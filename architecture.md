# Architecture: Gmail + Google Docs MCP Server

> Companion to [problemStatement.md](problemStatement.md). The problem statement says **what** to build. This document says **how** it is put together: the modules, how data moves through them, the auth model, how errors are handled, and the design decisions behind each choice. The Vercel rollout is planned step by step in [deployment-plan.md](deployment-plan.md).

---

## 1. System overview

The server exposes five tools: `send_email`, `create_draft`, `append_to_doc`, `create_doc` and `replace_doc_content`. Each tool turns its validated input into one to three Google REST API calls, made with the user's own OAuth credentials. The same tool code runs in two **deployment modes**:

- **Local (stdio):** a small Python process that an MCP client (Cursor, Antigravity, Claude Desktop, Claude Code) launches as a child process. They talk JSON-RPC over **stdio**. This is the original v1 design, shown in the first diagram.
- **Remote (Streamable HTTP on Vercel):** the same `mcp` instance is served over stateless HTTP by `api/index.py`, behind a bearer API key, with the Google token supplied by an env var. See §1.1.

### Local mode

```mermaid
flowchart LR
    U([User]) -- natural language --> C

    subgraph Host["MCP client (Cursor / Antigravity / Claude)"]
        C[LLM + approval prompt]
    end

    subgraph Local["Local machine"]
        S["server.py<br/>FastMCP (stdio)"]
        A["google_auth.py<br/>load / refresh / save"]
        T[(token.json)]
        K[(credentials.json)]
        CLI["auth.py<br/>one-time sign-in"]
    end

    subgraph Google["Google APIs"]
        G[Gmail API<br/>users.messages.send]
        D[Docs API<br/>documents.get / batchUpdate]
        O[OAuth 2.0<br/>token endpoint]
    end

    C -- "stdin/stdout JSON-RPC" --> S
    S --> A
    A --> T
    A -- refresh --> O
    CLI --> A
    CLI -- browser consent --> O
    A -. reads client id/secret .-> K
    S -- HTTPS --> G
    S -- HTTPS --> D
```

### 1.1 Remote mode (Vercel)

```mermaid
flowchart LR
    C["MCP client<br/>(Cursor / Claude Code / Claude Desktop via mcp-remote)"]

    subgraph Vercel["Vercel Python function"]
        RW["vercel.json<br/>rewrite /(.*) → /api/index"]
        IDX["api/index.py<br/>RemoteMCPApp: bearer check,<br/>lazy session-manager start"]
        H["streamable_http_app<br/>stateless, JSON responses"]
        S["server.py tools"]
        A["google_auth.py<br/>remote mode: token from env,<br/>refresh in memory"]
        E[("Env vars<br/>MCP_API_KEY, GOOGLE_TOKEN_JSON,<br/>ALLOWED_RECIPIENT_DOMAINS, DOC_TIMEZONE")]
    end

    subgraph Google["Google APIs"]
        O[OAuth token endpoint]
        G[Gmail API]
        D[Docs API]
    end

    L["Your machine:<br/>uv run auth.py → token.json"] -. "pasted into<br/>GOOGLE_TOKEN_JSON" .-> E
    C -- "HTTPS POST /mcp<br/>Authorization: Bearer key" --> RW --> IDX --> H --> S --> A
    E -.-> IDX
    E -.-> A
    A -- refresh --> O
    S --> G
    S --> D
```

The interactive sign-in never runs on Vercel. You mint the refresh token locally with `auth.py` and copy it into the `GOOGLE_TOKEN_JSON` env var.

### Key properties

| Property | Local mode | Remote mode |
|---|---|---|
| Transport | stdio (the client spawns the process; no network port opened) | Streamable HTTP at `/mcp`, stateless, JSON responses (no SSE) |
| Endpoint auth | None needed (no listener) | `Authorization: Bearer <MCP_API_KEY>`, fails closed if unset |
| Users | Single user, the person whose Google account signed in | Same: single user |
| State | Only `token.json` on disk. No other state between calls. | None on disk. The refreshed token is cached in memory per warm instance. |
| Process lifetime | Owned by the MCP client, which starts and stops it | Owned by Vercel. Instances start cold, are reused while warm, and can run concurrently. |
| Size | About 365 lines of Python (`server.py`, `google_auth.py`, `auth.py`) | Plus about 110 lines in `api/index.py` |

---

## 2. Components

