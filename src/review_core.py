"""Framework-free core of the review server: every answer it gives (its routes, NDJSON streams and static files) and
the request/response types they pass.

Nothing here imports a web framework. A front end (review_asgi's FastAPI + uvicorn by default, demo_serve's
http.server with AER_SERVER=stdlib and in a review package) turns its request into a `Req`, asks `Core`, and writes the
`Resp` back. `static` answers files with http.server.SimpleHTTPRequestHandler's own rules, reusing its path
translation and type guessing, so the URLs the review page uses keep meaning what they meant.
"""
from __future__ import annotations

import dataclasses
import hashlib
import html
import http.server
import io
import json
import os
import queue
import re
import shutil
import sys
import threading
import urllib.parse
from dataclasses import dataclass
from email.utils import formatdate
from types import SimpleNamespace
from typing import Callable, Iterator, Mapping

NO_CACHE = ("Cache-Control", "no-cache")  # added to every Resp by Core.answer


@dataclass
class Req:
    method: str
    path: str  # the raw request path: percent-encoded, no query string
    query: dict[str, list[str]]
    headers: Mapping[str, str]  # case-insensitive
    body: bytes | None  # None: the front end could not read it (a Content-Length that is no length, or too big)
    port: int
    query_string: str = ""  # raw, undecoded, without the "?"
    peer: str = ""  # the connecting address, as the front end saw it ("" when it named none)


@dataclass
class Resp:
    status: int
    headers: list[tuple[str, str]]
    body: bytes = b""
    stream: Iterator[bytes] | None = None
    after: Callable[[], None] | None = None  # runs once the response is fully sent


_SH = http.server.SimpleHTTPRequestHandler
_INDEX_PAGES = getattr(_SH, "index_pages", ("index.html", "index.htm"))  # the attribute is Python 3.12+


def _shim(root: str) -> SimpleNamespace:
    # translate_path and guess_type read only these two attributes of the handler
    return SimpleNamespace(directory=root, extensions_map=_SH.extensions_map)


def _error(req: Req, code: int, message: str) -> Resp:
    # http.server.send_error's body, byte for byte
    explain = http.server.BaseHTTPRequestHandler.responses[code][1]
    body = http.server.DEFAULT_ERROR_MESSAGE % {
        "code": code,
        "message": html.escape(message, quote=False),
        "explain": html.escape(explain, quote=False),
    }
    body = body.encode("UTF-8", "replace")
    return Resp(code, [("Connection", "close"),
                       ("Content-Type", http.server.DEFAULT_ERROR_CONTENT_TYPE),
                       ("Content-Length", str(len(body)))],
                b"" if req.method == "HEAD" else body)


def _listing(req: Req, path: str) -> Resp:
    # SimpleHTTPRequestHandler.list_directory, with the request path in place of self.path
    try:
        names = os.listdir(path)
    except OSError:
        return _error(req, 404, "No permission to list directory")
    names.sort(key=lambda a: a.lower())
    displaypath = req.path.split("#", 1)[0].split("?", 1)[0]
    try:
        displaypath = urllib.parse.unquote(displaypath, errors="surrogatepass")
    except UnicodeDecodeError:
        displaypath = urllib.parse.unquote(displaypath)
    displaypath = html.escape(displaypath, quote=False)
    enc = sys.getfilesystemencoding()
    title = f"Directory listing for {displaypath}"
    r = ["<!DOCTYPE HTML>", '<html lang="en">', "<head>", f'<meta charset="{enc}">',
         '<style type="text/css">\n:root {\ncolor-scheme: light dark;\n}\n</style>',
         f"<title>{title}</title>\n</head>", f"<body>\n<h1>{title}</h1>", "<hr>\n<ul>"]
    for name in names:
        fullname = os.path.join(path, name)
        displayname = linkname = name
        if os.path.isdir(fullname):
            displayname = linkname = name + "/"
        if os.path.islink(fullname):
            displayname = name + "@"
        r.append('<li><a href="%s">%s</a></li>' % (urllib.parse.quote(linkname, errors="surrogatepass"),
                                                   html.escape(displayname, quote=False)))
    r.append("</ul>\n<hr>\n</body>\n</html>\n")
    encoded = "\n".join(r).encode(enc, "surrogateescape")
    return Resp(200, [("Content-Type", "text/html; charset=%s" % enc), ("Content-Length", str(len(encoded)))],
                b"" if req.method == "HEAD" else encoded)


def static(root: str, req: Req, listing: bool = True) -> Resp:
    """Answer `req` from the directory `root` as SimpleHTTPRequestHandler would. A conditional request is always
    answered in full (never 304): the directory served can change under the same URLs. With `listing` False (a team
    server) a directory with no index page answers as a missing file does."""
    shim = _shim(root)
    if req.path[:1] in ("/", "\\"):
        # Deliberate divergence from http.server for hosting: collapse a leading run of "/" and
        # "\\" to one "/", so no redirect Location can start "//" or "/\\" (browsers read both as another host).
        req = dataclasses.replace(req, path="/" + req.path.lstrip("/\\"))
    path = _SH.translate_path(shim, req.path)
    if os.path.isdir(path):
        if not req.path.endswith(("/", "%2f", "%2F")):
            location = req.path + "/" + ("?" + req.query_string if req.query_string else "")
            return Resp(301, [("Location", location), ("Content-Length", "0")])
        for index in _INDEX_PAGES:
            candidate = os.path.join(path, index)
            if os.path.isfile(candidate):
                path = candidate
                break
        else:
            return _listing(req, path) if listing else _error(req, 404, "File not found")
    ctype = _SH.guess_type(shim, path)
    if path.endswith("/"):
        return _error(req, 404, "File not found")
    try:
        with open(path, "rb") as f:
            st = os.fstat(f.fileno())
            data = f.read() if req.method != "HEAD" else b""
    except (OSError, ValueError):  # ValueError: an embedded NUL byte
        return _error(req, 404, "File not found")
    return Resp(200, [("Content-Type", ctype), ("Content-Length", str(st.st_size)),
                      ("Last-Modified", formatdate(st.st_mtime, usegmt=True))], data)


# --- run-scoped URLs --------------------------------------------------------------------------

RUN_PREFIX = "/r/"
RUN_KEY = re.compile(r"[0-9a-f]{8}(-{1,3}[A-Za-z0-9]+)*")   # team_runs.RUN_KEY: no dot, slash or escape


def split_run(path: str):
    """(run key, slash, in-run rest) for a /r/<run>... path, else None. The key is not checked here."""
    if not path.startswith(RUN_PREFIX):
        return None
    key, slash, rest = path[len(RUN_PREFIX):].partition("/")
    return key, slash, rest


def in_run_path(path: str) -> str:
    """The path a run's core sees for `path`: /r/<run>/<rest> is "/" + rest; any other path is itself."""
    got = split_run(path)
    return path if got is None or not got[1] else "/" + got[2]


# --- the review server's own routes -------------------------------------------------------------------------

_host_module = None


def bind(module) -> None:
    """Give the core the module that holds the review server's route helpers (demo_serve). Looked up at call time, so
    a test that patches a helper there is answered by the patched one. demo_serve binds itself; the core never
    imports it (it may be running as __main__, and importing it again would load a second copy)."""
    global _host_module
    _host_module = module


def same_origin(headers: Mapping[str, str], port: int, hosts: frozenset | None = None) -> bool:
    """Refuse a request whose Host or Origin does not name this server.

    The write key lives in this process precisely so the browser never holds it, but
    any page open in the same browser -- another tab, an ad, a DNS-rebound page whose
    domain now resolves to 127.0.0.1 -- can still ask this server to POST for it. A
    browser stamps Origin on every cross-origin fetch/POST and Host on every request;
    both must name this server, or the request came from somewhere else and is refused
    before it reads a step or writes to Applitools.

    `hosts` (a team server's AER_TEAM_HOSTS, "host:port" each, a bare host meaning the default port) are this server
    too, beside loopback on `port`, and their Origin may be http:// or https://; None
    is exactly the loopback-only check."""
    host = (headers.get("Host") or "").split(",")[0].strip()
    names = (f"127.0.0.1:{port}", f"localhost:{port}")
    if hosts is None:
        if host not in names:
            return False
        origin = headers.get("Origin")
        return origin is None or origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")
    if host not in names and not _named(host.lower(), hosts, ("80", "443")):
        return False
    origin = headers.get("Origin")
    if origin is None or origin in ("http://" + n for n in names):
        return True
    scheme, sep, hostport = origin.lower().partition("://")
    if not sep or scheme not in ("http", "https") or "/" in hostport:
        return False
    return _named(hostport, hosts, ("80",) if scheme == "http" else ("443",))


def _split_hostport(hp: str) -> tuple[str, str | None]:
    if hp.startswith("["):                                   # [v6]:port
        end = hp.find("]")
        rest = hp[end + 1:] if end >= 0 else ""
        return hp[:end + 1], (rest[1:] if rest.startswith(":") else None)
    h, sep, p = hp.rpartition(":")
    return (h, p) if sep else (hp, None)


def _named(hostport: str, hosts: frozenset, defaults: tuple) -> bool:
    """Whether `hostport` (as a Host header or an Origin's authority sends it) is one of `hosts`: exactly, or as the
    same host on a default port (`defaults`), where a listed bare host means a default port and a bare `hostport`
    means one."""
    if not hostport:
        return False
    if hostport in hosts:
        return True
    host, port = _split_hostport(hostport)
    if port is None:
        return any(f"{host}:{d}" in hosts for d in defaults)
    return port in defaults and host in hosts


def _saved_rules_moved(h, page_dir, data=None):
    """Final review #6: whether the link rules saved for the served page's site pair now differ from those it was built
    with (link_verify.rules_changed). False where this copy has no link rules or link_verify, or the page cannot be
    read: nothing to compare, and nothing is said."""
    try:
        import link_verify
        if getattr(h, "link_rules", None) is None:
            return False
        return link_verify.rules_changed(h._page_data(page_dir) if data is None else data, h.link_rules_state(page_dir))
    except (ImportError, OSError, ValueError):
        return False


def read_json(req: Req, empty: bytes | None):
    """The request body as JSON. An empty body reads as `empty` (the route's own default: b"{}", b"null"), or, when
    `empty` is None, raises -- the route answers 400 "That request could not be read." as it did. A body the front end
    could not read raises too, whatever `empty` is."""
    if req.body is None:
        raise ValueError("unreadable body")
    raw = req.body or empty
    if raw is None:
        raise ValueError("empty body")
    return json.loads(raw)


class _Lines:
    """The lines a worker emits, in order, until it ends. `close` (the reader went away) drops every later line, so
    the worker never blocks and never fills memory for a reader who is gone."""

    _END = object()

    def __init__(self):
        self.q, self.gone = queue.Queue(), threading.Event()

    def put(self, line: bytes) -> None:
        if not self.gone.is_set():
            self.q.put(line)

    def end(self) -> None:
        self.q.put(self._END)

    def __iter__(self):
        return self

    def __next__(self) -> bytes:
        if self.gone.is_set():
            raise StopIteration
        x = self.q.get()
        if x is self._END:
            self.gone.set()
            raise StopIteration
        return x

    def close(self) -> None:
        self.gone.set()
        self.q.put(self._END)          # wakes a reader blocked in __next__, so its thread is free at once


def ndjson(work: Callable[[Callable[[dict], None]], dict]) -> Resp:
    """A 200 NDJSON stream of what `work(emit)` emits, then the dict it returns, as the last line. The work runs on its
    own thread, started now, so it runs to its end whether the reader reads, leaves mid-stream (emit becomes a no-op)
    or never starts reading: the run file and the page it builds stand, and whatever it holds it releases in its own
    `finally`. Work that raises ends the stream with no last line, and its traceback is printed once, here, through
    api.redact: it never reaches an adapter's redacted handle_error, and a thread's excepthook prints it raw."""
    lines = _Lines()

    def emit(o) -> None:
        lines.put((json.dumps(o) + "\n").encode("utf-8"))

    def run() -> None:
        try:
            final = work(emit)
            if final is not None:
                emit(final)
        except BaseException:
            import traceback

            import api
            sys.stderr.write(api.redact(traceback.format_exc()))
        finally:
            lines.end()

    threading.Thread(target=run, name="review-ndjson", daemon=True).start()
    return Resp(200, [("Content-Type", "application/x-ndjson")], stream=lines)


def _news(act, name: str, what: str, **extra) -> None:
    """A team action's news, written after the action has stood: a write that raises loses the news (its traceback
    printed once, through api.redact), never the action's answer or a stream's last line."""
    try:
        act.event(name, what, **extra)
    except Exception:
        import traceback

        import api
        sys.stderr.write(api.redact(traceback.format_exc()))


