"""The review server on FastAPI + uvicorn: the same answers as http.server, from the same core.

`app_for(core, port)` is one catch-all route for every method. It asks the core whether the request's body is read
 before reading a byte of it, so a refused origin, an unknown path and a route that reads no body
answer unread, as the stdlib handler does. The core's work runs on worker threads from a limiter of its own (THREADS),
never on the event loop, so a blocked Open never keeps Status or Cancel waiting. A streamed answer (NDJSON) is read
from the core on those threads too; a reader who leaves closes the stream, so the work's emit becomes a no-op and the
work runs to its end: the run file and the page it builds stand.

`AsgiServer` has http.server.ThreadingHTTPServer's contract (server_port, RequestHandlerClass, serve_forever,
shutdown, server_close): its socket is bound and listening once it is constructed, and it answers from a core of its
own over the handler class's served run, whose stop shuts down THIS server.

The review server's default: demo_serve.Server imports this unless AER_SERVER is "stdlib", and only then,
never at module level. A review package ships no copy of it, so a package's server runs on the system Python's
http.server with no FastAPI.
"""
from __future__ import annotations

import dataclasses
import logging
import socket
import threading
import traceback
import urllib.parse

import anyio
import anyio.to_thread
import uvicorn
from fastapi import FastAPI
from starlette.requests import ClientDisconnect, Request
from starlette.routing import request_response
from uvicorn.protocols.http.h11_impl import H11Protocol

import api
import review_core
from review_core import BODY_POSTS, Core, Req, Resp

THREADS = 64                 # worker threads for the core's work (reads_body, answer); an Open holds one while it runs
STREAM_THREADS = 64          # worker threads reading streams, a limiter of their own: streams never starve Status
MAX_BODY = 1 << 31           # a Content-Length above this reads as "could not be read" (None), unread (stdlib: MemoryError)
GRACE = 2                    # seconds a shutdown waits for answers still being sent before it cancels them
_END = object()


class _Redact(logging.Filter):
    """Every line uvicorn logs goes out through api.redact, a traceback included: no key in any log line."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if record.exc_info:
            msg += "\n" + "".join(traceback.format_exception(*record.exc_info)).rstrip()
            record.exc_info, record.exc_text = None, None
        record.msg, record.args = api.redact(msg), None
        return True


def _redact_uvicorn_logs() -> None:
    for name in ("uvicorn", "uvicorn.error", "uvicorn.asgi"):
        log = logging.getLogger(name)
        if not any(isinstance(f, _Redact) for f in log.filters):
            log.addFilter(_Redact())


class _HalfClose(H11Protocol):
    """h11 as uvicorn runs it, except that a client which half-closes its side (sends EOF) after its request, before
    the answer has started, still gets the answer, as http.server gives it: the request in flight is answered and then
    the connection closes. A body that fell short of its Content-Length is what came, as http.server's short read
    gives it. An EOF once the answer has started is the reader leaving: the connection closes, the app hears
    http.disconnect and a stream stops being read. With no request in flight the connection closes at once.
    Built on uvicorn's internal cycle attributes: requirements.txt pins uvicorn's minor version for it."""

    def eof_received(self):
        cycle = self.cycle
        if cycle is None or cycle.response_complete or cycle.response_started:
            return None                          # nothing in flight, or the reader left mid-answer: close
        cycle.keep_alive = False                 # answer, then close
        if cycle.more_body:
            cycle.more_body = False              # the body ends here, short or not
            cycle.message_event.set()
        return True                              # keep the transport open for writing the answer


class _Live:
    """The streams being sent now (event loop thread only). When the server stops (Quit, Restart, Ctrl-C) every one is
    closed at once, so its answer ends with no last line, as an http.server reader's connection ends when that
    process goes, instead of holding the shutdown for GRACE and then being cancelled with a traceback.
    A stream that starts once the server is stopping is closed as it starts."""

    def __init__(self):
        self.streams, self.stopping = set(), False

    def add(self, stream) -> None:
        self.streams.add(stream)
        if self.stopping:
            stream.close()

    def discard(self, stream) -> None:
        self.streams.discard(stream)

    def close_all(self) -> None:
        self.stopping = True
        for stream in list(self.streams):
            stream.close()


class _Answer:
    """One `Resp` as an ASGI response. A stream is read on a worker thread chunk by chunk and sent as it comes; when the
    reader goes away, or the server stops (`live`), the stream is closed and nothing more is read. `after` runs once
    the answer was attempted, whether or not it reached the reader."""

    def __init__(self, resp: Resp, limiter: anyio.CapacityLimiter, live: _Live):     # limiter: the stream limiter
        self.resp, self.limiter, self.live = resp, limiter, live

    async def __call__(self, scope, receive, send) -> None:
        resp = self.resp
        try:
            # names as the core gives them ("Content-Type"), as http.server sends them: h11 keeps their case on the
            # wire, and a client reading headers into a plain dict finds the same keys on both adapters
            await send({"type": "http.response.start", "status": resp.status,
                        "headers": [(k.encode("latin-1"), str(v).encode("latin-1")) for k, v in resp.headers]})
            if resp.stream is None or scope["method"] == "HEAD":
                await send({"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else resp.body})
            else:
                self.live.add(resp.stream)
                await self._stream(resp.stream, receive, send)
        except OSError:
            pass                                 # the reader went away: the work goes on without them
        finally:
            self.live.discard(resp.stream)
            close = getattr(resp.stream, "close", None)
            if close is not None:
                close()
            if resp.after is not None:
                resp.after()

    async def _stream(self, stream, receive, send) -> None:
        async with anyio.create_task_group() as tg:
            async def gone():
                while (await receive())["type"] != "http.disconnect":
                    pass
                tg.cancel_scope.cancel()         # the reader left: stop reading the stream (closed in __call__)
            tg.start_soon(gone)
            while True:
                chunk = await anyio.to_thread.run_sync(next, stream, _END, limiter=self.limiter,
                                                       abandon_on_cancel=True)
                if chunk is _END:
                    break
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            tg.cancel_scope.cancel()


async def _body(request: Request) -> bytes | None:
    """The body as the stdlib handler reads it: Content-Length bytes (none when it names none), or None when it could
    not be read (a length too big to read, or a reader who left before sending it). h11 has already refused a length
    that is not a number."""
    cl = request.headers.get("content-length")
    if not cl:
        return b""
    if int(cl) > MAX_BODY:
        return None
    try:
        return await request.body()
    except ClientDisconnect:
        return None


_log = logging.getLogger("uvicorn.error")
_FAILED = b"Internal Server Error"


def _failed() -> Resp:
    """This adapter's own 500: no detail, and Cache-Control: no-cache as every answer carries."""
    return Resp(500, [("Content-Type", "text/plain; charset=utf-8"), ("Content-Length", str(len(_FAILED))),
                      review_core.NO_CACHE], _FAILED)