| File | Responsibility | Approx. size | Talks to |
|---|---|---|---|
| `server.py` | FastMCP instance, the two tool definitions, input validation, `DOC_TIMEZONE` handling, Google API calls, error-to-message mapping (mode-aware auth messages), stderr logging. Runs stdio when executed directly. | ~210 lines | `google_auth`, Gmail API, Docs API |
| `google_auth.py` | Single source of truth for scopes, token sources (file **or** `GOOGLE_TOKEN_JSON` env var) and credential lifecycle (load → refresh → save). Builds API service clients. | ~140 lines | `token.json`, `credentials.json`, env, OAuth endpoint |
| `auth.py` | Terminal entry point that runs the interactive browser consent flow once and writes `token.json` | ~15 lines | `google_auth` |
| `api/index.py` | Vercel entrypoint. Builds the stateless Streamable HTTP app from `server.mcp`, checks the bearer key, and starts the SDK session manager lazily. | ~110 lines | `server`, `mcp` SDK, Starlette |
| `vercel.json` | Routes every path to `api/index.py`, sets `maxDuration` | — | — |
| `.vercelignore` | Keeps `credentials.json`, `token.json`, `.env*`, `.venv/` out of Vercel uploads | — | — |
| `requirements.txt` | Pinned dependencies exported from `uv.lock` for the Vercel build | — | — |
| `.python-version` | Pins Python 3.12 for `uv` and Vercel | — | — |
| `pyproject.toml` | Dependencies (including `tzdata` for `zoneinfo`) and Python version, managed by `uv` | — | — |
| `.gitignore` | Keeps `credentials.json`, `token.json`, `.venv/`, `__pycache__/` out of git | — | — |
| `README.md` | Google Cloud setup, sign-in, client configs (local and remote), Vercel deployment, troubleshooting | — | — |
| `deployment-plan.md` | Phased Vercel rollout plan, risks, runbook | — | — |

### Dependency graph (no cycles)

```
                 api/index.py ──► mcp (streamable_http_app, TransportSecuritySettings), starlette
                      │
                      ▼
auth.py ──► google_auth.py ◄── server.py ──► mcp (FastMCP)
                 │                  │
                 ▼                  ▼
     google-auth-oauthlib    google-api-python-client
     google-auth (Request)   googleapiclient.errors.HttpError
```

`server.py` **never** imports or triggers the interactive flow, and neither does `api/index.py`. Only `auth.py` does. This is what keeps the server safe to run headless, locally or on Vercel.

---

## 3. Module design

### 3.1 `google_auth.py`

```python
SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.compose",  # create_draft
    "https://www.googleapis.com/auth/documents",       # append / create / replace docs
]

class AuthError(Exception):
    """Raised when there are no usable credentials. The message tells the user what to do."""

def credentials_path() -> Path   # env GOOGLE_CREDENTIALS_PATH, default <project dir>/credentials.json
def token_path() -> Path         # env GOOGLE_TOKEN_PATH,       default <project dir>/token.json

def remote_mode() -> bool        # True when GOOGLE_TOKEN_JSON is set (non-empty)
def not_signed_in_message() -> str  # NOT_SIGNED_IN (local) or NOT_SIGNED_IN_REMOTE

def get_credentials(interactive: bool = False) -> Credentials
def gmail_service() -> Resource  # build("gmail", "v1", credentials=..., cache_discovery=False)
def docs_service() -> Resource   # build("docs",  "v1", credentials=..., cache_discovery=False)
```

**`get_credentials` algorithm**

```mermaid
flowchart TD
    M{"remote_mode()<br/>and not interactive?"} -- yes --> RC{cached creds<br/>in memory?}
    RC -- no --> PJ["Credentials.from_authorized_user_info(<br/>json.loads(GOOGLE_TOKEN_JSON))"]
    PJ -- "bad JSON / fields" --> XE["AuthError: GOOGLE_TOKEN_JSON is not valid …"]
    PJ --> RS{has all SCOPES?}
    RS -- no --> XR["AuthError: NOT_SIGNED_IN_REMOTE<br/>(re-run auth.py, update env var, redeploy)"]
    RS -- yes --> RV
    RC -- yes --> RV{valid?}
    RV -- yes --> RR[cache + return creds]
    RV -- no --> RF{"has refresh_token?"}
    RF -- yes --> RFR["creds.refresh(Request())<br/>in memory only, no disk write"]
    RFR -- ok --> RR
    RFR -- RefreshError --> XR
    RF -- no --> XR
    M -- "no (local file mode)" --> B
    A[start] --> M
    B{token.json exists?}
    B -- no --> I{interactive?}
    B -- yes --> L[Credentials.from_authorized_user_file]
    L --> S{has all SCOPES?}
    S -- no --> I
    S -- yes --> V{valid?}
    V -- yes --> R[return creds]
    V -- no --> E{expired and has refresh_token?}
    E -- yes --> F["creds.refresh(Request())"]
    F -- ok --> W[save token.json] --> R
    F -- RefreshError --> I
    E -- no --> I
    I -- "yes (auth.py)" --> Q{credentials.json exists?}
    Q -- no --> X1["AuthError: download OAuth client JSON …"]
    Q -- yes --> P["InstalledAppFlow.run_local_server(port=0)"] --> W
    I -- "no (server.py)" --> X2["AuthError: run `uv run auth.py` …"]
```