def json_resp(code: int, obj) -> Resp:
    body = json.dumps(obj).encode("utf-8")
    return Resp(code, [("Content-Type", "application/json"), ("Content-Length", str(len(body)))], body)


# the POST routes that read a body (the others, /api/restart among them, read none)
BODY_POSTS = frozenset(("/api/speed/measure", "/api/run-test", "/api/package", "/api/notes/kept", "/api/notes",
                        "/api/a11y-settings/apply", "/api/layout-threshold/apply", "/api/link-rules", "/api/link-rules/apply", "/api/settings",
                        "/api/settings/test", "/api/open", "/api/fetch", "/api/finalized", "/api/workbook",
                        "/api/quit", "/api/links/verify", "/api/flow-notes", "/api/flow-finalize"))
_OPEN_POSTS = ("/api/open", "/api/fetch")       # answered 501 unread where the open half is absent (a package)
_STOP_POSTS = ("/api/quit", "/api/restart")     # answered 501 unread by a core with no stop
UNREADABLE = "That request could not be read."

# a team server with a run registry
_REGISTRY_POSTS = ("/api/open", "/api/runs/refresh")     # answered from the registry, never by a run's core
# a team with no run-wide actions (team_gate's Team alone, no delta store) still refuses a fetch inside a run, which
# would swap that run's Served to another run; team_core's Team fetches through the registry instead
_TEAM_REFUSED_POSTS = ("/api/fetch",)
TEAM_NO_FETCH = ("Fetching a run is not available on a team review yet: fetch it on the computer running the review "
                 "server, then open it from the run list.")
# a run's run-wide actions under a team, by route (team_core.ACTIONS names them)
TEAM_ACTIONS = {"/api/link-rules/apply": "link-rules", "/api/a11y-settings/apply": "wcag",
                "/api/links/check": "check-links", "/api/fetch": "fetch", "/api/run-test": "run-test",
                "/api/speed/measure": "speed", "/api/links/verify": "verify-links"}
# the saves that hold the team store's state in a team run
TEAM_SEALS = ("/api/finalized", "/api/workbook", "/api/package")
TEAM_NOT_THIS_STATE = ("This copy was not made from the run's marks as of change {seq}, so it was not kept. Choose "
                       "Save locked copy again.")
TEAM_NOT_TEAMS = "These marks are not the team's marks. Reload and finalize again."
TEAM_PAGES_UNREAD = "The page states cannot be checked: pages.csv was not read. Rebuild the page and finalize again."
TEAM_OPEN_A_RUN = "Open a run first: this team review serves each run at its own address."
TEAM_NO_SUCH_RUN = "There is no such run in this review's run list."
TEAM_IN_USE = "{who} {verb} this run open now, so its page is not built again. Open it as it is, or ask {who} first."


def _data_block(body: bytes):
    """A finalized file's DATA: the file must hold exactly ONE data block, its start marker right
    after `const DATA=` and one end marker after it, so no decoy block (in a comment, before or after) can be the one
    read; its JSON object, else None."""
    a, z, lead = b"/*__DATA__*/", b"/*__END__*/", b"const DATA="
    if body.count(a) != 1 or body.count(z) != 1:
        return None
    i = body.index(a)
    j = body.index(z)
    if j < i or body[max(0, i - len(lead)):i] != lead:
        return None
    try:
        data = json.loads(body[i + len(a):j])
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _page_facts(page_dir):
    """The built page's pages.csv as {path: {"result", "issues": [ids]}} (what a locked workbook's page
    states are checked against); None when it cannot be read. issue_ids "none" is no issue."""
    import csv
    try:
        with open(os.path.join(page_dir, "pages.csv"), newline="", encoding="utf-8-sig") as fh:
            return {r["page"]: {"result": r.get("result") or "", "issues": [i for i in (r.get("issue_ids") or "").split() if i != "none"],
                                # Applitools' own status, when the build wrote it (a Passed reading over Unresolved)
                                **({"applitools": r["applitools_status"] or ""} if "applitools_status" in r else {})}
                    for r in csv.DictReader(fh) if r.get("page")}
    except (OSError, ValueError, KeyError, csv.Error):
        return None


def _no_path(exc) -> str:
    """An error's words for a reply body: an OSError's reason and the file's base name, never the server's path;
    anything else by its kind only (its text may quote a path or the page's data)."""
    if isinstance(exc, OSError):
        name = os.path.basename(str(exc.filename)) if exc.filename else ""
        return f"{exc.strerror or type(exc).__name__}" + (f" ({name})" if name else "") + ". Rebuild the page and try again."
    return f"the built page's files could not be read ({type(exc).__name__}). Rebuild the page and try again."


def _foreign_left_out(stamp, rows) -> bool:
    """Whether a Finalize's final.pagesOut (the record of each left-out page) names a page, or who left it out, when
    and why, other than the store's `out` rows say; the record's other fields are the page's own."""
    if stamp is None:
        return False
    if not isinstance(stamp, list):
        return True
    import team_rows
    for e in stamp:
        row = rows.get(("out", e.get("path"))) if isinstance(e, dict) else None
        if row is None:
            return True
        v = row["value"] if isinstance(row["value"], dict) else {}
        if any(k in e and team_rows._canon(e[k]) != team_rows._canon(v.get(k)) for k in ("by", "at", "why")):
            return True
    return False


def _names(who) -> str:
    return who[0] if len(who) == 1 else ", ".join(who[:-1]) + " and " + who[-1]


CHOOSER_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Team review runs</title>
<style>
:root { color-scheme: light dark; }
body { font: 16px/1.5 system-ui, sans-serif; margin: 0; padding: 16px; background: Canvas; color: CanvasText; }
main { max-width: 32rem; margin: 8vh auto 0; }
li { margin: .4rem 0; }
button { font: inherit; margin-left: .5rem; }
#msg { min-height: 1.5em; }
</style>
</head>
<body>
<main>
<h1>Team review</h1>
<p>Choose a run to review.</p>
<ul>
%s
</ul>
<p id="msg" role="status"></p>
</main>
<script>
document.querySelectorAll("button[data-run]").forEach(function (b) {
  b.addEventListener("click", function () {
    var msg = document.getElementById("msg");
    b.disabled = true;
    msg.textContent = "Building the run's page. This can take a few minutes.";
    fetch("/api/open", {method: "POST", credentials: "same-origin",
                        headers: {"X-Review": "1", "Content-Type": "application/json"},
                        body: JSON.stringify({run: b.dataset.run})})
      .then(function (r) { return r.json(); })
      .then(function (o) { if (o.url) location.assign(o.url); else { msg.textContent = o.error || "The run could not be opened."; b.disabled = false; } })
      .catch(function () { msg.textContent = "The review server did not answer."; b.disabled = false; });
  });
});
</script>
</body>
</html>
"""

REFUSED_ORIGIN = "Refused: this request's Host/Origin does not match this server."


NOTE_NO_NAME = "A note in a team run carries your name; that name cannot be used: {why}."


def _note_author(by) -> str:
    """The writer a team run's note POST names, as the team routes take a name (NFC, 1-40 characters, no control or
    format character, no spaces before or after); ValueError with a sentence otherwise. Imported here, not at module
    level: Plan 1's server never loads the team store."""
    import team_store
    if isinstance(by, str) and by != by.strip():
        raise ValueError(NOTE_NO_NAME.format(why="it has spaces before or after it"))
    try:
        name = team_store.check_name(by)
    except ValueError as exc:
        raise ValueError(NOTE_NO_NAME.format(why=str(exc).rstrip("."))) from None
    if " \u2014 " in name:                  # the suffix's own separator: a name holding it would split
        raise ValueError(NOTE_NO_NAME.format(why='it contains " \u2014 "'))
    return name


TEAM_CLIENT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "team_client.js")
NO_TEAM_CLIENT = b"/* no team client: this review is not a run of a team server */\n"


def _team_client(team: bool) -> Resp:
    """GET /team-client.js: the page's team half (src/team_client.js) in a run of a team server, read
    fresh; anywhere else nothing, answered as F4 answers an absent marks seed (an empty script, never a 404)."""
    body = NO_TEAM_CLIENT
    if team:
        with open(TEAM_CLIENT, "rb") as fh:
            body = fh.read()
    return Resp(200, [("Content-Type", "text/javascript; charset=utf-8"), NO_CACHE, ("Content-Length", str(len(body)))],
                body)


