"""Marks <-> rows: the page's v3 marks blob cut into the team store's rows, and the rows put back together.

Hosted team review. With the team flag on the unit of write is ONE ROW, never
the whole `mig-marks:<run>` blob; the page still reads the v3 marks shape (`marksNow` in demo_page.html: issues,
blocks, pairs, pagesOut, unplaced, pageSigs, blockSigs, reopened), so the server projects its rows back into it.

Row kinds and keys (each value is the row's JSON; a tombstone, value None, removes the row):

  issue     "<ref>|<path>"          {"text": issue title}        one issue marked Not a problem on one page
  block     BLOCKS key              true                          one area mark
  pair      PAIRS key (left side)   the right side                one link
  out       page path               {by, at, why}                 one page left out (PAGES_OUT)
  unplaced  digest of the entry     the entry                     a mark this build could not place
  psig      "<ref>|<path>"          [by, at]                      the page mark's signature (pageSigs)
  bsig      BLOCKS key              [by, at]                      the area mark's signature (blockSigs)
  reopened  "page|<ref>|<path>" or "block|<BLOCKS key>"   [by, at, was by, was at]

`by`/`at` of the WRITE are the store's, per row. The v3 issue entry's single `by` (issues[i][3]) is the `by` of that
issue's newest row: the one who last changed any page of it. Lists come back in a canonical order (issues and their
paths in `run_meta`'s order, anything it does not name after it, sorted; every other list sorted by its key): the page
reads each list into a Set or Map, so the order it was written in carries nothing.
"""
from __future__ import annotations

import hashlib
import json

from team_store import Row

ROW_KINDS = ("issue", "block", "pair", "unplaced", "out", "psig", "bsig", "reopened")


def _canon(v) -> str:
    return json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _ref_path(ref, path) -> str:
    if not isinstance(ref, str) or not ref or "|" in ref:
        raise ValueError(f"an issue ref must be a non-empty string without '|': {ref!r}")
    if not isinstance(path, str) or not path:
        raise ValueError(f"a marked page needs a path: {path!r}")
    return f"{ref}|{path}"


def unplaced_key(entry) -> str:
    """An unplaced entry has no name of its own: its key is a digest of its canonical JSON."""
    return "u:" + hashlib.sha256(_canon(entry).encode("utf-8")).hexdigest()[:32]


def marks_row_list(m) -> list:
    """A v3 (or v2) marks blob as its rows, one (kind, key, value) per entry in the blob's own order, a repeated
    (kind, key) repeated: what marks_rows collapses (last wins) and a seal's check refuses."""
    m = m or {}
    out: list = []
    for ent in m.get("issues") or []:
        ref, text, paths = ent[0], ent[1], ent[2]
        for path in paths or []:
            out.append(("issue", _ref_path(ref, path), {"text": text}))
    for k in m.get("blocks") or []:
        out.append(("block", k, True))
    for a, b in m.get("pairs") or []:
        out.append(("pair", a, b))
    for e in m.get("pagesOut") or []:
        out.append(("out", e["path"], {k: v for k, v in e.items() if k != "path"}))
    for e in m.get("unplaced") or []:
        out.append(("unplaced", unplaced_key(e), e))
    for ref, by_path in (m.get("pageSigs") or {}).items():
        for path, sig in by_path.items():
            out.append(("psig", _ref_path(ref, path), sig))
    for k, sig in (m.get("blockSigs") or {}).items():
        out.append(("bsig", k, sig))
    reo = m.get("reopened") or {}
    for ref, by_path in (reo.get("pages") or {}).items():
        for path, four in by_path.items():
            out.append(("reopened", "page|" + _ref_path(ref, path), four))
    for k, four in (reo.get("blocks") or {}).items():
        out.append(("reopened", "block|" + k, four))
    return out


def marks_rows(m) -> dict:
    """A v3 (or v2) marks blob as {(kind, key): value}. The issue entries' `by` is not a row's value: it is the writer."""
    return {(kind, key): value for kind, key, value in marks_row_list(m)}


# --- a seal's check -------------------------------------------------------------

MARK_KEYS = frozenset(("v", "issues", "blocks", "pairs", "pagesOut", "unplaced", "pageSigs", "blockSigs", "reopened"))