def app_for(core: Core, port: int, live: _Live | None = None) -> FastAPI:
    """The FastAPI app answering every request from `core` (one catch-all: the router's default); `port` is the bound
    port the same-origin check names; `live` holds the streams being sent, which the server closes when it stops."""
    live = live if live is not None else _Live()
    limiter, streams = anyio.CapacityLimiter(THREADS), anyio.CapacityLimiter(STREAM_THREADS)

    async def answer(request: Request):
        scope = request.scope
        raw = (scope.get("raw_path") or scope["path"].encode("utf-8")).decode("latin-1")
        path = raw.split("#", 1)[0]                      # the raw path, no query, as http.server's self.path
        qs = scope.get("query_string", b"").decode("latin-1")
        method = scope["method"]
        peer = (scope.get("client") or ("",))[0] or ""
        req = Req(method, path, urllib.parse.parse_qs(qs), request.headers, b"", port, qs, str(peer))
        try:
            if method == "POST":
                if await anyio.to_thread.run_sync(core.reads_body, req, limiter=limiter):
                    req = dataclasses.replace(req, body=await _body(request))
                elif path in BODY_POSTS:
                    req = dataclasses.replace(req, body=None)    # not read: never acted on as an empty body
            resp = await anyio.to_thread.run_sync(core.answer, req, limiter=limiter, abandon_on_cancel=True)
        except anyio.get_cancelled_exc_class():
            # the server is stopping and its grace (GRACE) ran out with this request's body still arriving or its
            # answer still being worked out: the reader gets this adapter's 500 (no-cache, no
            # detail), not uvicorn's bare one. The cancellation ends here: re-raised, uvicorn would answer its own 500
            # and print a traceback; the task still ends at once, so the shutdown goes on. A worker thread is
            # abandoned (the process is going).
            resp = _failed()
        except Exception:
            # the core raised (http.server drops the connection here): logged redacted, answered 500 with no detail
            _log.error("Exception in ASGI application", exc_info=True)
            resp = _failed()
        return _Answer(resp, streams, live)

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    # no routes: every request, whatever its method or target, reaches the core (it answers 501 to a method it does
    # not serve, and an absolute-form target as http.server does)
    app.router.default = request_response(answer)
    return app


class _Uvicorn(uvicorn.Server):
    """uvicorn's server, except that its shutdown first closes every stream being sent (`live`): a reader holding an
    NDJSON stream open (another tab mid-Open) no longer holds a Quit or Restart for GRACE."""

    def __init__(self, config: uvicorn.Config, live: _Live):
        super().__init__(config)
        self.live = live

    async def shutdown(self, sockets=None) -> None:
        self.live.close_all()
        await super().shutdown(sockets)


class AsgiServer:
    """http.server.ThreadingHTTPServer's contract on uvicorn. `handler_cls` is demo_serve.handler's class: its
    `core` names the served run this server answers for."""

    def __init__(self, addr: tuple[str, int], handler_cls):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.socket.bind(addr)
            self.socket.listen(2048)
        except OSError:
            self.socket.close()
            raise
        self.server_address = self.socket.getsockname()
        self.server_port = self.server_address[1]
        self.RequestHandlerClass = handler_cls        # as ThreadingHTTPServer names it
        self.core = Core(handler_cls.core.served, self._stop, team=handler_cls.core.team)
        _redact_uvicorn_logs()
        live = _Live()
        self._uv = _Uvicorn(uvicorn.Config(
            app_for(self.core, self.server_port, live), http=_HalfClose, loop="asyncio", lifespan="off",
            interface="asgi3", access_log=False, log_level="warning", log_config=None, proxy_headers=False,
            timeout_graceful_shutdown=GRACE), live)
        self._serving = threading.Event()
        self._done = threading.Event()

    def _stop(self) -> None:
        """Quit's and Restart's `after`: this server stops once the answer has gone (serve_forever returns)."""
        self._uv.should_exit = True

    def serve_forever(self) -> None:
        self._done.clear()
        self._serving.set()
        try:
            self._uv.run(sockets=[self.socket])
        finally:
            self._done.set()

    def shutdown(self) -> None:
        self._uv.should_exit = True
        if self._serving.is_set():
            self._done.wait()

    def server_close(self) -> None:
        self.socket.close()
