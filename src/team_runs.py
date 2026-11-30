"""The team review's run registry: every run is served under its own prefix,
`/r/<run>/`, from its own `Served`, so opening a run in one browser never changes what another browser sees.

`Registry(out_dir, make_served)` hands out one `Served` per built run, made the first time it is asked for and kept,
so a run's busy lock, running job and speed state are that run's alone. `ensure` builds a run's page (through
`open_runs.prepare` and `open_runs.build`) only when it has never been built; `rebuild` replaces a built page in place
for the front core, which allows that only when nobody has the run open. Both hold the
run's `rebuild_lock`, which 's run-wide actions share, so a run is built one thing at a time.

A run key is `[0-9a-f]{8}(-{1,3}[A-Za-z0-9]+)*` or it names no run: no dot and no slash, so nothing outside `out/`
can be reached through it. No `.review-<run>.json` record is written (spec R-M2: the hosted server is one process).
"""
from __future__ import annotations

import os
import re
import threading
from typing import Callable

RUN_KEY = re.compile(r"[0-9a-f]{8}(-{1,3}[A-Za-z0-9]+)*")   # 1a2b3c4d--20261008T213146Z, 1a2b3c4d-head

NO_RUN = "There is no run {run} in this review's run list."
BUILDING = "This run's page is being built or rebuilt now. Wait for it to finish, then open it."
NOT_SERVED = "The run's page was built but could not be served."
# a run-wide action holds its run's rebuild lock, and the lock remembers who took it and for what, so a
# second action on that run is refused by name ("Sam is running Check links.")
RUNNING = "{who} is running {what}."
# with no presence source, nobody can say who has a run open, so no built page is built again. 's
# team_core.Team wires its presence in (attach_presence), so a team server names who has the run open instead
NO_PRESENCE = ("This run's page is already built, and this server cannot yet tell who has it open, so it is not built "
               "again. Open it as it is.")


def valid(run) -> bool:
    return isinstance(run, str) and RUN_KEY.fullmatch(run) is not None


class Refused(Exception):
    """A build that did not happen or did not succeed: the HTTP code and JSON body the open answers with."""

    def __init__(self, code: int, body: dict):
        super().__init__(code, body)
        self.code, self.body = code, body


