"""The team review's configuration: environment variables read once, when the server starts.

AER_TEAM=1 (or true/yes) turns the team layer on; unset, empty, 0, false or no leaves the review server exactly as it
was; any other value refuses to start.
AER_TEAM_PASSCODE is the team passcode (8 characters or more), AER_TEAM_HOSTS the comma list of host:port the
team's browsers will type, AER_TEAM_BIND the address to listen on (default 127.0.0.1). A bind other than loopback
refuses to start without a passcode and hosts. No refusal sentence ever repeats the passcode.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Mapping

LOOPBACK_BINDS = frozenset(("127.0.0.1", "::1", "localhost"))
MIN_PASSCODE = 8
TRUTHY = frozenset(("1", "true", "yes"))
FALSY = frozenset(("", "0", "false", "no"))
_HOST = re.compile(r"^(\[[0-9a-f:.]+\]|[a-z0-9]([a-z0-9.-]*[a-z0-9])?)(:(\d{1,5}))?$")


def team_on(value) -> bool:
    """AER_TEAM as a word: True for 1/true/yes, False for unset/empty/0/false/no (any case), else SystemExit."""
    v = (value or "").strip().lower()
    if v in FALSY:
        return False
    if v in TRUTHY:
        return True
    raise SystemExit("AER_TEAM must be 1, true or yes (team review on) or 0, false, no or empty (off); "
                     "the server has not started.")


def _hosts(raw: str) -> frozenset:
    """AER_TEAM_HOSTS as a set of host:port. A bare host is the default port (80 or 443)."""
    out = set()
    for h in (x.strip().lower() for x in raw.split(",")):
        if not h:
            continue
        m = _HOST.match(h)
        if m is None or (m.group(4) is not None and not 0 < int(m.group(4)) < 65536):
            raise SystemExit(f"AER_TEAM_HOSTS names {h!r}, which is not host:port (a bare host only for the default "
                             "port 80 or 443); the server has not started.")
        if m.group(4) is not None and m.group(4).startswith("0"):     # final review T1
            raise SystemExit(f"AER_TEAM_HOSTS names {h!r}, whose port has a leading zero; a browser never sends one, "
                             f"so write it as {m.group(1)}:{int(m.group(4))}. The server has not started.")
        out.add(h)
    return frozenset(out)


@dataclass(frozen=True)
class TeamConfig:
    passcode: str
    hosts: frozenset  # of "host:port", as the browser sends Host
    bind: str
    db_path: str

    def __repr__(self) -> str:                   # never the passcode, in a traceback or a log line
        return f"TeamConfig(passcode=<hidden>, hosts={sorted(self.hosts)!r}, bind={self.bind!r}, db_path={self.db_path!r})"

    __str__ = __repr__

    @classmethod
    def from_env(cls, environ: Mapping[str, str], out_dir: str) -> "TeamConfig | None":
        if not team_on(environ.get("AER_TEAM")):
            return None
        passcode = (environ.get("AER_TEAM_PASSCODE") or "").strip()
        hosts = _hosts(environ.get("AER_TEAM_HOSTS") or "")
        bind = (environ.get("AER_TEAM_BIND") or "").strip() or "127.0.0.1"
        if bind not in LOOPBACK_BINDS:
            missing = [n for n, v in (("AER_TEAM_PASSCODE", passcode), ("AER_TEAM_HOSTS", hosts)) if not v]
            if missing:
                raise SystemExit(f"AER_TEAM_BIND={bind} opens this review to other computers, so the server needs "
                                 f"{' and '.join(missing)} set before it starts; it has not started.")
        if not passcode:
            raise SystemExit("AER_TEAM=1 needs a team passcode: set AER_TEAM_PASSCODE (8 characters or more); "
                             "the server has not started.")
        if len(passcode) < MIN_PASSCODE:
            raise SystemExit(f"AER_TEAM_PASSCODE is shorter than {MIN_PASSCODE} characters; choose a longer one. "
                             "The server has not started.")
        return cls(passcode, hosts, bind, os.path.join(out_dir, "team.sqlite"))
