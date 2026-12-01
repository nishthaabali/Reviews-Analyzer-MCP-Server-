# Problem Statement: Gmail + Google Docs MCP Server

> **How to use this file:** Put it at the root of an empty project folder, open the folder in Cursor, Antigravity or Claude Code, and tell the agent:
> *"Read problemStatement.md and build the MCP server it describes. Follow the milestones in order and stop after each one so I can test it."*

---

## 1. Background

The **Model Context Protocol (MCP)** is an open standard that lets AI assistants (Claude, Cursor, Antigravity and others) call external tools through a small local or remote "server." The server exposes **tools** with typed inputs. The assistant decides when to call them, and the host app asks the user to approve each call.

Today, sending a quick email or appending notes to a running Google Doc means leaving the AI chat, switching tabs and copy-pasting. We want the assistant to do both directly, with the user approving each action.

## 2. Problem

> As someone who works with AI assistants all day, I want to say *"email this summary to priya@example.com"* or *"append today's meeting notes to my Weekly Log doc"* and have it happen. I don't want to copy-paste between the chat, Gmail and Google Docs.

## 3. Goals

1. Build a **minimal, working MCP server** that exposes exactly two tools:
   - `send_email`: sends an email from the user's own Gmail account.
   - `append_to_doc`: appends text to the end of an existing Google Doc.
2. The **same server** works in **Cursor, Antigravity, Claude Desktop and Claude Code** with config changes only, no code changes.
3. Authentication is a **one-time OAuth sign-in** as the user. Tokens are stored locally and refreshed automatically.
4. The code is small and readable (roughly 150–250 lines), so it can serve as a learning project and a portfolio piece.

## 4. Non-goals (v1)

- Reading or searching the inbox, or reading full documents (see stretch goals).
- Attachments, HTML templates, CC/BCC scheduling, drafts.
- Creating new Google Docs, or rich formatting (headings, tables, images).
- Hosting the server remotely or supporting multiple users. v1 is **local, single-user, stdio transport**.
- A UI. The AI client is the UI.

## 5. Users and user stories

| # | As a… | I want to… | So that… |
|---|-------|-----------|----------|
| U1 | user in an AI chat | ask the assistant to email someone a message it just wrote | I don't have to open Gmail |
| U2 | user | append notes or a summary to a specific Google Doc | my running log stays up to date |
| U3 | user | see exactly what will be sent or appended before it happens | nothing goes out by mistake |
| U4 | developer | add the server to any MCP client with a short JSON block | I can reuse it everywhere |
| U5 | developer | get clear error messages (bad doc ID, expired token, missing scope) | I can fix problems myself |

## 6. Recommended tech stack

| Concern | Choice | Why |
|---|---|---|
| Language | **Python 3.10+** | Simplest MCP SDK, and Google's client libraries are mature |
| MCP SDK | `mcp` (official Python SDK) using **`FastMCP`** | Tools are plain decorated functions, and the schema is generated from type hints |
| Package manager / runner | **`uv`** | One command (`uv run`) works the same way in every client config |
| Google APIs | `google-api-python-client`, `google-auth-oauthlib`, `google-auth-httplib2` | Official libraries |
| Transport | **stdio** | Supported by every target client, nothing to host |

> Alternative: TypeScript with `@modelcontextprotocol/sdk` + `googleapis` is equally valid. If the agent picks it, keep the same tool names and schemas.

## 7. Functional requirements

### Tool 1: `send_email`

**Description (shown to the model):** "Send a plain-text email from the user's Gmail account. Always show the user the recipient, subject and body and get their confirmation before calling."

**Inputs**

| Field | Type | Required | Rules |
|---|---|---|---|
| `to` | string | yes | One or more addresses, comma-separated. Validate the email format. |
| `subject` | string | yes | Non-empty, max 200 characters |
| `body` | string | yes | Plain text, non-empty |
| `cc` | string | no | Comma-separated addresses |

**Behaviour**
1. Build an RFC 2822 message (Python `email.message.EmailMessage`).
2. Base64url-encode it and call **Gmail API `users.messages.send`** with `userId="me"`.
3. Return: `"Email sent to <to>. Message ID: <id>"`.