Design notes:
- **Default paths are resolved relative to the module file** (`Path(__file__).parent`), not the current working directory. This lets the server find its files even if a client launches it from somewhere else. Env vars still override.
- When a refresh succeeds in local mode, the new token is **written back to disk** so the next process start doesn't need to refresh again.
- **Remote mode** (`GOOGLE_TOKEN_JSON` set) never touches the filesystem, because Vercel's deployment filesystem is read-only. The refreshed credentials are cached in a module global, so a warm instance refreshes about once an hour instead of on every call. A cold start refreshes once. `auth.py` passes `interactive=True`, so it always uses the file flow, even if the env var happens to be set in your shell.
- `cache_discovery=False` stops googleapiclient from trying to use a file cache and logging a warning.
- Services are built **per call**, not cached at import time. This costs a few milliseconds and means a token deleted or replaced while the server runs is picked up straight away. It is also what makes acceptance criterion "delete token.json → friendly message" work without a restart. (In remote mode, changing the env var requires a redeploy anyway.)

### 3.2 `auth.py`

```python
from google_auth import get_credentials, token_path
get_credentials(interactive=True)
print(f"Signed in. Token saved to {token_path()}")   # stdout is fine here: this is not the MCP process
```

### 3.3 `server.py`

```python
mcp = FastMCP("gmail-docs")

@mcp.tool()
def send_email(to: str, subject: str, body: str, cc: str | None = None) -> str: ...

@mcp.tool()
def append_to_doc(document: str, text: str, add_timestamp: bool = False) -> str: ...

if __name__ == "__main__":
    mcp.run()          # stdio transport by default
```

> **SDK note:** in `mcp` 2.x, `FastMCP` was renamed `MCPServer` (`from mcp.server.mcpserver import MCPServer`), and `ToolError` lives in `mcp.server.mcpserver.exceptions`. The code uses the 2.x names. Behaviour is the same as described here.

Internal helpers (private, kept in the same file to stay inside the line budget):

| Helper | Purpose |
|---|---|
| `_parse_addresses(raw: str) -> list[str]` | Split on commas, strip whitespace, validate each address against a regex, reject CR/LF (header injection) |
| `_check_allowed_domains(addrs)` | If `ALLOWED_RECIPIENT_DOMAINS` is set, reject any address whose domain is not on the list. Applies to `to` **and** `cc`. |
| `_extract_doc_id(document: str) -> str` | Regex `/document/d/([A-Za-z0-9_-]+)` for URLs, otherwise accept a bare ID matching `^[A-Za-z0-9_-]{20,}$` |
| `_now() -> datetime` | Current time in `DOC_TIMEZONE` (IANA name, via `zoneinfo`) if set, otherwise local time. An invalid zone raises `ValueError`. |
| `_friendly_error(exc, action) -> str` | Maps `AuthError`, `HttpError`, `ValueError` and network errors to a single readable sentence (see §5). Auth and scope messages depend on `remote_mode()`. |

Tool docstrings become the descriptions the model sees, so they carry the exact text from the problem statement, including the *"confirm with the user before calling"* instruction for `send_email`. Type hints become the JSON input schema that FastMCP generates automatically.

### 3.4 `api/index.py` (remote mode)

```python
_build_app() = mcp.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,     # any instance can answer any request
    json_response=True,      # plain JSON, no SSE streams
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

class RemoteMCPApp:          # the ASGI `app` Vercel serves
    async def __call__(scope, receive, send):
        lifespan → ack startup/shutdown itself
        http     → MCP_API_KEY unset?  500 (fail closed)
                   Authorization != "Bearer <key>" (hmac.compare_digest)?  401
                   inner = await _ensure_started();  await inner(scope, receive, send)

app = RemoteMCPApp()
```

