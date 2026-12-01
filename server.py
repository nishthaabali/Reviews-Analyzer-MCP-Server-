"""Gmail + Google Docs MCP server. Exposes send_email and append_to_doc.

Run directly for stdio (local clients). api/index.py serves the same `mcp` over
Streamable HTTP for Vercel.

stdout carries the MCP JSON-RPC stream in stdio mode, so never print() here.
All logging goes to stderr.
"""
import base64
import logging
import os
import re
import sys
from datetime import datetime
from email.message import EmailMessage
from typing import Annotated, NoReturn
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httplib2
from google.auth.exceptions import TransportError
from googleapiclient.errors import HttpError
from mcp.server.mcpserver import MCPServer  # mcp 2.x name for FastMCP
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from google_auth import (
    AuthError,
    docs_service,
    gmail_service,
    not_signed_in_message,
    remote_mode,
)

logging.basicConfig(
    stream=sys.stderr,
    level=getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s gmail-docs %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("gmail-docs")

mcp = MCPServer("gmail-docs")

_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
EMAIL_RE = re.compile(rf"[A-Za-z0-9.!#$%&'*+/=?^_`{{|}}~-]+@{_LABEL}(?:\.{_LABEL})+")
DOC_URL_RE = re.compile(r"/document/d/([A-Za-z0-9_-]+)")
DOC_ID_RE = re.compile(r"[A-Za-z0-9_-]{20,}")


# ---------------------------------------------------------------- helpers

def _parse_addresses(raw: str, field: str) -> list[str]:
    if "\r" in raw or "\n" in raw:
        raise ValueError(f"Line breaks are not allowed in '{field}'.")
    addrs = [a.strip() for a in raw.split(",") if a.strip()]
    if not addrs:
        raise ValueError(f"'{field}' needs at least one email address.")
    for addr in addrs:
        if not EMAIL_RE.fullmatch(addr):
            raise ValueError(f"Invalid email address: '{addr}'.")
    return addrs


def _check_allowed_domains(addrs: list[str]) -> None:
    raw = os.environ.get("ALLOWED_RECIPIENT_DOMAINS", "")
    allowed = {d.strip().lstrip("@").lower() for d in raw.split(",") if d.strip()}
    if not allowed:
        return
    for addr in addrs:
        if addr.rsplit("@", 1)[1].lower() not in allowed:
            raise ValueError(
                f"Refusing to send to '{addr}': domain not in ALLOWED_RECIPIENT_DOMAINS."
            )


def _extract_doc_id(document: str) -> str:
    value = document.strip()
    if match := DOC_URL_RE.search(value):
        return match.group(1)
    if DOC_ID_RE.fullmatch(value):
        return value
    raise ValueError(
        f"Couldn't find a Google Doc ID in '{value[:120]}'. "
        "Pass a docs.google.com/document/d/<ID> URL or the ID."
    )


def _now() -> datetime:
    """Current time in DOC_TIMEZONE (IANA name) if set, else the machine's local time.

    Hosted functions (e.g. Vercel) run in UTC, so set DOC_TIMEZONE there.
    """
    tz = os.environ.get("DOC_TIMEZONE", "").strip()
    if not tz:
        return datetime.now()
    try:
        return datetime.now(ZoneInfo(tz))
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(
            f"DOC_TIMEZONE '{tz}' is not a valid IANA time zone (e.g. 'Asia/Kolkata')."
        ) from None


def _friendly_error(exc: Exception, action: str, docs: bool = False) -> str:
    if isinstance(exc, (AuthError, ValueError)):
        return str(exc)
    if isinstance(exc, HttpError):
        status = exc.resp.status
        detail = f"{getattr(exc, 'reason', '')} {getattr(exc, 'error_details', '')}".lower()
        if status == 401:
            return not_signed_in_message()
        if status == 429 or (status == 403 and ("rate" in detail or "quota" in detail)):
            return "Google API rate limit or quota hit. Wait a minute and retry."
        if status == 403 and ("insufficient" in detail or "scope" in detail):
            if remote_mode():
                return ("The server's Google token lacks the required scope. On your machine "
                        "delete token.json, run `uv run auth.py` approving both permissions, "
                        "then update GOOGLE_TOKEN_JSON in Vercel and redeploy.")
            return ("The saved token lacks the required scope. "
                    "Delete token.json and run `uv run auth.py`.")
        if status == 403 and docs:
            return "You don't have edit access to this document."
        if status == 404 and docs:
            return "Document not found. Check the ID or URL."
        if status >= 500:
            return f"Google API is having problems (HTTP {status}). Try again shortly."
        return f"Google API error while {action} (HTTP {status}): {getattr(exc, 'reason', '')}"
    if isinstance(exc, (OSError, httplib2.HttpLib2Error, TransportError)):
        return "Couldn't reach Google. Check your internet connection."
    return f"Unexpected error while {action}: {type(exc).__name__}. See server logs."


def _fail(exc: Exception, tool: str, action: str, docs: bool = False, **ctx) -> NoReturn:
    message = _friendly_error(exc, action, docs)
    status = exc.resp.status if isinstance(exc, HttpError) else type(exc).__name__
    fields = " ".join([*(f"{k}={v}" for k, v in ctx.items()), f"status={status}"])
    expected = isinstance(exc, (ValueError, AuthError))
    # Traceback goes to stderr for the developer; the model only sees `message`.
    log.warning("%s failed %s", tool, fields, exc_info=not expected)
    raise ToolError(message) from None


# ---------------------------------------------------------------- tools

@mcp.tool()
def send_email(
    to: Annotated[str, Field(description="One or more recipient addresses, comma-separated.")],
    subject: Annotated[str, Field(description="Subject line, 1-200 characters, single line.")],
    body: Annotated[str, Field(description="Plain-text message body. Must not be empty.")],
    cc: Annotated[str | None, Field(description="Optional comma-separated CC addresses.")] = None,
) -> str:
    """Send a plain-text email from the user's Gmail account. Always show the user the recipient, subject and body and get their confirmation before calling."""
    try:
        to_addrs = _parse_addresses(to, "to")
        cc_addrs = _parse_addresses(cc, "cc") if cc and cc.strip() else []
        _check_allowed_domains(to_addrs + cc_addrs)
        if not subject.strip() or len(subject) > 200:
            raise ValueError("Subject must be 1-200 characters.")
        if "\r" in subject or "\n" in subject:
            raise ValueError("Subject must be a single line (no line breaks).")
        if not body.strip():
            raise ValueError("Body must not be empty.")

        msg = EmailMessage()
        msg["To"] = ", ".join(to_addrs)
        if cc_addrs:
            msg["Cc"] = ", ".join(cc_addrs)
        msg["Subject"] = subject
        msg.set_content(body)  # text/plain; utf-8. From is filled in by Gmail.
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()

        sent = gmail_service().users().messages().send(userId="me", body={"raw": raw}).execute()
    except Exception as exc:
        _fail(exc, "send_email", "sending the email")

    log.info("send_email ok recipients=%d id=%s", len(to_addrs) + len(cc_addrs), sent.get("id"))
    return f"Email sent to {', '.join(to_addrs)}. Message ID: {sent.get('id')}"


@mcp.tool()
def append_to_doc(
    document: Annotated[str, Field(description="Google Doc ID, or a full docs.google.com/document/d/<ID>/... URL.")],
    text: Annotated[str, Field(description="Text to append. Must not be empty.")],
    add_timestamp: Annotated[bool, Field(description="Prefix the text with [YYYY-MM-DD HH:MM] in the server's configured time zone.")] = False,
) -> str:
    """Append text to the end of an existing Google Doc. Accepts a document ID or a full Google Docs URL."""
    doc_id = "?"
    try:
        if not text.strip():
            raise ValueError("Text must not be empty.")
        doc_id = _extract_doc_id(document)
        stamp = f"[{_now():%Y-%m-%d %H:%M}] " if add_timestamp else ""
        payload = stamp + text.replace("\r\n", "\n")

        docs = docs_service().documents()
        # Cheap existence/access check before writing; also gives us the title.
        title = docs.get(documentId=doc_id, fields="title").execute().get("title", doc_id)
        request = {"insertText": {"endOfSegmentLocation": {}, "text": "\n" + payload}}
        docs.batchUpdate(documentId=doc_id, body={"requests": [request]}).execute()
    except Exception as exc:
        _fail(exc, "append_to_doc", "appending to the document", docs=True, doc=doc_id)

    log.info("append_to_doc ok doc=%s chars=%d", doc_id, len(payload))
    return f"Appended {len(payload)} characters to '{title}'"


if __name__ == "__main__":
    mcp.run()  # stdio transport by default
