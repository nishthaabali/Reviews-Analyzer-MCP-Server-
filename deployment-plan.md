# Deployment Plan: Gmail + Google Docs MCP Server on Vercel

> Companion to [architecture.md](architecture.md) and [README.md](README.md). This plan turns the local, stdio-only server into a **remote MCP server over Streamable HTTP**, hosted on Vercel, while keeping local stdio mode working unchanged.

---

## 1. Goal and scope

**Goal:** any MCP client (Cursor, Claude Code, Claude Desktop, Antigravity) can reach `send_email` and `append_to_doc` at a URL such as `https://gmail-docs-mcp.vercel.app/mcp`, with no local Python, `uv` or `token.json` on the client machine.

**In scope (this plan)**
- Single user: the server acts as **your** Google account, exactly as it does today.
- Streamable HTTP transport, stateless, on Vercel Python serverless functions.
- The endpoint is protected by a secret bearer token (API key).
- Local stdio mode (`uv run server.py`) keeps working.

**Out of scope (see §15, Future work)**
- Multiple users each signing in with their own Google account.
- A full MCP OAuth flow, which claude.ai web "custom connectors" require.

---

## 2. Why it can't be deployed as-is

| Current design (local) | Problem on Vercel | Change |
|---|---|---|
| `mcp.run()` uses **stdio** | Vercel serves HTTP requests. There is no long-lived child process. | Expose `mcp.streamable_http_app(...)` as an ASGI `app` |
| Sessions are kept in process memory | Serverless instances aren't sticky. A session started on one instance is unknown to the next one. | `stateless_http=True`, `json_response=True` |
| Token is read from and written back to **`token.json`** on disk | The deployment filesystem is read-only (only `/tmp` is writable, and it is ephemeral). Secrets must not be bundled. | Load the token from the **`GOOGLE_TOKEN_JSON` env var**, refresh it in memory, and never write it |
| No network listener, so no endpoint auth is needed | A public URL means **anyone could send email as you** | Require `Authorization: Bearer <MCP_API_KEY>` on every request |
| The SDK enables DNS-rebinding protection for `host="127.0.0.1"` (the default), with only localhost Host headers allowed | Requests to `*.vercel.app` would be rejected | Pass explicit `TransportSecuritySettings` (see §5.3) |
| `add_timestamp` uses local machine time | Vercel functions run in **UTC** | Optional `DOC_TIMEZONE` env var (IANA name) |
| Google consent screen is in *Testing* | Refresh tokens expire after about 7 days, so the server breaks weekly | Publish the consent screen to *In production* (see §4) |
| Error text says "Run `uv run auth.py` in the server folder" | Misleading for a remote server | Make the message depend on the mode (see §5.1) |

---

## 3. Target architecture

```mermaid
flowchart LR
    subgraph Clients["MCP clients"]
        CU[Cursor]
        CC[Claude Code]
        CD["Claude Desktop<br/>(via mcp-remote)"]
        AG[Antigravity]
    end

    subgraph Vercel["Vercel (Python runtime)"]
        RW["vercel.json rewrite<br/>/(.*) → /api/index"]
        AUTH["BearerAuth ASGI wrapper<br/>checks MCP_API_KEY"]
        APP["MCPServer.streamable_http_app<br/>stateless, JSON responses"]
        TOOLS["server.py tools<br/>send_email / append_to_doc"]
        GA["google_auth.py<br/>creds from GOOGLE_TOKEN_JSON<br/>(in-memory refresh)"]
        ENV[("Env vars (Sensitive)<br/>MCP_API_KEY<br/>GOOGLE_TOKEN_JSON<br/>ALLOWED_RECIPIENT_DOMAINS")]
    end

    subgraph Google["Google APIs"]
        O[OAuth token endpoint]
        G[Gmail API]
        D[Docs API]
    end

    Clients -- "HTTPS POST /mcp<br/>Authorization: Bearer …" --> RW --> AUTH --> APP --> TOOLS --> GA
    ENV -.-> AUTH
    ENV -.-> GA
    GA -- refresh --> O
    TOOLS --> G
    TOOLS --> D
```

