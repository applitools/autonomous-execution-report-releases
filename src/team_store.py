"""The team delta store: a run's marks kept as one history row per change.

Hosted team review (decisions 3 and 5). With the team flag on, a run's marks
leave the browser for the server, and the unit of write is ONE ROW, never the whole marks blob.
Every change is a history row (who, when, what, before -> after); the current state is derived
from it, last write wins per (run, kind, key), and the overwritten value stays in history.

Stdlib only (sqlite3). One connection per thread, because the Core answers in threads; WAL so
readers never block the writer; ``apply`` is one ``BEGIN IMMEDIATE`` transaction and assigns the
run's next sequence number inside it, so concurrent writers never lose or duplicate a number.

Tables (schema version 2, in ``PRAGMA user_version``):
  deltas(run, seq, at, by, undo_of)      one row per applied delta; undo_of names the undone seq
  history(run, seq, ord, kind, key, before, after)   one row per changed row (JSON text, NULL=absent)
  current(run, kind, key, value, by, at, seq)        the newest live value per row; tombstones delete
  undone(run, seq)                       every delta an undo has consumed, including an undo that
                                         changed nothing and so wrote no delta of its own
"""
from __future__ import annotations

import json
import math
import sqlite3
import threading
import unicodedata
from datetime import datetime, timezone
from typing import NamedTuple

SCHEMA_VERSION = 2

KINDS = frozenset({"issue", "block", "pair", "unplaced", "out", "psig", "bsig",
                   "reopened", "claim", "done", "event"})

NAME_MAX = 40          # characters, counted after NFC
IDENT_MAX = 200        # a run, characters
KEY_MAX = 1024         # a row key, characters: "<ref>|<path>" holds a page's whole URL path
VALUE_MAX = 256 * 1024  # serialised value, UTF-8 bytes


class Row(NamedTuple):
    """One mark row. ``value`` None is a tombstone (the row is removed from current)."""
    kind: str
    key: str
    value: object | None


_TABLES_V1 = """
CREATE TABLE IF NOT EXISTS deltas (
    run TEXT NOT NULL, seq INTEGER NOT NULL, at TEXT NOT NULL, by TEXT NOT NULL,
    undo_of INTEGER, PRIMARY KEY (run, seq));
CREATE TABLE IF NOT EXISTS history (
    run TEXT NOT NULL, seq INTEGER NOT NULL, ord INTEGER NOT NULL,
    kind TEXT NOT NULL, key TEXT NOT NULL, before TEXT, after TEXT,
    PRIMARY KEY (run, seq, ord));
CREATE TABLE IF NOT EXISTS current (
    run TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,
    value TEXT NOT NULL, by TEXT NOT NULL, at TEXT NOT NULL, seq INTEGER NOT NULL,
    PRIMARY KEY (run, kind, key));
"""

_TABLES_V2 = """
CREATE TABLE IF NOT EXISTS undone (
    run TEXT NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY (run, seq));
CREATE INDEX IF NOT EXISTS history_row ON history (run, kind, key, seq);
INSERT OR IGNORE INTO undone (run, seq) SELECT run, undo_of FROM deltas WHERE undo_of IS NOT NULL;
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _check_ident(s: object, what: str, limit: int = IDENT_MAX) -> str:
    """A run (at most 200 characters) or a row key (at most 1024): a string with no control characters (NUL included)."""
    if not isinstance(s, str):
        raise ValueError(f"{what} must be a string")
    if len(s) > limit:
        raise ValueError(f"{what} is longer than {limit} characters")
    if any(unicodedata.category(c) == "Cc" for c in s):
        raise ValueError(f"{what} contains a control character")
    return s


def check_name(by: object) -> str:
    """A `by` name, returned NFC-normalised so one person is one name however it was typed.

    Non-empty (not only spaces), at most 40 characters counted AFTER NFC, and no control (Cc) or
    format (Cf: bidi overrides, zero-width characters) characters, and no lone surrogate (Cs: it cannot be written
    as UTF-8, so every later read of the name would fail). Lookalike letters from other
    scripts are allowed: names are not accounts, and nothing is refused by who someone is.
    """
    if not isinstance(by, str):
        raise ValueError("name must be a string")
    by = unicodedata.normalize("NFC", by)
    if not by.strip():
        raise ValueError("name is empty")
    if len(by) > NAME_MAX:
        raise ValueError(f"name is longer than {NAME_MAX} characters")
    if any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in by):
        raise ValueError("name contains a control, format or unpaired surrogate character")
    return by


def _check_at(at: object) -> str:
    """``at`` must be an ISO-8601 timestamp string (as datetime.fromisoformat reads it)."""
    if not isinstance(at, str) or "\x00" in at:
        raise ValueError("at must be an ISO-8601 string")
    try:
        datetime.fromisoformat(at)
    except ValueError as exc:
        raise ValueError(f"at is not ISO-8601: {at!r}") from exc
    return at


def _check_value(v: object) -> None:
    """Refuse NUL anywhere in a value's strings, non-string dict keys, NaN and infinities."""
    if isinstance(v, str):
        if "\x00" in v:
            raise ValueError("value contains NUL")
    elif isinstance(v, float):
        if not math.isfinite(v):
            raise ValueError("value contains NaN or an infinity")
    elif isinstance(v, dict):
        for k, x in v.items():
            if not isinstance(k, str):
                raise ValueError("value has a non-string key")
            if "\x00" in k:
                raise ValueError("value key contains NUL")
            _check_value(x)
    elif isinstance(v, (list, tuple)):
        for x in v:
            _check_value(x)


