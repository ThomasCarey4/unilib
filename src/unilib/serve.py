"""Serve the MCP server over streamable HTTP, behind a bearer-token check and an idle exit.

Run under systemd socket activation, the server starts on the first connection and exits
once it has been idle for `UNILIB_IDLE_EXIT_S` seconds, so the models only hold memory
while the library is in use; systemd keeps the socket and starts it again on demand.
The transport is stateless, so a client never holds a session that an idle exit could strand.
"""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import os
import socket
import sys
import time
from pathlib import Path
from typing import Callable

DEFAULT_PORT = 8095
DEFAULT_IDLE_EXIT_S = 900.0
SD_LISTEN_FDS_START = 3  # first fd systemd passes (sd_listen_fds(3))


class Gate:
    """ASGI middleware: rejects HTTP requests without the bearer token (when one is set), declines
    the GET event stream, and records activity, so `idle_for` is 0 while a request is in flight
    or `busy()` (an index job is running).
    Event-stream responses (subscriptions) stop counting as in flight once they start."""

    def __init__(self, app, token: str | None, clock: Callable[[], float] = time.monotonic,
                 busy: Callable[[], bool] = lambda: False):
        self.app = app
        self._expected = f"Bearer {token}".encode() if token else None
        self._clock = clock
        self._last = clock()
        self._inflight = 0
        self._busy = busy

    def idle_for(self) -> float:
        if self._inflight or self._busy():
            if not self._inflight:
                self._last = self._clock()  # idle time counts from when the job ends
            return 0.0
        return self._clock() - self._last

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":  # lifespan: starts the MCP session manager
            return await self.app(scope, receive, send)
        if self._expected is not None:
            got = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(got, self._expected):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body", "body": b"unauthorized\n"})
                return
        if scope["method"] == "GET":
            # The optional GET stream is for server-initiated messages; a stateless JSON server
            # sends none. Clients (Claude Code) hold it open indefinitely, which would count as
            # in-flight forever and block the idle exit, so decline it (spec: 405 when unsupported).
            await send({"type": "http.response.start", "status": 405,
                        "headers": [(b"allow", b"POST"), (b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"no server-initiated stream\n"})
            return
        self._inflight += 1
        counted = True

        async def watch(message):
            # A text/event-stream response is a subscription (MCP subscriptions/listen) that the
            # client holds open for its whole session; it must not keep the server from idling.
            nonlocal counted
            if (counted and message["type"] == "http.response.start"
                    and dict(message.get("headers", [])).get(b"content-type", b"").startswith(b"text/event-stream")):
                counted = False
                self._inflight -= 1
                self._last = self._clock()
            await send(message)

        try:
            await self.app(scope, receive, watch)
        finally:
            if counted:
                self._inflight -= 1
            self._last = self._clock()


async def exit_when_idle(gate: Gate, server, idle_s: float, poll_s: float | None = None) -> None:
    """Set `server.should_exit` once `gate` has been idle for `idle_s` seconds."""
    poll_s = poll_s if poll_s is not None else min(30.0, idle_s / 4)
    while not server.should_exit:
        if gate.idle_for() >= idle_s:
            print(f"unilib-mcp: idle for {idle_s:.0f} s, exiting", file=sys.stderr)
            server.should_exit = True
            return
        await asyncio.sleep(poll_s)


def systemd_socket() -> socket.socket | None:
    """The listening socket passed by systemd socket activation, if any.

    LISTEN_PID may name the parent: `uv run` starts this interpreter as its child."""
    if (os.environ.get("LISTEN_PID") not in (str(os.getpid()), str(os.getppid()))
            or int(os.environ.get("LISTEN_FDS", "0")) < 1):
        return None
    return socket.socket(fileno=SD_LISTEN_FDS_START)  # family and type are read from the fd


def _is_loopback(sock: socket.socket) -> bool:
    try:
        return ipaddress.ip_address(sock.getsockname()[0]).is_loopback
    except (ValueError, IndexError, TypeError):
        return False


def read_token() -> str | None:
    path = os.environ.get("UNILIB_TOKEN_FILE")
    if not path:
        return None
    token = Path(path).expanduser().read_text().strip()
    if not token:
        raise SystemExit(f"unilib-mcp: {path} is empty")
    return token


def endpoint_path(index: int, name: str) -> str:
    """The first library is served at /mcp (unchanged for existing clients), the others at /<name>/mcp."""
    return "/mcp" if index == 0 else f"/{name}/mcp"


def build_app(servers, host: str, names: list[str] | None = None):
    """One stateless JSON streamable-HTTP app serving each MCP server at its endpoint path.

    `servers` is a list of MCPServer, or of (Library, MCPServer) pairs as server.build_servers returns.
    Each server's session manager runs for the app's lifetime."""
    import contextlib

    from starlette.applications import Starlette

    pairs = [s if isinstance(s, tuple) else (None, s) for s in servers]
    if names is None:
        names = [lib.name if lib is not None else f"lib{i}" for i, (lib, _) in enumerate(pairs)]
    routes = []
    for i, ((_, m), name) in enumerate(zip(pairs, names)):
        sub = m.streamable_http_app(streamable_http_path=endpoint_path(i, name), stateless_http=True,
                                    json_response=True, host=host)
        routes += sub.routes

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with contextlib.AsyncExitStack() as stack:
            for _, m in pairs:
                await stack.enter_async_context(m.session_manager.run())
            yield

    return Starlette(routes=routes, lifespan=lifespan)


def serve_http(mcp, host: str, port: int, idle_s: float | None, names: list[str] | None = None) -> None:
    """Serve `mcp` (one MCP server, or a list served at endpoint_path(i, names[i])) on the systemd
    socket if there is one, else on host:port. idle_s=None never exits."""
    import uvicorn

    from . import index_jobs

    sock = systemd_socket()
    if sock is None:
        sock = socket.create_server((host, port), family=socket.AF_INET6 if ":" in host else socket.AF_INET)
    token = read_token()
    if token is None and not _is_loopback(sock):
        raise SystemExit("unilib-mcp: set UNILIB_TOKEN_FILE to serve beyond loopback")
    # host="0.0.0.0": no DNS-rebinding Host check; the bearer token guards the endpoint instead.
    servers = mcp if isinstance(mcp, list) else [mcp]
    app = build_app(servers, host="127.0.0.1" if token is None else "0.0.0.0", names=names)
    gate = Gate(app, token, busy=index_jobs.running)
    # Open subscription streams would otherwise hold an idle exit forever.
    server = uvicorn.Server(uvicorn.Config(gate, log_level="warning", timeout_graceful_shutdown=5))

    async def run() -> None:
        tasks = [asyncio.create_task(server.serve(sockets=[sock]))]
        if idle_s:
            tasks.append(asyncio.create_task(exit_when_idle(gate, server, idle_s)))
        await tasks[0]
        for t in tasks[1:]:
            t.cancel()

    paths = ", ".join(endpoint_path(i, n) for i, n in enumerate(names or ["uni"] * len(servers)))
    print(f"unilib-mcp: serving {paths} on {sock.getsockname()[:2]}"
          f"{f', idle exit after {idle_s:.0f} s' if idle_s else ''}", file=sys.stderr)
    asyncio.run(run())