**What stays the same:** the two tools, their schemas and docstrings, input validation, the `_friendly_error` mapping, stderr logging (it appears in Vercel's runtime logs) and the scopes (`gmail.send`, `documents`).

**One-time sign-in still happens locally.** You run `uv run auth.py` on your machine to mint a refresh token, then copy `token.json`'s contents into a Vercel environment variable. The Desktop OAuth client stays as it is.

---

## 4. Phase 0: Prerequisites

| # | Task | Notes |
|---|---|---|
| 0.1 | Create a Vercel account and install the CLI: `npm i -g vercel`, then `vercel login` | The Hobby plan is enough for personal, non-commercial use |
| 0.2 | Put the project under git: `git init`, commit, push to a **private** GitHub repo | The folder isn't a git repo yet. Check `git status` before the first commit to confirm `credentials.json` and `token.json` are **not** staged. `.gitignore` already covers them. |
| 0.3 | **Google Cloud → OAuth consent screen → Publish app** (move from *Testing* to *In production*) | Stops the 7-day refresh-token expiry. Without verification, Google shows an "unverified app" warning at sign-in. You click through it once, which is fine for personal use (limit of 100 users). |
| 0.4 | After publishing, **delete `token.json` and re-run `uv run auth.py`** | Tokens minted while the app was in *Testing* keep the 7-day expiry |
| 0.5 | Generate the endpoint API key: `python -c "import secrets; print(secrets.token_urlsafe(32))"` | Store it in a password manager. This is `MCP_API_KEY`. |

---

## 5. Phase 1: Code changes

The aim is minimal edits that keep stdio mode working. Files touched:

```
M3 - MCP Server/
├── api/
│   └── index.py          NEW   Vercel entrypoint: HTTP app + bearer auth
├── google_auth.py        EDIT  load token from GOOGLE_TOKEN_JSON, no disk writes
├── server.py             EDIT  DOC_TIMEZONE, mode-aware error text
├── vercel.json           NEW   rewrite all paths to the function
├── .vercelignore         NEW   never upload secrets / venv
├── requirements.txt      NEW   generated from uv.lock (for the Vercel build)
├── .python-version       NEW   pin the Python version (e.g. 3.12)
└── pyproject.toml        EDIT  add tzdata
```

### 5.1 `google_auth.py`: credentials from an env var

Add an env-var source that takes priority over the file. When it is used, cache the credentials object in memory, so a warm instance refreshes once an hour instead of on every call, and never write it to disk.

```python
import json

_env_creds: Credentials | None = None  # warm-instance cache (env mode only)

def _from_env() -> Credentials | None:
    raw = os.environ.get("GOOGLE_TOKEN_JSON")
    if not raw:
        return None
    try:
        creds = Credentials.from_authorized_user_info(json.loads(raw))
    except (ValueError, KeyError):
        raise AuthError("GOOGLE_TOKEN_JSON is not valid token.json content.")
    return creds if creds.has_scopes(SCOPES) else None

def remote_mode() -> bool:
    return bool(os.environ.get("GOOGLE_TOKEN_JSON"))

def get_credentials(interactive: bool = False) -> Credentials:
    global _env_creds
    if remote_mode():
        creds = _env_creds or _from_env()
        if creds and creds.valid:
            _env_creds = creds
            return creds
        if creds and creds.refresh_token:
            try:
                creds.refresh(Request())      # in memory only, filesystem is read-only
                _env_creds = creds
                return creds
            except RefreshError:
                pass
        raise AuthError(NOT_SIGNED_IN_REMOTE)
    ...  # existing file-based logic unchanged
```

The new message:

```python
NOT_SIGNED_IN_REMOTE = (
    "The server's Google sign-in expired or was revoked. On your machine run "
    "`uv run auth.py`, paste the new token.json into the GOOGLE_TOKEN_JSON env var "
    "in Vercel, and redeploy."
)
```

In `server.py`, `_friendly_error` should return `NOT_SIGNED_IN_REMOTE` instead of `NOT_SIGNED_IN` for HTTP 401 when `remote_mode()` is true. The "lacks the required scope" message should get the same treatment.

### 5.2 `server.py`: timezone for `add_timestamp`

```python
from zoneinfo import ZoneInfo

def _now() -> datetime:
    tz = os.environ.get("DOC_TIMEZONE")   # e.g. "Asia/Kolkata", "Europe/London"
    return datetime.now(ZoneInfo(tz)) if tz else datetime.now()
```

Replace `datetime.now()` in `append_to_doc` with `_now()`. Add `tzdata` to `pyproject.toml` dependencies so `zoneinfo` works even if the runtime image has no system tz database.

`if __name__ == "__main__": mcp.run()` stays as it is, so local stdio mode is unaffected.

### 5.3 `api/index.py`: the Vercel entrypoint (new)

Vercel's Python runtime serves an ASGI callable named `app`. This file builds the stateless HTTP app from the existing `mcp` instance and wraps it in a bearer-token check.

```python
"""Vercel entrypoint: serves the MCP server over Streamable HTTP at /mcp."""
import hmac
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # import root modules

from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

from server import mcp

_inner = mcp.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,    # no server-side sessions: any instance can answer any request
    json_response=True,     # plain JSON replies instead of SSE streams
    # The SDK's default (host=127.0.0.1) only allows localhost Host headers.
    # DNS-rebinding protection is meant for servers on localhost; for this public
    # HTTPS endpoint the bearer token below is the access control.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


class BearerAuth:
    """Rejects any HTTP request without `Authorization: Bearer <MCP_API_KEY>`."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":           # let 'lifespan' events pass straight through
            key = os.environ.get("MCP_API_KEY", "")
            got = dict(scope["headers"]).get(b"authorization", b"")
            if not key:
                resp = JSONResponse({"error": "server misconfigured: MCP_API_KEY unset"}, 500)
                return await resp(scope, receive, send)
            if not hmac.compare_digest(got, f"Bearer {key}".encode()):
                resp = JSONResponse({"error": "unauthorized"}, 401)
                return await resp(scope, receive, send)
        await self.app(scope, receive, send)


app = BearerAuth(_inner)
```

Notes:
- **Fail closed:** if `MCP_API_KEY` is missing, every request gets a 500. The server is never left open.
- `hmac.compare_digest` is a constant-time comparison, so the key can't be recovered by timing attacks.
- The SDK's Starlette app has a **lifespan** that starts the `StreamableHTTPSessionManager`, and each manager can be started only once. **As implemented**, [api/index.py](api/index.py) doesn't depend on the host sending ASGI lifespan events. It starts the manager lazily on the first request, in a background task behind an `asyncio.Lock`, once per event loop, and builds a fresh app if the loop changes. The snippet above is the simplified version.

### 5.4 `vercel.json` (new)

```json
{
  "$schema": "https://openapi.vercel.sh/vercel.json",
  "functions": {
    "api/index.py": { "maxDuration": 60 }
  },
  "rewrites": [
    { "source": "/(.*)", "destination": "/api/index" }
  ]
}
```

- The rewrite sends `/mcp` (and every other path) to the one function. **Correction after deployment:** the Python runtime hands the app the *rewritten* path (`/api/index`), not the original one, so `/mcp` returned 404. `api/index.py` now maps every path to `/mcp` after the auth check.
- Tool calls take 1–3 s, so 60 s is plenty.
- Optional: add `"regions": ["bom1"]` (or the region closest to you) to reduce latency. The default is `iad1`.

### 5.5 `.vercelignore` (new)

The Vercel CLI uploads the local folder, so list the secrets explicitly instead of relying on `.gitignore`:

```
credentials.json
token.json
client_secret*.json
.venv/
__pycache__/
*.pyc
```

### 5.6 Dependencies and Python version

```bash
uv add tzdata
uv export --no-dev --no-hashes -o requirements.txt   # re-run whenever dependencies change
echo 3.12 > .python-version
```

Vercel can read `pyproject.toml`/`uv.lock` directly, but a committed `requirements.txt` makes the build predictable. `mcp[cli]` brings in extra CLI packages (`typer`, `rich`). They are harmless and well under the function size limit. You could split them into a dev group later.

---

## 6. Phase 2: Test locally over HTTP (before touching Vercel)

```powershell
# PowerShell, from the project folder
$env:MCP_API_KEY = "<your key>"
$env:GOOGLE_TOKEN_JSON = Get-Content token.json -Raw
$env:DOC_TIMEZONE = "Asia/Kolkata"          # optional, use your own zone
uv run uvicorn api.index:app --port 8000
```

In a second terminal:

```bash
npx @modelcontextprotocol/inspector
```

Connect with **Transport = Streamable HTTP**, **URL = `http://localhost:8000/mcp`**, and header `Authorization: Bearer <your key>`.

| Check | Expected |
|---|---|
| No / wrong `Authorization` header | HTTP 401, `{"error":"unauthorized"}` |
| `tools/list` | `send_email`, `create_draft`, `append_to_doc`, `create_doc`, `replace_doc_content` |
| `append_to_doc` on a test doc with `add_timestamp=true` | Text appended, timestamp in `DOC_TIMEZONE` |
| `send_email` to yourself | Email arrives |
| Corrupt `GOOGLE_TOKEN_JSON` | Friendly message about the env var, no stack trace |
| `uv run server.py` (stdio) and `uv run mcp dev server.py` | Still work exactly as before |

Optional, closest to production: `vercel dev` runs the function through Vercel's own runtime locally, using env vars from `vercel env pull`.

---

## 7. Phase 3: Create the Vercel project and set secrets

```bash
vercel link                      # create / link the project (framework preset: Other)
```

Set environment variables (Dashboard → Project → Settings → Environment Variables, or the CLI). **Mark the secrets as Sensitive** so they can't be read back from the dashboard.

| Variable | Environments | Value | Sensitive |
|---|---|---|---|
| `MCP_API_KEY` | Production (+ Preview if you test previews) | Key from step 0.5 | Yes |
| `GOOGLE_TOKEN_JSON` | Production (+ Preview) | Full contents of `token.json` | Yes |
| `ALLOWED_RECIPIENT_DOMAINS` | Production | e.g. `gmail.com,yourcompany.com`. **Strongly recommended** on a public endpoint. | No |
| `DOC_TIMEZONE` | All | IANA zone, e.g. `Asia/Kolkata` | No |
| `LOG_LEVEL` | All | `INFO` | No |

CLI equivalent for the token (reads the value from stdin, so it never appears in shell history):

```bash
vercel env add GOOGLE_TOKEN_JSON production < token.json
vercel env add MCP_API_KEY production
```

`GOOGLE_CREDENTIALS_PATH` and `GOOGLE_TOKEN_PATH` are **not** needed on Vercel.

---

## 8. Phase 4: Deploy, smoke-test, promote

1. **Preview deploy:** `vercel` (or push a branch, if the GitHub repo is connected).
   - Preview URLs sit behind **Vercel Authentication** (Deployment Protection) by default, and MCP clients can't get past it. Either test previews with a *Protection Bypass for Automation* secret sent as the `x-vercel-protection-bypass` header, or skip straight to production for this single-user server.
2. **Production deploy:** `vercel --prod` (or merge to `main`).
3. **Smoke test** with curl. This is a stateless `initialize` call and should return JSON with `serverInfo.name = "gmail-docs"`:

   ```bash
   curl -s https://<project>.vercel.app/mcp \
     -H "Authorization: Bearer $MCP_API_KEY" \
     -H "Content-Type: application/json" \
     -H "Accept: application/json, text/event-stream" \
     -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
   ```

   Then repeat the without-key call and confirm you get a **401**.
4. Run the Inspector checks from §6 against the production URL.
5. Check **Vercel → Project → Logs**: you should see `send_email ok recipients=1 id=...` style lines, and no bodies or tokens.

**Rollback:** Vercel keeps every deployment immutable. Use Dashboard → Deployments → *Promote to Production* on the last good one, or `vercel rollback`.

---

## 9. Phase 5: Point clients at the remote server

Replace `<project>` and keep the key out of committed files (use env interpolation where the client supports it).

**Cursor** (`~/.cursor/mcp.json`):
```json
{
  "mcpServers": {
    "gmail-docs": {
      "url": "https://<project>.vercel.app/mcp",
      "headers": { "Authorization": "Bearer ${env:GMAIL_DOCS_MCP_KEY}" }
    }
  }
}
```

**Claude Code:**
```bash
claude mcp add --transport http gmail-docs https://<project>.vercel.app/mcp \
  --header "Authorization: Bearer <MCP_API_KEY>"
```

**Claude Desktop** (its config file launches local processes, so bridge to the remote server with `mcp-remote`; Node.js required):
```json
{
  "mcpServers": {
    "gmail-docs": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://<project>.vercel.app/mcp",
               "--header", "Authorization:${AUTH_HEADER}"],
      "env": { "AUTH_HEADER": "Bearer <MCP_API_KEY>" }
    }
  }
}
```

**Antigravity:** in the raw MCP config, use the remote-server form (`serverUrl` plus `headers` with the same `Authorization` value). Check the current Antigravity docs for the exact key names.

**claude.ai (web) custom connectors** don't support a static bearer header. They need OAuth (see §15).

Keep **auto-approve off for `send_email`** in every client, as in local mode.

---

## 10. Operations runbook

| Situation | Action |
|---|---|
| Tools return "server's Google sign-in expired or was revoked" | Locally: delete `token.json`, run `uv run auth.py`. Update `GOOGLE_TOKEN_JSON` in Vercel. Redeploy (env changes only apply to new deployments). |
| `MCP_API_KEY` leaked or rotating | Generate a new key, update the env var, redeploy, update each client config |
| Suspected misuse of Gmail | Revoke the app at myaccount.google.com/permissions, rotate `MCP_API_KEY`, review Vercel logs, then re-auth |
| Dependency change | `uv add …`, then `uv export --no-dev --no-hashes -o requirements.txt`, commit, deploy |
| Bad deploy | Promote the previous deployment / `vercel rollback` |
| Debugging | Vercel → Logs (stderr from `server.py`). Raise `LOG_LEVEL=DEBUG` temporarily. |

---

## 11. Security checklist

- [ ] `credentials.json` / `token.json` are absent from git history **and** from the uploaded deployment (`.vercelignore`). Confirm under Deployment → Source.
- [ ] `MCP_API_KEY` and `GOOGLE_TOKEN_JSON` are stored as **Sensitive** env vars, never in code or `vercel.json`.
- [ ] Requests without the key get 401, and a missing key gets 500 (fails closed).
- [ ] `ALLOWED_RECIPIENT_DOMAINS` is set in production. It limits the damage if the key leaks.
- [ ] Logs still contain only the tool name, recipient count, doc ID and status. No bodies, no tokens, no `Authorization` header.
- [ ] Scopes are limited to `gmail.send`, `gmail.compose` and `documents`. Don't add read scopes for the remote deployment.
- [ ] The GitHub repo is private.
- [ ] Optional: a Vercel Firewall rate-limit rule on `/mcp` (e.g. 30 requests/min per IP).

---

## 12. Risks and mitigations

| Risk | Likelihood | Mitigation |
|---|---|---|
| Endpoint key leaks, so someone sends email as you | Medium | Domain allowlist, key rotation runbook, Google access revocation, optional rate limit |
| Refresh token expires or is revoked | Low once the consent screen is *In production* | Remote-specific error message plus the §10 runbook |
| The ASGI lifespan doesn't run on Vercel, so the session manager isn't started | Mitigated | `api/index.py` starts the manager itself on the first request (tested with no lifespan events and with a new event loop per request) |
| Cold starts (~1–2 s for Google client imports) | Medium | Acceptable for human-paced tool calls. Fluid compute reuses warm instances. |
| `requirements.txt` drifts from `uv.lock` | Medium | Regenerate in the same commit as any dependency change (optionally a pre-commit hook) |
| Timestamps appear in UTC | High if unset | Set `DOC_TIMEZONE` |
| Client doesn't support remote HTTP plus custom headers | Low | Use the `mcp-remote` bridge (as for Claude Desktop) |

---

## 13. Acceptance criteria

- [ ] `https://<project>.vercel.app/mcp` answers `initialize` and `tools/list` (all five tools) with a valid key, and returns 401 without one.
- [ ] *"Append 'Deployed on Vercel ✅' to <doc URL> with a timestamp"* works from at least two clients. The timestamp is in `DOC_TIMEZONE`.
- [ ] *"Send an email to me@… with subject 'Vercel MCP test'"* asks for approval and the email arrives.
- [ ] A recipient outside `ALLOWED_RECIPIENT_DOMAINS` is refused with the friendly message.
- [ ] A broken `GOOGLE_TOKEN_JSON` produces the remote re-auth message, not a stack trace.
- [ ] Local stdio mode (`uv run server.py`) still passes the original acceptance criteria.
- [ ] No secrets in git, in the deployment source or in the logs.

---

## 14. Follow-up documentation

- **README.md:** add a "Remote deployment (Vercel)" section with the env var table (§7) and client snippets (§9).
- **architecture.md:** update §1 (transport options), §6 (new env vars `GOOGLE_TOKEN_JSON`, `MCP_API_KEY`, `DOC_TIMEZONE`), §7.2 (threat table: public endpoint and bearer key) and §11 (decision record: "stateless Streamable HTTP on Vercel").

---

## 15. Future work (v3)

- **MCP OAuth instead of a static key:** configure `MCPServer(auth=AuthSettings(...), token_verifier=...)` with an external identity provider (e.g. Auth0, WorkOS, Clerk, Stytch). This enables claude.ai web custom connectors and per-device revocation.
- **Multi-user:** each user completes Google OAuth through a web callback (*Web application* OAuth client) and refresh tokens are stored per user, encrypted, in a store such as Upstash Redis or Vercel Postgres. `google_auth.py` is already the only module that knows where tokens live, so this change stays contained.
- **`create_draft` tool** as a safer default than sending directly from a remote endpoint.

---

## 16. Effort estimate

| Phase | Effort |
|---|---|
| 0 Prerequisites (git, Vercel, consent screen, re-auth) | ~30 min |
| 1 Code changes | ~1–2 h |
| 2 Local HTTP testing | ~30 min |
| 3–4 Vercel setup, deploy, smoke test | ~30–45 min |
| 5 Client wiring | ~15 min per client |
| Docs updates | ~30 min |