def credit(current: dict, history: list, undos: set) -> dict:
    """The store's current rows with each row's `by` the writer of the value that stands, and `since` the seq they
    wrote it at: an undo restores a value someone else wrote, and it is theirs (an undo makes nobody a contributor).
    The writer is the newest history entry on the row, at or before the row's seq, that is not an undo and wrote that
    value; none found (never expected) credits nobody."""
    by_key: dict = {}
    for h in history:
        by_key.setdefault((h["kind"], h["key"]), []).append(h)
    out = {}
    for k, row in current.items():
        want = _canon(row["value"])
        who = since = None
        for h in reversed(by_key.get(k, ())):
            if h["seq"] <= row["seq"] and h["seq"] not in undos and h["after"] is not None and _canon(h["after"]) == want:
                who, since = h["by"], h["seq"]
                break
        out[k] = {**row, "by": who, "since": since}
    return out


def contributors(rows: dict) -> list:
    """Everyone whose marks stand in `rows` (credited, mark kinds only: never a claim, a Done or an event), in the order
    they first marked one of them."""
    first: dict = {}
    for (kind, _), row in rows.items():
        if kind in ROW_KINDS and row.get("by") is not None:
            first[row["by"]] = min(first.get(row["by"], row["since"]), row["since"])
    return sorted(first, key=lambda n: (first[n], n))


def foreign_marks(posted, rows: dict) -> str | None:
    """None when every entry of `posted` (a Finalize's final.marks) is one of the store's `rows` exactly, with the issue
    credited as the store credits it; else what is not. The page may leave entries out (left-out pages, hidden issues:
    finalData), never add or change one; a renumbered "index:<n>" ref is a change."""
    if not isinstance(posted, dict):
        return "the marks are not an object"
    if type(posted.get("v")) is not int or posted.get("v") != 3:
        return "the marks are not version 3"
    if set(posted) - MARK_KEYS:
        return f"the marks carry {sorted(set(posted) - MARK_KEYS)}"
    issues = posted.get("issues", [])
    if not isinstance(issues, list):
        return "issues is not a list"
    credited = {e[0]: e[3] for e in rows_to_marks(rows)["issues"]}
    refs = set()
    for e in issues:
        if not isinstance(e, list) or len(e) != 4 or not isinstance(e[2], list) or not e[2] \
                or not all(isinstance(p, str) for p in e[2]):
            return f"an issue entry is not [ref, text, [page paths], by]: {str(e)[:80]}"
        if not isinstance(e[0], str) or e[0] in refs:
            return f"issue {str(e[0])[:80]} is listed twice"
        refs.add(e[0])
        if e[0] not in credited or _canon(e[3]) != _canon(credited[e[0]]):
            return f"issue {e[0]} is credited to {e[3]!r}"
    try:
        listed = marks_row_list(posted)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return "the marks cannot be read as the page writes them"
    seen = set()
    for kind, key, value in listed:
        if (kind, key) in seen:
            return f"{kind} {key} is listed twice"
        seen.add((kind, key))
        got = rows.get((kind, key))
        if got is None or _canon(got["value"]) != _canon(value):
            return f"{kind} {key} is not the team's"
    return None


def subset_rows(posted, rows: dict) -> dict:
    """The store's (credited) rows a Finalize's final.marks stands for: the marks the file holds, once
    foreign_marks has found every one of them in `rows`."""
    return {(kind, key): rows[(kind, key)] for kind, key, _ in marks_row_list(posted) if (kind, key) in rows}


def out_at(v):
    """demo_page's outAt for a signature's time: "2026-10-21 10:00 UTC"; falsy is None; a time it cannot read is kept as
    text. A time with no zone is read as UTC (the page's browser would read it in its own zone; the page writes Z)."""
    if not v:
        return None
    from datetime import datetime, timezone
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return str(v)
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _four(v) -> list:
    return list(v) + [None] * (4 - len(v)) if isinstance(v, list) else [None] * 4


def _family(word):
    """A page's result word as the workbook reads it (review_workbook.legacy_state's renames), cut to its family:
    "Accepted", "Passed", or the word before its links qualifier."""
    if not isinstance(word, str):
        return None
    if word == "Differences":
        word = "Unresolved"
    elif word.startswith("Matched after review"):
        word = "Accepted" + word[len("Matched after review"):]
    elif word.startswith("Matched"):
        word = "Passed" + word[len("Matched"):]
    for fam in ("Accepted", "Passed"):
        if word.startswith(fam):
            return fam
    return word.split("; links", 1)[0]


BUG_OUTSIDE = "Bug outside flagged areas"