class Core:
    """Every answer the review server gives, as a function of a `Req`. `stop` is the front end's "shut down the server
    that took this request", run (as a Resp's `after`) once Quit's or Restart's answer was attempted. With none, Quit
    and Restart answer as http.server answers a POST it does not serve, reading no body."""

    def __init__(self, served, stop=None, team=None, listing=None, hosts=None, records=True, runs=None, seed=None,
                 note_names=False, actions=None, seal=None):
        self.served = served
        # a run's core under a team: Finalize, the workbook and the package name their saver
        # and the change they were made at (?by=&seq=) and hold the team store's state, never the posting browser's;
        # None saves as it always has
        self.seal = seal
        # a run's core under a team: its run-wide actions (team_core.RunActions) name their starter,
        # hold the run's rebuild lock and write the news row; None runs them as it always has
        self.actions = actions
        # a run's core under a team: a note POST names its writer ("by"), the note's text
        # carries "— <name>" and the write holds its step's lock; False writes as typed, unlocked. Under a
        # team it is a callable answering the run's known writers
        self.note_names = note_names
        # a run's core under a team: `seed` is that run's marks-seed.js from the team store, answered
        # in place of the page directory's file; None serves the file as before
        self.seed = seed
        # .review-<run>.json records: Plan 1 writes them; a run's core under a team writes none
        self.records = records
        self.inner_runs = runs                # a run's core under a team: the registry (Quit/Restart wait on builds)
        self.stop = stop
        self.team = team                      # None: Plan 1's server, unchanged; else a team_gate.Team (AER_TEAM)
        # directory listings: Plan 1 lists; a team server does not. A per-run inner core behind a gated front core
        # is built with team=None, listing=False: ungated (its Req was gated once already), still unlisted
        self.listing = (team is None) if listing is None else bool(listing)
        # the hosts the same-origin check names beside loopback: a team's (AER_TEAM_HOSTS); an inner core is handed
        # its front core's, so a reviewer on a listed host reaches /r/<run>/api/... as the gate let them in
        self.hosts = hosts if team is None else team.gate.hosts

    def _same(self, req: Req) -> bool:
        return same_origin(req.headers, req.port, self.hosts)

    def _runs(self):
        """The team's run registry, or None: Plan 1's server, or a team gate with no registry."""
        return None if self.team is None else getattr(self.team, "runs", None)

    def _known_writers(self, run: str):
        """The names that have written to `run` in the team store (a team with no store: none)."""
        store = getattr(self.team, "store", None)
        return (lambda: frozenset()) if store is None else (lambda: store.authors(run))

    def _actions(self, key):
        """The run's run-wide actions under this team, else None."""
        make = getattr(self.team, "actions", None)
        return None if make is None else make(key)

    def _seal(self, key):
        """The run's seals under this team, else None."""
        make = getattr(self.team, "seal", None)
        return None if make is None else make(key)

    def _inner(self, served, seed=None, names=None, actions=None, seal=None) -> "Core":
        """A run's core: over that run's own Served, ungated (the front gated this request once), unlisted,
        same-origin against the team's hosts. It holds no state of its own, so one is made per request; the run's
        state (busy, job, speed) is its Served's, which the registry keeps one of per run."""
        return Core(served, self.stop, team=None, listing=False, hosts=self.team.gate.hosts, records=False,
                    runs=self._runs(), seed=seed, note_names=names or (lambda: frozenset()), actions=actions,
                    seal=seal)

    def _team_route(self, inner: Req) -> bool:
        """Whether `inner` (a run's request, gate passed) is a team route /api/team/... that the front core's team
        answers; False for a team that has none."""
        is_route = getattr(self.team, "is_route", None)
        return is_route is not None and is_route(inner.path)

    def _in_run(self, req: Req, runs):
        """(run key, its Served, the Req as the run's core sees it) for a /r/<run>/... request to a built run, else
        None. Called only after the gate has passed `req`."""
        got = split_run(req.path)
        if got is None:
            return None
        key, slash, rest = got
        if not slash or not RUN_KEY.fullmatch(key):
            return None
        served = runs.get(key)
        if served is None:
            return None
        return key, served, dataclasses.replace(req, path="/" + rest)

    def reads_body(self, req: Req) -> bool:
        """Whether answering `req` reads its body. A front end calls this before it has read one (req.body is not yet
        filled) and reads Content-Length bytes only when it is True, as the stdlib handler read only inside the routes
        that wanted a body: a refused origin, an unknown path and a route that reads none answer unread. With a team,
        nothing the gate would refuse is read, and the passcode POST only when it is small enough to be one."""
        if self.team is not None:
            if self.team.gate.allowed(req) is not None:
                return False
            if req.method == "POST" and req.path == "/team/enter":
                return self.team.gate.reads_enter_body(req)
            runs = self._runs()
            if runs is not None:
                return self._team_reads_body(req, runs)
        if not (req.method == "POST" and req.path in BODY_POSTS and self._same(req)):
            return False
        if req.path in _STOP_POSTS and self.stop is None:
            return False                      # the 501 answers unread
        h = _host_module
        if h is not None:
            if req.path in h.SPEED_REFUSES and h.speed_running(self.served) is not None:
                return False                  # the speed refusal answers before any body is read, as it did
            if req.path in _OPEN_POSTS and h._open_mod() is None:
                return False
        return True

    def _team_reads_body(self, req: Req, runs) -> bool:
        """reads_body with a registry, the gate passed: a run's request reads what that run's core would read, the
        two registry routes read as Plan 1's did, and nothing else on the front page reads a body."""
        if req.method != "POST":
            return False
        got = self._in_run(req, runs)
        if got is None:
            return split_run(req.path) is None and req.path == "/api/open" and self._same(req)
        key, served, inner = got
        if self._team_route(inner):
            return self.team.reads_team_body(inner)
        if inner.path in _REGISTRY_POSTS:
            return inner.path == "/api/open" and self._same(inner)
        actions = self._actions(key)
        if inner.path in _TEAM_REFUSED_POSTS and actions is None:
            return False
        return self._inner(served, actions=actions).reads_body(inner)

    def answer(self, req: Req) -> Resp:
        resp = self._answer(req)
        if not any(k.lower() == NO_CACHE[0].lower() for k, _ in resp.headers):
            resp.headers.append(NO_CACHE)
        return resp

    def _answer(self, req: Req) -> Resp:
        if self.team is not None:
            gate = self.team.gate
            refused = gate.allowed(req)
            if refused is not None:
                return refused
            if req.path == "/team/enter":
                return gate.enter(req)
            runs = self._runs()
            if runs is not None:
                return self._team(req, runs)
        if req.method == "GET":
            if req.path.startswith("/api/") and not self._same(req):
                return json_resp(403, {"error": REFUSED_ORIGIN})
            return self._get(req)
        if req.method == "POST":
            if not self._same(req):
                return json_resp(403, {"error": REFUSED_ORIGIN})
            return self._post(req)
        if req.method != "HEAD":                       # what SimpleHTTPRequestHandler answers an unsupported method
            return _error(req, 501, f"Unsupported method ({req.method!r})")
        # HEAD is answered from the page directory only, as http.server did: never an API route
        return static(self.served.now()[0], req, listing=self.listing)

    # --- a team server with a run registry ----------------------------------------------------

    def _team(self, req: Req, runs) -> Resp:
        """Every answer of a team server with a registry, the gate passed once: /r/<run>/... goes to that run's core,
        / is the run chooser, Open and Refresh list answer from the registry, and nothing else is served: there is
        no server-wide current run."""
        got = split_run(req.path)
        if got is not None:
            key, slash, _ = got
            if not RUN_KEY.fullmatch(key) or runs.get(key) is None:
                return _error(req, 404, "No such run")
            if not slash:
                location = f"{RUN_PREFIX}{key}/" + ("?" + req.query_string if req.query_string else "")
                return Resp(301, [("Location", location), ("Content-Length", "0")])
            got = self._in_run(req, runs)
            if got is None:                                # its page went between the two looks
                return _error(req, 404, "No such run")
            key, served, inner = got
            if self._team_route(inner):                    # the front core answers, gated once
                return self.team.team_answer(key, inner)
            actions = self._actions(key)
            refused = _TEAM_REFUSED_POSTS if actions is None else ()
            if req.method == "POST" and inner.path in _REGISTRY_POSTS + refused:
                if not self._same(req):
                    return json_resp(403, {"error": REFUSED_ORIGIN})
                if inner.path == "/api/fetch":
                    return json_resp(409, {"error": TEAM_NO_FETCH})
                return (self._team_open(inner, runs) if inner.path == "/api/open"
                        else self._team_refresh(runs, key, inner, actions))
            seed_js = getattr(self.team, "seed_js", None)
            resp = self._inner(served, None if seed_js is None else (lambda: seed_js(key)),
                               self._known_writers(key), actions, self._seal(key)).answer(inner)
            for i, (k, v) in enumerate(resp.headers):    # the run's own redirects stay inside its prefix
                if k.lower() == "location" and v.startswith("/") and not v.startswith("//"):
                    resp.headers[i] = (k, f"{RUN_PREFIX}{key}{v}")
            return resp
        if req.method in ("GET", "HEAD") and req.path == "/":
            return self._chooser(req, runs)
        if req.method == "POST" and req.path in _REGISTRY_POSTS:
            if not self._same(req):
                return json_resp(403, {"error": REFUSED_ORIGIN})
            return self._team_open(req, runs) if req.path == "/api/open" else self._team_refresh(runs, None)
        if req.path.startswith("/api/"):
            return json_resp(404, {"error": TEAM_OPEN_A_RUN})
        if req.method not in ("GET", "HEAD", "POST"):
            return _error(req, 501, f"Unsupported method ({req.method!r})")
        return _error(req, 404, "File not found")

    def _chooser(self, req: Req, runs) -> Resp:
        """GET /: the runs this server can serve, by run key only (never a path); a built one is a link to its
        /r/<run>/, one never built has an Open button that builds it."""
        items = []
        for key in runs.known():
            k = html.escape(key)
            if runs.get(key) is not None:
                items.append(f'<li><a href="{RUN_PREFIX}{k}/">Run {k}</a></li>')
            else:
                items.append(f'<li>Run {k} <button type="button" data-run="{k}">Open</button></li>')
        body = (CHOOSER_PAGE % ("\n".join(items) or "<li>No runs yet.</li>")).encode("utf-8")
        return Resp(200, [("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body))),
                          ("X-Frame-Options", "DENY")], b"" if req.method == "HEAD" else body)

    def _team_refresh(self, runs, key, inner=None, actions=None) -> Resp:
        """POST /api/runs/refresh with a registry: the run list read again, held by the registry's own lock, never a
        run's busy lock; the dialog data names the run the asking page shows (`key`), no other browser's. Inside a
        run of a team with run-wide actions the asker names themself (`?by=`), and a refresh refused because
        another one runs names who started it. It changes the run list, not the run's page, so it writes no event."""
        h = _host_module
        om = h._open_mod()
        if om is None:
            return json_resp(501, {"ok": False, "sentence": h.OPEN_ABSENT, "error": h.OPEN_ABSENT})
        name = None
        if actions is not None and inner is not None:
            name, bad = actions.who(inner)
            if bad is not None:
                return bad
        refused = runs.take_refresh(name)
        if refused is not None:
            refused = refused or om.BUSY
            return json_resp(409, {"ok": False, "busy": True, "sentence": refused, "error": refused})
        try:
            ok, sentence = om.refresh_list(runs.out_dir, os.environ, h.KEY_FROM)
            if ok:
                h.RUNS_STALE.clear()
            inv = om.inventory(runs.out_dir, serving=runs.bundle(key) if key else None,
                               account_id=os.environ.get("APPLITOOLS_ACCOUNT_ID"), stale=h.RUNS_STALE.is_set(),
                               refreshable=True, refresh_failed=not ok)
            return json_resp(200, {"ok": ok, "sentence": h.api.redact(sentence), **inv})
        except Exception as exc:
            return json_resp(500, {"ok": False, "sentence": h.safe_error(exc), "error": h.safe_error(exc)})
        finally:
            runs.give_refresh()

    def _team_open(self, rq: Req, runs) -> Resp:
        """POST /api/open {bundle | run, production, migrated, allow_incomplete} with a registry: per browser. A built
        run is answered its URL and nothing is built or swapped; a run never built is built once (NDJSON progress
        when asked, as Plan 1's Open streams); a built run asked for with other hosts is rebuilt only when nobody
        has it open (spec: never rebuilds one someone has open)."""
        h = _host_module
        om = h._open_mod()
        if om is None:
            return json_resp(501, {"error": h.OPEN_ABSENT})
        try:
            body = read_json(rq, None)
            if not isinstance(body, dict):
                raise ValueError
        except Exception:
            return json_resp(400, {"error": UNREADABLE})          # An unreadable body is 400, never 404
        name, key = body.get("bundle"), body.get("run")
        if name is not None:
            try:
                key = om.bundle_key(name)
            except (ValueError, TypeError):
                return json_resp(404, {"error": TEAM_NO_SUCH_RUN})
        if not isinstance(key, str) or not RUN_KEY.fullmatch(key):
            return json_resp(404 if key is not None else 400,
                             {"error": TEAM_NO_SUCH_RUN if key is not None else UNREADABLE})
        prod, mig = body.get("production"), body.get("migrated")
        allow = body.get("allow_incomplete") is True
        url = f"{RUN_PREFIX}{key}/"
        served = runs.get(key)
        import team_runs
        if served is not None:
            if not (prod and mig) or tuple(h._served_hosts(om, served.now()[0]) or ()) == (prod, mig):
                return json_resp(200, {"url": url, "bundle": runs.bundle(key) or name})
            try:
                who = runs.who(key)                                 # Refused when nobody can say who
            except team_runs.Refused as exc:
                return json_resp(exc.code, exc.body)
            if who:
                return json_resp(409, {"error": TEAM_IN_USE.format(who=_names(who),
                                                                   verb="has" if len(who) == 1 else "have"),
                                       "here": who})
            # A rebuild of a served run is refused while its speed worker runs,
            # and holds the run's busy lock so Run Test, Settings and Restart on it wait
            if not served.busy.acquire(blocking=False):
                return json_resp(409, {"error": om.BUSY, "busy": True})
            w = h.speed_running(served)
            if w is not None:
                served.busy.release()
                return json_resp(409, {"error": w.refusal(), "busy": True})
            held = served
        else:
            if runs.bundle(key) is None:
                return json_resp(404, {"error": TEAM_NO_SUCH_RUN})
            held = None
        name = runs.bundle(key) or name

        def build(job_emit):
            try:
                (runs.rebuild if held is not None else runs.ensure)(key, job_emit, prod, mig, allow)
                return 200, {"url": url, "bundle": name}
            except team_runs.Refused as exc:
                return exc.code, {k: (h.api.redact(v) if isinstance(v, str) else v) for k, v in exc.body.items()}

        handed = False
        try:
            if "application/x-ndjson" not in (rq.headers.get("Accept") or ""):
                return json_resp(*build(None))

            def work(emit):
                try:
                    code, out = build(emit)
                    return {"ok": code == 200, **out}
                finally:
                    if held is not None:
                        held.busy.release()
            resp = ndjson(work)
            handed = True
            return resp
        finally:
            if held is not None and not handed:
                held.busy.release()

    def _get(self, req: Req) -> Resp:
        h = _host_module
        served, path = self.served, req.path
        if path == "/marks-seed.js" and self.seed is not None:
            # a team run's marks are the store's rows, never a file; read fresh on every open
            body = self.seed()
            return Resp(200, [("Content-Type", "text/javascript; charset=utf-8"), NO_CACHE,
                              ("Content-Length", str(len(body)))], body)
        if path == "/team-client.js":
            return _team_client(self.seed is not None)
        page_dir, targets, kept, _ = served.now()
        if path == "/api/status":
            status = {"write": bool(os.environ.get("APPLITOOLS_WRITE_KEY")), "open": h._open_mod() is not None,
                      "boot": h.BOOT, "template": h.template_now(), "linkStore": h.link_store_digest(page_dir)}
            if self.seed is not None:
                status["team"] = True         # a team run's page loads team-client.js; Plan 1's status is as it was
            return json_resp(200, status)
        if path == "/api/settings":
            try:
                return json_resp(200, h.settings_rows(targets))
            except Exception as exc:
                return json_resp(500, {"error": h.safe_error(exc)})
        if path == "/api/layout-threshold":
            if h.a11y_settings is None:
                return json_resp(501, {"error": h.LAYOUT_SETTINGS_ABSENT})
            try:
                return json_resp(200, h.layout_threshold_state(page_dir, from_run=served.now()[3] is not None))
            except Exception as exc:
                return json_resp(500, {"error": h.safe_error(exc)})
        if path == "/api/a11y-settings":
            if h.a11y_settings is None:
                return json_resp(501, {"error": h.A11Y_SETTINGS_ABSENT})
            try:
                return json_resp(200, h.a11y_settings_state(page_dir, from_run=served.now()[3] is not None))
            except Exception as exc:
                return json_resp(500, {"error": h.safe_error(exc)})
        if path == "/api/link-rules":
            if h.link_rules is None:
                return json_resp(501, {"error": h.LINK_RULES_ABSENT})
            st = h.link_rules_state(page_dir)
            return json_resp(200, st) if st is not None else json_resp(409, {"error": h.LINK_RULES_NO_PAIR})
        if path == "/api/run-test/form":
            code, o = h.run_test_open(served)
            if code != 200:
                return json_resp(code, o)
            exec_id = (req.query.get("exec") or [""])[0]
            return json_resp(*h.run_test_form(o["bundle"], exec_id, o["prod"], o["mig"]))
        if path == "/api/run-test/status":
            return json_resp(*h.run_test_status((req.query.get("run") or [""])[0]))
        if path == "/api/speed":
            return json_resp(200, h.speed_status(served))
        if path.startswith("/a11y-report/"):
            body = h.a11y_report(served, path[len("/a11y-report/"):])
            if body is None:
                return json_resp(404, {"error": "No such Lighthouse report for this run."})
            return Resp(200, [("Content-Type", "text/html; charset=utf-8"),
                              ("Content-Security-Policy", "sandbox allow-scripts"),
                              ("Content-Length", str(len(body)))], body)
        if path == "/api/runs":
            om = h._open_mod()
            if om is None:
                return json_resp(501, {"error": h.OPEN_ABSENT})
            return json_resp(200, h.runs_inventory(om, served))
        if path == "/api/flow-notes":
            import flow_notes
            try:
                return json_resp(200, {"notes": flow_notes.load(*self._flow_where(page_dir))})
            except ValueError as exc:
                return json_resp(400, {"error": h.safe_error(exc)})
        if path == "/api/flow-finalized":
            return self._flow_finalized(page_dir)
        if path == "/api/notes":
            q = dict(urllib.parse.parse_qsl(req.query_string))
            try:
                b, s, i = q["batch"], q["session"], int(q.get("index", 0))
                if not targets.allowed(b, s, i):
                    return json_resp(403, {"error": "This page does not show that step."})
                anns = h._at("Reading the step's notes", f"GET sessions/batches/{b}/{s}", "APPLITOOLS_API_KEY",
                             h.read_step, b, s, i)
                kept.saw(b, s, i, anns)
                return json_resp(200, {"notes": h.human_notes(anns), "regions": h.staged_regions(anns)})
            except Exception as exc:
                return json_resp(502, {"error": __import__("flow_page").plain_error(h.safe_error(exc))})
        # final look F4: the page always asks for these two; absent, they are answered as nothing (an
        # empty seed, no kept read) rather than a 404 that prints a console error on every open of every page
        if path in ("/marks-seed.js", "/notes-kept.json") and \
                not os.path.isfile(os.path.join(page_dir, path.lstrip("/"))):
            body = b"" if path.endswith(".json") else b"/* no marks seed: this page was not sent as a package */\n"
            headers = [] if not body else [("Content-Type", "text/javascript; charset=utf-8")]
            return Resp(204 if not body else 200, headers + [("Content-Length", str(len(body)))], body)
        return static(page_dir, req, listing=self.listing)

    # --- POST routes ---------------------------------------------------------------------------------------

    def _post(self, req: Req) -> Resp:
        h = _host_module
        served = self.served
        path = req.path
        if path in _STOP_POSTS and self.stop is None:
            return _error(req, 501, f"Unsupported method ({req.method!r})")
        page_dir, targets, kept, _ = served.now()
        running = h.speed_running(served)
        if running is not None and path in h.SPEED_REFUSES:
            # The speed worker is the only writer
            # of the run's a11y-perf.json while it runs, so nothing that builds or replaces the run starts
            return json_resp(409, {"error": running.refusal(), "busy": True})
        if self.actions is not None and path in TEAM_ACTIONS:
            return self._team_action(req, TEAM_ACTIONS[path], page_dir)
        if self.seal is not None and path in TEAM_SEALS:
            return self._team_seal(req, path, page_dir)
        if path == "/api/speed/measure":
            return self._speed_measure(req)
        if path == "/api/open":
            return self._open(req)
        if path == "/api/fetch":
            return self._fetch(req)
        if path == "/api/finalized":
            return self._finalized(req, page_dir)
        if path == "/api/workbook":
            return self._workbook(req, page_dir)
        if path == "/api/flow-notes":
            return self._flow_notes(req, page_dir)
        if path == "/api/flow-finalize":
            return self._flow_finalize(req, page_dir)
        if path == "/api/run-test":
            return self._run_test(req)
        if path == "/api/speed/cancel":
            w = h.speed_running(served)
            if w is None:
                return json_resp(200, {"cancelled": False})
            w.cancel.set()
            if not w.measured.wait(h.SPEED_CANCEL_WAIT):
                return json_resp(504, {"error": h.SPEED_STILL_EXITING})
            return json_resp(200, {"cancelled": w.state == "cancelled", "done": w.done, "total": w.total})
        if path == "/api/package":
            # Package for sending: this review, the server and its launchers zipped for someone
            # else to continue it; the body is the sender's marks (the page's marksNow, v2) or null.
            try:
                marks = read_json(req, b"null")
            except Exception:
                return json_resp(400, {"error": "That request could not be read."})
            return self._package(page_dir, marks)
        if path == "/api/notes/kept":
            try:
                body = read_json(req, None)
                steps = [(x["batch"], x["session"], int(x.get("index", 0))) for x in body["steps"]]
            except Exception:
                return json_resp(400, {"error": "That request could not be read."})
            if not all(targets.allowed(*x) for x in steps):
                return json_resp(403, {"error": "This page does not show that step."})
            try:
                return json_resp(200, {"at": kept.keep(steps)})
            except LookupError as exc:
                return json_resp(409, {"error": str(exc)})
            except OSError as exc:
                return json_resp(500, {"error": f"The read could not be kept: {exc}"})
        if path == "/api/links/verify":
            return self._verify_links(req)
        if path == "/api/links/check":
            return self._links_check(req)
        if path == "/api/runs/refresh":
            # List the account in force with the keys in force (this process's
            # resolved env: Settings over .env, never the shell); the snapshot is written only on success. The
            # answer is {ok, sentence} and the dialog data to redraw from; no request body is read or logged.
            om = h._open_mod()
            if om is None:
                return json_resp(501, {"ok": False, "sentence": h.OPEN_ABSENT, "error": h.OPEN_ABSENT})
            if not served.busy.acquire(blocking=False):
                why = self._busy_word(om.BUSY)
                return json_resp(409, {"ok": False, "busy": True, "sentence": why, "error": why})
            try:
                ok, sentence = om.refresh_list(served.out_dir, os.environ, h.KEY_FROM)
                if ok:
                    h.RUNS_STALE.clear()
                return json_resp(200, {"ok": ok, "sentence": h.api.redact(sentence),
                                       **h.runs_inventory(om, served, refresh_failed=not ok)})
            except Exception as exc:
                return json_resp(500, {"ok": False, "sentence": h.safe_error(exc), "error": h.safe_error(exc)})
            finally:
                served.busy.release()
        if path == "/api/cancel":
            # LOADING-DIALOG: stop the Open or fetch running now; answered once its busy lock is free
            return json_resp(200, {"cancelled": h.cancel_running(served)})
        if path == "/api/quit":
            return self._quit(req)
        if path == "/api/restart":
            return self._restart()
        if path == "/api/a11y-settings/apply":
            return self._a11y_settings(req, page_dir)
        if path == "/api/layout-threshold/apply":
            return self._layout_threshold(req)
        if path in ("/api/link-rules", "/api/link-rules/apply"):
            return self._link_rules(req, path.endswith("/apply"), page_dir)
        if path in ("/api/settings", "/api/settings/test"):
            try:
                body = read_json(req, b"{}")
            except Exception:
                return json_resp(400, {"error": "That request could not be read."})
            try:
                if path == "/api/settings/test":
                    typed = body.get("key") if isinstance(body, dict) else None
                    return json_resp(200, h.test_key(targets, typed if isinstance(typed, str) else None))
                if not served.busy.acquire(blocking=False):      # as Restart is: never under an Open or fetch
                    return json_resp(409, {"error": self._busy_word(h.SETTINGS_BUSY), "busy": True})
                try:
                    h.apply_settings(body)
                finally:
                    served.busy.release()
                return json_resp(200, h.settings_rows(targets))
            except ValueError as exc:
                return json_resp(400, {"error": h.safe_error(exc)})
            except Exception as exc:
                return json_resp(500, {"error": h.safe_error(exc)})
        if path != "/api/notes":
            return json_resp(404, {"error": "Not found."})
        try:
            body = read_json(req, None)
            b, s, i = body["batch"], body["session"], int(body.get("index", 0))
        except Exception:
            return json_resp(400, {"error": "That request could not be read."})
        author, known = None, ()
        if self.note_names:
            try:
                author = _note_author(body.get("by"))
            except ValueError as exc:
                return json_resp(400, {"error": str(exc)})
        if not targets.allowed(b, s, i):
            return json_resp(403, {"error": "This page does not show that step."})
        try:
            if author is not None:
                known = self.note_names()
            after = (h.write_change(b, s, i, body) if author is None
                     else h.write_change(b, s, i, body, author=author, known=known))
            kept.saw(b, s, i, after)
            return json_resp(200, {"notes": h.human_notes(after), "regions": h.staged_regions(after)})
        except (ValueError, h.NoteGone) as exc:
            return json_resp(409, {"error": str(exc)})
        except Exception as exc:
            return json_resp(502, {"error": h.safe_error(exc)})

    def _package(self, page_dir, marks, extra=None) -> Resp:
        h = _host_module
        try:
            import package_review
            got = package_review.package(page_dir, marks=marks)
        except ValueError as exc:
            return json_resp(400, {"error": str(exc)})
        except ImportError:
            return json_resp(501, {"error": "This copy of the review cannot make a package."})
        except OSError as exc:
            return json_resp(500, {"error": f"The package could not be written: {h.safe_error(exc)}"})
        return json_resp(200, {"path": got["path"], "bytes": got["bytes"], "sha256": got["sha256"], **(extra or {})})

    def _team_seal(self, req: Req, path: str, page_dir) -> Resp:
        """Finalize, the workbook or the package in a run of a team: the saver's
        name and the change the page has loaded first (400 without them), then the team store's state at that change
        (409 "Load Sam's 2 changes first." when the run has moved past it; a Finalize's copy and its locked workbook
        also 409 "Dana is finalizing this run." while another name's Finalize holds the run). A Finalize's file is kept
        only when the final.team block it carries is the server's own at that change, signed by the saver, and a kept
        copy gives the run's Finalize back; a package carries the store's marks, never the posted ones; a workbook is
        the view the page built from that change. Nothing here writes a history row."""
        import team_rows
        seal = self.seal
        name, seq, bad = seal.ask(req)
        locked = path == "/api/workbook" and dict(urllib.parse.parse_qsl(req.query_string)).get("locked") == "1"
        if bad is not None:
            if name is not None and (path == "/api/finalized" or locked):
                seal.release(name)                 # the holder's own bad request gives the Finalize back
            return bad
        state, bad = seal.check(name, seq, hold=path == "/api/finalized" or locked)
        if bad is not None:
            return bad
        if path == "/api/package":
            return self._package(page_dir, state["marks"], {"seq": state["seq"]})
        if path == "/api/workbook" and not locked:
            return self._workbook(req, page_dir)

        def refused(resp: Resp) -> Resp:           # The holder's own failure gives the Finalize back
            seal.release(name)
            return resp
        if path == "/api/workbook":                # the locked workbook ends the Finalize, kept or not
            try:
                view = read_json(req, b"null")
            except Exception:
                return refused(json_resp(400, {"error": UNREADABLE}))
            pages = _page_facts(page_dir)
            if not pages:                          # unread, or no page in it: page states cannot be checked (nor built)
                return refused(json_resp(409, {"error": TEAM_PAGES_UNREAD}))
            if team_rows.foreign_view(view, state["rows"], pages) is not None:
                return refused(json_resp(409, {"error": TEAM_NOT_TEAMS}))
            try:
                return self._workbook(req, page_dir)
            finally:                               # kept, refused or raised: the Finalize is given back
                seal.release(name)
        if req.body is None:
            return refused(json_resp(400, {"error": UNREADABLE}))
        data = _data_block(req.body)
        final = data.get("final") if data is not None else None
        stale = json_resp(409, {"error": TEAM_NOT_THIS_STATE.format(seq=state["seq"]), "seq": state["seq"]})
        if not isinstance(final, dict):
            return refused(stale)
        if team_rows.foreign_marks(final.get("marks"), state["rows"]) is not None \
                or _foreign_left_out(final.get("pagesOut"), state["rows"]):
            return refused(json_resp(409, {"error": TEAM_NOT_TEAMS}))
        # The stamp names the people whose marks the file holds, as a prep over those marks answers it
        if not seal.same_team(final.get("team"), state, name, final["marks"]):
            return refused(stale)
        if "by" in final and team_rows._canon(final["by"]) != team_rows._canon(name):
            return refused(stale)                  # the single-user stamp's signer, when the page writes one
        q = [(k, v) for k, v in urllib.parse.parse_qsl(req.query_string) if k != "signer"] + [("signer", name)]
        resp = self._finalized(dataclasses.replace(req, query_string=urllib.parse.urlencode(q)), page_dir)
        if resp.status != 200:
            return refused(resp)
        # kept: the Finalize stays held for its locked workbook, which gives it back (or finalize-release, or the lease)
        return json_resp(200, {**json.loads(resp.body), "seq": state["seq"]})

    def _team_action(self, req: Req, what: str, page_dir) -> Resp:
        """A run-wide action in a run of a team: the starter's name first (400 without
        one), then the run's rebuild lock without waiting (409 naming who holds it), then the action exactly as Plan 1
        runs it, and, when a rebuild or a Run Test start succeeded, its news row. The lock is given back when the
        action ends; a speed measure holds it only while its worker is set up, as it holds busy."""
        h, served, act = _host_module, self.served, self.actions
        name, bad = act.who(req)
        if bad is not None:
            return bad
        if what == "speed":
            w = h.speed_running(served)
            if w is not None and getattr(w, "by", None):
                return json_resp(409, {"error": act.running(w.by, what), "busy": True})
        refused = act.take(name, what)
        if refused is not None:
            return refused
        if what == "fetch":
            return self._team_fetch(req, name)              # gives the lock back when its stream ends
        if what == "verify-links":
            return self._team_verify(req, name)             # so does Verify links
        try:
            if what == "check-links":
                resp = self._links_check(req)
            elif what == "link-rules":
                resp = self._link_rules(req, True, page_dir)
            elif what == "wcag":
                resp = self._a11y_settings(req, page_dir)
            elif what == "run-test":
                resp = self._run_test(req)
            else:
                resp = self._speed_measure(req)
            if what == "speed":
                if resp.status == 202 and served.speed is not None:
                    served.speed.by = name                  # a second measure is refused by this name
            elif resp.status == 200:
                extra = {}
                if what == "run-test":
                    try:
                        extra["run_id"] = json.loads(resp.body).get("run_id")
                    except (ValueError, AttributeError):
                        pass
                _news(act, name, what, **extra)
            return resp
        finally:
            act.give()

    def _team_fetch(self, rq: Req, name: str) -> Resp:
        """POST /r/<run>/api/fetch?by=<name> {target} in a team: the fetched run file is a NEW run, so its page
        is built through the registry (never swapped into the run it was asked from), and the stream ends with that
        run's own address. The asking run's lock, taken by _team_action, is held until the stream ends; on success the
        asking run's history gets "fetched run <key>"."""
        h, served, act, runs = _host_module, self.served, self.actions, self.inner_runs
        import team_runs
        handed, job = False, None
        try:
            om = h._open_mod()
            if om is None:
                return json_resp(501, {"error": h.OPEN_ABSENT})
            try:
                target = read_json(rq, None)["target"]
            except Exception:
                return json_resp(400, {"error": UNREADABLE})
            try:
                run_id = om.run_id_of(target)
            except (ValueError, TypeError) as exc:
                return json_resp(400, {"error": h.api.redact(str(exc))})
            env = om.child_env(h.ENV_PATH)
            why = om.fetch_precondition(env)
            if why:
                return json_resp(409, {"error": why})
            job = om.Job()
            served.job = job                                # Cancel (/api/cancel) stops it, as it stops Plan 1's

            def work(emit):
                try:
                    job._emit = emit
                    fname = om.new_bundle_name(runs.out_dir, run_id[:8])
                    ok, status, sentence, block = om.fetch(runs.out_dir, run_id, fname, env, job.say, job=job)
                    if job.cancelled or (not ok and sentence == om.CANCELLED):
                        return {"ok": False, "cancelled": True, "error": om.CANCELLED}
                    if block is not None:
                        return {"ok": False, "incomplete": om.fetch_run.completeness_words(block), "bundle": fname,
                                "error": sentence}
                    if not ok:
                        return {"ok": False, "status": status, "error": sentence}
                    key = om.bundle_key(fname)
                    try:
                        runs.ensure(key, None, job=job)
                    except team_runs.Refused as exc:
                        if exc.body.get("cancelled"):
                            return {"ok": False, "cancelled": True, "bundle": fname, "error": om.CANCELLED}
                        return {"ok": False, "status": None, "bundle": fname,
                                "error": h.api.redact(str(exc.body.get("error") or om.BUILT_NOT_SERVED))}
                    _news(act, name, "fetch", run=key)
                    return {"ok": True, "url": f"{RUN_PREFIX}{key}/", "bundle": fname}
                finally:
                    if served.job is job:
                        served.job = None
                    job.done.set()
                    act.give()
            resp = ndjson(work)
            handed = True
            return resp
        finally:
            if not handed:
                if job is not None:
                    if served.job is job:
                        served.job = None
                    job.done.set()
                act.give()

    def _team_verify(self, rq: Req, name: str) -> Resp:
        """POST /r/<run>/api/links/verify?by=<name> {ids} in a team: Plan 1's Verify links, with the run's lock (taken by
        _team_action) handed to the end of its stream, and "verified links" news only when its last line is ok."""
        act, handed = self.actions, False

        def done(final):
            try:
                if isinstance(final, dict) and final.get("ok") is True:
                    _news(act, name, "verify-links")
            finally:
                act.give()
        try:
            resp = self._verify_links(rq, on_done=done)
            handed = resp.stream is not None                # a stream calls done when its work ends; a refusal never
            return resp
        finally:
            if not handed:
                act.give()

    def _busy_word(self, word):
        """`word`, or VERIFYING while POST /api/links/verify holds busy (its own busy word, as CHECKING is Check links
        again's)."""
        return _host_module.VERIFYING if getattr(self.served, "verifying", False) else word

    def _verify_links(self, rq: Req, on_done=None) -> Resp:
        """POST /api/links/verify {ids}: re-probe only the link issues named, by the targets the
        SERVED page's DATA.issues gives them (a body URL is never read), answer the new readings at once as the first
        NDJSON line, rebuild the run offline with no probe against a staged copy of the store, and keep that copy only
        once the rebuilt page is served; the last line is {ok, sentence, select} or {ok: false, error}. Every refusal
        (unreadable body, busy, not from a run, unknown id 403, not verifiable 400) is plain JSON, before any probe.
        `on_done(last line or None)`, when given, is called once as a stream's work ends (a team's lock and news)."""
        h, served = _host_module, self.served
        import link_lane
        import link_probe
        import link_seen
        import link_verify as lv
        om = h._open_mod()
        if om is None:
            return json_resp(501, {"ok": False, "error": h.OPEN_ABSENT})
        try:
            ids = lv.ids_of(read_json(rq, None))
        except Exception:
            return json_resp(400, {"ok": False, "error": UNREADABLE})
        if not served.busy.acquire(blocking=False):
            return json_resp(409, {"ok": False, "error": self._busy_word(h.CHECKING if served.checking else om.BUSY)})
        served.verifying = True
        job, held, handed = None, None, False

        def end():
            if held is not None:
                held.release()
            served.job = None
            served.verifying = False
            served.busy.release()
            if job is not None:
                job.done.set()

        def said(text):
            return lv.no_paths(h.api.redact(str(text)))
        try:
            # the run is read only once busy is held: an Open finishing before then has swapped in its own run
            page_dir, _, _, name = served.now()
            if name is None:
                return json_resp(409, {"ok": False, "error": h.NOT_FROM_A_RUN})
            try:
                before = h._page_data(page_dir)
            except OSError as exc:
                return json_resp(500, {"ok": False, "error": said(lv.plain_error(exc))})
            run_id = (before.get("run") or {}).get("id")
            if not run_id:
                return json_resp(409, {"ok": False, "error": h.NOT_FROM_A_RUN})
            try:
                issues, urls = lv.targets(before, ids)
            except lv.Refused as exc:
                return json_resp(exc.code, {"ok": False, "error": str(exc)})
            # final review #6 (a): the rebuild reads the link rules saved now; when they differ from the page's, it would
            # apply them unannounced (and the drop guard would refuse it after the probe), so refuse first, naming why
            if _saved_rules_moved(h, page_dir, before):
                return json_resp(409, {"ok": False, "error": lv.RULES_CHANGED})
            code, prepared = om.prepare(served.out_dir, name, *(h._served_hosts(om, page_dir) or ()),
                                        allow_incomplete=True)
            if code is not None:
                return json_resp(code, {"ok": False, **{k: (said(v) if isinstance(v, str) else v)
                                                        for k, v in prepared.items()}})
            target = prepared[3]
            # the page's build lock, held across build, swap and promotion, so a build of this page in
            # another process (the menu) is refused as an Open is -- before anything is probed
            try:
                held = om.build_lock(target)
            except h.integrity.Locked as exc:
                return json_resp(409, {"ok": False, "error": om._locked_sentence(exc.holder, om.BUILD_LOCKED,
                                                                                  om.BUILD_LOCKED_NO_TIME)})
            job = om.Job()
            served.job = job
            store = link_seen.store_dir(h.link_store_root(), run_id)
            defaults = {**link_lane.DEFAULTS, **((before.get("linkRules") or {}).get("defaults") or {})}
            n = len(ids)

            def verify(emit):
                tmp, staging = None, lv.staging_dir(target)
                try:
                    results = link_probe.check(urls, serve_port=rq.port)
                    emit({"answers": lv.answers(before, issues, results, defaults)})
                    tmp = lv.stage(store, results, page_dir)       # the record the reader saw, over the store's
                    shutil.rmtree(staging, ignore_errors=True)
                    job._emit = emit                 # the rebuild's progress lines, between the answers and the result
                    code, body = om.build((prepared[0], prepared[1], prepared[2], staging), env_path=h.ENV_PATH,
                                          job=job, extra=(om.NO_PROBE, om.OFFLINE, "--link-store", tmp))
                    job._emit = None
                    if code != 200:
                        return {"ok": False, **({"cancelled": True} if body.get("cancelled") else {}),
                                "error": said(body.get("error"))}
                    built = body["page_dir"]
                    if lv.clean_missing(built) > 0:
                        return {"ok": False, "error": lv.CLEAN_MISSING}
                    gone = lv.dropped(before, h._page_data(built))       # never an issue lost without a state
                    if gone:
                        return {"ok": False, "error": lv.DROPPED.format(n=len(gone), s="" if len(gone) == 1 else "s",
                                                                        refs=", ".join(gone))}
                    # the check goes in first (its old copy kept), then the served swap promotes the
                    # record; a swap that fails puts the check back, so the two agree after any one failure
                    lv.promote_store(tmp, store)
                    try:
                        code, body = lv.swap_page(built, target, lambda: self.serve_built(om, name, target, rq.port))
                    except Exception as exc:
                        code, body = 500, {"error": f"{om.BUILT_NOT_SERVED} {lv.plain_error(exc)}"}
                    if code != 200:
                        try:
                            lv.restore_store(tmp, store)
                        except Exception as exc:
                            return {"ok": False, "error": said(lv.NOT_PUT_BACK.format(why=lv.plain_error(exc)))}
                        return {"ok": False, "error": said(body.get("error"))}
                    # applied: page, record and check are in place; nothing after this may read as a failure
                    try:
                        sentence = lv.result_line(before, h._page_data(target), ids)
                    except Exception:
                        sentence = lv.APPLIED.format(n=n, s="" if n == 1 else "s")
                    return {"ok": True, "sentence": sentence, "select": ids[0]}
                except Exception as exc:
                    return {"ok": False, "error": said(lv.plain_error(exc))}
                finally:
                    if tmp is not None:
                        shutil.rmtree(tmp, ignore_errors=True)
                    shutil.rmtree(staging, ignore_errors=True)
                    end()

            def work(emit):
                final = None
                try:
                    final = verify(emit)
                    return final
                finally:
                    if on_done is not None:
                        on_done(final)
            resp = ndjson(work)
            handed = True
            return resp
        finally:
            if not handed:
                end()

    def _run_test(self, req: Req) -> Resp:
        h, served = _host_module, self.served
        try:
            body = read_json(req, b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except Exception:
            return json_resp(400, {"error": "That request could not be read."})
        if not served.busy.acquire(blocking=False):
            return json_resp(409, {"error": self._busy_word("Another action is running. Try again when it finishes."),
                                   "busy": True})
        try:
            code, o = h.run_test_open(served)
            if code != 200:
                return json_resp(code, o)
            return json_resp(*h.run_test_start(o["bundle"], body.get("exec_id") or "", body.get("values") or {},
                                               o["prod"], o["mig"]))
        finally:
            served.busy.release()

    def _links_check(self, req: Req) -> Resp:
        h, served = _host_module, self.served
        # Check links again rebuilds the served
        # run with --check-links-again, into a temp dir swapped in only on success (a Job), so a failed build
        # leaves the served page standing
        om = h._open_mod()
        if om is None:
            return json_resp(501, {"ok": False, "error": h.OPEN_ABSENT})
        if not served.busy.acquire(blocking=False):
            return json_resp(409, {"ok": False, "error": self._busy_word(h.CHECKING if served.checking else om.BUSY)})
        served.checking = True
        # the run is read only once busy is held: an Open finishing before then has swapped in its own run
        page_dir, _, _, name = served.now()
        if name is None:
            served.checking = False
            served.busy.release()
            return json_resp(409, {"ok": False, "error": h.NOT_FROM_A_RUN})
        job = om.Job()
        served.job = job
        try:
            # final review #6 (b): the build applies the link rules saved now; when they differ from the page's,
            # the answer says so
            rules_moved = _saved_rules_moved(h, page_dir)
            was = h.page_threshold(page_dir)    # Check links again says when it changed the threshold
            try:
                shown = h._page_data(page_dir) if rules_moved else None
            except OSError:
                shown = None
            code, prepared = om.prepare(served.out_dir, name, *(h._served_hosts(om, page_dir) or ()),
                                        allow_incomplete=True)   # The page is served; the reader chose it at Open
            if code is None:
                code, body = om.build(prepared, env_path=h.ENV_PATH, job=job, extra=("--check-links-again",))
                if code == 200:
                    page_dir = body["page_dir"]
                    code, body = self.serve_built(om, name, page_dir, req.port)
                    if code == 200:
                        try:
                            body = {"checked_from": h._checked_from(page_dir)}
                            if rules_moved:
                                import link_verify
                                body["rules"] = link_verify.rules_applied_line(shown, h._page_data(page_dir))
                            said = h.rebuilt_words("", was, h.page_threshold(page_dir))
                            if said:
                                body["sentence"] = said
                        except OSError as exc:
                            code, body = 500, {"error": f"{om.BUILT_NOT_SERVED} {h.safe_error(exc)}"}
            else:
                body = prepared
            body = {k: (h.api.redact(v) if isinstance(v, str) else v) for k, v in body.items()}
            return json_resp(code, {"ok": code == 200, **body})
        finally:
            served.job = None
            served.checking = False
            served.busy.release()
            job.done.set()

    def serve_built(self, om, name, page_dir, port):
        """(200, {"url", "bundle"}) once the built page is served and the menu's record rewritten, else (500, ...)."""
        h, served = _host_module, self.served
        try:
            served.swap(page_dir, name)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return 500, {"error": f"{om.BUILT_NOT_SERVED} {h.safe_error(exc)}"}
        if self.records:
            try:
                om.write_record(served.out_dir, name, page_dir, port)
            except OSError:
                pass                           # the page is served either way; the menu's record is best effort
        return 200, {"url": "/", "bundle": name}

    def _quit(self, req: Req) -> Resp:
        """FILE-QUIT: refused while an Open or fetch runs unless the reader chose to cancel it; then the record is
        forgotten and the answer goes, and the server shuts down once it is sent (`after`)."""
        h, served = _host_module, self.served
        try:
            body = read_json(req, b"{}")
        except Exception:
            return json_resp(400, {"error": UNREADABLE})
        if self.inner_runs is not None and self.inner_runs.building():
            return json_resp(409, {"error": h.QUIT_BUSY, "busy": True})     # A run's page is being built
        if served.busy.locked():
            if not (isinstance(body, dict) and body.get("cancel") is True):
                return json_resp(409, {"error": self._busy_word(h.QUIT_BUSY), "busy": True})
            h.cancel_running(served)
            if served.busy.locked():
                return json_resp(409, {"error": self._busy_word(h.QUIT_BUSY), "busy": True})
        w = h.speed_running(served)
        if w is not None:                      # The Lighthouse group is killed, not orphaned
            w.cancel.set()
            w.measured.wait(h.SPEED_CANCEL_WAIT)
        if self.inner_runs is not None:        # a team: every run's worker, since Quit stops them all
            others = [x for x in (h.speed_running(s) for s in self.inner_runs.served_all() if s is not served) if x]
            for x in others:
                x.cancel.set()
            for x in others:
                x.measured.wait(h.SPEED_CANCEL_WAIT)
        h.forget_records(served.out_dir)
        resp = json_resp(200, {"stopped": True})
        resp.after = self.stop
        return resp

    def _restart(self) -> Resp:
        """FILE-RESTART: the page asks for a fresh process so .env is read again (changed API keys). Refused while
        an Open or fetch runs; else answer, shut down, and main re-execs the same command. The busy lock is held for
        good once accepted: no Open can start after."""
        h, served = _host_module, self.served
        if self.inner_runs is not None and self.inner_runs.building():
            return json_resp(409, {"error": h.RESTART_BUSY, "busy": True})   # A run's page is being built
        if self.inner_runs is not None:        # a team: another run's speed worker refuses it as this run's does
            for s in self.inner_runs.served_all():
                w = h.speed_running(s) if s is not served else None
                if w is not None:
                    return json_resp(409, {"error": w.refusal(), "busy": True})
        if not served.busy.acquire(blocking=False):
            return json_resp(409, {"error": self._busy_word(h.RESTART_BUSY), "busy": True})
        w = h.speed_running(served)
        if w is not None:
            served.busy.release()
            return json_resp(409, {"error": w.refusal(), "busy": True})
        resp = json_resp(200, {"restarting": True})   # no key, no value: the answer says only that it will

        def after():
            h.RESTART.set()                    # Set with the stop, so main re-execs only a server that stopped
            self.stop()
        resp.after = after
        return resp

    def _end_job(self, job) -> None:
        """An Open's or fetch's end, exactly once, on whichever thread ran it: busy is a threading.Lock, which any
        thread may release."""
        served = self.served
        served.job = None
        served.busy.release()
        job.done.set()

    def _take_busy(self, om):
        """None once busy is held for an Open or fetch, else its refusal (busy, or the speed worker running)."""
        h, served = _host_module, self.served
        if not served.busy.acquire(blocking=False):
            return json_resp(409, {"error": self._busy_word(om.BUSY)})
        w = h.speed_running(served)
        if w is not None:
            served.busy.release()
            return json_resp(409, {"error": w.refusal(), "busy": True})
        return None

    def _open(self, rq: Req) -> Resp:
        """POST /api/open {bundle, production, migrated, allow_incomplete}: build one listed run file's page and serve
        it. Asked for NDJSON, the build's progress objects stream, then
        {ok, ...}; a refusal before the build starts stays a plain JSON status either way."""
        h, served = _host_module, self.served
        om = h._open_mod()
        if om is None:
            return json_resp(501, {"error": h.OPEN_ABSENT})
        try:
            req = read_json(rq, None)
            name = req["bundle"]
        except Exception:
            return json_resp(400, {"error": UNREADABLE})
        refused = self._take_busy(om)
        if refused is not None:
            return refused
        job = om.Job()
        served.job = job
        handed = False                      # once the stream's worker owns the job, it ends it, not this thread
        try:
            code, prepared = om.prepare(served.out_dir, name, req.get("production"), req.get("migrated"),
                                       allow_incomplete=req.get("allow_incomplete") is True)
            if code is not None:
                return json_resp(code, {k: (h.api.redact(v) if isinstance(v, str) else v) for k, v in prepared.items()})

            def build():
                was = h.page_threshold(prepared[3])     # An Open that changes the threshold says so
                code, body = om.build(prepared, env_path=h.ENV_PATH, job=job)
                if code == 200:
                    built = body["page_dir"]
                    code, body = self.serve_built(om, name, built, rq.port)
                    said = h.layout_threshold_changed(was, h.page_threshold(built)) if code == 200 else ""
                    if said:
                        body = {**body, "sentence": said}
                return code, {k: (h.api.redact(v) if isinstance(v, str) else v) for k, v in body.items()}

            if "application/x-ndjson" not in (rq.headers.get("Accept") or ""):
                return json_resp(*build())

            def work(emit):
                try:
                    job._emit = emit
                    code, body = build()
                    return {"ok": code == 200, **body}
                finally:
                    self._end_job(job)
            resp = ndjson(work)
            handed = True
            return resp
        finally:
            if not handed:
                self._end_job(job)

    def _fetch(self, rq: Req) -> Resp:
        """POST /api/fetch {target}: File › Open's fetch: a result URL or run id -> a NEW run
        file (never over one), its progress lines streamed as NDJSON, then opened exactly as /api/open opens a listed
        file. Refusals before the fetch starts are plain JSON."""
        h, served = _host_module, self.served
        om = h._open_mod()
        if om is None:
            return json_resp(501, {"error": h.OPEN_ABSENT})
        try:
            target = read_json(rq, None)["target"]
        except Exception:
            return json_resp(400, {"error": UNREADABLE})
        try:
            run_id = om.run_id_of(target)
        except (ValueError, TypeError) as exc:
            return json_resp(400, {"error": h.api.redact(str(exc))})
        env = om.child_env(h.ENV_PATH)          # fetch_run reads no .env: the child gets .env's key here
        why = om.fetch_precondition(env)
        if why:
            return json_resp(409, {"error": why})
        refused = self._take_busy(om)
        if refused is not None:
            return refused
        job = om.Job()
        served.job = job

        def work(emit):
            try:
                job._emit = emit
                name = om.new_bundle_name(served.out_dir, run_id[:8])
                ok, status, sentence, block = om.fetch(served.out_dir, run_id, name, env, job.say, job=job)
                if job.cancelled or (not ok and sentence == om.CANCELLED):
                    return {"ok": False, "cancelled": True, "error": om.CANCELLED}
                if block is not None:
                    return {"ok": False, "incomplete": om.fetch_run.completeness_words(block), "bundle": name,
                            "error": sentence}
                if not ok:
                    return {"ok": False, "status": status, "error": sentence}
                code, body = om.open_bundle(served.out_dir, name, env_path=h.ENV_PATH, job=job)
                if code == 200:
                    code, body = self.serve_built(om, name, body["page_dir"], rq.port)
                if body.get("cancelled"):
                    return {"ok": False, "cancelled": True, "bundle": name, "error": om.CANCELLED}
                if code != 200:
                    return {"ok": False, "status": None, "bundle": name, "error": h.api.redact(body["error"])}
                return {"ok": True, **body}       # a reader who left gets nothing; the run file and the page stand
            finally:
                self._end_job(job)
        try:
            return ndjson(work)
        except BaseException:                    # the worker never started: nothing else will end the job
            self._end_job(job)
            raise

    def _finalized(self, rq: Req, page_dir) -> Resp:
        """POST /api/finalized?name&signer&sha256: Finalize keeps a copy of the file it just saved beside
        the tool, so the menu can offer the sealed record later; kept only when the bytes match the fingerprint the
        page computed. One kept copy per RUN: review-<p>--<suffix> keeps under <p> (FINALIZE-OVERWRITES)."""
        h = _host_module
        q = dict(urllib.parse.parse_qsl(rq.query_string))
        if rq.body is None:
            return json_resp(400, {"error": UNREADABLE})
        out_dir, prefix = os.path.dirname(page_dir), os.path.basename(page_dir)
        prefix = prefix[len("review-"):] if prefix.startswith("review-") else prefix
        prefix = prefix.split("--")[0]
        try:
            s = h.sealed.record(out_dir, prefix, q.get("name", ""), rq.body,
                                signer=q.get("signer", ""), sha256=q.get("sha256", ""))
        except h.sealed.BadName as exc:
            return json_resp(400, {"error": str(exc)})
        except ValueError as exc:
            return json_resp(409, {"error": str(exc)})
        except OSError as exc:
            return json_resp(500, {"error": f"The copy could not be kept: {exc}"})
        return json_resp(200, {"path": s.path, "name": s.name, "sha256": s.sha256})

    @staticmethod
    def _flow_where(page_dir):
        """(out_dir, run prefix) of the served flow page review-<prefix>, where the local notes are kept."""
        prefix = os.path.basename(page_dir)
        prefix = (prefix[len("review-"):] if prefix.startswith("review-") else prefix).split("--")[0]
        return os.path.dirname(page_dir), prefix

    @staticmethod
    def _flow_key(page_dir):
        """The served flow page's fetch: review-<prefix>[--<stamp>] without "review-"."""
        key = os.path.basename(page_dir)
        return key[len("review-"):] if key.startswith("review-") else key

    def _flow_notes(self, rq: Req, page_dir) -> Resp:
        """POST /api/flow-notes {step, op, note}: a local note, kept with the record. Only a `local` step of the
        served page's flow.json takes one (any other step, or no usable step, is 403)."""
        h = _host_module
        import flow_notes
        try:
            body = read_json(rq, None)
            step, op, note = body["step"], body["op"], body["note"]
        except Exception:
            return json_resp(400, {"error": UNREADABLE})
        try:
            with open(os.path.join(page_dir, "flow.json"), encoding="utf-8") as fh:
                local = {st["id"] for st in json.load(fh)["steps"] if st.get("target_kind") == "local"}
        except (OSError, ValueError, KeyError, TypeError):
            return json_resp(409, {"error": "This page's step list could not be read, so no note is kept. "
                                            "Reopen the run to rebuild the page."})
        if not isinstance(step, str) or not step or step not in local:
            return json_resp(403, {"error": "This page does not show that step."})
        try:
            return json_resp(200, {"notes": flow_notes.change(*self._flow_where(page_dir), step, op, note)})
        except ValueError as exc:
            return json_resp(400, {"error": h.safe_error(exc)})
        except OSError as exc:
            return json_resp(500, {"error": h.safe_error(exc)})

    def _flow_finalized(self, page_dir) -> Resp:
        """GET /api/flow-finalized: this page's run's sealed flow file, as a download. It takes no
        parameter, so nothing steers it to another file; 404 until Finalize has kept one. The run keeps one copy,
        whichever fetch's page finalized last, so it is served only to the page of the fetch it was built from
        a page never downloads a copy made from another fetch."""
        h = _host_module
        out_dir, prefix = self._flow_where(page_dir)
        name = h.sealed.name_for(prefix, "flow")
        path = os.path.join(h.sealed.dir_for(out_dir, prefix), name)
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            return json_resp(404, {"error": "No locked copy has been kept for this run yet; use Finalize."})
        try:
            with open(path + ".json", encoding="utf-8") as fh:
                source = json.load(fh).get("source")
        except (OSError, ValueError, AttributeError):
            source = None
        if not source:
            return json_resp(409, {"error": "The locked copy kept for this run does not record which fetch it was "
                                            "made from, so it is not served here; use Finalize to keep one from "
                                            "this page."})
        if source != self._flow_key(page_dir):
            return json_resp(409, {"error": "The locked copy kept for this run was made from another fetch of it, "
                                            "not the one this page shows; use Finalize to keep one from this page."})
        return Resp(200, [("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(data))),
                          ("Content-Disposition", f'attachment; filename="{name}"')], data)

    def _flow_finalize(self, rq: Req, page_dir) -> Resp:
        """POST /api/flow-finalize[?signer=]: the locked copy of the flow page. The model is
        derived afresh from the run's bundle, never from the page's flow.json; every placed (batch, session) of it
        is read from Applitools, one that cannot be read is named in the copy and does not stop the others."""
        import tempfile
        import flow_notes
        import flow_page
        h = _host_module
        import execution_report
        import results_list
        out_dir, prefix = self._flow_where(page_dir)
        key = page_key = self._flow_key(page_dir)
        name = next((n for n in results_list.bundle_names(out_dir) if results_list.bundle_key(n) == key), None)
        if name is None:
            return json_resp(409, {"error": f"No run file for this page ({key}) was found beside it; reopen the run."})
        bundle = os.path.join(out_dir, name)
        try:
            with open(bundle, encoding="utf-8") as fh:
                is_flow = execution_report.is_custom_flow(json.load(fh))
        except Exception as exc:
            return json_resp(500, {"error": f"The run file could not be read: {h.safe_error(exc)}"})
        if not is_flow:
            return json_resp(409, {"error": "This run is not a custom flow, so it has no flow record."})
        tmp = tempfile.mkdtemp(prefix=".flow-final-", dir=out_dir)
        try:
            try:
                flow_page.build_flow_page(bundle, tmp)       # the one derivation the served page used, run afresh
                with open(os.path.join(tmp, "flow.json"), encoding="utf-8") as fh:
                    model = json.load(fh)
                local = flow_notes.load(out_dir, prefix)
            except Exception as exc:
                return json_resp(500, {"error": f"The locked copy could not be built: {h.safe_error(exc)}"})
            notes, read_errors = {}, {}
            for st in model["steps"]:
                for env in st["envs"]:
                    if not env.get("session"):
                        continue
                    key = (env.get("batch"), env["session"])
                    if key in notes or key in read_errors:
                        continue
                    try:
                        notes[key] = h.human_notes(h.read_step(key[0], key[1], 0))
                    except Exception as exc:
                        read_errors[key] = flow_page.plain_error(h.safe_error(exc))
            try:
                data = flow_page.finalized_html(model, notes, local, read_errors, os.path.join(tmp, "img"))
                s = h.sealed.record(out_dir, prefix, h.sealed.name_for(prefix, "flow"), data,
                                    dict(urllib.parse.parse_qsl(rq.query_string)).get("signer", ""),
                                    hashlib.sha256(data).hexdigest(), kind="flow", source=page_key)
            except Exception as exc:
                return json_resp(500, {"error": f"The copy could not be built or kept: {h.safe_error(exc)}"})
            return json_resp(200, {"path": s.path, "name": s.name, "sha256": s.sha256})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _workbook(self, rq: Req, page_dir) -> Resp:
        """POST /api/workbook[?locked=1]: the Excel review workbook of the view the page
        POSTs; ?locked=1 (Save locked copy) also keeps it beside the sealed record, one copy per run, written over as
        /api/finalized's is."""
        h = _host_module
        locked = dict(urllib.parse.parse_qsl(rq.query_string)).get("locked") == "1"
        try:
            view = read_json(rq, b"null")
        except Exception:
            return json_resp(400, {"error": UNREADABLE})
        try:
            import review_workbook
        except ImportError:
            return json_resp(503, {"error": h.WORKBOOK_ABSENT})
        if locked and isinstance(view, dict):
            view = {**view, "locked": True}
        try:
            body = review_workbook.build(page_dir, view)
        except review_workbook.ViewError as exc:
            return json_resp(400, {"error": str(exc)})
        except Exception as exc:                   # a build's own files unreadable: say which file, never its path
            return json_resp(500, {"error": f"The workbook could not be written: {_no_path(exc)}"})
        prefix = os.path.basename(page_dir)
        prefix = (prefix[len("review-"):] if prefix.startswith("review-") else prefix).split("--")[0]
        name = review_workbook.filename(prefix, locked)
        if locked:
            d = h.sealed.dir_for(os.path.dirname(page_dir), prefix)
            try:
                os.makedirs(d, exist_ok=True)
                tmp = os.path.join(d, f".{name}.tmp")
                with open(tmp, "wb") as fh:
                    fh.write(body)
                os.replace(tmp, os.path.join(d, name))
            except OSError as exc:
                return json_resp(500, {"error": f"The workbook's copy could not be kept: {_no_path(exc)}"})
        return Resp(200, [("Content-Type", review_workbook.MIME),
                          ("Content-Disposition", f'attachment; filename="{name}"'),
                          ("Content-Length", str(len(body)))], body)

    def _link_rules(self, rq: Req, apply, page_dir):
        """POST /api/link-rules (validate and save the served pair's rules) and POST /api/link-rules/apply (the same
        save when the body carries rules or defaults, then rebuild the served run from the bundle on disk with no
        Applitools fetch of the run and no link probe: link-checks.json and its time are kept)."""
        h, served = _host_module, self.served
        if h.link_rules is None:
            return json_resp(501, {"error": h.LINK_RULES_ABSENT})
        try:
            req = read_json(rq, b"{}")
        except Exception:
            return json_resp(400, {"error": h.LINK_RULES_UNREADABLE})
        try:
            if not apply or (isinstance(req, dict) and ("rules" in req or "defaults" in req)):
                st = h.save_link_rules(page_dir, req)
                if not apply:
                    return json_resp(200, st)
        except (ValueError, h.link_rules.RuleError) as exc:      # RuleError is a ValueError: its sentence, redacted
            return json_resp(400, {"error": h.safe_error(exc)})
        except Exception as exc:
            return json_resp(500, {"error": h.safe_error(exc)})
        om = h._open_mod()
        if om is None:
            return json_resp(501, {"ok": False, "error": h.OPEN_ABSENT})
        if not served.busy.acquire(blocking=False):
            return json_resp(409, {"ok": False, "error": self._busy_word(om.BUSY)})
        page_dir, _, _, name = served.now()
        if name is None:
            served.busy.release()
            return json_resp(409, {"ok": False, "error": h.NOT_FROM_A_RUN})
        job = om.Job()
        served.job = job
        try:
            was = h.page_threshold(page_dir)            # The rebuild says when it changed the threshold
            code, prepared = om.prepare(served.out_dir, name, *(h._served_hosts(om, page_dir) or ()),
                                       allow_incomplete=True)
            if code is None:
                code, body = om.build(prepared, env_path=h.ENV_PATH, job=job, extra=(om.NO_PROBE, om.OFFLINE))
                if code == 200:
                    page_dir = body["page_dir"]
                    code, body = self.serve_built(om, name, page_dir, rq.port)
                    if code == 200:
                        try:
                            body = {"checked_from": h._checked_from(page_dir),
                                    "sentence": h.rebuilt_words(h._apply_sentence(page_dir), was,
                                                                h.page_threshold(page_dir))}
                        except OSError as exc:
                            code, body = 500, {"error": f"{om.BUILT_NOT_SERVED} {h.safe_error(exc)}"}
            else:
                body = prepared
            body = {k: (h.api.redact(v) if isinstance(v, str) else v) for k, v in body.items()}
            return json_resp(code, {"ok": code == 200, **body})
        finally:
            served.job = None
            served.busy.release()
            job.done.set()

    def _a11y_settings(self, rq: Req, page_dir):
        """POST /api/a11y-settings/apply {standard, bp} : save the served pair's WCAG setting,
        then rebuild the served run from the bundle on disk as link rules' Apply does -- no Applitools fetch, no
        link probe, no Lighthouse run. Every error body is {"ok": false, "error", "saved"}: saved is set the
        moment save_entry returns; after it, every error reads "Your WCAG setting was saved; the page could
        not be rebuilt: <reason>". A 200 only when the rebuilt page's own DATA.a11y.wcag.setting is the one
        saved; its sentence is the setting's own effect; note says an unreadable
        store was kept aside (save_entry), else None."""
        h, served = _host_module, self.served
        def fail(code, msg, saved):
            return json_resp(code, {"ok": False, "error": h.api.redact(str(msg)), "saved": saved})
        try:
            req = read_json(rq, b"{}")
        except Exception:
            return fail(400, h.A11Y_SETTINGS_UNREADABLE, False)
        if h.a11y_settings is None:
            return fail(501, h.A11Y_SETTINGS_ABSENT, False)
        om = h._open_mod()
        if om is None:
            return fail(501, h.A11Y_SETTINGS_NO_BUILD, False)
        if not served.busy.acquire(blocking=False):
            return fail(409, self._busy_word(h.A11Y_SETTINGS_BUSY), False)
        job, saved = None, False
        try:
            page_dir, _, _, name = served.now()
            if name is None:
                return fail(409, h.A11Y_SETTINGS_NOT_FROM_A_RUN, False)
            pair = h._link_rules_pair(page_dir)       # the page served now, read under busy (an Open swaps it)
            if pair is None:
                return fail(409, h.A11Y_SETTINGS_NO_PAIR, False)
            try:                                    # the setting the reader sees now: the page's own, else stored
                old = ((h._page_data(page_dir).get("a11y") or {}).get("wcag") or {}).get("setting")
            except OSError:
                old = None
            if not isinstance(old, dict):
                old = h.a11y_settings.entry_with_error(h._env_dir(), *pair)[0]
            was = h.page_threshold(page_dir)            # The rebuild says when it changed the threshold
            try:
                note = h.a11y_settings.save_entry(h._env_dir(), *pair, req)
            except h.a11y_settings.SaveFailed as exc:
                return fail(500, h.A11Y_SETTINGS_NOT_SAVED + h.safe_error(exc), False)
            except ValueError as exc:
                return fail(400, h.safe_error(exc), False)
            except Exception as exc:
                return fail(500, h.A11Y_SETTINGS_NOT_SAVED + h.safe_error(exc), False)
            saved = True
            new = h.a11y_settings.wl.normal(req)
            job = om.Job()
            served.job = job
            code, prepared = om.prepare(served.out_dir, name, *(h._served_hosts(om, page_dir) or ()),
                                       allow_incomplete=True)
            if code is not None:
                return fail(code, h.A11Y_SETTINGS_SAVED_NOT_BUILT + h._reason(prepared), True)
            code, body = om.build(prepared, env_path=h.ENV_PATH, job=job, extra=(om.NO_PROBE, om.OFFLINE))
            if code != 200:
                return fail(code, h.A11Y_SETTINGS_SAVED_NOT_BUILT + h._reason(body), True)
            new_dir = body["page_dir"]
            w = (h._page_data(new_dir).get("a11y") or {}).get("wcag") or {}
            if w.get("setting") != new:              # The build read another setting than the one saved
                got = w.get("label") or "no WCAG setting"
                want = h.a11y_settings.wl.describe(new)["label"]
                return fail(500, f"{h.A11Y_SETTINGS_SAVED_NOT_BUILT}the rebuilt page was checked with {got}, "
                                 f"not with {want}.", True)
            code, body = self.serve_built(om, name, new_dir, rq.port)
            if code != 200:
                return fail(code, h.A11Y_SETTINGS_SAVED_NOT_BUILT + h._reason(body), True)
            sentence = h.a11y_setting_effect(served, old, new, new_dir)
            sentence = h.rebuilt_words(sentence or h.A11Y_SETTINGS_REBUILT, was, h.page_threshold(new_dir))
            return json_resp(200, {"ok": True, "sentence": sentence,
                                    "setting": w["setting"], "note": h.api.redact(note) if note else None})
        except Exception as exc:
            if saved:
                return fail(500, h.A11Y_SETTINGS_SAVED_NOT_BUILT + h.safe_error(exc), True)
            return fail(500, h.A11Y_SETTINGS_NOT_SAVED + h.safe_error(exc), False)
        finally:
            if job is not None:
                served.job = None
                job.done.set()
            served.busy.release()

    def _layout_threshold(self, rq: Req):
        """POST /api/layout-threshold/apply {threshold}: save the served pair's Layout drift threshold in
        the WCAG setting's store, then rebuild the served run offline exactly as _a11y_settings does (no Applitools
        fetch, no link probe). Error bodies are {"ok": false, "error", "saved"}; after the save every error reads
        "Your Layout drift threshold was saved; the page could not be rebuilt: <reason>". A 200 only when the rebuilt
        page's own DATA.layout.threshold is the one saved."""
        h, served = _host_module, self.served
        def fail(code, msg, saved):
            return json_resp(code, {"ok": False, "error": h.api.redact(str(msg)), "saved": saved})
        try:
            req = read_json(rq, b"{}")
        except Exception:
            return fail(400, h.A11Y_SETTINGS_UNREADABLE, False)
        if h.a11y_settings is None:
            return fail(501, h.LAYOUT_SETTINGS_ABSENT, False)
        n = req.get("threshold") if isinstance(req, dict) else None
        if not h.a11y_settings.threshold_ok(n):           # refused before anything is locked, saved or built
            return fail(400, h.a11y_settings.LAYOUT_REFUSED, False)
        om = h._open_mod()
        if om is None:
            return fail(501, h.LAYOUT_SETTINGS_NO_BUILD, False)
        if not served.busy.acquire(blocking=False):
            return fail(409, h.LAYOUT_SETTINGS_BUSY, False)
        job, saved = None, False
        try:
            page_dir, _, _, name = served.now()
            if name is None:
                return fail(409, h.LAYOUT_SETTINGS_NOT_FROM_A_RUN, False)
            pair = h._link_rules_pair(page_dir)
            if pair is None:
                return fail(409, h.LAYOUT_SETTINGS_NO_PAIR, False)
            try:
                note = h.a11y_settings.save_layout_threshold(h._env_dir(), *(x.lower() for x in pair), n)
            except h.a11y_settings.SaveFailed as exc:
                return fail(500, h.LAYOUT_SETTINGS_NOT_SAVED + h.safe_error(exc), False)
            except ValueError as exc:
                return fail(400, h.safe_error(exc), False)
            except Exception as exc:
                return fail(500, h.LAYOUT_SETTINGS_NOT_SAVED + h.safe_error(exc), False)
            saved = True
            job = om.Job()
            served.job = job
            code, prepared = om.prepare(served.out_dir, name, *(h._served_hosts(om, page_dir) or ()),
                                       allow_incomplete=True)
            if code is not None:
                return fail(code, h.LAYOUT_SETTINGS_SAVED_NOT_BUILT + h._reason(prepared), True)
            code, body = om.build(prepared, env_path=h.ENV_PATH, job=job, extra=(om.NO_PROBE, om.OFFLINE))
            if code != 200:
                return fail(code, h.LAYOUT_SETTINGS_SAVED_NOT_BUILT + h._reason(body), True)
            new_dir = body["page_dir"]
            got = (h._page_data(new_dir).get("layout") or {}).get("threshold")
            if got != n:                               # the build took another threshold than the one saved
                return fail(500, f"{h.LAYOUT_SETTINGS_SAVED_NOT_BUILT}the rebuilt page counts blocks beyond "
                                 f"{got}px, not beyond {n}px.", True)
            code, body = self.serve_built(om, name, new_dir, rq.port)
            if code != 200:
                return fail(code, h.LAYOUT_SETTINGS_SAVED_NOT_BUILT + h._reason(body), True)
            return json_resp(200, {"ok": True, "threshold": n, "note": h.api.redact(note) if note else None,
                                    "sentence": h.LAYOUT_SETTINGS_REBUILT.format(n=n)})
        except Exception as exc:
            if saved:
                return fail(500, h.LAYOUT_SETTINGS_SAVED_NOT_BUILT + h.safe_error(exc), True)
            return fail(500, h.LAYOUT_SETTINGS_NOT_SAVED + h.safe_error(exc), False)
        finally:
            if job is not None:
                served.job = None
                job.done.set()
            served.busy.release()

    def _speed_measure(self, rq: Req):
        """POST /api/speed/measure {pages: "all" | "missing" | [page path], mobile: bool, a11y_only: bool}: 202
        {total, eta_s, sentence} once the worker has started; page paths of the served run only, never a URL; the
        run's two hosts resolved and refused by link_probe.refused_address before Lighthouse starts. a11y_only (R8
        A11Y-RUN-ON-OPENED: Check accessibility) runs no speed step: accessibility alone, and "missing" takes
        the pages lacking an accessibility reading."""
        h, served = _host_module, self.served
        if h.a11y_lane is None:
            return json_resp(501, {"error": h.SPEED_ABSENT})
        try:
            req = read_json(rq, b"{}")
        except Exception:
            return json_resp(400, {"error": "That request could not be read."})
        if (not isinstance(req, dict) or "pages" not in req or set(req) - {"pages", "mobile", "a11y_only", "a11y_side"}
                or not isinstance(req.get("mobile", False), bool)
                or not isinstance(req.get("a11y_only", False), bool)
                or req.get("a11y_side", "mig") not in ("prod", "mig")
                or ("a11y_side" in req and not req.get("a11y_only"))):
            return json_resp(400, {"error": h.SPEED_PATHS_ONLY})
        # busy only while the worker is set up: an Open or fetch holding it refuses the measure, and an Open
        # cannot start between this check and the worker's start
        if not served.busy.acquire(blocking=False):
            om = h._open_mod()
            rebuilding = (served.rebuild or {}).get("state") == "running"   # The offline rebuild holds busy
            why = h.VERIFYING if getattr(served, "verifying", False) else \
                h.SPEED_CHECKING_BUSY if served.checking else h.REBUILDING if rebuilding else \
                (om.BUSY if om else h.RESTART_BUSY) if served.job is not None else h.SPEED_OTHER_BUSY
            return json_resp(409, {"error": why, "busy": True})
        try:
            with served.speed_lock:
                w = h.speed_running(served)
                if w is not None:
                    return json_resp(409, {"error": w.refusal(), "busy": True})
                code, target = h.speed_target(served)
                if code is not None:
                    return json_resp(code, {"error": target})
                rec = h.speed_elsewhere(target)
                if rec is not None:
                    return json_resp(409, {"error": h.SPEED_ELSEWHERE.format(done=rec.get("done") or 0,
                                                                            total=rec.get("total") or 0),
                                            "busy": True})
                forms = ("desktop", "mobile") if req.get("mobile") else ("desktop",)
                a11y_only = req.get("a11y_only", False)
                target = {**target, "a11y_side": req.get("a11y_side", "mig")}
                if a11y_only and served.speed_tools.a11y is None:
                    return json_resp(501, {"error": h.A11Y_ABSENT})
                plan = h._speed_plan(req["pages"], target, forms, a11y_only)
                if plan is None:
                    return json_resp(400, {"error": h.SPEED_PATHS_ONLY})
                left = 0
                if a11y_only:   # "missing" too, so the 409 or the sentence says why
                    err = h._http_error_pages(target)
                    left = sum(1 for p, _ in plan if p in err)
                    plan = [(p, fs) for p, fs in plan if p not in err]
                    if not plan:
                        return json_resp(409, {"error": h.A11Y_HTTP_REFUSED.format(
                            side=h.A11Y_SIDE_WORD[target["a11y_side"]], what="this page" if left == 1 else "these pages")})
                if not plan:
                    return json_resp(409, {"error": h.A11Y_NONE_MISSING if a11y_only else h.SPEED_NONE_MISSING})
                port = rq.port
                for path, _ in plan:
                    for side in ("prod", "mig"):
                        if a11y_only and side != target["a11y_side"]:
                            continue
                        bad = h._url_shape_refused(target["pages"][path][side], port)
                        if bad:   # Both URL refusals name production/migrated, as the speed host refusal does
                            return json_resp(403, {"error": h.A11Y_URL_REFUSED.format(page=path, side=h.SPEED_SIDE_WORD[side])
                                                    if a11y_only else h.SPEED_URL_REFUSED.format(
                                                        page=path, side=h.SPEED_SIDE_WORD[side])})
                tools = served.speed_tools
                resolve = tools.resolve or h.link_probe.resolve
                pin = {}
                for side, host in zip(("prod", "mig"), target["hosts"]):
                    if a11y_only and side != target["a11y_side"]:
                        continue
                    pin[host] = h._checked_address(host, resolve)
                    if pin[host] is None:
                        return json_resp(403, {"error": h.A11Y_REFUSED_HOST.format(side=h.A11Y_SIDE_WORD[side])
                                                if a11y_only else h.SPEED_REFUSED_HOST.format(side=h.SPEED_SIDE_WORD[side])})
                target = {**target, "pin": pin, "serve_port": port}
                chrome = tools.chrome()
                if not chrome:
                    return json_resp(409, {"error": h.SPEED_NO_CHROMIUM})
                skip = (h._skip(h._store_pages(target), target["pages"], forms,
                              h.a11y_expected(target)) if req["pages"] == "missing" else set())
                if a11y_only:
                    skip = {(p, f, "speed") for p, fs in plan for f in fs}
                run = h.SpeedRun(served, target, plan, tools, port, chromium=h._chromium_label(chrome), skip=skip)
                run.a11y_only = a11y_only
                served.speed = run
                run.save()
                run.thread.start()
                eta, n = run.eta(), len(plan)
                about = (f"{n} page{'s' if n != 1 else ''}, about "
                         f"{h._minutes(eta)} minute{'s' if h._minutes(eta) != 1 else ''}. ")
                return json_resp(202, {"total": n, "eta_s": eta, "forms": run.forms, "chromium": run.chromium,
                                        "a11y_only": a11y_only,
                                        "sentence": ((f"Checks {'base URL' if target['a11y_side'] == 'prod' else 'checkpoint'} accessibility on {about}"
                                                      + (h.A11Y_HTTP_LEFT.format(n=left, page="page" if left == 1 else "pages",
                                                                               side=h.A11Y_SIDE_WORD[target["a11y_side"]],
                                                                               reads="it reads" if left == 1 else "they read")
                                                         if left else "")).strip() if a11y_only
                                                     else f"Measures {about}"
                                                     "You can keep reviewing; the page fills in as pages finish.")})
        finally:
            served.busy.release()

