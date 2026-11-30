"""Local notes for custom-flow steps that have no Applitools session.

Kept with the record, not in Applitools. One JSON file per run.
"""
import json
import os
import re
import tempfile
import threading
import uuid
from datetime import datetime, timezone

# Bug / Comment. A local copy of demo_serve.NOTE_GROUPS (demo_serve is heavy and
# absent from packages); tests/test_flow_notes.py pins the two equal.
NOTE_GROUPS = ("mismatching", "remarks")
_UNREADABLE = "flow notes file cannot be read"
_LOCK = threading.Lock()   # change is read-modify-write; one lock serialises it in this process
_FIELDS = ("id", "step", "group", "caption")


def path_for(out_dir, run):
    if not isinstance(run, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", run):
        raise ValueError("run id must be letters, digits, _ or -")
    return os.path.join(out_dir, "flow-notes-%s.json" % run)


def load(out_dir, run):
    p = path_for(out_dir, run)
    if not os.path.exists(p):
        return []
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        raise ValueError(_UNREADABLE)
    if not isinstance(data, list) or not all(isinstance(n, dict) and all(k in n for k in _FIELDS) for n in data):
        raise ValueError(_UNREADABLE)
    return data


def _write(out_dir, run, notes):
    p = path_for(out_dir, run)
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=".flow-notes-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(notes, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def change(out_dir, run, step, op, note):
    with _LOCK:
        return _change(out_dir, run, step, op, note)


def _change(out_dir, run, step, op, note):
    if op not in ("create", "edit", "delete"):
        raise ValueError("unknown operation: %r" % (op,))
    if not isinstance(note, dict):
        raise ValueError("note must be an object")
    notes = load(out_dir, run)
    nid = note.get("id")
    if op == "delete":
        if not any(n.get("id") == nid for n in notes):
            raise ValueError("unknown note id")
        notes = [n for n in notes if n.get("id") != nid]
        _write(out_dir, run, notes)
        return notes
    caption = note.get("caption")
    if not isinstance(caption, str):
        raise ValueError("caption must be text")
    caption = caption.strip()
    if not caption:
        raise ValueError("caption is empty")
    group = note.get("group")
    if group not in NOTE_GROUPS:
        raise ValueError("group must be one of %s" % ", ".join(NOTE_GROUPS))
    if op == "create":
        notes.append({"id": uuid.uuid4().hex, "step": step, "group": group,
                      "caption": caption, "at": _now()})
    else:
        for n in notes:
            if n.get("id") == nid:
                n.update(group=group, caption=caption, at=_now())
                break
        else:
            raise ValueError("unknown note id")
    _write(out_dir, run, notes)
    return notes