class Registry:
    def __init__(self, out_dir: str, make_served: Callable, env_path: str | None = None,
                 here: Callable[[str], list] | None = None):
        self.out_dir = os.path.abspath(out_dir)
        self.make_served = make_served
        self.env_path = env_path
        # who has a run open now (names seen in the last minute): 's presence; nobody until it is wired
        self.here = here
        self.presence = here is not None       # False: every rebuild of a built page is refused
        self.refresh_lock = threading.Lock()   # Refresh list runs one at a time for the whole server
        self._lock = threading.Lock()
        self._served: dict = {}
        self._rebuild: dict = {}
        self._holder: dict = {}                # run -> (name, what) while a named action holds its rebuild lock
        self._refresher = None                 # the name holding refresh_lock, when one was given

    def __repr__(self) -> str:
        return f"Registry({self.out_dir!r})"

    def page_dir(self, run: str) -> str:
        return os.path.join(self.out_dir, f"review-{run}")

    def get(self, run):
        """The run's Served when its page is built, else None (never builds)."""
        if not valid(run) or not os.path.isfile(os.path.join(self.page_dir(run), "notes-targets.json")):
            return None
        with self._lock:
            got = self._served.get(run)
            if got is None:
                try:
                    got = self.make_served(self.page_dir(run))
                except (OSError, ValueError, KeyError, TypeError):
                    return None                # a page whose notes targets cannot be read is never served
                self._served[run] = got
            return got

    def rebuild_lock(self, run: str) -> threading.Lock:
        with self._lock:
            return self._rebuild.setdefault(run, threading.Lock())

    def take(self, run: str, name: str, what: str):
        """Take `run`'s rebuild lock for `name`'s `what` without waiting: None once held, else the refusal sentence
        naming who holds it (or BUILDING when an Open's build holds it, which names nobody). `give` releases it."""
        lock = self.rebuild_lock(run)
        if not lock.acquire(blocking=False):
            return self.running(run)
        with self._lock:
            self._holder[run] = (name, what)
        return None

    def give(self, run: str) -> None:
        with self._lock:
            self._holder.pop(run, None)
        self.rebuild_lock(run).release()

    def running(self, run: str) -> str:
        """The sentence a refused action on `run` reads: who is running what there, else BUILDING."""
        with self._lock:
            held = self._holder.get(run)
        return RUNNING.format(who=held[0], what=held[1]) if held else BUILDING

    def take_refresh(self, name=None):
        """Take the server-wide refresh_lock without waiting: None once held, else the refusal sentence naming who
        holds it (None as the sentence's who when nobody was named: the caller keeps its own words)."""
        if not self.refresh_lock.acquire(blocking=False):
            with self._lock:
                who = self._refresher
            return RUNNING.format(who=who, what="Refresh list") if who else ""
        with self._lock:
            self._refresher = name
        return None

    def give_refresh(self) -> None:
        with self._lock:
            self._refresher = None
        self.refresh_lock.release()

    def served_all(self) -> list:
        """Every run's Served made so far (Quit stops each one's speed worker)."""
        with self._lock:
            return list(self._served.values())

    def known(self) -> list:
        """The run keys a team review can serve, sorted: every run file's in out/, and every built page's."""
        import open_runs
        keys = {open_runs.bundle_key(n) for n in open_runs.bundle_names(self.out_dir)}
        try:
            keys |= {d[len("review-"):] for d in os.listdir(self.out_dir) if d.startswith("review-")
                     and os.path.isfile(os.path.join(self.out_dir, d, "notes-targets.json"))}
        except OSError:
            pass
        return sorted(k for k in keys if valid(k))

    def attach_presence(self, here: Callable[[str], list]) -> None:
        """Wire the team's presence in, unless a source was given at construction: from now on a rebuild is
        refused by name while anyone has the run open, and goes ahead when nobody does."""
        if self.here is None:
            self.here = here
            self.presence = True

    def who(self, run) -> list:
        """The names that have `run` open now; raises Refused when this registry has no presence source."""
        if not self.presence:
            raise Refused(409, {"error": NO_PRESENCE, "busy": True})
        return [str(n) for n in self.here(run)]

    def building(self) -> bool:
        """Whether any run's page is being built or rebuilt, a run-wide action holds a run, or the run list is
        being refreshed, now: Quit and Restart wait for it."""
        with self._lock:
            locks = list(self._rebuild.values())
        return self.refresh_lock.locked() or any(lk.locked() for lk in locks)

    def bundle(self, run):
        import open_runs
        return open_runs.bundle_for_key(self.out_dir, run) if valid(run) else None

    def ensure(self, run, job_emit=None, prod=None, mig=None, allow_incomplete=False, job=None):
        """The run's Served, its page built first only if it was never built. Raises Refused."""
        got = self.get(run)
        if got is not None:
            return got
        return self._build(run, job_emit, prod, mig, allow_incomplete, job, rebuild=False)

    def rebuild(self, run, job_emit=None, prod=None, mig=None, allow_incomplete=False, job=None):
        """Build a built run's page again and serve it from the same Served. Raises Refused; always, with no presence
        source."""
        if not self.presence:
            raise Refused(409, {"error": NO_PRESENCE, "busy": True})
        return self._build(run, job_emit, prod, mig, allow_incomplete, job, rebuild=True)

    def _build(self, run, job_emit, prod, mig, allow_incomplete, job, rebuild):
        import open_runs as om
        name = self.bundle(run)
        if name is None:
            raise Refused(404, {"error": NO_RUN.format(run=run)})
        lock = self.rebuild_lock(run)
        if not lock.acquire(blocking=False):
            raise Refused(409, {"error": self.running(run), "busy": True})
        try:
            if not rebuild:
                got = self.get(run)
                if got is not None:            # built by another open between the check and the lock
                    return got
            code, prepared = om.prepare(self.out_dir, name, prod, mig, allow_incomplete=allow_incomplete)
            if code is not None:
                raise Refused(code, prepared)
            code, body = om.build(prepared, env_path=self.env_path, job=job or om.Job(job_emit))
            if code != 200:
                raise Refused(code, body)
            got = self.get(run)
            if got is None:
                raise Refused(500, {"error": NOT_SERVED})
            if rebuild:
                try:
                    got.swap(body["page_dir"], name)
                except (OSError, ValueError, KeyError, TypeError):
                    raise Refused(500, {"error": NOT_SERVED}) from None
            return got
        finally:
            lock.release()