# The settled words a page prints, exactly (demo_page.html's REVIEWED/rwq and MW/mwq, demo_page.py's
# matched_word, links_qualifier); a word that only starts like one is not one
_LQ = ("not checked", "not compared", "not probed", "not settled")
_UNTEXT, _TXNC = "Passed in Applitools; page text not checked", "Passed (text not compared)"
_SETTLED = {"Accepted": "Accepted", **{f"Accepted; links {q}": "Accepted" for q in _LQ},
            "Passed": "Passed", _UNTEXT: "Passed", _TXNC: "Passed",
            "Passed in Applitools; page text and links not checked": "Passed",
            **{f"Passed in Applitools; links {q}": "Passed" for q in _LQ},
            **{f"{_UNTEXT}; links {q}": "Passed" for q in _LQ},
            **{f"Passed (text not compared; links {q})": "Passed" for q in _LQ}}


def _state_family(word):
    """A page state the view posts, cut to its family as _family does, but a settled word only when it is exactly one
    the page prints (after review_workbook.legacy_state's renames); any other word keeps its own (links qualifier
    aside), so it settles nothing."""
    if not isinstance(word, str):
        return None
    if word == "Differences":
        return "Unresolved"
    if word.startswith("Matched after review"):
        word = "Accepted" + word[len("Matched after review"):]
    elif word.startswith("Matched"):
        word = "Passed" + word[len("Matched"):]
    if word in _SETTLED:
        return _SETTLED[word]
    return word if word.startswith(("Accepted", "Passed")) else word.split("; links", 1)[0]


PAGES_UNREAD = "page states cannot be checked: pages.csv was not read"


