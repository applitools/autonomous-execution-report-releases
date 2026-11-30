"""The team review's gate: what a request must carry before the review server
answers it with AER_TEAM set.

`Gate.allowed(req)` is the one check, run by `review_core.Core` at the top of `reads_body` and `_answer` and nowhere
else (with a Team, the front core gates once). In order: Host and Origin name this server (a host the team
listed, or loopback on this port); Settings, Restart and Quit come from a loopback peer; a POST carries `X-Review: 1`;
and every request but the enter page carries the session cookie that `/team/enter` hands out for the right passcode.
Every refusal answers unread and closes the connection, so an unread body is never parsed as a next request.

The passcode is never logged, echoed or put in a URL; it is compared with hmac.compare_digest. The cookie is
hmac(secret, "v1") with a secret made fresh in each process, so a restart asks every reviewer for the passcode once.
Five wrong passcodes in a minute from one peer answer 429 for the rest of that minute.
"""
from __future__ import annotations

import collections
import hashlib
import hmac
import json
import os
import threading
import time
from typing import Callable

from review_core import REFUSED_ORIGIN, Req, Resp, in_run_path, same_origin

LOOPBACK_ONLY: frozenset = frozenset({"/api/settings", "/api/settings/test", "/api/restart", "/api/quit"})
LOOPBACK_PEERS = frozenset(("127.0.0.1", "::1", "::ffff:127.0.0.1"))
ENTER = "/team/enter"
COOKIE = "aer_team"
TRIES, WINDOW = 5, 60.0          # wrong passcodes per peer per window (seconds) before 429
MAX_PEERS = 10000                # peers whose wrong tries are remembered at once; the oldest are forgotten first
FORWARDED = ("X-Forwarded-For", "Forwarded", "X-Real-IP")   # a proxy in front: the real client is not this peer
MAX_ENTER_BODY = 4096            # a passcode POST longer than this is not read

LOOPBACK_ONLY_WORDS = "Settings, Restart and Quit answer only on the computer running the review server."
NOT_FROM_PAGE = "Refused: this request did not come from the review page."
ENTER_FIRST = "Enter the team passcode first."
WRONG = "That passcode is not right."
TOO_MANY = "Too many wrong passcodes from this computer. Wait a minute, then try again."
UNREADABLE = "That request could not be read."

