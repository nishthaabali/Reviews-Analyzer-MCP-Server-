"""Credential lifecycle for the Gmail + Docs MCP server: load -> refresh -> save.

This is the only module that knows the scopes and where tokens live.

Two token sources:
- Local (default): token.json on disk, refreshed and written back.
- Remote (GOOGLE_TOKEN_JSON env var set, e.g. on Vercel): the token.json contents
  come from the environment, are refreshed in memory and never written to disk.
"""
import json
import os
from pathlib import Path

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.compose",  # create_draft (drafts.create)
    "https://www.googleapis.com/auth/documents",       # append / create / replace docs
]
PROJECT_DIR = Path(__file__).resolve().parent
NOT_SIGNED_IN = (
    "Not signed in to Google (or the sign-in expired). "
    "Run `uv run auth.py` in the server folder, then try again."
)
NOT_SIGNED_IN_REMOTE = (
    "The server's Google sign-in expired or was revoked. On your machine run "
    "`uv run auth.py`, paste the new token.json into the GOOGLE_TOKEN_JSON env var "
    "in Vercel, and redeploy."
)

_env_creds: Credentials | None = None  # warm-instance cache (remote mode only)


class AuthError(Exception):
    """Raised when there are no usable credentials. The message tells the user what to do."""


def remote_mode() -> bool:
    """True when the token comes from the GOOGLE_TOKEN_JSON env var (read-only hosting)."""
    return bool(os.environ.get("GOOGLE_TOKEN_JSON", "").strip())


def not_signed_in_message() -> str:
    return NOT_SIGNED_IN_REMOTE if remote_mode() else NOT_SIGNED_IN


def credentials_path() -> Path:
    return Path(os.environ.get("GOOGLE_CREDENTIALS_PATH") or PROJECT_DIR / "credentials.json")


def token_path() -> Path:
    return Path(os.environ.get("GOOGLE_TOKEN_PATH") or PROJECT_DIR / "token.json")


def _save(creds: Credentials) -> None:
    path = token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(creds.to_json(), encoding="utf-8")


def _load() -> Credentials | None:
    path = token_path()
    if not path.exists():
        return None
    try:
        # No scopes argument: we want the scopes actually stored with the token.
        creds = Credentials.from_authorized_user_file(str(path))
    except ValueError:  # corrupt or incomplete token file
        return None
    return creds if creds.has_scopes(SCOPES) else None


def _from_env() -> Credentials | None:
    try:
        info = json.loads(os.environ["GOOGLE_TOKEN_JSON"])
        creds = Credentials.from_authorized_user_info(info)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise AuthError(
            "GOOGLE_TOKEN_JSON is not valid token.json content. Paste the full contents "
            "of the token.json written by `uv run auth.py` and redeploy."
        ) from None
    return creds if creds.has_scopes(SCOPES) else None


def _remote_credentials() -> Credentials:
    """Env-var token: refresh in memory only (the deployment filesystem is read-only)."""
    global _env_creds
    creds = _env_creds or _from_env()
    if creds and creds.valid:
        _env_creds = creds
        return creds
    if creds and creds.refresh_token:
        try:
            creds.refresh(Request())
            _env_creds = creds
            return creds
        except RefreshError:
            _env_creds = None
    raise AuthError(NOT_SIGNED_IN_REMOTE)


def get_credentials(interactive: bool = False) -> Credentials:
    # auth.py (interactive) always uses the local file flow, even if the env var is set.
    if remote_mode() and not interactive:
        return _remote_credentials()

    creds = _load()
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            _save(creds)
            return creds
        except RefreshError:
            pass  # refresh token revoked/expired: fall through to re-consent
    if not interactive:
        raise AuthError(NOT_SIGNED_IN)

    secrets = credentials_path()
    if not secrets.exists():
        raise AuthError(
            f"credentials.json not found at {secrets}. "
            "Download the OAuth Desktop client JSON from Google Cloud Console."
        )
    from google_auth_oauthlib.flow import InstalledAppFlow  # only needed by auth.py

    flow = InstalledAppFlow.from_client_secrets_file(str(secrets), SCOPES)
    creds = flow.run_local_server(port=0)
    _save(creds)
    return creds


def gmail_service():
    return build("gmail", "v1", credentials=get_credentials(), cache_discovery=False)


def docs_service():
    return build("docs", "v1", credentials=get_credentials(), cache_discovery=False)