**Why the session manager is started lazily.** The SDK's `StreamableHTTPSessionManager` owns an anyio task group and must be running (`run()`) before it can handle a request. Each manager can be started only **once**. Normally the Starlette app's lifespan starts it, but a serverless host may not send ASGI lifespan events. `_ensure_started()` therefore:

1. On the first request, behind an `asyncio.Lock`, builds the app and starts `inner.router.lifespan_context(inner)` in a **background task**. That task stays open until shutdown and waits until the manager is ready.
2. Remembers the event loop it started on. If a later request arrives on a **different loop** (a host that runs each invocation in a fresh loop), it builds a fresh app and manager. The old one died with its loop.
3. On ASGI `lifespan.shutdown`, signals the background task to exit cleanly.

This has been tested with no lifespan events and with a new event loop per batch of requests.

**Why DNS-rebinding protection is off.** With the default `host="127.0.0.1"`, the SDK accepts only `localhost` Host headers, which would reject `*.vercel.app`. The protection is meant for servers bound to localhost that a malicious web page could reach. For a public HTTPS endpoint, the bearer key is the access control.

---

## 4. Request flows

### 4.1 `append_to_doc`

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant Client as MCP client
    participant Server as server.py
    participant Auth as google_auth
    participant Docs as Docs API

    User->>Client: "Append today's notes to <doc URL>"
    Client->>User: Approval prompt (tool + args)
    User-->>Client: Approve
    Client->>Server: tools/call append_to_doc {document, text, add_timestamp}
    Server->>Server: validate text non-empty, extract doc ID
    Server->>Auth: docs_service()
    Auth-->>Server: service (refreshed if needed)
    Server->>Docs: documents.get(documentId, fields="title")
    Docs-->>Server: {title}
    Server->>Docs: documents.batchUpdate([insertText{endOfSegmentLocation:{}, text:"\n"+payload}])
    Docs-->>Server: 200 OK
    Server-->>Client: "Appended N characters to '<title>'"
    Client-->>User: Confirmation
```

- **Payload** = `"[YYYY-MM-DD HH:MM] "` (in `DOC_TIMEZONE` if set, else local time; only if `add_timestamp`) + `text`. Vercel runs in UTC, so set `DOC_TIMEZONE` there. The inserted string is `"\n" + payload`, so it starts on a new line.
- **N** is `len(payload)`, the characters the user asked for, not counting the leading newline.
- `endOfSegmentLocation: {}` with no `segmentId` targets the end of the document body. That means **no index maths**, which also avoids UTF-16 index bugs with emoji.
- `documents.get` runs **first**. It checks that the doc exists and is accessible (a clean 404/403) before any write, and it supplies the title for the response. It asks for `fields="title"` so it doesn't download the whole document.

### 4.2 `send_email`

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant Client as MCP client
    participant Server as server.py
    participant Auth as google_auth
    participant Gmail as Gmail API

    User->>Client: "Email this summary to priya@example.com"
    Client->>User: Model shows to / subject / body and asks to confirm
    User-->>Client: Confirm
    Client->>User: Approval prompt (auto-approve OFF)
    User-->>Client: Approve
    Client->>Server: tools/call send_email {to, subject, body, cc?}
    Server->>Server: validate addresses, domain allowlist, subject ≤200, body non-empty
    Server->>Server: build EmailMessage → bytes → base64url
    Server->>Auth: gmail_service()
    Auth-->>Server: service
    Server->>Gmail: users.messages.send(userId="me", body={raw})
    Gmail-->>Server: {id, threadId}
    Server-->>Client: "Email sent to <to>. Message ID: <id>"
```

Message construction:

```python
msg = EmailMessage()
msg["To"] = ", ".join(to_addrs)
if cc_addrs: msg["Cc"] = ", ".join(cc_addrs)
msg["Subject"] = subject
msg.set_content(body)                    # text/plain; utf-8, so unicode and emoji are safe
raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
```

`From` is left unset. Gmail fills it in with the authenticated account. This is `_build_email()`, which `send_email` and `create_draft` share. It validates the addresses, subject and body, and applies the domain allowlist only when `enforce_allowlist=True` (i.e. for sends).

### 4.3 `create_draft`

Same validation and message construction as `send_email`, then a single `users.drafts.create(userId="me", body={"message": {"raw": raw}})`. It returns `"Draft saved (not sent) to <to>. Draft ID: <id>. …"`.

