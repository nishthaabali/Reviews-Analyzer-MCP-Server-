"""Vercel entrypoint: serves the MCP server over Streamable HTTP at /mcp.

Every request must carry `Authorization: Bearer <MCP_API_KEY>`. Local test:
    uv run uvicorn api.index:app --port 8000
"""
import asyncio
import hmac
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # import root modules

from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402

from server import mcp  # noqa: E402

log = logging.getLogger("gmail-docs")
MCP_PATH = "/mcp"


def _build_app():
    return mcp.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,  # no server-side sessions: any instance can answer any request
        json_response=True,   # plain JSON replies instead of SSE streams
        # The SDK default (host=127.0.0.1) only accepts localhost Host headers.
        # DNS-rebinding protection is for servers bound to localhost; for this public
        # HTTPS endpoint the bearer token below is the access control.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


class RemoteMCPApp:
    """ASGI app: bearer-token check, then the MCP Streamable HTTP app.

    The SDK's session manager must be running (it owns a task group) before it can
    handle requests, and it can only be started once. Rather than depend on the host
    sending ASGI lifespan events, it is started lazily on the first request in a
    background task, once per event loop. A new loop gets a freshly built app.
    """

    def __init__(self):
        self._inner = None
        self._loop = None
        self._lock: asyncio.Lock | None = None
        self._stop: asyncio.Event | None = None
        self._runner: asyncio.Task | None = None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self._lifespan(receive, send)
        if scope["type"] != "http":
            return  # no websockets

        key = os.environ.get("MCP_API_KEY", "")
        if not key:  # fail closed: never serve without a key configured
            log.error("MCP_API_KEY is not set; refusing request")
            resp = JSONResponse({"error": "server misconfigured: MCP_API_KEY unset"}, 500)
            return await resp(scope, receive, send)
        got = dict(scope["headers"]).get(b"authorization", b"")
        if not hmac.compare_digest(got, f"Bearer {key}".encode()):
            resp = JSONResponse({"error": "unauthorized"}, 401)
            return await resp(scope, receive, send)

        if scope.get("path") != MCP_PATH:
            # vercel.json rewrites every path to /api/index, and the Python runtime hands
            # the app that rewritten path, so a request for /mcp arrives as /api/index and
            # 404s. This server has exactly one endpoint, so route everything to it.
            scope = dict(scope, path=MCP_PATH, raw_path=MCP_PATH.encode(), root_path="")

        inner = await self._ensure_started()
        await inner(scope, receive, send)

    async def _ensure_started(self):
        loop = asyncio.get_running_loop()
        if self._inner is not None and self._loop is loop:
            return self._inner
        if self._lock is None or self._loop is not loop:
            self._lock, self._loop, self._inner = asyncio.Lock(), loop, None
        async with self._lock:
            if self._inner is None:
                inner = _build_app()
                ready, self._stop = asyncio.Event(), asyncio.Event()
                self._runner = asyncio.create_task(self._run(inner, ready, self._stop))
                await ready.wait()
                if self._runner.done():  # startup failed: surface the error
                    self._runner.result()
                self._inner = inner
        return self._inner

    @staticmethod
    async def _run(inner, ready: asyncio.Event, stop: asyncio.Event):
        try:
            async with inner.router.lifespan_context(inner):  # starts the session manager
                ready.set()
                await stop.wait()
        finally:
            ready.set()

    async def _lifespan(self, receive, send):
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                if self._stop is not None:
                    self._stop.set()
                if self._runner is not None:
                    await asyncio.gather(self._runner, return_exceptions=True)
                await send({"type": "lifespan.shutdown.complete"})
                return


app = RemoteMCPApp()