def _enc(v: object | None) -> str | None:
    """Canonical JSON, so equal values compare equal whatever their key order.

    Anything JSON cannot hold exactly (NaN, infinities, sets, objects) and anything over 256 KB
    serialised is a ValueError.
    """
    if v is None:
        return None
    _check_value(v)
    try:
        text = json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                          allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"value is not JSON-serialisable: {exc}") from exc
    if len(text.encode("utf-8")) > VALUE_MAX:
        raise ValueError(f"value is larger than {VALUE_MAX} bytes serialised")
    return text


def _dec(s: str | None) -> object | None:
    return None if s is None else json.loads(s)


class UndoMoved(Exception):
    """undo_last(expect=...) refused: this name's newest undoable change is `target`, not the one expected."""

    def __init__(self, target: int):
        super().__init__(f"this name's newest change is {target}")
        self.target = target


class Store:
    """The delta store for every run, in one SQLite file at ``path``."""

    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        con = self._con()
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"team store {path} has schema {version}; this code knows {SCHEMA_VERSION}")
        if version < SCHEMA_VERSION:
            con.execute("BEGIN IMMEDIATE")
            try:
                # Fresh file: v1 tables then v2. A v1 file: v2 adds `undone`, backfilled from
                # deltas.undo_of. Every statement is idempotent, so a re-run is harmless.
                for stmt in filter(str.strip, (_TABLES_V1 + _TABLES_V2).split(";")):
                    con.execute(stmt)
                con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise

    def _con(self) -> sqlite3.Connection:
        con = getattr(self._local, "con", None)
        if con is None:
            con = sqlite3.connect(self.path, timeout=30, isolation_level=None,
                                  check_same_thread=True)
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            con.execute("PRAGMA busy_timeout=30000")
            self._local.con = con
        return con

    # -- writes -------------------------------------------------------------------------

    def apply(self, run: str, by: str, rows: list[Row], at: str | None = None, undoable: bool = True) -> int:
        """Apply ``rows`` as one delta by ``by``; return the run's sequence number after it (``apply_wrote``'s seq)."""
        return self.apply_wrote(run, by, rows, at, undoable)[0]

    def apply_wrote(self, run: str, by: str, rows: list[Row], at: str | None = None,
                    undoable: bool = True) -> tuple[int, bool]:
        """Apply ``rows`` as one delta by ``by``; return (the run's sequence number after it, whether this call wrote a
        delta). With nothing written the seq is the head, which may be anyone's change: only ``True`` makes it this
        caller's own.

        ``undoable`` False records the delta as already consumed (in ``undone``), so ``undo_last`` never targets it:
        the news of a run-wide rebuild, which an Undo cannot take back.

        One transaction. A (kind, key) repeated inside ``rows`` counts once, as its LAST row (at
        that last row's position), so one delta never logs a row twice or diffs against a stale
        ``before``. Rows whose value equals the current value (a tombstone of an absent row
        included) are skipped and not logged; if every row is unchanged, no delta is written and
        the current head is returned.
        """
        _check_ident(run, "run")
        by = check_name(by)
        at = _check_at(at if at is not None else _now())
        last: dict[tuple[str, str], str | None] = {}
        for r in rows:
            kind, key, value = r
            if kind not in KINDS:
                raise ValueError(f"unknown row kind {kind!r}")
            _check_ident(key, "key", KEY_MAX)
            enc = _enc(value)
            last.pop((kind, key), None)  # re-insert so the row sits at its last position
            last[(kind, key)] = enc
        checked = [(kind, key, enc) for (kind, key), enc in last.items()]
        con = self._con()
        con.execute("BEGIN IMMEDIATE")
        try:
            seq, wrote = self._write(con, run, by, at, checked, undo_of=None, guard=None)
            if wrote and not undoable:
                con.execute("INSERT INTO undone (run, seq) VALUES (?, ?)", (run, seq))
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        return seq, bool(wrote)

    def _write(self, con, run, by, at, rows, undo_of, guard):
        """Write one delta; the caller holds a BEGIN IMMEDIATE transaction on ``con``.

        ``rows`` are (kind, key, encoded value), each (kind, key) once. The run's next seq is read
        and used inside that transaction. ``guard``, when given, is (target seq, {(kind, key):
        value the target wrote}): undo's protection of later writes. A row is written only if it
        still holds the target's value AND every later history entry on it is an undo or a delta
        an undo has consumed; otherwise it is skipped. Rows equal to the current value are skipped.
        Returns (seq, changed); with nothing changed no delta is written and seq is the head.
        """
        head = con.execute("SELECT COALESCE(MAX(seq), 0) FROM deltas WHERE run=?",
                           (run,)).fetchone()[0]
        seq = head + 1
        changed = []
        for kind, key, after in rows:
            got = con.execute("SELECT value FROM current WHERE run=? AND kind=? AND key=?",
                              (run, kind, key)).fetchone()
            before = got[0] if got else None
            if guard is not None:
                tseq, wrote = guard
                if before != wrote[(kind, key)]:
                    continue
                # Every later entry on this row must be an undo, or a delta an undo has consumed:
                # a plain later write (whatever its value: the ABA case) makes the row skipped.
                plain_later = con.execute(
                    "SELECT 1 FROM history h JOIN deltas d ON d.run=h.run AND d.seq=h.seq "
                    "WHERE h.run=? AND h.kind=? AND h.key=? AND h.seq>? AND d.undo_of IS NULL "
                    "AND NOT EXISTS (SELECT 1 FROM undone u WHERE u.run=h.run AND u.seq=h.seq) "
                    "LIMIT 1", (run, kind, key, tseq)).fetchone()
                if plain_later:
                    continue
            if before == after:
                continue
            changed.append((kind, key, before, after))
        if not changed:
            return head, False
        con.execute("INSERT INTO deltas (run, seq, at, by, undo_of) VALUES (?,?,?,?,?)",
                    (run, seq, at, by, undo_of))
        for ord_, (kind, key, before, after) in enumerate(changed):
            con.execute("INSERT INTO history (run, seq, ord, kind, key, before, after) "
                        "VALUES (?,?,?,?,?,?,?)", (run, seq, ord_, kind, key, before, after))
            if after is None:
                con.execute("DELETE FROM current WHERE run=? AND kind=? AND key=?",
                            (run, kind, key))
            else:
                con.execute("INSERT INTO current (run, kind, key, value, by, at, seq) "
                            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(run, kind, key) DO UPDATE SET "
                            "value=excluded.value, by=excluded.by, at=excluded.at, seq=excluded.seq",
                            (run, kind, key, after, by, at, seq))
        return seq, bool(changed)

    def undo_last(self, run: str, by: str, expect: int | None = None) -> int | None:
        """Undo ``by``'s own last delta, as a NEW delta; never restores a snapshot.

        The target is ``by``'s newest delta that is not itself an undo and has not already been
        consumed by an undo, so repeated undos walk back through this user's own changes. Other
        users' deltas are never targets. ``by`` is NFC-normalised like every name.

        A later write is never clobbered silently. A row is reverted only while (a) it still holds
        the value the target wrote and (b) every later history entry on it is an undo delta or a
        delta an undo has consumed. Any other later write to the row, by anyone and whatever value
        it wrote (x=1 rewritten to 1 after a detour through 2 still counts: the ABA case), makes
        the row SKIPPED; that write stands, and the rest of the delta is undone. (b) is what lets
        a user undo twice in a row: undoing their newer delta writes the row back, and that undo
        does not block undoing the older one.
        Choosing the target, the check and the write share one BEGIN IMMEDIATE transaction.

        Returns:
          * the new sequence number when the undo changed at least one row;
          * 0 when the target was consumed but every row had been overridden, so nothing changed:
            NO delta and NO history row is written (head unchanged); the target is recorded in
            ``undone`` so the next undo reaches the delta before it;
          * None when ``by`` has nothing left to undo (nothing is written).
        ``expect``: when given and ``by``'s newest undoable delta is another
        one (a second tab of the same name wrote since), raises UndoMoved with nothing written or consumed.
        """
        _check_ident(run, "run")
        by = check_name(by)
        con = self._con()
        con.execute("BEGIN IMMEDIATE")
        try:
            target = con.execute(
                "SELECT seq FROM deltas d WHERE run=? AND by=? AND undo_of IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM undone u WHERE u.run=d.run AND u.seq=d.seq) "
                "ORDER BY seq DESC LIMIT 1", (run, by)).fetchone()
            if target is None:
                con.execute("COMMIT")
                return None
            tseq = target[0]
            if expect is not None and tseq != expect:
                con.execute("COMMIT")      # nothing written, nothing consumed
                moved = tseq
            else:
                moved = None
                hist = con.execute("SELECT kind, key, before, after FROM history "
                                   "WHERE run=? AND seq=? ORDER BY ord", (run, tseq)).fetchall()
                rows = [(kind, key, before) for kind, key, before, _a in hist]
                wrote = {(kind, key): after for kind, key, _b, after in hist}
                seq, changed = self._write(con, run, by, _now(), rows, undo_of=tseq,
                                           guard=(tseq, wrote))
                con.execute("INSERT INTO undone (run, seq) VALUES (?, ?)", (run, tseq))
                con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        if moved is not None:
            raise UndoMoved(moved)
        return seq if changed else 0

    # -- reads --------------------------------------------------------------------------

    def head(self, run: str) -> int:
        """The run's newest sequence number; 0 when nothing has been written."""
        return self._con().execute("SELECT COALESCE(MAX(seq), 0) FROM deltas WHERE run=?",
                                   (run,)).fetchone()[0]

    def authors(self, run: str) -> set[str]:
        """Every name that has written to the run (a delta's `by`): the names a team note's "— <name>" can carry."""
        return {by for (by,) in self._con().execute("SELECT DISTINCT by FROM deltas WHERE run=?", (run,))}

    def current(self, run: str) -> dict[tuple[str, str], dict]:
        """The live value of every row: {(kind, key): {value, by, at, seq}}. Tombstones absent."""
        out = {}
        for kind, key, value, by, at, seq in self._con().execute(
                "SELECT kind, key, value, by, at, seq FROM current WHERE run=?", (run,)):
            out[(kind, key)] = {"value": _dec(value), "by": by, "at": at, "seq": seq}
        return out

    def snapshot(self, run: str, since: int | None = None) -> tuple:
        """(head, current, the history rows after ``since`` or None) read in ONE read transaction, so the three agree:
        WAL gives the transaction one snapshot of the file, whatever a writer commits meanwhile."""
        if since is not None and (not isinstance(since, int) or isinstance(since, bool)):
            raise TypeError(f"since must be an int, got {type(since).__name__}")
        con = self._con()
        con.execute("BEGIN")
        try:
            h = self.head(run)
            cur = self.current(run)
            changes = None if since is None else self.since(run, since)
        finally:
            con.execute("COMMIT")
        return h, cur, changes

    def history_snapshot(self, run: str) -> tuple:
        """(head, current, every history row, the seqs of undo deltas), read in ONE read transaction (
        a seal credits each standing row to the writer of its value, and an undo restores a value it did not write)."""
        con = self._con()
        con.execute("BEGIN")
        try:
            h = self.head(run)
            cur = self.current(run)
            hist = self.since(run, 0)
            undos = {s for (s,) in con.execute("SELECT seq FROM deltas WHERE run=? AND undo_of IS NOT NULL", (run,))}
        finally:
            con.execute("COMMIT")
        return h, cur, hist, undos

    def since(self, run: str, seq: int) -> list[dict]:
        """Every history row after ``seq``, in order: {seq, at, by, kind, key, before, after}.

        ``seq`` must be an int (not a bool, str or None): a poller passing "0" would otherwise
        compare as text and silently get the wrong rows.
        """
        if not isinstance(seq, int) or isinstance(seq, bool):
            raise TypeError(f"seq must be an int, got {type(seq).__name__}")
        return [{"seq": s, "at": at, "by": by, "kind": kind, "key": key,
                 "before": _dec(before), "after": _dec(after)}
                for s, at, by, kind, key, before, after in self._con().execute(
                    "SELECT h.seq, d.at, d.by, h.kind, h.key, h.before, h.after "
                    "FROM history h JOIN deltas d ON d.run=h.run AND d.seq=h.seq "
                    "WHERE h.run=? AND h.seq>? ORDER BY h.seq, h.ord", (run, seq))]