- Needs the `gmail.compose` scope. `gmail.send` only allows `messages.send`.
- `ALLOWED_RECIPIENT_DOMAINS` is **not** applied. It guards sending, and a draft goes nowhere until the user sends it from Gmail.
- The tool description steers the model to prefer drafts when the user wants to review first. This makes drafts a safer default than `send_email`.

### 4.4 `create_doc`

1. Validate the title: 1–200 characters, single line.
2. `documents.create(body={"title": title})` returns the `documentId`. Docs API creates it at the top level of My Drive. Choosing a folder would need a Drive scope, which the server deliberately doesn't request.
3. If `text` is given: `batchUpdate([insertText{location:{index:1}, text}])`. Index 1 is the start of the body of a new, empty document.
4. Return `"Created '<title>': https://docs.google.com/document/d/<id>/edit"`.

### 4.5 `replace_doc_content`

```mermaid
sequenceDiagram
    autonumber
    participant Server as server.py
    participant Docs as Docs API
    Server->>Server: validate text non-empty, extract doc ID
    Server->>Docs: documents.get(documentId, fields="title,body(content(endIndex))")
    Docs-->>Server: {title, body.content[...].endIndex}
    Server->>Docs: batchUpdate([deleteContentRange{1, end-1}, insertText{index 1, text}])
    Docs-->>Server: 200 OK (both requests applied atomically)
    Server-->>Server: "Replaced the content of '<title>' with N characters."
```

- The body's last structural element ends at `endIndex`. The final newline (`end-1` to `end`) can never be deleted, and index 0 is the section break, so the deletable range is `[1, end-1)`. If the doc is already empty (`end == 2`), only `insertText` is sent.
- Both requests go in **one** `batchUpdate`. Docs applies a batch atomically, so a failure leaves the document untouched rather than half-cleared.
- Only the body of the first tab is replaced. Headers, footers and other tabs are left alone.
- This is the only **destructive** tool. Its description tells the model to name the target document, show the new content, and get confirmation before calling. Clients should keep auto-approve off for it.

---

## 5. Error handling

**Principle:** a tool never lets an exception escape as a stack trace. Each tool body is wrapped in `try/except`. Errors are turned into one sentence by `_friendly_error` and raised as FastMCP's `ToolError`, so the client receives `isError: true` along with a readable message. The full traceback goes to **stderr** for the developer.

| Condition | Detected by | Message returned to the model |
|---|---|---|
| No `token.json` / refresh failed / missing scope (local) | `AuthError` from `google_auth` | "Not signed in to Google (or the sign-in expired). Run `uv run auth.py` in the server folder, then try again." |
| Refresh failed / missing scope (remote) | `AuthError` from `google_auth` | "The server's Google sign-in expired or was revoked. On your machine run `uv run auth.py`, paste the new token.json into the GOOGLE_TOKEN_JSON env var in Vercel, and redeploy." |
| `GOOGLE_TOKEN_JSON` unparseable (remote) | `_from_env` → `AuthError` | "GOOGLE_TOKEN_JSON is not valid token.json content. Paste the full contents of the token.json written by `uv run auth.py` and redeploy." |
| Invalid `DOC_TIMEZONE` | `_now` → `ValueError` | "DOC_TIMEZONE '<tz>' is not a valid IANA time zone (e.g. 'Asia/Kolkata')." |
| `credentials.json` missing (auth.py only) | `AuthError` | "credentials.json not found at <path>. Download the OAuth Desktop client JSON from Google Cloud Console." |
| Invalid email address | `_parse_addresses` → `ValueError` | "Invalid email address: 'bob@'." |
| Domain not allowed | `_check_allowed_domains` → `ValueError` | "Refusing to send to 'x@other.com': domain not in ALLOWED_RECIPIENT_DOMAINS." |
| Empty subject/body/text, subject > 200 | validation → `ValueError` | "Subject must be 1–200 characters." etc. |
| Unrecognised doc URL/ID | `_extract_doc_id` → `ValueError` | "Couldn't find a Google Doc ID in '<input>'. Pass a docs.google.com/document/d/<ID> URL or the ID." |
| HTTP 401 | `HttpError.status_code` | Same as the auth message for the current mode (`not_signed_in_message()`) |
| HTTP 403 `insufficientPermissions` / scope | `HttpError` reason | Local: "The saved token lacks the required scope. Delete token.json and run `uv run auth.py`." Remote: the same advice, plus updating `GOOGLE_TOKEN_JSON` and redeploying. |
| HTTP 403 on Docs (other) | `HttpError` | "You don't have edit access to this document." |
| HTTP 404 on Docs | `HttpError` | "Document not found. Check the ID or URL." |
| HTTP 429 / quota | `HttpError` | "Google API rate limit or quota hit. Wait a minute and retry." |
| HTTP 5xx | `HttpError` | "Google API is having problems (HTTP 5xx). Try again shortly." |
| Network failure | `OSError` / `httplib2` errors | "Couldn't reach Google. Check your internet connection." |
| Anything else | bare `Exception` | "Unexpected error while <action>: <ExceptionType>. See server logs." |

