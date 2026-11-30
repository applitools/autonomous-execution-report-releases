"""The team review's server state: what the front Core holds as `team` with AER_TEAM set.

`Team` grows team_gate.Team (the configuration, its gate and the run registry), so the front core still holds ONE team
object. adds the delta store (`store`, opened at the configuration's `db_path` on first use) and `seed_js(run)`,
the run's marks-seed.js projected from the store's current rows.

Adds the team routes, every one under /r/<run>/api/team/ and answered by the FRONT core after its one gate pass
:

  POST whoami   {name}                          -> {name}  (as stored: NFC)
  POST delta    {name, base_seq, rows}          -> {seq, touches: [{path, claimant}]}  (409 {reset} when base_seq is
                                                   ahead of the history: the DB was replaced, the page reloads)
  POST undo     {name[, target]}                -> {seq | null}  (0: the change was since overridden; null: nothing);
                                                   with `target` (the seq the page undoes), 409 {moved: true} and nothing
                                                   written when this name's newest change is another
  GET  poll     ?since=<seq>&name=<n>           -> {seq, reset, changes, deltas, presence, claims, done}
  POST presence {name, page, leaving?}          heartbeat; lapses LAPSE seconds after the last one
  POST claim | unclaim | takeover {name, paths} -> {seq, held: [{path, claimant}]}
  POST done     {name, paths, on}               -> {seq}
  POST finalize-prep {name, seen_seq}           -> {seq, marks, contributors, others, finalizer, stamp}
  POST finalize-release {name}                  -> {released}  (the holder's Finalize given back; anyone else: no-op)

Claims and Done are store rows (kinds claim/done, value {"by": name}), so they are in poll and in history; a takeover
also writes an `event` row whose text is "<name> took over <path> from <name>". Claims are a sign, not a lock: a delta
touching a page someone else has claimed is applied, and its answer names them. Presence is in memory only and is lost
on restart (heartbeats rebuild it); it is wired into the run registry, so an Open that would rebuild a run is refused
by name while anyone has the run open. `by` and `at` are always the server's: a client `at` is never read.

Run-wide actions: `actions(run)` is what a run's inner core holds around Apply link rules, Apply
WCAG setting, Check links, Fetch, Run Test and Measure speed. Each names its starter (`?by=<name>` on the POST, a name
as the routes above take one, else 400 and nothing runs), takes the run's `Registry.rebuild_lock` without waiting (held:
409 {"error": "Sam is running Check links.", "busy": true}) and, when a rebuild (or a Run Test start) succeeds, appends
one `event` row (key "rebuild:<what>", or "action:run-test"; value {by, what, at, id[, run | run_id]}) that the poll carries
with the toast's words ("changed the link rules"). The server writes it; a delta can never carry one; Undo never targets
it (a rebuild cannot be taken back).

Finalize: a seal holds the server's state, never a browser's view. `finalize-prep` answers
the store's marks at head (rows_to_marks, as the seed projects them), everyone who marked in the order they first did
(the finalizer among them only when they marked) and the stamp "Finalized by Dana · marks by Dana, Sam, Lee"; it is
refused 409 "Load Sam's 2 changes first." while the page has not loaded every change after `seen_seq`, and 409 "Dana is
finalizing this run." while another name holds the run's Finalize, which a prep takes for FINALIZE_LEASE seconds (a
kept copy gives it back). `seal(run)` is what the run's inner core holds around /api/finalized, /api/workbook and
/api/package: each names `?by=` and `?seq=` and is refused the same way when the run moved past that seq. A Finalize
writes no history row: the locked workbook POSTed after it carries the same seq.

Every write is checked before the store is touched (kinds, keys, page paths, values), and anything the store refuses
answers 400 with a sentence: never a 500, never a dropped row. A POST body over MAX_TEAM_BODY is answered 413 unread.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import unicodedata
import time
import uuid
from typing import Callable

import team_gate
import team_rows
from review_core import Req, Resp, _names
from team_store import KEY_MAX, Row, Store, UndoMoved, check_name, _now

PREFIX = "/api/team/"
POSTS = frozenset(("whoami", "delta", "undo", "presence", "claim", "unclaim", "takeover", "done", "finalize-prep",
                   "finalize-release"))
MAX_TEAM_BODY = 1 << 20          # bytes: a team POST longer than this is answered 413, unread
LAPSE = 60.0                     # seconds after the last heartbeat that a name stops being here
DELTA_KINDS = frozenset(team_rows.ROW_KINDS)    # claim, done and event are written only by their own routes
PAGE_KEYED = ("issue", "psig")   # "<ref>|<path>"; reopened's page form is "page|<ref>|<path>", the longest
COMPOSED = "page|"               # the longest prefix a page path is stored under, before "<ref>|"

UNREADABLE = "That request could not be read."
TOO_BIG = "That change is larger than 1 MB, so it was not read."
NO_ROUTE = "There is no such team request."
PAGE_TOO_LONG = "A page path in that change is too long to keep, so nothing in it was saved."
RESET = ("This run's history was replaced on the server since this page loaded. Reload the page, then make the change "
         "again.")
BAD_NAME = "That name cannot be used: {why}."
BAD_ROW = "That change was not saved: {why}."
BAD_POLL = "A poll needs since, a whole number 0 or more."
SPACED = "That name cannot be used: it has spaces before or after it."
DASHED = "That name cannot be used: it has \" — \" in it, which a note's signature uses."   # final review W
SEQ_MAX = (1 << 63) - 1          # SQLite's largest integer: a since past it is past any head

# Finalize
FINALIZE_LEASE = 300.0           # seconds a prep holds the run's Finalize for its name, unless a kept copy gives it back
FINALIZING = "{who} is finalizing this run."
START_FIRST = "Start Finalize first."
# undo {name, target}: this name's newest change is not `target` (a second tab of the same name wrote since); nothing is
# written, and the page sends its own revert as an ordinary change instead
UNDO_MOVED = "Not undone on the server: you changed something else since, in another tab."
NOT_TEAMS = "These marks are not the team's marks. Reload and finalize again."
NEED_NAME = "Saving from a team run needs your name, so nothing was saved."
UNSEEN = "Load {what} first."
BAD_SEEN = "A Finalize needs seen_seq, the number of the last change this page has loaded (a whole number 0 or more)."
BAD_SEQ = ("Saving from a team run needs seq, the number of the last change this page has loaded (a whole number 0 or "
           "more).")
STAMP = "Finalized by {who} \u00b7 {marks}"

# A run-wide action's name in "Sam is running <what>.", its event row's key, and its news in the poll
ACTIONS = {"link-rules": "Apply link rules", "wcag": "Apply WCAG setting", "check-links": "Check links",
           "fetch": "Fetch", "run-test": "Run Test", "speed": "Measure speed",
           "verify-links": "Verify links"}
EVENT_KEYS = {"link-rules": "rebuild:link-rules", "wcag": "rebuild:wcag", "check-links": "rebuild:check-links",
              "fetch": "rebuild:fetch", "run-test": "action:run-test",
              "verify-links": "rebuild:verify-links"}
NEWS = {"link-rules": "changed the link rules", "wcag": "changed the WCAG setting",
        "check-links": "checked the links again", "fetch": "fetched run {run}", "run-test": "started Run Test",
        "verify-links": "verified links"}


def _json(code: int, obj, *extra) -> Resp:
    # ASCII JSON: a lone surrogate that got past every check is escaped, never an encode error (a 500 on every poll)
    body = json.dumps(obj, ensure_ascii=True).encode("ascii")
    return Resp(code, [("Content-Type", "application/json; charset=utf-8"), ("Content-Length", str(len(body))),
                       *extra], body)


class Bad(Exception):
    """A request the team routes answer 400 (or another code) with a plain sentence."""

    def __init__(self, sentence: str, code: int = 400, **extra):
        super().__init__(sentence)
        self.code, self.body = code, {"error": sentence, **extra}


def _sentence(why) -> str:
    return str(why).rstrip(".")


def _length(req: Req) -> int:
    try:
        return int(req.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        return -1


def _name(v) -> str:
    if isinstance(v, str) and v != v.strip():
        raise Bad(SPACED)                       # "Sam " and "Sam" are one person, so the spaced one is refused
    if isinstance(v, str) and " — " in v:
        raise Bad(DASHED)                       # a note is signed "<text> — <name>" (team_client nameWhy's twin)
    try:
        return check_name(v)
    except ValueError as exc:
        raise Bad(BAD_NAME.format(why=_sentence(exc))) from None


def _page_cap(ref: str) -> int:
    """The longest a page path may be beside `ref`, measured against the longest key it is stored under
    ("page|<ref>|<path>"), so an issue, its signature and its reopen agree on one cap."""
    return KEY_MAX - (len(COMPOSED) + len(ref) + 1)


def _ref_path(key: str, kind: str) -> tuple:
    ref, bar, path = key.partition("|")
    if not bar or not ref or not path:
        raise Bad(BAD_ROW.format(why=f"a {kind} row's key must be <issue>|<page path>"))
    if len(path) > _page_cap(ref):
        raise Bad(PAGE_TOO_LONG)
    return ref, path


def _clean(s: str, what: str) -> str:
    """Refuse control characters and lone surrogates (which cannot be written as UTF-8) in a key or path."""
    if any(unicodedata.category(c) in ("Cc", "Cs") for c in s):
        raise Bad(BAD_ROW.format(why=f"{what} contains a control character or an unpaired surrogate"))
    return s


def _path(p, what: str = "a page path") -> str:
    """A page named alone (left out, claimed, Done, present on, or the page a delta was made on): a non-empty string
    of at most KEY_MAX characters (it has no ref, so the store's key limit is its cap), clean."""
    if not isinstance(p, str) or not p:
        raise Bad(BAD_ROW.format(why=f"{what} must be a page path"))
    if len(p) > KEY_MAX:
        raise Bad(PAGE_TOO_LONG)
    return _clean(p, what)


def _paths(body) -> list:
    paths = body.get("paths")
    if not isinstance(paths, list) or not paths:
        raise Bad(BAD_ROW.format(why="paths must be a list of page paths"))
    return list(dict.fromkeys(_path(p) for p in paths))


def _sig(v, n: int) -> bool:
    """A signature as marksNow writes it: a list of `n` items, each a string or null."""
    return isinstance(v, list) and len(v) == n and all(x is None or isinstance(x, str) for x in v)


def _shape_ok(kind: str, v) -> bool:
    """Whether a live (non-tombstone) value has the shape marksNow writes for its kind (team_rows.marks_rows)."""
    if kind == "issue":
        return isinstance(v, dict) and isinstance(v.get("text"), str)
    if kind == "block":
        return v is True
    if kind == "pair":
        return isinstance(v, str)
    if kind in ("out", "unplaced"):
        return isinstance(v, dict)
    if kind in ("psig", "bsig"):
        return _sig(v, 2)
    if kind == "reopened":
        return _sig(v, 4)
    return False


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


class Team(team_gate.Team):
    def __init__(self, cfg, clock: Callable[[], float] = time.monotonic, runs=None, store: Store | None = None):
        super().__init__(cfg, clock, runs=runs)
        self._store = store
        self._store_lock = threading.Lock()
        self._clock = clock
        self._here: dict = {}                 # run -> {name: (page, since (UTC ISO), last heartbeat (clock))}
        self._here_lock = threading.Lock()
        self._write_lock = threading.Lock()   # claim checks and their writes are one step
        self._finals: dict = {}               # run -> (the name whose Finalize holds it, until (clock))
        self._finals_lock = threading.Lock()
        if runs is not None:
            runs.attach_presence(self.present)

    @property
    def store(self) -> Store:
        with self._store_lock:
            if self._store is None:
                self._store = Store(self.cfg.db_path)
            return self._store

    # --- the seed ------------------------------------------------------------------------------------------

    def marks(self, run: str, run_meta=None) -> tuple:
        """(the run's v3 marks from the store's current rows, the sequence number they were read at): one read."""
        head, current, history, undos = self.store.history_snapshot(run)
        # Each mark credited to the writer of the value that stands, as a seal credits it
        return team_rows.rows_to_marks(team_rows.credit(current, history, undos), run_meta), head

    def seed_js(self, run: str, run_meta=None) -> bytes:
        marks, head = self.marks(run, run_meta)
        return team_rows.seed_js(marks, head).encode("utf-8")

    # --- presence (in memory) ---------------------------------------------------------------------------------------

    def _live(self, run: str) -> dict:
        """The run's names seen within LAPSE seconds (under _here_lock); the lapsed are forgotten."""
        now = self._clock()
        got = self._here.get(run, {})
        for n in [n for n, (_, _, seen) in got.items() if now - seen >= LAPSE]:
            del got[n]
        return got

    def present(self, run: str) -> list:
        """The names that have `run` open now, sorted: the registry's `here`."""
        with self._here_lock:
            return sorted(self._live(run))

    def _presence_rows(self, run: str) -> list:
        with self._here_lock:
            return [{"name": n, "page": page, "since": since}
                    for n, (page, since, _) in sorted(self._live(run).items())]

    # --- the toast sentence -----------------------------------------------------------------------------------------

    @staticmethod
    def summary(rows) -> str:
        """What a change did, as the toast says it after the name: "marked 3 issues Not a problem". `rows` are
        (kind, key, value[, before]) with value None for a removal (an event's removal is the undo of a takeover, told
        from its `before`). Signatures ride with their marks and are not counted."""
        sets: dict = {}
        events = []
        for row in rows:
            kind, key, value = row[0], row[1], row[2]
            before = row[3] if len(row) > 3 else None
            on = value is not None
            if kind == "event":
                if on and isinstance(value, dict) and value.get("what") in NEWS and not value.get("text"):
                    events.append(NEWS[value["what"]].format(run=str(value.get("run") or "")))
                elif on:
                    events.append(str((value or {}).get("text") or ""))
                elif isinstance(before, dict) and before.get("path"):
                    events.append(f"undid taking over {before['path']}")
                continue
            if kind in ("psig", "bsig"):
                continue
            ident = key.split("|", 1)[0] if kind == "issue" else key
            sets.setdefault((kind, on), set()).add(ident)
        if ("done", True) in sets and ("claim", False) in sets:
            sets[("claim", False)] -= sets[("done", True)]          # Done ends the claim; it is not news of its own
            if not sets[("claim", False)]:
                del sets[("claim", False)]
        words = {("issue", True): ("marked {} Not a problem", "issue"),
                 ("issue", False): ("cleared Not a problem on {}", "issue"),
                 ("block", True): ("marked {} Not a problem", "area"),
                 ("block", False): ("cleared Not a problem on {}", "area"),
                 ("pair", True): ("linked {}", "pair"),
                 ("pair", False): ("unlinked {}", "pair"),
                 ("out", True): ("left out {}", "page"),
                 ("out", False): ("put back {}", "page"),
                 ("unplaced", True): ("kept {}", "unplaced mark"),
                 ("unplaced", False): ("cleared {}", "unplaced mark"),
                 ("reopened", True): ("reopened {}", "mark"),
                 ("reopened", False): ("cleared the reopen on {}", "mark"),
                 ("claim", True): ("claimed {}", "page"),
                 ("claim", False): ("unclaimed {}", "page"),
                 ("done", True): ("marked {} Done", "page"),
                 ("done", False): ("took Done off {}", "page")}
        parts = [fmt.format(_plural(len(sets[k]), noun)) for k, (fmt, noun) in words.items() if k in sets]
        if events and set(sets) <= {("claim", True)}:
            return ", ".join(events)            # a takeover says only who took what from whom
        parts += events
        return ", ".join(parts) or "changed nothing"

    # --- run-wide actions ---------------------------------------------------------------------------------

    def actions(self, run: str) -> "RunActions | None":
        """What `run`'s inner core holds around a run-wide action; None without a run registry."""
        return None if self.runs is None else RunActions(self, run)

    # --- routing ----------------------------------------------------------------------------------------------------

    @staticmethod
    def is_route(path: str) -> bool:
        return path.startswith(PREFIX)

    def reads_team_body(self, req: Req) -> bool:
        """A team POST reads its body only when it is a team POST route and its length is 1..MAX_TEAM_BODY; anything
        else is answered unread (the gate has already passed `req`)."""
        return (req.method == "POST" and req.path[len(PREFIX):] in POSTS
                and 0 < _length(req) <= MAX_TEAM_BODY)

    def team_answer(self, run: str, req: Req) -> Resp:
        """The answer to /r/<run>/api/team/<route>, `req` as the run sees it (path /api/team/<route>), gate passed."""
        route = req.path[len(PREFIX):]
        try:
            if route == "poll":
                if req.method != "GET":
                    return _json(405, {"error": NO_ROUTE})
                return _json(200, self._poll(run, req))
            if route not in POSTS:
                return _json(404, {"error": NO_ROUTE})
            if req.method != "POST":
                return _json(405, {"error": NO_ROUTE})
            if _length(req) > MAX_TEAM_BODY:
                return _json(413, {"error": TOO_BIG}, ("Connection", "close"))
            try:
                if not req.body:
                    raise ValueError
                body = json.loads(req.body)
                if not isinstance(body, dict):
                    raise ValueError
            except (ValueError, UnicodeDecodeError, RecursionError):
                raise Bad(UNREADABLE) from None
            name = _name(body.get("name"))
            return _json(200, getattr(self, "_" + route.replace("-", "_"))(run, name, body))
        except Bad as exc:
            return _json(exc.code, exc.body)

    # --- the routes -------------------------------------------------------------------------------------------------

    def _whoami(self, run, name, body) -> dict:
        return {"name": name}

    def _apply(self, run, name, rows, at=None) -> tuple:
        """(seq, wrote): wrote is False when every row equalled what the store holds, and seq is then the run's head,
        which may be someone else's change -- a reply carries it so a page never owns a seq it did not write."""
        try:
            return self.store.apply_wrote(run, name, rows, at=at)
        except ValueError as exc:
            raise Bad(BAD_ROW.format(why=_sentence(exc))) from None

    def _check_rows(self, raw) -> tuple:
        """(the rows as Row, the page paths they touch), every row checked before the store sees any."""
        if not isinstance(raw, list):
            raise Bad(BAD_ROW.format(why="rows must be a list"))
        rows, paths = [], []
        for r in raw:
            if not isinstance(r, dict) or not {"kind", "key", "value"} <= set(r):
                raise Bad(BAD_ROW.format(why="each row needs a kind, a key and a value"))
            kind, key, value = r["kind"], r["key"], r["value"]
            if not isinstance(kind, str) or kind not in DELTA_KINDS:
                raise Bad(BAD_ROW.format(why=f"a row of kind {str(kind)[:40]!r} cannot be written here"))
            if not isinstance(key, str) or not key:
                raise Bad(BAD_ROW.format(why="a row's key must be a string"))
            if kind in PAGE_KEYED:
                paths.append(_ref_path(key, kind)[1])
            elif kind == "reopened":
                side, bar, rest = key.partition("|")
                if side == "page" and bar:
                    paths.append(_ref_path(rest, kind)[1])
                elif not (side == "block" and bar and rest):
                    raise Bad(BAD_ROW.format(why="a reopened row's key must be page|<issue>|<path> or block|<area>"))
            elif kind == "out":
                if len(key) > KEY_MAX:
                    raise Bad(PAGE_TOO_LONG)
                paths.append(key)
            if len(key) > KEY_MAX:
                raise Bad(BAD_ROW.format(why=f"a row's key is longer than {KEY_MAX} characters"))
            _clean(key, "a row's key")
            if value is not None and not _shape_ok(kind, value):
                raise Bad(BAD_ROW.format(why=f"a {kind} row's value is not the shape the review page writes"))
            rows.append(Row(kind, key, value))
        return rows, list(dict.fromkeys(paths))

    def _base_seq(self, run, body) -> int:
        b = body.get("base_seq")
        if not isinstance(b, int) or isinstance(b, bool) or b < 0:
            raise Bad(BAD_ROW.format(why="base_seq must be a whole number 0 or more"))
        if b > self.store.head(run):
            raise Bad(RESET, 409, reset=True)
        return b

    def _claimed(self, run) -> dict:
        """{path: claimant} of the run's live claims."""
        return {k: (v["value"] or {}).get("by") or v["by"] for (kind, k), v in self.store.current(run).items()
                if kind == "claim"}

    def _delta(self, run, name, body) -> dict:
        rows, paths = self._check_rows(body.get("rows"))
        if body.get("page") is not None:   # The page the change was made on, for rows with no path of their own
            paths = list(dict.fromkeys(paths + [_path(body["page"], "page")]))
        with self._write_lock:
            self._base_seq(run, body)
            seq, wrote = self._apply(run, name, rows)
            claimed = self._claimed(run)
        return {"seq": seq, "touches": [{"path": p, "claimant": claimed[p]} for p in paths
                                        if p in claimed and claimed[p] != name], "wrote": wrote}

    def _undo(self, run, name, body) -> dict:
        target = body.get("target")
        if target is not None and (not isinstance(target, int) or isinstance(target, bool) or target < 1):
            raise Bad(BAD_ROW.format(why="target must be a whole number 1 or more"))
        with self._write_lock:
            try:
                return {"seq": self.store.undo_last(run, name, expect=target)}
            except UndoMoved:
                raise Bad(UNDO_MOVED, 409, moved=True) from None
            except ValueError as exc:
                raise Bad(BAD_ROW.format(why=_sentence(exc))) from None

    def _presence(self, run, name, body) -> dict:
        page = body.get("page")
        if page is not None:
            page = _path(page, "page")
        leaving = body.get("leaving", False)
        if not isinstance(leaving, bool):
            raise Bad(BAD_ROW.format(why="leaving must be true or false"))
        with self._here_lock:
            got = self._live(run)
            if leaving:
                got.pop(name, None)
            else:
                old = got.get(name)
                got[name] = (page, old[1] if old else _now(), self._clock())
                self._here[run] = got
        return {"ok": True}

    def _claims(self, run, name, body, want) -> dict:
        paths = _paths(body)
        with self._write_lock:
            claimed = self._claimed(run)
            rows, held, at = [], [], _now()
            mine = {"by": name, "at": at}      # the claim keeps its own time, so an undo restores it as it was
            for p in paths:
                who = claimed.get(p)
                if want == "claim":
                    if who is None:
                        rows.append(Row("claim", p, mine))
                    elif who != name:
                        held.append({"path": p, "claimant": who})
                elif want == "unclaim":
                    if who == name:
                        rows.append(Row("claim", p, None))
                    elif who is not None:
                        held.append({"path": p, "claimant": who})
                else:                                   # takeover: recorded, by name, in history
                    if who != name:
                        rows.append(Row("claim", p, mine))
                        if who is not None:
                            rows.append(Row("event", "e:" + uuid.uuid4().hex,
                                            {"text": f"{name} took over {p} from {who}", "path": p, "from": who}))
            seq, wrote = self._apply(run, name, rows, at)
        return {"seq": seq, "held": held, "wrote": wrote}

    def _claim(self, run, name, body):
        return self._claims(run, name, body, "claim")

    def _unclaim(self, run, name, body):
        return self._claims(run, name, body, "unclaim")

    def _takeover(self, run, name, body):
        return self._claims(run, name, body, "takeover")

    def _done(self, run, name, body) -> dict:
        paths = _paths(body)
        on = body.get("on")
        if not isinstance(on, bool):
            raise Bad(BAD_ROW.format(why="on must be true or false"))
        at = _now()
        rows = [Row("done", p, {"by": name, "at": at} if on else None) for p in paths]
        with self._write_lock:
            if on:                                      # Done ends a claim on that page, whoever held it
                claimed = self._claimed(run)
                rows += [Row("claim", p, None) for p in paths if p in claimed]
            seq, wrote = self._apply(run, name, rows, at)
        return {"seq": seq, "wrote": wrote}

    def _finalize_prep(self, run, name, body) -> dict:
        seen = body.get("seen_seq")
        if not isinstance(seen, int) or isinstance(seen, bool) or seen < 0:
            raise Bad(BAD_SEEN)
        marks = body.get("marks")                       # The page's kept subset, which the stamp names
        state = self.sealing(run, name, seen, "prep", marks=marks)
        return {k: v for k, v in state.items() if k != "rows"}

    def _finalize_release(self, run, name, body) -> dict:
        with self._finals_lock:
            held = self.finalizer(run) == name
            if held:
                del self._finals[run]
        return {"released": held}

    # --- Finalize ------------------------------------------------------------------------------------------

    def finalizer(self, run: str) -> str | None:
        """The name whose Finalize holds `run` now (under _finals_lock), else None; a lapsed hold is forgotten."""
        got = self._finals.get(run)
        if got is not None and self._clock() >= got[1]:
            del self._finals[run]
            got = None
        return None if got is None else got[0]

    @staticmethod
    def stamp(name: str, contributors: list) -> str:
        return STAMP.format(who=name, marks="marks by " + ", ".join(contributors) if contributors else "no marks")

    def state_at(self, run: str, seq: int, name: str | None = None) -> dict:
        """The run's state as of `seq`, read in one snapshot: {seq, marks, contributors, rows (credited)}. 409 with the
        reset flag when `seq` is ahead of the history (the DB was replaced); 409 naming who made the changes after `seq`
        when the page has not loaded them ("Load Sam's 2 changes first.", counted in changes: one delta each; `name`'s
        own are "your change")."""
        head, current, history, undos = self.store.history_snapshot(run)
        if seq > head:
            raise Bad(RESET, 409, reset=True)
        if seq < head:
            unseen: dict = {}
            for h in history:
                if h["seq"] > seq:
                    unseen.setdefault(h["by"], set()).add(h["seq"])
            parts = [("your change" if len(s) == 1 else f"your {len(s)} changes") if who == name
                     else f"{who}'s {_plural(len(s), 'change')}" for who, s in unseen.items()]
            raise Bad(UNSEEN.format(what=_names(parts)), 409,
                      unseen=[{"name": who, "changes": len(s)} for who, s in unseen.items()])
        # Everyone whose marks stand in the sealed set (credited to the writer of each standing value), in the order
        # they first marked one of them; a mark cleared, overwritten or undone names nobody
        rows = team_rows.credit(current, history, undos)
        return {"seq": head, "marks": team_rows.rows_to_marks(rows), "contributors": team_rows.contributors(rows),
                "rows": rows}

    def block(self, state: dict, name: str, marks=None) -> dict:
        """The team block a Finalize by `name` stamps: contributors and the stamp over the store's credited rows
        that `marks` (a Finalize's final.marks, already found to be the team's) stands for; None: the whole projection."""
        names = (state["contributors"] if marks is None
                 else team_rows.contributors(team_rows.subset_rows(marks, state["rows"])))
        return {"seq": state["seq"], "finalizer": name, "contributors": names,
                "others": [c for c in names if c != name], "stamp": self.stamp(name, names)}

    def sealing(self, run: str, name: str, seq: int, mode: str = "free", marks=None) -> dict:
        """The state a seal by `name` at `seq` holds, with its finalizer, the others and the stamp. `mode`:
          "prep"  refused 409 while another name's Finalize holds the run; else holds it for `name` for FINALIZE_LEASE
                  seconds (the same name renews it). The check and the take are one step: two preps give one Finalize.
          "hold"  a Finalize's copy or its locked workbook: `name` must hold the run's Finalize ("Dana is
                  finalizing this run." / "Start Finalize first."); a refusal of the state is the holder's own failure
                  and gives the Finalize back.
          "free"  a plain export (the workbook, the package): the state rule only.
        Then as state_at refuses. `marks` (a prep's kept subset): refused 409 NOT_TEAMS unless every entry is the team's
        (and nothing is held); the block is then over that subset."""
        with self._finals_lock:
            holder = self.finalizer(run) if mode in ("prep", "hold") else None
            if holder is not None and holder != name:
                raise Bad(FINALIZING.format(who=holder), 409, busy=True)
            if mode == "hold" and holder is None:
                raise Bad(START_FIRST, 409, busy=True)
            try:
                state = self.state_at(run, seq, name)
            except Bad:
                if mode == "hold":
                    del self._finals[run]
                raise
            if marks is not None and team_rows.foreign_marks(marks, state["rows"]) is not None:
                raise Bad(NOT_TEAMS, 409)
            if mode == "prep":
                self._finals[run] = (name, self._clock() + FINALIZE_LEASE)
        return {**state, **self.block(state, name, marks)}

    def release(self, run: str, name: str) -> None:
        """A kept Finalize gives the run's Finalize back, when `name` holds it."""
        with self._finals_lock:
            if self.finalizer(run) == name:
                del self._finals[run]

    def seal(self, run: str) -> "RunSeal":
        """What `run`'s inner core holds around /api/finalized, /api/workbook and /api/package."""
        return RunSeal(self, run)

    def _poll(self, run, req: Req) -> dict:
        raw = (req.query.get("since") or [None])[0]
        if raw is None or not raw.isdigit() or not raw.isascii():
            raise Bad(BAD_POLL)
        since = int(raw)
        names = req.query.get("name")
        me = _name(names[0]) if names else None
        head, current, changes = self.store.snapshot(run, since=min(since, SEQ_MAX))
        reset = since > head
        out_changes, deltas = [], []
        if not reset:
            for h in changes:
                summary = self.summary([(h["kind"], h["key"], h["after"], h["before"])])
                out_changes.append({"seq": h["seq"], "by": h["by"], "at": h["at"], "kind": h["kind"],
                                    "key": h["key"], "summary": summary, "mine": h["by"] == me})
                if not deltas or deltas[-1]["seq"] != h["seq"]:
                    deltas.append({"seq": h["seq"], "by": h["by"], "at": h["at"], "rows": []})
                deltas[-1]["rows"].append((h["kind"], h["key"], h["after"], h["before"]))
        for d in deltas:
            d["summary"] = self.summary(d.pop("rows"))
        def who(v):              # a claim's or Done's own by/at: an undo that restores one restores its time too
            val = v["value"] if isinstance(v["value"], dict) else {}
            return {"by": val.get("by") or v["by"], "at": val.get("at") or v["at"]}
        claims = {k: who(v) for (kind, k), v in current.items() if kind == "claim"}
        done = {k: who(v) for (kind, k), v in current.items() if kind == "done"}
        return {"seq": head, "reset": reset, "changes": out_changes, "deltas": deltas,
                "presence": self._presence_rows(run), "claims": claims, "done": done}


class RunActions:
    """One run's run-wide actions under a team: the starter's name, the run's lock, and the news row."""

    def __init__(self, team: Team, run: str):
        self.team, self.run, self.runs = team, run, team.runs

    def who(self, req: Req) -> tuple:
        """(the name `?by=` gives, None) or (None, the 400 answer): a name as the team routes take one."""
        got = req.query.get("by") or [None]
        try:
            return _name(got[0]), None
        except Bad as exc:
            return None, _json(exc.code, exc.body)

    @staticmethod
    def running(name: str, what: str) -> str:
        import team_runs
        return team_runs.RUNNING.format(who=name, what=ACTIONS[what])

    def take(self, name: str, what: str) -> Resp | None:
        """None once the run's lock is held for `name`'s `what`; else the 409 naming who holds it."""
        refused = self.runs.take(self.run, name, ACTIONS[what])
        return None if refused is None else _json(409, {"error": refused, "busy": True})

    def give(self) -> None:
        self.runs.give(self.run)

    def event(self, name: str, what: str, **extra) -> int | None:
        """Append the news of `name`'s `what` to the run's history, as one delta Undo never targets; the run's new
        sequence number, or None when the store refused it (the rebuild stands either way). The value carries its own
        id, so two of the same news in one millisecond are two rows, never one skipped as unchanged."""
        at = _now()
        try:
            return self.team.store.apply(self.run, name, [Row("event", EVENT_KEYS[what],
                                                              {"by": name, "what": what, "at": at,
                                                               "id": uuid.uuid4().hex, **extra})],
                                         at=at, undoable=False)
        except (ValueError, OSError, sqlite3.Error):
            return None


class RunSeal:
    """One run's seals under a team: the saver's name and seq, the server's state at it, and the Finalize hold."""

    TEAM_KEYS = ("seq", "finalizer", "contributors", "stamp")      # a Finalize's file carries these as final.team

    def __init__(self, team: Team, run: str):
        self.team, self.run = team, run

    def ask(self, req: Req) -> tuple:
        """(name, seq, None) from `?by=` and `?seq=`, or (name or None, None, the 400 answer): a good name with a bad
        seq is still given, so the holder's own bad request can give the Finalize back."""
        name = None
        try:
            by = (req.query.get("by") or [""])[0]
            if by == "":
                raise Bad(NEED_NAME)                    # No name is said as no name
            name = _name(by)
            raw = (req.query.get("seq") or [None])[0]
            if raw is None or not raw.isascii() or not raw.isdigit():
                raise Bad(BAD_SEQ)
            return name, min(int(raw), SEQ_MAX), None
        except Bad as exc:
            return name, None, _json(exc.code, exc.body)

    def check(self, name: str, seq: int, hold: bool) -> tuple:
        """(the server's state for a seal by `name` at `seq`, None) or (None, the 409 answer). `hold`: a Finalize's copy
        or its locked workbook, which `name` must hold the run's Finalize for; a plain export does not."""
        try:
            return self.team.sealing(self.run, name, seq, "hold" if hold else "free"), None
        except Bad as exc:
            return None, _json(exc.code, exc.body)

    def team_block(self, state: dict) -> dict:
        return {k: state[k] for k in self.TEAM_KEYS}

    def same_team(self, posted, state: dict, name: str, marks=None) -> bool:
        """The file's final.team is the server's block over the marks the file holds, key for key, compared as
        canonical JSON (true and 1.0 are not 1)."""
        return (isinstance(posted, dict) and set(posted) == set(self.TEAM_KEYS)
                and team_rows._canon(posted) == team_rows._canon(self.team_block(self.team.block(state, name, marks))))

    def release(self, name: str) -> None:
        self.team.release(self.run, name)