def foreign_view(view, rows: dict, pages: dict | None = None) -> str | None:
    """None when a locked workbook's view (xlsxView) claims no state the store's `rows` do not hold; else
    what it claims. `pages` is the built page's pages.csv as {path: {"result", "issues": [ids]}} (None: not read).

      issues   "Not a problem" has a stored mark; its `by` (sigNames) names exactly the signers of its stored page
               marks ("name not given" for one with no signature); an Open issue carries no `by`.
      marks    a page mark row is a stored issue mark with its stored signature (by, and at as outAt says it); a
               Reopened row is a stored reopen with its by/at and the mark it lifted; an area row names its own BLOCKS
               key (`block`), which is stored, and carries that key's signature (or its reopen's).
      pages_out  each is a stored left-out page with its stored by/at/why, and every stored one on a page of the run
               is listed.
      pages    a page may read Accepted only where pages.csv's result (in today's words) is Unresolved, and
               Passed only where it is Passed or Unresolved: case-only issues are hidden by default and a source turned
               off hides its issues, so an honest page reads settled over issues no one marked. A page pages.csv calls
               Couldn't check, Not passed or anything else never reads settled; there its word is the result's (its
               links qualifier aside), and an Unresolved page may also read Bug outside flagged areas.
               Unresolved is never rounded. A settled word is one the page prints, exactly. Accepted
               on an Unresolved page needs a stored issue mark on that page (of an issue pages.csv lists there; a page
               listing none needs none): the page reads Accepted only once every issue is marked, and an area mark
               that settles an issue rolls up into an issue mark. Passed on an Unresolved page needs pages.csv's
               applitools_status to read Passed (Applitools passed it and a source of ours, now off, lifted it); a
               marked page Applitools left unsettled reads Accepted, never Passed. The status must read exactly
               Passed; where pages.csv has no applitools_status column (an older build), Passed over Unresolved is
               refused whatever marks the page holds. One stored mark of any listed issue is enough for Accepted
               (Hidden issues cannot be checked).
    An issue's signers are those of its stored marks on pages pages.csv lists it on (when `pages` is read): a
    mark on a path this build does not show the issue on (after Apply link rules, a rebuild) signs nothing here.
    With `pages` None (pages.csv unread) no page state can be checked, so a page in the Accepted/Passed family is
    refused (PAGES_UNREAD), never kept unchecked; the seal route refuses every locked workbook then.
    "Open", fewer mark rows and fewer issues are omissions, which the page may make."""
    if not isinstance(view, dict):
        return "the view is not an object"
    out = {key: r["value"] for (kind, key), r in rows.items() if kind == "out"}
    listed = view.get("pages_out", [])
    if not isinstance(listed, list):
        return "pages_out is not a list"
    seen = set()
    for e in listed:
        if not isinstance(e, dict) or e.get("path") not in out or e["path"] in seen:
            return f"a left-out page the team did not leave out: {str(e)[:80]}"
        seen.add(e["path"])
        v = out[e["path"]] if isinstance(out[e["path"]], dict) else {}
        if any(_canon(e.get(k)) != _canon(v.get(k)) for k in ("by", "at", "why")):
            return f"left-out page {e['path']} is not recorded so"
    if pages is not None and {p for p in out if p in pages} - seen:
        return "a page the team left out is not listed"
    marked: dict = {}
    for (kind, key) in rows:
        if kind == "issue":
            ref, path = key.split("|", 1)
            if path not in out and (pages is None or ref in (pages.get(path) or {}).get("issues", ())):
                sig = rows.get(("psig", key))
                marked.setdefault(ref, set()).add((_four(sig["value"])[0] if sig else None) or "name not given")
    for i in view.get("issues") or []:
        if not isinstance(i, dict) or i.get("status") not in ("Open", "Not a problem"):
            return f"an issue's status is not Open or Not a problem: {str(i)[:80]}"
        if i["status"] == "Open":
            if "by" in i:
                return f"open issue {i.get('id')} names a signer"
            continue
        names = marked.get(i.get("id"))
        if not names:
            return f"issue {i.get('id')} has no mark"
        if not isinstance(i.get("by"), str) or set(i["by"].split(", ")) != names:
            return f"issue {i.get('id')} is not signed {i.get('by')!r}"
    for m in view.get("marks") or []:
        if not isinstance(m, dict):
            return "a mark row is not an object"
        st, area = m.get("status"), m.get("area")
        by, at = _canon(m.get("by")), _canon(m.get("at"))
        if area is not None:
            k = m.get("block")
            if not isinstance(k, str) or ("block", k) not in rows and ("reopened", "block|" + k) not in rows:
                return f"an area row names no stored area mark: {str(k)[:80]}"
        if st in (None, "Not a problem"):
            if area is None:
                key = f"{m.get('id')}|{m.get('path')}"
                if ("issue", key) not in rows:
                    return f"no mark of {key}"
                sig = rows.get(("psig", key))
            else:
                if ("block", m["block"]) not in rows:
                    return f"no area mark {m['block']}"
                sig = rows.get(("bsig", m["block"]))
            want = _four(sig["value"]) if sig else [None] * 4
            if (by, at) != (_canon(want[0]), _canon(out_at(want[1]))):
                return f"the mark of {m.get('id')}|{m.get('path')} is not signed so"
        elif st == "Reopened":
            r = rows.get(("reopened", f"page|{m.get('id')}|{m.get('path')}" if area is None else "block|" + m["block"]))
            if r is None:
                return f"no reopen of {m.get('id')}|{m.get('path')}"
            v = _four(r["value"])
            was = m.get("was") if isinstance(m.get("was"), dict) else {}
            if (by, at, _canon(was.get("by")), _canon(was.get("at"))) != \
                    (_canon(v[0]), _canon(out_at(v[1])), _canon(v[2]), _canon(out_at(v[3]))):
                return f"the reopen of {m.get('id')}|{m.get('path')} is not signed so"
        else:
            return f"a mark row's status is {st!r}"
    if pages is None:                       # fail closed: a settled page word is a claim only pages.csv can back
        if any(isinstance(p, dict) and str(_state_family(p.get("state"))).startswith(("Accepted", "Passed"))
               for p in view.get("pages") or []):
            return PAGES_UNREAD
    else:
        for p in view.get("pages") or []:
            if not isinstance(p, dict) or p.get("path") not in pages:
                return f"a page the run does not have: {str(p)[:80]}"
            f = pages[p["path"]]
            fam, result = _state_family(p.get("state")), _family(f["result"])
            # A stored mark on this page, of an issue pages.csv lists here
            mark = any(("issue", f"{ref}|{p['path']}") in rows for ref in f.get("issues") or ())
            if fam == "Accepted":
                if result != "Unresolved":
                    return f"page {p['path']} reads Accepted, pages.csv {f['result']!r}"
                if f.get("issues") and not mark:
                    return f"page {p['path']} reads Accepted with no stored mark on it"
            elif fam == "Passed":
                if result not in ("Passed", "Unresolved"):
                    return f"page {p['path']} reads Passed, pages.csv {f['result']!r}"
                # re-review I: no applitools_status column, nothing shows Applitools passed it (marks make Accepted)
                if result == "Unresolved" and f.get("applitools") != "Passed":
                    return f"page {p['path']} reads Passed, pages.csv {f['result']!r} and Applitools did not pass it"
            elif not (fam == result or (p.get("state") == BUG_OUTSIDE and result == "Unresolved")):
                return f"page {p['path']} reads {p.get('state')!r}, pages.csv {pages[p['path']]['result']!r}"
    return None