Validation happens **before** auth or network calls, so bad input fails fast and never touches Google.

**Transport-level errors (remote mode only).** These come from `api/index.py` before any MCP processing, so they are plain HTTP responses rather than tool errors:

| Condition | Response |
|---|---|
| `MCP_API_KEY` not set on the server | `500 {"error": "server misconfigured: MCP_API_KEY unset"}` (also logged at ERROR) |
| Missing or wrong `Authorization` header | `401 {"error": "unauthorized"}` |
| Any path other than `/mcp` (after auth) | Served as `/mcp`. The Vercel rewrite delivers requests to the app as `/api/index`, so `RemoteMCPApp` maps every path to the single MCP endpoint. |

---

## 6. Configuration

All configuration comes from environment variables. In local mode the MCP client's `env` block sets them. In remote mode they are Vercel project env vars. There is no config file.

| Variable | Default | Mode | Used by |
|---|---|---|---|
| `GOOGLE_CREDENTIALS_PATH` | `<project dir>/credentials.json` | Local | `google_auth` (only during interactive auth) |
| `GOOGLE_TOKEN_PATH` | `<project dir>/token.json` | Local | `google_auth` |
| `GOOGLE_TOKEN_JSON` | unset | Remote | `google_auth`. Full `token.json` contents. Setting it switches on remote mode. **Sensitive.** |
| `MCP_API_KEY` | unset (all requests refused) | Remote | `api/index.py` bearer check. **Sensitive.** |
| `ALLOWED_RECIPIENT_DOMAINS` | unset (no restriction) | Both | `send_email`. Comma-separated, case-insensitive, e.g. `example.com,mycompany.com`. Strongly recommended for remote. |
| `DOC_TIMEZONE` | unset (machine local time) | Both | `append_to_doc` timestamps. IANA name, e.g. `Asia/Kolkata`. |
| `LOG_LEVEL` | `INFO` | Both | logging setup in `server.py` |

**Remote endpoint:** `https://<project>.vercel.app/mcp` with header `Authorization: Bearer <MCP_API_KEY>`. Locally the same app runs with `uv run uvicorn api.index:app --port 8000`.

**Local client launch command (identical everywhere):**

```
uv run --directory <ABS_PATH_TO_PROJECT> server.py
```

`uv` sets up the virtualenv from `pyproject.toml` on first launch, so a client config only ever needs the JSON block in problemStatement §11. On Windows, paths in JSON need escaped backslashes (`C:\\Users\\...`) or forward slashes, and GUI clients may need the full path to `uv.exe` (`where uv`).

---

## 7. Cross-cutting concerns

### 7.1 stdout discipline
- In stdio mode, stdout belongs to the MCP JSON-RPC stream. **Any** stray `print()` in `server.py` corrupts the protocol. Remote mode doesn't use stdout for protocol traffic, but the same rule applies because the module is shared.
- At the top of `server.py`: `logging.basicConfig(stream=sys.stderr, level=..., format=...)`.
- `print` is used only in `auth.py`, which is never run as an MCP server.
- Clients show stderr in their MCP logs panel, which is where developers look when debugging. On Vercel, stderr appears in the project's runtime logs.

