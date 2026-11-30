"""The sealed copies of a run: finalized files kept beside the tool, in `out/finalized-<run>/`.

From the menu, a run opens as its sealed record or as the editable
review page. The menu can offer the sealed one only if it can SEE it, and a file the browser dropped
into Downloads is invisible to it (another folder, another machine, renamed, deleted) -- so Finalize
keeps a copy here through the served page's `/api/finalized` route, and `tools/build-finalized.sh`
already writes its `final.html` here. This module is the one place that knows the folder, the
sidecar and the rule for keeping a copy.

Two honesty rules, both pinned in `tests/test_sealed.py`:

- **A copy is kept only when its bytes match the fingerprint the page computed.** The whole FIN task
  exists so the SHA-256 the sender was shown is the SHA-256 of the file; a copy whose bytes differ
  from the one claimed is refused, not "kept with a warning".
- **What the menu prints beside a copy is what was recorded, never a guess.** The sidecar
  (`<name>.json`) carries when, who, size and fingerprint. A copy with no sidecar (the headless
  tool's `final.html`) is listed with the file's own time and "not recorded" for the signer. A copy
  whose bytes no longer match its own sidecar is listed as changed since it was finalized -- the
  menu does not hide it, and it does not pretend it is the file that was issued.
"""
import dataclasses
import datetime
import hashlib
import json
import os
import re

#: A kept copy's name: a plain filename ending in .html. No separators, no traversal. The page
#: downloads `migration-check-<run>-final.html` (name_for); anything else that fits is accepted.
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]*\.html$")


class BadName(ValueError):
    """The name would not stay inside the run's folder, or is not an .html file."""


@dataclasses.dataclass
class Sealed:
    path: str
    name: str
    bytes: int
    sha256: str      # of the bytes on disk, always -- never copied from a sidecar
    at: str          # ISO-8601 UTC, "Z"; the sidecar's, else the file's own time
    signer: str      # the sidecar's, else "not recorded"
    altered: bool = False   # the bytes no longer match the fingerprint recorded beside them


def dir_for(out_dir, prefix):
    return os.path.join(out_dir, f"finalized-{prefix}")


def _sha_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _utc(ts=None):
    dt = (datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc) if ts is not None
          else datetime.datetime.now(datetime.timezone.utc))
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_json(path):
    try:
        with open(path) as fh:
            obj = json.load(fh)
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def list_sealed(out_dir, prefix):
    """Every sealed copy of this run, newest first. Empty when there is none.

    Every .html file in the run's folder is a copy. Its facts come from its sidecar when there is
    one; from `finalize.json` (the headless tool's receipt) when that names the file; and from the
    file itself otherwise. The fingerprint is always re-computed from the bytes on disk, and
    `altered` says whether a recorded fingerprint disagrees with it.
    """
    d = dir_for(out_dir, prefix)
    if not os.path.isdir(d):
        return []
    receipt = _read_json(os.path.join(d, "finalize.json")) or {}
    out = []
    for fn in sorted(os.listdir(d)):
        path = os.path.join(d, fn)
        if not fn.lower().endswith(".html") or not os.path.isfile(path):
            continue
        sha = _sha_file(path)
        at, signer, recorded = _utc(os.path.getmtime(path)), "not recorded", None
        side = _read_json(path + ".json")
        if side:
            at = str(side.get("at") or at)
            signer = str(side.get("signer") or "not recorded")
            recorded = side.get("sha256")
        elif os.path.basename(str(receipt.get("out") or "")) == fn:
            recorded = receipt.get("file_sha256")
        out.append(Sealed(path=path, name=fn, bytes=os.path.getsize(path), sha256=sha, at=at,
                          signer=signer, altered=bool(recorded) and str(recorded).lower() != sha))
    out.sort(key=lambda s: (s.at, s.name), reverse=True)
    return out


def _pretty_size(n):
    if n >= 1_048_576:
        return f"{n / 1_048_576:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


def when_text(at):
    """`2026-10-01T14:24:00Z` -> `2026-10-01 14:24 UTC`; anything else is printed as it is."""
    m = re.match(r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})", at or "")
    return f"{m.group(1)} {m.group(2)} UTC" if m else (at or "time not recorded")


def describe(s):
    """One line for a menu row: what it is, when, who, how big, which bytes -- and read-only."""
    line = (f"Sealed record · locked copy saved {when_text(s.at)} by {s.signer} · {_pretty_size(s.bytes)}"
            f" · SHA-256 {s.sha256[:8]}… · read-only")
    if s.altered:
        line += " · CHANGED SINCE it was saved: its bytes no longer match the fingerprint kept beside it"
    return line


_KINDS = {"migration": "migration-check-{}-final.html", "flow": "flow-record-{}-final.html"}


def name_for(prefix, kind="migration"):
    """The one finalized copy a run keeps: no date, no " (n)" -- each Finalize writes over it.

    `kind` is the run kind; an unknown kind raises ValueError rather than borrowing the migration name."""
    if kind not in _KINDS:
        raise ValueError(f"Unknown run kind {kind!r}; expected one of {sorted(_KINDS)}.")
    return _KINDS[kind].format(prefix)


def record(out_dir, prefix, name, data, signer, sha256, kind="migration", source=None):
    """Keep a run's finalized copy and its sidecar, writing over the copy kept before. Returns the Sealed row.

    "finalize must overwrite the existing file". The copy is always `name_for(prefix)`;
    `name` -- the page's download name, which carries the day and Chrome's " (n)" -- is only checked.
    Refuses (ValueError) when the bytes' SHA-256 is not `sha256`, the fingerprint the page computed
    and showed the sender: nothing is written and the kept copy stays as it was. Refuses (BadName) a
    name that is not a plain .html filename. The file and sidecar are each replaced whole (os.replace).
    `source`, when given, is the fetch the copy was built from (the served page's key); the sidecar keeps it.
    """
    if not isinstance(name, str) or not _NAME.match(name) or ".." in name:
        raise BadName("The copy's name must be a plain filename ending in .html.")
    got = hashlib.sha256(data).hexdigest()
    if got != str(sha256 or "").strip().lower():
        raise ValueError(f"The copy's fingerprint ({got[:12]}…) is not the one the page computed "
                         f"({str(sha256 or '')[:12] or 'none'}…); nothing was kept.")
    d = dir_for(out_dir, prefix)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, name_for(prefix, kind))
    side = {"name": os.path.basename(path), "bytes": len(data), "sha256": got, "at": _utc(),
            "signer": str(signer or "").strip() or "not recorded"}
    if source is not None:
        side["source"] = source
    with open(path + ".tmp", "wb") as fh:
        fh.write(data)
    with open(path + ".json.tmp", "w") as fh:
        json.dump(side, fh, indent=1)
    os.replace(path + ".tmp", path)
    os.replace(path + ".json.tmp", path + ".json")
    return Sealed(path=path, name=side["name"], bytes=side["bytes"], sha256=got, at=side["at"],
                  signer=side["signer"], altered=False)