ENTER_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Team review</title>
<style>
:root { color-scheme: light dark; }
body { font: 16px/1.5 system-ui, sans-serif; margin: 0; padding: 16px; background: Canvas; color: CanvasText; }
main { max-width: 26rem; margin: 12vh auto 0; }
label { display: block; margin: 1rem 0 .25rem; }
input { font: inherit; padding: .4rem .5rem; width: 100%; box-sizing: border-box; }
button { font: inherit; margin-top: .75rem; padding: .4rem 1.2rem; }
#msg { min-height: 1.5em; margin-top: .75rem; }
</style>
</head>
<body>
<main>
<h1>Team review</h1>
<p>This review is for your team. Enter the team passcode.</p>
<form id="f" autocomplete="off">
<label for="p">Team passcode</label>
<input id="p" type="password" required autofocus>
<button type="submit">Enter</button>
</form>
<p id="msg" role="status"></p>
</main>
<script>
document.getElementById("f").addEventListener("submit", function (e) {
  e.preventDefault();
  var msg = document.getElementById("msg");
  msg.textContent = "";
  fetch("/team/enter", {method: "POST", credentials: "same-origin",
                        headers: {"X-Review": "1", "Content-Type": "application/json"},
                        body: JSON.stringify({passcode: document.getElementById("p").value})})
    .then(function (r) {
      if (r.ok) {
        if (location.pathname === "/team/enter") location.replace("/"); else location.reload();
        return;
      }
      return r.json().then(function (o) { msg.textContent = o.error || "The passcode could not be checked."; });
    })
    .catch(function () { msg.textContent = "The review server did not answer."; });
});
</script>
</body>
</html>
""".encode("utf-8")


def _json(code: int, obj, *extra) -> Resp:
    body = json.dumps(obj).encode("utf-8")
    return Resp(code, [("Content-Type", "application/json"), ("Content-Length", str(len(body))), *extra], body)


def _refuse(code: int, words: str) -> Resp:
    # answered unread: close, so a body that was never read is never parsed as the next request
    return _json(code, {"error": words}, ("Connection", "close"))


def _page(code: int, req: Req) -> Resp:
    return Resp(code, [("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(ENTER_PAGE))),
                       ("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                                                   "style-src 'unsafe-inline'; connect-src 'self'"),
                       ("X-Frame-Options", "DENY")],
                b"" if req.method == "HEAD" else ENTER_PAGE)


def is_loopback(peer: str) -> bool:
    return peer in LOOPBACK_PEERS


def local_peer(req: Req) -> bool:
    """A loopback peer that names no other client: a reverse proxy on this machine forwards for someone
    else, so any forwarding header makes the request not local, whatever it says."""
    return is_loopback(req.peer) and not any(req.headers.get(h) is not None for h in FORWARDED)


def _wants_page(req: Req) -> bool:
    """A browser navigation (GET/HEAD of a page, not an API call or a file): answered the enter page."""
    path = in_run_path(req.path)
    if req.method not in ("GET", "HEAD") or path.startswith("/api/"):
        return False
    last = path.rsplit("/", 1)[-1]
    return last == "" or last.endswith((".html", ".htm")) or "." not in last


def _cookie(headers, name: str) -> str | None:
    for part in (headers.get("Cookie") or "").split(";"):
        k, sep, v = part.strip().partition("=")
        if sep and k == name:
            return v
    return None


class Gate:
    def __init__(self, cfg, clock: Callable[[], float] = time.monotonic):
        self.cfg = cfg
        self.hosts = frozenset(cfg.hosts)
        self._secret = os.urandom(32)
        self._token = hmac.new(self._secret, b"v1", hashlib.sha256).hexdigest()
        self._clock = clock
        self._fails: dict[str, collections.deque] = {}
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"Gate(hosts={sorted(self.hosts)!r})"

    def same_origin(self, req: Req) -> bool:
        return same_origin(req.headers, req.port, self.hosts)

    def _session(self, req: Req) -> bool:
        got = _cookie(req.headers, COOKIE)
        return got is not None and hmac.compare_digest(got.encode("utf-8", "replace"), self._token.encode())

    def allowed(self, req: Req) -> Resp | None:
        """None when `req` may be answered; else the gate's own answer (a refusal, or the enter page). Reads no body."""
        if not self.same_origin(req):
            return _refuse(403, REFUSED_ORIGIN)
        if (req.path in LOOPBACK_ONLY or in_run_path(req.path) in LOOPBACK_ONLY) and not local_peer(req):
            return _refuse(403, LOOPBACK_ONLY_WORDS)     # /r/<run>/api/quit is /api/quit to the run's core
        if req.method == "POST" and (req.headers.get("X-Review") or "").strip() != "1":
            return _refuse(403, NOT_FROM_PAGE)
        if req.path == ENTER:
            if req.method in ("GET", "HEAD"):
                return _page(200, req)
            return None if req.method == "POST" else _refuse(405, "Use the form on this page.")
        if self._session(req):
            return None
        if _wants_page(req):
            return _page(401, req)
        return _refuse(401, ENTER_FIRST)

    def reads_enter_body(self, req: Req) -> bool:
        """POST /team/enter, gate passed: read only a body small enough to be a passcode."""
        try:
            return 0 < int(req.headers.get("Content-Length") or 0) <= MAX_ENTER_BODY
        except (TypeError, ValueError):
            return False

    def _prune(self, now: float) -> None:
        """Forget tries older than WINDOW, and the oldest peers beyond MAX_PEERS (under self._lock)."""
        for peer in list(self._fails):
            q = self._fails[peer]
            while q and now - q[0] >= WINDOW:
                q.popleft()
            if not q:
                del self._fails[peer]
        if len(self._fails) > MAX_PEERS:
            for peer in sorted(self._fails, key=lambda p: self._fails[p][-1])[:len(self._fails) - MAX_PEERS]:
                del self._fails[peer]

    def enter(self, req: Req) -> Resp:
        """POST /team/enter {"passcode": "..."}: the session cookie for the right passcode, 401 for a wrong one, 429
        once a peer has given TRIES wrong ones within WINDOW seconds (the right one waits too)."""
        try:
            if not req.body:
                raise ValueError
            typed = json.loads(req.body).get("passcode")
            if not isinstance(typed, str):
                raise ValueError
        except Exception:
            return _json(400, {"error": UNREADABLE})
        # the try is counted under the lock BEFORE the compare, so concurrent guesses from one peer cannot all pass
        # the check before any is counted; a right passcode takes its own count back
        with self._lock:
            now = self._clock()
            self._prune(now)
            q = self._fails.get(req.peer)
            if q is not None and len(q) >= TRIES:
                return _json(429, {"error": TOO_MANY}, ("Retry-After", str(int(WINDOW))))
            q = self._fails.setdefault(req.peer, collections.deque())
            q.append(now)
            self._prune(now)                 # the cap holds with this peer counted (it is the newest, so it stays)
        if not hmac.compare_digest(typed.encode("utf-8", "replace"), self.cfg.passcode.encode("utf-8")):
            return _json(401, {"error": WRONG})
        with self._lock:
            q = self._fails.get(req.peer)
            if q is not None:
                try:
                    q.remove(now)
                except ValueError:
                    pass
                if not q:
                    del self._fails[req.peer]
        return _json(200, {"ok": True},
                     ("Set-Cookie", f"{COOKIE}={self._token}; Path=/; HttpOnly; SameSite=Strict"))


class Team:
    """What Core holds with AER_TEAM set. the configuration and its gate; the run registry (`runs`, a
    team_runs.Registry: with one, every run is served under /r/<run>/ and there is no server-wide current run);
    's team_core.Team grows it."""

    def __init__(self, cfg, clock: Callable[[], float] = time.monotonic, runs=None):
        self.cfg = cfg
        self.gate = Gate(cfg, clock)
        self.runs = runs

    def __repr__(self) -> str:
        return f"Team({self.cfg!r})"
