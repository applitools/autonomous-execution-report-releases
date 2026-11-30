"""What each custom-flow step set, sent, got back and returned, as the record prints it.

Pure Python, no rendering. The fetcher (`fetch_run.project_step_values`) keeps a step's reported values on its
row under `values` and masks every secret before the bundle is written; this module only turns them into
summary lines, value blocks, Ran as text and "used later as" names. It re-runs and re-derives nothing:
a masked string already reads "(secret, not shown)" and is printed as given.

Values are keyed by (test_id, ui_step), because ui_step restarts at 1 in every test.
"""
import json
import re
from typing import Iterable

import execution_report as er
from fetch_run import SECRET_TEXT

REPORTED = "reported by Applitools"
SUMMARY_MAX = 100       # a summary line longer than this is cut, and the value gets a block
PDF_COLS = 90
PDF_LINES = 40
_CUT = "…"
_USED = " · used later as "

_IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
#: A later step's AUTHORED text naming this kind of step's result. Never the as-run text.
_REFERS = {"http": (re.compile(r"\{\s*response\b", re.I), "response"),
           "js_result": (re.compile(r"\{\s*js-result\b", re.I), "js-result")}

DEFINITIONS = [
    ("Returned", "value",
     "What the step returned, reported by Applitools: an HTTP request step's response status and body, or a "
     "JavaScript step's result. This record re-runs and re-derives nothing."),
    ("Set", "value",
     "A variable the step assigned, with the value Applitools reported for it, under the name Applitools reported. A "
     "value Applitools marks secret prints as \"(secret, not shown)\". The line is omitted where the step's own "
     "printed text already sets that variable to the same value."),
    ("Sent", "value",
     "The request an HTTP request step sent, reported by Applitools: its address, with any user name and password "
     "removed, and its body. Headers and cookies are not kept."),
    ("Ran as", "value",
     "The step's text with its variables filled in, as Applitools reported running it. Printed only where it "
     "differs from the text the step was written with; a step that did not run has none."),
    ("used later as", "value",
     "The name a later step's own text uses for this step's result: {response…} for an HTTP request, "
     "{js-result} for JavaScript. Printed only where a later step in the same test refers to it."),
]