**Errors to handle:** invalid address, missing or expired token, insufficient scope, API quota or HTTP errors. Return a readable message and never a raw stack trace.

### Tool 2: `append_to_doc`

**Description (shown to the model):** "Append text to the end of an existing Google Doc. Accepts a document ID or a full Google Docs URL."

**Inputs**

| Field | Type | Required | Rules |
|---|---|---|---|
| `document` | string | yes | Doc ID **or** full `docs.google.com/document/d/<ID>/...` URL. Extract the ID with a regex. |
| `text` | string | yes | Non-empty |
| `add_timestamp` | boolean | no (default `false`) | If true, prefix the text with `[YYYY-MM-DD HH:MM]` in local time |

**Behaviour**
1. Parse the document ID.
2. Call **Docs API `documents.batchUpdate`** with one `insertText` request using `endOfSegmentLocation: {}` (appends at the end of the body, so no index maths is needed).
3. Start the inserted text with a newline so it lands on its own line.
4. Return: `"Appended N characters to '<doc title>'"`. Fetch the title with `documents.get`, or skip it if that adds complexity.

**Errors to handle:** doc not found or no edit access (403/404), bad URL, auth errors.

### Authentication

- Use an **OAuth 2.0 "Desktop app" client** created in Google Cloud Console. The user downloads `credentials.json`.
- **Scopes (least privilege):**
  - `https://www.googleapis.com/auth/gmail.send`
  - `https://www.googleapis.com/auth/documents`
- First run: open a browser for consent (`InstalledAppFlow.run_local_server`) and save `token.json`.
- Later runs: load `token.json` and refresh it automatically when expired.
- File locations come from environment variables, with defaults:
  - `GOOGLE_CREDENTIALS_PATH` (default `./credentials.json`)
  - `GOOGLE_TOKEN_PATH` (default `./token.json`)
- Provide a separate **`auth.py`** (or `uv run server.py --auth`) that runs the consent flow once from the terminal. MCP clients run the server headless over stdio, so the first sign-in shouldn't happen inside the client.

## 8. Non-functional requirements

- **Security**
  - `credentials.json` and `token.json` must be in `.gitignore`. They must never be logged or committed.
  - **Never print to stdout** apart from MCP protocol traffic, because stdio servers break if you do. All logging goes to **stderr**.
  - Request only the two scopes above.
  - Optional safety switch: an `ALLOWED_RECIPIENT_DOMAINS` env var. If it is set, refuse to email addresses outside those domains.
- **Human in the loop:** tool descriptions tell the model to confirm with the user before acting. MCP clients also show an approval prompt per tool call, and **auto-approve should stay off** for `send_email`.
- **Portability:** run with `uv run --directory <abs path> server.py` so every client launches it the same way.
- **Simplicity:** one `server.py` file plus a `google_auth.py` helper is enough. No frameworks beyond those listed.

## 9. Proposed project structure

```
gmail-docs-mcp/
├── problemStatement.md      # this file
├── README.md                # setup + client configs
├── pyproject.toml           # deps: mcp[cli], google-api-python-client, google-auth-oauthlib, google-auth-httplib2
├── server.py                # FastMCP server + 2 tools
├── google_auth.py           # load/refresh/save credentials
├── auth.py                  # one-time terminal sign-in
├── .gitignore               # credentials.json, token.json, .venv
└── credentials.json         # (user-provided, git-ignored)
```

## 10. Google Cloud setup (one-time, manual)

1. Go to Google Cloud Console and create a project (for example `mcp-gmail-docs`).
2. **Enable APIs:** Gmail API and Google Docs API.
3. **OAuth consent screen:** User type *External*, app in *Testing* mode. Add your own Gmail address as a **Test user**.
4. **Credentials → Create OAuth client ID → Desktop app.** Download the JSON and save it as `credentials.json` in the project folder.
5. Run `uv run auth.py`. A browser opens, you approve, and `token.json` is created.

> Note: in Testing mode, refresh tokens can expire after about 7 days. If auth starts failing, delete `token.json` and rerun `auth.py`.

