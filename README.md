# gmail-docs-mcp

A small [MCP](https://modelcontextprotocol.io) server that gives any MCP client (Cursor, Antigravity, Claude Desktop, Claude Code) five tools:

| Tool | What it does |
|---|---|
| `send_email(to, subject, body, cc?)` | Sends a plain-text email from **your** Gmail account |
| `create_draft(to, subject, body, cc?)` | Saves a plain-text email to Gmail **Drafts without sending it**, so you can review and send it yourself |
| `append_to_doc(document, text, add_timestamp?)` | Appends text on a new line at the end of an existing Google Doc (doc ID or full URL) |
| `create_doc(title, text?)` | Creates a new Google Doc at the top level of your My Drive, optionally with initial text, and returns its URL |
| `replace_doc_content(document, text)` | **Overwrites** the whole body of an existing Google Doc with new text. Headers and footers are kept. |

It signs in once as you with OAuth, and the token is refreshed automatically. It runs in two modes:

| Mode | Transport | Where the token lives | Setup |
|---|---|---|---|
| **Local** (default) | stdio. The client launches `server.py`. | `token.json` on disk | Sections 1–6 |
| **Remote** | Streamable HTTP at `https://<project>.vercel.app/mcp`, protected by an API key | `GOOGLE_TOKEN_JSON` env var on Vercel | Sections 1–3, then [section 7](#7-deploy-to-vercel-remote-mode) |

See [problemStatement.md](problemStatement.md) for the requirements, [architecture.md](architecture.md) for the design and [deployment-plan.md](deployment-plan.md) for the full Vercel plan.

```
server.py         MCP server + the five tools (runs stdio when executed directly)
google_auth.py    scopes, token sources (file or env var), load / refresh / save credentials
auth.py           one-time browser sign-in from the terminal
api/index.py      Vercel entrypoint: Streamable HTTP at /mcp + bearer-key check
vercel.json       routes every path to api/index.py
.vercelignore     keeps credentials.json / token.json out of uploads
requirements.txt  generated from uv.lock for the Vercel build
```

---

## 1. Prerequisites

- Python 3.10+
- [`uv`](https://docs.astral.sh/uv/). Install it with `pip install uv`, or use the official installer:
  - macOS/Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`
  - Windows: `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`

## 2. Google Cloud setup (one time)

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project (for example `mcp-gmail-docs`).
2. **APIs & Services → Library**: enable the **Gmail API** and the **Google Docs API**.
3. **OAuth consent screen**: set User type to *External* and leave the app in *Testing*. Add your own Gmail address under **Test users**. If you'll deploy to Vercel, **publish the app** (*In production*) instead, so the refresh token doesn't expire every 7 days. You'll see an "unverified app" warning at sign-in; click through it.
4. **Credentials → Create credentials → OAuth client ID → Desktop app.** Download the JSON and save it as `credentials.json` in this folder.

The server asks for exactly three scopes, and none of them can read your mail:

| Scope | Used by |
|---|---|
| `gmail.send` | `send_email` |
| `gmail.compose` | `create_draft`. This scope can create and manage drafts and send mail, but can't read your inbox. |
| `documents` | `append_to_doc`, `create_doc`, `replace_doc_content` |

> **Upgrading from the two-tool version?** The old `token.json` lacks `gmail.compose`, so the server reports "Not signed in". Run `uv run auth.py` again and approve all permissions. It notices the missing scope and starts a new sign-in automatically. On Vercel, also paste the new `token.json` into `GOOGLE_TOKEN_JSON` and redeploy.

## 3. Sign in (one time)

```bash
uv run auth.py
```

A browser opens. Approve **all** permissions (Gmail send, Gmail compose, Docs), and the script writes `token.json`. Later runs refresh the token silently.

> In *Testing* mode, Google expires refresh tokens after about 7 days. If the tools start saying "Not signed in", run `uv run auth.py` again. If that doesn't fix it, delete `token.json` first.

## 4. Try it in the MCP Inspector

```bash
uv run mcp dev server.py
```

Call `append_to_doc` against a test doc, then call `send_email` with your own address. Then try `create_doc`, `create_draft` (check Gmail → Drafts), and `replace_doc_content` on a **throwaway** doc.

## 5. Add it to a client (local mode)

Every client uses the same block. For the hosted version, see [7.4](#74-connect-clients-to-the-remote-server). Replace the path with this folder's absolute path. On Windows, use forward slashes (`C:/Users/you/...`) or escaped backslashes (`C:\\Users\\you\\...`).

```json
{
  "mcpServers": {
    "gmail-docs": {
      "command": "uv",
      "args": ["run", "--directory", "/ABSOLUTE/PATH/TO/gmail-docs-mcp", "server.py"],
      "env": {
        "GOOGLE_CREDENTIALS_PATH": "/ABSOLUTE/PATH/TO/gmail-docs-mcp/credentials.json",
        "GOOGLE_TOKEN_PATH": "/ABSOLUTE/PATH/TO/gmail-docs-mcp/token.json"
      }
    }
  }
}
```

| Client | Where the config goes |
|---|---|
| **Cursor** | `~/.cursor/mcp.json` (global) or `.cursor/mcp.json` (project). Look for a green dot in *Settings → MCP*. |
| **Antigravity** | Agent panel → **…** → *MCP Servers* → *Manage MCP Servers* → *View raw config* (`~/.gemini/config/mcp_config.json`) |
| **Claude Desktop** | *Settings → Developer → Edit Config* (`claude_desktop_config.json`), then restart the app |
| **Claude Code** | `claude mcp add gmail-docs -- uv run --directory /ABSOLUTE/PATH/TO/gmail-docs-mcp server.py`, or a project `.mcp.json` containing the block above |

Keep **auto-approve off** for `send_email` and `replace_doc_content`, so you approve every send and every overwrite.

### Optional environment variables

| Variable | Default | Purpose |
|---|---|---|
| `GOOGLE_CREDENTIALS_PATH` | `<this folder>/credentials.json` | OAuth client file (only used by `auth.py`) |
| `GOOGLE_TOKEN_PATH` | `<this folder>/token.json` | Where the token is stored |
| `ALLOWED_RECIPIENT_DOMAINS` | unset (no restriction) | Comma-separated, e.g. `example.com,mycompany.com`. `send_email` refuses `to` or `cc` addresses outside these domains. `create_draft` isn't restricted, because nothing is sent. |
| `DOC_TIMEZONE` | unset (machine's local time) | IANA time zone for `add_timestamp`, e.g. `Asia/Kolkata` |
| `LOG_LEVEL` | `INFO` | Log verbosity. Logs go to stderr and show up in the client's MCP log panel. |

## 6. Example prompts

- *"Send an email to me@myaddress.com with subject 'MCP test' saying hello."*
- *"Append 'Tested MCP server ✅' to https://docs.google.com/document/d/XXXX/edit with a timestamp."*
- *"Draft an email to priya@example.com summarising this chat. Don't send it."*
- *"Create a new Google Doc called 'Weekly Log' with today's notes."*
- *"Replace everything in https://docs.google.com/document/d/XXXX/edit with this cleaned-up version."*

## 7. Deploy to Vercel (remote mode)

Remote mode runs the same tools as a stateless HTTP endpoint on Vercel, so clients need only a URL and a key, with no local Python or `uv`. It is still **single-user**: the server always acts as the Google account that ran `auth.py`. The full plan, with risks and a runbook, is in [deployment-plan.md](deployment-plan.md).

### 7.1 One-time setup

1. Complete sections 1–3. Publish the consent screen first (step 2.3), **then** run `uv run auth.py`. Tokens minted while the app was in *Testing* still expire after 7 days.
2. Generate an API key for the endpoint and keep it in a password manager:
   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```
3. Install the Vercel CLI and link the project (framework preset: *Other*):
   ```bash
   npm i -g vercel
   vercel login
   vercel link
   ```
4. Set the environment variables (Dashboard → *Settings → Environment Variables*). Mark the secrets **Sensitive**.

   | Variable | Value | Sensitive |
   |---|---|---|
   | `MCP_API_KEY` | The key from step 2 | Yes |
   | `GOOGLE_TOKEN_JSON` | Full contents of `token.json` | Yes |
   | `ALLOWED_RECIPIENT_DOMAINS` | e.g. `gmail.com,yourcompany.com`. **Strongly recommended** on a public endpoint. | No |
   | `DOC_TIMEZONE` | e.g. `Asia/Kolkata` (Vercel runs in UTC) | No |
   | `LOG_LEVEL` | `INFO` | No |

   From the CLI, the token can be piped in so it never appears in shell history:
   ```bash
   vercel env add GOOGLE_TOKEN_JSON production < token.json
   vercel env add MCP_API_KEY production
   ```

### 7.2 Test locally over HTTP (optional)

```powershell
$env:MCP_API_KEY = "<your key>"
$env:GOOGLE_TOKEN_JSON = Get-Content token.json -Raw
uv run uvicorn api.index:app --port 8000
```

Then run `npx @modelcontextprotocol/inspector`, choose **Streamable HTTP**, enter `http://localhost:8000/mcp`, and add the header `Authorization: Bearer <your key>`.

### 7.3 Deploy and check

```bash
vercel --prod
curl -s https://<project>.vercel.app/mcp \
  -H "Authorization: Bearer <your key>" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
```

The reply should contain `"name":"gmail-docs"`. The same request without the `Authorization` header must return **401**.

Preview deployments sit behind Vercel's Deployment Protection, which MCP clients can't pass. Test against production, or use a protection-bypass header.

### 7.4 Connect clients to the remote server

| Client | Config |
|---|---|
| **Cursor** | `~/.cursor/mcp.json`: `{"mcpServers": {"gmail-docs": {"url": "https://<project>.vercel.app/mcp", "headers": {"Authorization": "Bearer ${env:GMAIL_DOCS_MCP_KEY}"}}}}` |
| **Claude Code** | `claude mcp add --transport http gmail-docs https://<project>.vercel.app/mcp --header "Authorization: Bearer <your key>"` |
| **Claude Desktop** | Bridge with `mcp-remote` (needs Node.js). See the block below. |
| **Antigravity** | Remote-server entry (`serverUrl` + `headers` with the same `Authorization` value). Check Antigravity's docs for the exact keys. |

```json
{
  "mcpServers": {
    "gmail-docs": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://<project>.vercel.app/mcp",
               "--header", "Authorization:${AUTH_HEADER}"],
      "env": { "AUTH_HEADER": "Bearer <your key>" }
    }
  }
}
```

claude.ai web custom connectors can't send a static API key, so they aren't supported yet (they need OAuth).

### 7.5 Maintenance

| Task | Steps |
|---|---|
| Google sign-in expired or revoked | Locally: delete `token.json`, run `uv run auth.py`, update `GOOGLE_TOKEN_JSON` in Vercel, then redeploy. Env changes only apply to new deployments. |
| Rotate the API key | New key, then update `MCP_API_KEY`, redeploy, and update each client |
| Change dependencies | `uv add …`, then `uv export --no-dev --no-hashes --no-emit-project -o requirements.txt`, commit, deploy |
| Roll back | Vercel → *Deployments* → *Promote to Production* on the last good one, or `vercel rollback` |
| Logs | Vercel → *Logs* (the server's stderr) |

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| Server shows red / fails to start in a GUI client | The app can't find `uv`. Put the full path in `"command"` (find it with `where uv` on Windows or `which uv` on macOS/Linux). |
| "Not signed in to Google (or the sign-in expired)" | Run `uv run auth.py` in this folder |
| "The saved token lacks the required scope", or "Not signed in" right after upgrading | Run `uv run auth.py` (delete `token.json` first if that doesn't help), approving all permissions. Remote: update `GOOGLE_TOKEN_JSON` and redeploy. |
| `create_doc` works but you can't find the doc | It's at the top level of **My Drive**. The tool returns its URL. |
| "credentials.json not found at …" | Download the Desktop OAuth client JSON (step 2.4) |
| "Document not found" / "You don't have edit access" | Check the doc URL, and make sure the signed-in account can **edit** the doc |
| `access_blocked` / "app not verified" during sign-in | Add your address as a **Test user** on the OAuth consent screen |
| Client reports a protocol / JSON parse error | Something wrote to stdout. `server.py` must never `print()`; it only logs to stderr. |
| **Remote:** HTTP 401 `{"error":"unauthorized"}` | The client isn't sending `Authorization: Bearer <MCP_API_KEY>`, or the key doesn't match the Vercel env var |
| **Remote:** HTTP 500 "MCP_API_KEY unset" | Set `MCP_API_KEY` in Vercel and redeploy. The server refuses all requests without it. |
| **Remote:** "The server's Google sign-in expired or was revoked" | See 7.5. Re-run `auth.py` locally, update `GOOGLE_TOKEN_JSON`, redeploy. |
| **Remote:** "GOOGLE_TOKEN_JSON is not valid token.json content" | Paste the whole file, including the braces, with no extra quoting |
| **Remote:** timestamps are in UTC / "DOC_TIMEZONE … is not a valid IANA time zone" | Set `DOC_TIMEZONE` to a name like `Asia/Kolkata` or `Europe/London` |
| **Remote:** sign-in stops working after about a week | The consent screen is still in *Testing*. Publish it (step 2.3), then re-run `auth.py`. |

## Security notes

- `credentials.json` and `token.json` are git-ignored and listed in `.vercelignore`. Never commit or upload them. To keep them outside the repo, point the env vars at another folder.
- Logs record only the tool name, recipient count, doc ID and status. Email bodies and tokens are never logged.
- **Local mode** has no network listener (stdio only). `auth.py` opens a localhost port only briefly, during sign-in.
- **Remote mode** is a public URL. Every request needs `Authorization: Bearer <MCP_API_KEY>` (checked in constant time), and the server fails closed if the key isn't configured. Keep `MCP_API_KEY` and `GOOGLE_TOKEN_JSON` as Sensitive env vars, set `ALLOWED_RECIPIENT_DOMAINS`, and keep the GitHub repo private. If the key leaks, rotate it and revoke the app at myaccount.google.com/permissions.