def diff_marks(old, new) -> list:
    """The rows that take `old` to `new`: each changed or added row with its new value, each removed row a tombstone."""
    a, b = marks_rows(old), marks_rows(new)
    rows = [Row(kind, key, value) for (kind, key), value in b.items()
            if (kind, key) not in a or _canon(a[(kind, key)]) != _canon(value)]
    rows += [Row(kind, key, None) for (kind, key) in a if (kind, key) not in b]
    return rows


def _order(names, known):
    """`names` in `known`'s order, then the rest sorted."""
    pos = {n: i for i, n in enumerate(known or ())}
    return sorted(names, key=lambda n: (0, pos[n], "") if n in pos else (1, 0, n))


def rows_to_marks(rows: dict, run_meta=None) -> dict:
    """The v3 marks the page reads, from the store's current rows {(kind, key): {value, by, at, seq}}.

    `run_meta` (optional) orders the issues and their pages: {"issues": [ref, ...], "paths": [path, ...]}, the page's
    own order. Rows of a kind this module does not project (claim, done, event: other tasks') are left out.
    """
    meta = run_meta or {}
    issues: dict = {}            # ref -> {"text", "paths", "newest": (seq, at), "by"}
    blocks, pairs, out, unplaced = [], {}, {}, {}
    psig: dict = {}
    bsig: dict = {}
    rp: dict = {}
    rb: dict = {}
    for (kind, key), row in rows.items():
        v = row["value"]
        if kind == "issue":
            ref, path = key.split("|", 1)
            x = issues.setdefault(ref, {"paths": [], "newest": None})
            x["paths"].append(path)
            newest = (row.get("seq") or 0, row.get("at") or "")
            if x["newest"] is None or newest > x["newest"]:
                x.update(newest=newest, by=row.get("by"), text=(v or {}).get("text"))
        elif kind == "block":
            blocks.append(key)
        elif kind == "pair":
            pairs[key] = v
        elif kind == "out":
            out[key] = {"path": key, **v}
        elif kind == "unplaced":
            unplaced[key] = v
        elif kind == "psig":
            ref, path = key.split("|", 1)
            psig.setdefault(ref, {})[path] = v
        elif kind == "bsig":
            bsig[key] = v
        elif kind == "reopened":
            side, rest = key.split("|", 1)
            if side == "page":
                ref, path = rest.split("|", 1)
                rp.setdefault(ref, {})[path] = v
            else:
                rb[rest] = v
    m = {"v": 3,
         "issues": [[ref, issues[ref]["text"], _order(issues[ref]["paths"], meta.get("paths")), issues[ref]["by"]]
                    for ref in _order(issues, meta.get("issues"))],
         "blocks": sorted(blocks),
         "pairs": [[a, pairs[a]] for a in sorted(pairs)]}
    if out:
        m["pagesOut"] = [out[p] for p in sorted(out)]
    if unplaced:
        m["unplaced"] = [unplaced[k] for k in sorted(unplaced)]
    m["pageSigs"] = psig
    m["blockSigs"] = bsig
    if rp or rb:
        m["reopened"] = {"pages": rp, "blocks": rb}
    return m


_JS_ESCAPES = {"<": "\\u003c", ">": "\\u003e", "&": "\\u0026", "\u2028": "\\u2028", "\u2029": "\\u2029"}


def js_json(v) -> str:
    """JSON that is also a safe inline script: no `</script>`, `<!--`, and no raw U+2028/2029 line terminators."""
    text = json.dumps(v, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return "".join(_JS_ESCAPES.get(c, c) for c in text)


def seed_js(marks, head: int) -> str:
    """The body of a team run's marks-seed.js: the server's marks and the history sequence number they were read at."""
    if not isinstance(head, int) or isinstance(head, bool):
        raise TypeError("head must be an int")
    return f"window.MARKS_SEED={js_json(marks)};window.TEAM_SEQ={head};\n"