## 11. Client configuration

All clients use the same server definition. Replace `/ABSOLUTE/PATH/TO/gmail-docs-mcp` with your path.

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
| **Cursor** | `~/.cursor/mcp.json` (global) or `.cursor/mcp.json` (project). Check *Settings → MCP* for a green status. |
| **Antigravity** | Agent panel → **…** → *MCP Servers* → *Manage MCP Servers* → *View raw config*. The global file is `~/.gemini/config/mcp_config.json` and the workspace file is `.agents/mcp_config.json`. |
| **Claude Desktop** | *Settings → Developer → Edit Config* (`claude_desktop_config.json`), then restart the app. |
| **Claude Code** | `claude mcp add gmail-docs -- uv run --directory /ABSOLUTE/PATH/TO/gmail-docs-mcp server.py`, or a project-level `.mcp.json` with the JSON above. |

> Tip: on macOS/Windows GUI apps, `uv` may not be on the PATH. If the server fails to start, replace `"uv"` with its full path (`which uv` / `where uv`).

## 12. Milestones (build in this order)

| # | Milestone | Done when… |
|---|---|---|
| M0 | Scaffold | `uv init`, dependencies added, `.gitignore` in place |
| M1 | Hello MCP | A `ping` tool returns `"pong"` and is visible in the **MCP Inspector** (`uv run mcp dev server.py`) |
| M2 | Auth | `uv run auth.py` creates `token.json`, and the token refreshes on later runs |
| M3 | `append_to_doc` | Text appears at the end of a test Google Doc from the Inspector. Lower risk, so build it first. |
| M4 | `send_email` | An email arrives in your own inbox from the Inspector |
| M5 | Client wiring | Both tools work from at least two of Cursor, Antigravity and Claude via natural-language prompts |
| M6 | Polish | README with setup steps, error handling for each case in §7, `ping` removed |

## 13. Acceptance criteria

- [ ] The server starts over stdio and lists **exactly two tools** with clear descriptions and typed input schemas.
- [ ] Prompt: *"Send an email to me@myaddress.com with subject 'MCP test' saying hello."* The client asks for approval and the email arrives.
- [ ] Prompt: *"Append 'Tested MCP server ✅' to https://docs.google.com/document/d/XXXX/edit."* The text appears on a new line at the end.
- [ ] Passing a full Doc URL **or** a bare ID both work.
- [ ] An invalid doc ID returns a friendly error, not a crash.
- [ ] Deleting `token.json` and calling a tool returns a message telling the user to run `auth.py`.
- [ ] No secrets are in git, and nothing is written to stdout except protocol messages.
- [ ] The same config works in at least two different clients.

## 14. Test plan

1. **MCP Inspector** (`uv run mcp dev server.py`): call each tool with valid and invalid inputs.
2. **Edge cases:** empty body, malformed email, Doc URL with `?tab=` or `#heading` suffixes, a doc you only have view access to, unicode and emoji text, very long text (10k+ characters).
3. **Clients:** run the acceptance prompts in each target client.

## 15. Risks and mitigations

| Risk | Mitigation |
|---|---|
| AI sends an email the user didn't intend | Per-call approval in the client, a "confirm first" instruction in the tool description, optional domain allowlist |
| Token leaks via git | `.gitignore` plus env-var paths outside the repo |
| Server breaks because of print statements | Log only to stderr |
| Testing-mode token expiry | Documented re-auth step, with a clear error message pointing to it |
| Client can't find `uv` | Use the absolute path to `uv` in the config |

## 16. Stretch goals (v2)

- `create_draft` instead of sending directly (an extra safety level)
- `read_doc` / `search_emails` tools (needs read scopes)
- Markdown → Docs formatting (headings, bullets) on append
- HTML email and attachments
- Remote HTTP transport with OAuth, so it works from web clients
- An MCP **prompt** template, for example "weekly summary → email + append to log"

## 17. Success metrics (for a portfolio write-up)

- Time to send a summary email: **~60 s of tab-switching → under 10 s** in chat
- Setup time for a new client: **under 2 minutes** (paste one JSON block)
- Zero unintended sends during testing