### 7.2 Security
| Threat | Control |
|---|---|
| Secrets committed / uploaded | `.gitignore` and `.vercelignore` cover `credentials.json` and `token.json`. Env vars let both live outside the repo entirely. On Vercel the token is a Sensitive env var, never a file. |
| Secrets logged | Never log credential objects, token contents, or full email bodies. Log only the tool name, recipient count, doc ID and status. |
| Over-broad access | Exactly three scopes: `gmail.send`, `gmail.compose` (drafts and send; neither can read the inbox) and `documents`. The server never asks for Drive or Gmail read scopes. |
| Unintended send | Three layers: (1) the tool description tells the model to confirm first, (2) the client's per-call approval with auto-approve off, (3) the optional domain allowlist enforced in code. `create_draft` offers a no-send alternative. |
| Unintended overwrite | `replace_doc_content` requires confirmation in its description, keeps auto-approve off in clients, and applies delete + insert in one atomic `batchUpdate`. Google Docs version history (*File → Version history*) can restore the previous content. |
| Header injection | CR/LF rejected in `to`, `cc`, `subject`. `EmailMessage` also guards headers. |
| Network exposure (local) | stdio only. No listening socket. (`auth.py`'s `run_local_server(port=0)` briefly binds to localhost only during sign-in.) |
| Public endpoint (remote) | Every HTTP request needs `Authorization: Bearer <MCP_API_KEY>`, compared with `hmac.compare_digest` (constant time). If the key isn't configured, the server fails closed with 500. HTTPS is terminated by Vercel. |
| Leaked API key (remote) | `ALLOWED_RECIPIENT_DOMAINS` limits who can be emailed. Rotate the key (env var + redeploy). Revoke the app's Google access at myaccount.google.com/permissions. Optionally add a Vercel Firewall rate limit. |
| Stale or long-lived Google token (remote) | Consent screen published *In production*, so refresh tokens don't expire after 7 days. Re-mint with `auth.py` and replace the env var if revoked. |

### 7.3 Logging format
```
2026-11-28 10:15:02 INFO gmail-docs send_email ok recipients=1 id=18c2...
2026-11-28 10:16:40 WARNING gmail-docs append_to_doc failed doc=1AbC... status=404
```

---

## 8. Project layout

```
M3 - MCP Server/
├── problemStatement.md
├── architecture.md          # this file
├── README.md
├── deployment-plan.md       # Vercel rollout plan
├── pyproject.toml           # requires-python >=3.10; mcp[cli], google-api-python-client,
│                            # google-auth-oauthlib, google-auth-httplib2, tzdata
├── uv.lock
├── requirements.txt         # exported from uv.lock for Vercel
├── .python-version          # 3.12
├── server.py
├── google_auth.py
├── auth.py
├── api/
│   └── index.py             # Vercel entrypoint (Streamable HTTP + bearer auth)
├── vercel.json              # rewrite /(.*) → /api/index, maxDuration
├── .vercelignore            # credentials.json, token.json, .env*, .venv/, __pycache__/
├── .gitignore               # credentials.json, token.json, .venv/, __pycache__/
├── credentials.json         # user-provided, git-ignored
└── token.json               # generated by auth.py, git-ignored
```

---

## 9. Testing strategy

| Layer | How | Covers |
|---|---|---|
| Pure helpers | Quick manual checks or optional `pytest` on `_extract_doc_id` and `_parse_addresses` | URLs with `/edit`, `?tab=t.0`, `#heading=h.x`, bare IDs, junk input, multiple/malformed addresses |
| Tool behaviour | **MCP Inspector**: `uv run mcp dev server.py` | Schemas listed correctly, valid and invalid calls, error messages read well |
| Auth lifecycle | Delete `token.json` → call tool → expect "run auth.py". Run `auth.py` → call works. Wait for expiry or edit expiry → refresh happens silently. | Acceptance criterion on re-auth |
| Edge cases | Inspector | Empty body, emoji/unicode in subject, body and doc text, 10k+ character text, view-only doc (403), nonexistent doc (404) |
| End to end | Acceptance prompts from problemStatement §13 in two or more clients | Real approval UX, config portability |
| stdout hygiene | Run `uv run server.py < /dev/null` and confirm nothing non-JSON appears on stdout | §7.1 |
| HTTP entrypoint (in-process) | Drive `api.index.app` with `httpx.ASGITransport`, sending **no** lifespan events, across two `asyncio.run` calls | 401 with no or wrong key, 500 with no key configured, `initialize`/`tools/list` OK, tool errors, `/api/index` and other paths served as `/mcp`, restart on a new event loop |
| HTTP entrypoint (server) | `uv run uvicorn api.index:app` with `GOOGLE_TOKEN_JSON` set, then curl or the Inspector (Streamable HTTP) | Env-token refresh reaches Google (a fake doc ID returns "Document not found", not an auth error). `token.json` is not rewritten. |
| Deployment smoke test | curl `initialize` against `https://<project>.vercel.app/mcp` with and without the key | Vercel routing, env vars, entrypoint detection (deployment-plan.md §8) |

---

## 10. Milestone → architecture mapping

| Milestone | Pieces built |
|---|---|
| M0 Scaffold | `pyproject.toml`, `.gitignore`, empty modules |
| M1 Hello MCP | `server.py` with FastMCP and a temporary `ping` tool, stderr logging |
| M2 Auth | `google_auth.py` (full algorithm in §3.1), `auth.py` |
| M3 `append_to_doc` | `_extract_doc_id`, Docs flow (§4.1), Docs error mapping |
| M4 `send_email` | `_parse_addresses`, allowlist, message build, Gmail flow (§4.2) |
| M5 Client wiring | README config snippets, no code changes (this proves goal #2) |
| M6 Polish | Remove `ping`, complete `_friendly_error` table (§5), README |
| M7 Remote (Vercel) | `api/index.py`, remote mode in `google_auth.py`, `DOC_TIMEZONE`, `vercel.json`, `.vercelignore`, `requirements.txt` (§1.1, §3.4, deployment-plan.md) |

---

## 11. Design decisions

| Decision | Alternatives considered | Rationale |
|---|---|---|
| **Python + FastMCP** | TypeScript SDK | Least boilerplate. Schemas come from type hints. Mature Google client libraries. |
| **stdio transport** (local mode) | Streamable HTTP | Every target client supports it. Nothing to host or secure. Fits single-user scope. |
| **Stateless Streamable HTTP on Vercel** (remote mode) | Stateful sessions; SSE responses; a long-running host (Fly, Render, Cloud Run) | Serverless instances aren't sticky, so sessions held in memory would be lost between requests. `stateless_http` + `json_response` make every request self-contained. Vercel gives HTTPS, logs and instant rollback with no server to manage. |
| **Static bearer key** for the endpoint | MCP OAuth with an identity provider | Simplest control that Cursor, Claude Code, Antigravity and `mcp-remote` all support. OAuth (needed for claude.ai web connectors) is a future step (§12). |
| **Token from `GOOGLE_TOKEN_JSON` env var**, refreshed in memory | Token file in `/tmp`; external KV store | The deployment filesystem is read-only and `/tmp` is ephemeral. One user needs only one refresh token, and an env var keeps it out of the bundle and out of git. |
| **Lazy, per-loop session-manager start** | Rely on ASGI lifespan | Works whether or not the host sends lifespan events, and survives a host that uses a new event loop per invocation (§3.4) |
| **DNS-rebinding protection off** for remote | Allowlist `*.vercel.app` hosts | The protection targets localhost servers. Preview URLs vary, and the bearer key is the real access control on a public endpoint. |
| **Separate `auth.py`** | Sign-in on first tool call | A headless stdio process can't reliably open a browser or block waiting for consent. The client would time out. |
| **Build service per call** | Module-level cached clients | Picks up token changes without a restart and is negligible cost at human-driven call rates |
| **`endOfSegmentLocation`** | Read doc and compute end index | No index maths, no extra full-document read, no UTF-16 offset bugs |
| **`documents.get` before write** | Skip title lookup | Gives a nicer response and a clean "not found / no access" error before attempting the write. Costs one cheap call with a field mask. |
| **Errors as `ToolError`** | Return error text as normal success output | `isError: true` lets the model see the call failed and adjust, rather than reporting success |
| **Paths relative to module file** | Relative to CWD | Robust no matter which directory the client launches from |
| **Plain text email only** | HTML / multipart | Non-goal for v1. `EmailMessage` makes adding HTML later a one-line `add_alternative` change. |

---

## 12. Extension points (v2)

The structure leaves room for the stretch goals without reshaping anything:

- **New tools** (`create_draft`, `read_doc`, `search_emails`): add a decorated function in `server.py` and, if needed, a scope in `SCOPES`. Changing scopes forces a re-consent, and the scope check in `get_credentials` already detects that and points the user to `auth.py`.
- **Markdown → Docs formatting**: replace the single `insertText` request with a list built by a converter function. The `batchUpdate` call stays the same.
- **HTML email / attachments**: `msg.add_alternative(html, subtype="html")` / `msg.add_attachment(...)`. Encoding and send stay the same.
- **Remote HTTP transport**: *done* for a single user (§1.1, §3.4). Next steps:
  - **MCP OAuth instead of a static key**: `MCPServer(auth=AuthSettings(...), token_verifier=...)` with an external identity provider. This enables claude.ai web custom connectors and per-device revocation.
  - **Multi-user**: Google OAuth through a web callback (*Web application* client), with refresh tokens stored per user, encrypted, in a KV/Postgres store. This is the one change that alters the auth model, so `google_auth.py` is deliberately the only module that knows where tokens live.
- **Prompt templates**: `@mcp.prompt()` functions that combine both tools (e.g. weekly summary → email + log append).