def compact(value) -> str:
    """One line: a string JSON-quoted, an object `{ ref: "Q-1", premium: "42" }`, an array `[a, b]`."""
    if isinstance(value, dict):
        if not value:
            return "{}"
        parts = [f"{k if _IDENT_RE.match(str(k)) else json.dumps(str(k), ensure_ascii=False)}: {compact(v)}"
                 for k, v in value.items()]
        return "{ " + ", ".join(parts) + " }"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(compact(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False)


class _Lossy(ValueError):
    """Re-serialising this text would drop or alter something that was sent."""


def _pairs(pairs):
    if len({k for k, _v in pairs}) != len(pairs):
        raise _Lossy("duplicate key")
    return dict(pairs)


def _number(text):
    """A number whose text json.dumps would print differently (170.00, 1E2, 1e400) is not re-serialised."""
    value = float(text) if any(c in text for c in ".eE") else int(text)
    if json.dumps(value) != text:
        raise _Lossy(text)
    return value


def _constant(text):
    raise _Lossy(text)


def pretty(value, from_string=False) -> str:
    """Indented JSON. With from_string, a string is parsed first and printed verbatim when it is not JSON, or when
    re-serialising it would drop a key or change a number's text."""
    if from_string and isinstance(value, str):
        try:
            value = json.loads(value, object_pairs_hook=_pairs, parse_float=_number, parse_int=_number,
                               parse_constant=_constant)
        except ValueError:                          # _Lossy is a ValueError, as is not-JSON
            return value
    return json.dumps(value, indent=2, ensure_ascii=False)


def byte_size(value) -> int:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return len(text.encode("utf-8"))


def cut_block(text: str, cols: int = PDF_COLS, limit: int = PDF_LINES) -> tuple:
    """(kept, was_cut): every line hard-wrapped at `cols`, then the first `limit` wrapped lines kept."""
    wrapped = []
    for line in str(text).split("\n"):
        wrapped += [line[i:i + cols] for i in range(0, len(line), cols)] or [""]
    return "\n".join(wrapped[:limit]), len(wrapped) > limit


def _cut(line):
    return line if len(line) <= SUMMARY_MAX else line[:SUMMARY_MAX] + _CUT


def _did_not_run(row):
    """Skipped, not run, or not reported: the record's own classification (er.STATUS_WORDS, as flow_view reads it).
    Such a step prints neither values nor Ran as, whatever Applitools put on its row. Aborted and failed keep theirs."""
    word = er.STATUS_WORDS.get(str(row.get("status") or "").strip().lower(), er.NOT_REPORTED)
    return word in (er.SKIPPED, er.NOT_REPORTED)


def _ran_as(row):
    run = row.get("instruction_as_run")
    if run is None or not str(run).strip():         # not reported, or the step did not run: nothing to print
        return None
    return run if str(run).strip() != str(row.get("instruction") or "").strip() else None


def _used_later(rows, i, kind):
    """The name a later row of the same test uses for row i's result, before the next step of the same kind."""
    rx, name = _REFERS[kind]
    for later in rows[i + 1:]:
        if rx.search(str(later.get("instruction") or "")):  # the next same-kind step's own text binds here too
            return name
        if kind in (later.get("values") or {}):
            return None
    return None


_SET_RE = re.compile(r"""^\s*set\s+(\S+)\s*(?:=|\bto\b)\s*(?:"([^"]*)"|'([^']*)'|(-?\d+(?:\.\d+)?))\s*$""",
                     re.IGNORECASE)


def _stated(row, name, value):
    """True when the step's authored text is `set <name> = <literal>` naming this variable (case-insensitively:
    Applitools may report the name lower-cased) and that literal is the reported value, so a Set line would
    only repeat the row. A quoted literal matches a string value; a bare number matches the same digits."""
    m = _SET_RE.match(str(row.get("instruction") or ""))
    if not m or m.group(1).lower() != str(name).lower():
        return False
    quoted = m.group(2) if m.group(2) is not None else m.group(3)
    if quoted is not None:
        return isinstance(value, str) and value == quoted
    return isinstance(value, (str, int, float)) and not isinstance(value, bool) and str(value) == m.group(4)


def _entry(rows, i):
    row = rows[i]
    if _did_not_run(row):
        return {"ui_step": row["ui_step"], "lines": [], "blocks": [], "ran_as": None}
    vals = row.get("values") if isinstance(row.get("values"), dict) else {}
    lines, blocks, stated = [], [], []
    for v in vals.get("variables") or []:
        if not isinstance(v, dict) or not str(v.get("name") or "").strip():
            continue                                # an unnamed entry: nothing to print it under
        name = v.get("name")
        if v.get("secret"):
            lines.append(f"Set {name} = {SECRET_TEXT}")
            continue
        line = f"Set {name} = {compact(v.get('value'))}"
        said = _stated(row, name, v.get("value"))
        if len(line) > SUMMARY_MAX:
            blocks.append({"label": name, "name": name, "text": pretty(v.get("value")),
                           "bytes": byte_size(v.get("value")), **({"stated": True} if said else {})})
        lines.append(_cut(line))
        if said:                                    # the step's own text says it: marked, dropped only where
            stated.append(lines[-1])                # that text prints
    http = vals.get("http")
    if isinstance(http, dict):
        status = " ".join(str(http[k]) for k in ("status", "statustext") if http.get(k) is not None)
        if status:
            used = _used_later(rows, i, "http")
            lines.append(f"Returned {status}" + (_USED + used if used else ""))
        url, req, resp = http.get("url"), http.get("request_body"), http.get("response_body")
        if url is not None or req is not None:
            sent = ([f"To: {url}"] if url is not None else []) + ([pretty(req, from_string=True)] if req is not None
                                                                   else [])
            blocks.append({"label": "Sent", "name": "request", "text": "\n".join(sent),
                           "bytes": byte_size(req) if req is not None else 0})
        if resp is not None:
            blocks.append({"label": "Returned", "name": "response", "text": pretty(resp), "bytes": byte_size(resp)})
    if "js_result" in vals and vals["js_result"] is not None:
        js = vals["js_result"]
        line = f"Returned {compact(js)}"
        if len(line) > SUMMARY_MAX:
            blocks.append({"label": "Returned", "name": "js result", "text": pretty(js), "bytes": byte_size(js)})
        used = _used_later(rows, i, "js_result")
        lines.append(_cut(line) + (_USED + used if used else ""))
    return {"ui_step": row["ui_step"], "lines": lines, "blocks": blocks, "ran_as": _ran_as(row),
            **({"stated": stated} if stated else {})}


def without_stated(entry):
    """The entry as printed under a row that also prints the step's authored text: its Set lines (and their blocks)
    that the text already states are dropped. None when nothing is left to print. Only a row whose text
    the record prints may call this; the PDF's inner flow steps keep their stated lines."""
    if not entry or not entry.get("stated"):
        return entry
    said = set(entry["stated"])
    out = {k: v for k, v in entry.items() if k != "stated"}
    out.update(lines=[ln for ln in entry["lines"] if ln not in said],
               blocks=[b for b in entry["blocks"] if not b.get("stated")])
    return out if out["lines"] or out["blocks"] or out["ran_as"] else None


def by_step(bundle) -> dict:
    """{(test_id, ui_step): entry} for every step with a summary line, a block or a Ran as text."""
    if not er.is_custom_flow(bundle):               # values and Ran as print only on a custom-flow record
        return {}
    tests = {}
    for r in bundle.get("step_statuses") or []:
        if isinstance(r, dict) and isinstance(r.get("ui_step"), int):
            tests.setdefault(r.get("test_id"), []).append(r)
    out = {}
    for tid, rows in tests.items():
        rows = sorted(rows, key=lambda r: r["ui_step"])
        for i in range(len(rows)):
            e = _entry(rows, i)
            if e["lines"] or e["blocks"] or e["ran_as"]:
                out[(tid, e["ui_step"])] = e
    return out


def for_method(method: dict, values: dict) -> dict:
    """The values a test's rows may print: none when its rows cannot be matched to executed steps (the record
    says execution order cannot be reconstructed), since a row's id is then not its ui_step. The PDF and the
    HTML both read this one predicate."""
    return values if method.get("rows_match_steps") else {}


def terms(entries: Iterable[dict]) -> set:
    """The definition terms the given entries print."""
    out = set()
    for e in entries:
        if not e:
            continue
        for line in e.get("lines") or []:
            out.add(line.split(" ", 1)[0])
            if _USED in line:
                out.add("used later as")
        out.update(b["label"] for b in e.get("blocks") or [] if b["label"] in ("Sent", "Returned"))
        if e.get("ran_as"):
            out.add("Ran as")
    return out & {t for t, _k, _m in DEFINITIONS}
