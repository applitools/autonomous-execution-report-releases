"""The migration demo page — one Autonomous run read as production vs migrated.

This renders the approved result-page design
over REAL run data, as a preview until the migration app renders it itself. It is not the
sealed record and says so on the page.

What it can honestly show from an Autonomous run, and what it cannot:
- **Visual** — Applitools compared the two screenshots; its diff regions are the evidence.
- **Fonts, Headings** — only where Applitools described a flagged region. A page with
  no such description is "not checked", never "matched": the absence of a description is
  not evidence the fonts match. Applitools' text tags are not read as text at all
  (GENERALIZE-APPLITOOLS-TEXT): each such area is a visual difference it did not describe.
- **Markup** — Autonomous does not capture it. Always "not checked".

A capture's side comes from its URL host, never from its Eyes arm: a run that paired the
sites both ways round holds inverted pairs, and an arm is only the order Eyes saw them.

    python3 src/demo_page.py out/run-<id>-bundle.json \\
        --production www.example.com --migrated staging.example.com \\
        -o out/demo-<id> [--fetch-clean]
"""

import argparse
import collections
import csv
import datetime
import difflib
import gzip
import hashlib
import json
import os
import re
import shutil
import sys
import unicodedata
from urllib.parse import parse_qs, urlencode, urlparse, urlsplit, urlunsplit

import compare_model as cm
import integrity
import execution_report as er
import layout_drift as ld
import link_lane
import link_rules
import link_probe
import link_seen
import triage_reach
import record_verdict as rv
import speed_reading as sr
import a11y_reading as ar
import a11y_lane as al
import a11y_settings
import wcag_levels as wl
import perf_sheet
import review_sheet as rsheet

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TEMPLATE = os.path.join(HERE, "demo_page.html")
# Finalize's Compact file carries each screenshot as lossy WebP at this quality, picked by
# looking at the smallest text at 100% on one run (q75..q85, 2026-10-01), and Applitools' diff image as lossless
# WebP. Encoded once per source PNG and kept in WEBP_CACHE (out/ is rebuildable), so a rebuild does not re-encode.
WEBP_Q = 80
WEBP_CACHE = os.path.join(ROOT, "out", ".webp-cache")

CHECKS = ("Visual", "Text", "Links", "Headings", "Fonts", "Markup")
# VISUAL-DIFFERENCE ("it is a different issue. so remove the verbose and they both would become just
# visual difference"; VISUAL-DIFFERENCES-PLURAL 10-08: plural, it is many): the catch-all of areas Applitools flagged without describing reads "Visual differences"; a Group as
# Visual row does; the page's subline and the words card keep what it means. Its stable id is derived from its OLD words,
# frozen in VISUAL_UNGROUPED_ID (R-FIN-IDS: V-6ce95e must survive the rename; Adobe tickets cite it), never from the name
VISUAL_UNGROUPED = "Visual differences"
VISUAL_UNGROUPED_ID = "Visual differences found by Applitools (not grouped by cause)"   # FROZEN: the id's input, not words
# what the catch-all means, as the page's subline and row title say it (UNDESC_SUB there); issues.csv travels alone (into
# Jira), so its 'issue' cell reads the row title's words, "Visual differences — <this>"
VISUAL_UNGROUPED_MEANS = "Applitools flagged these areas without saying what changed"
# OVSORT ("add type and columns should be sortable"): an issue's Type is the words Group by Type
# heads its group with -- its title without any value after ": ", the catch-all's own group words -- computed here
# (PYTHON-OWNS-CLAIMS) for the page's typePhrase and for issues.csv's `type`. Group as Visual, a view setting, is the
# page's alone: the CSV keeps each issue's own words
TYPE_UNDESC = "Not described (judged area by area)"


def issue_type(x):
    """The words of the issue's Type: as Group by Type names its group, before Group as Visual."""
    if x.get("ungrouped"):
        return TYPE_UNDESC
    if x.get("kind") == "Layout":   # Every Layout issue is one Type, never its own words
        return "Layout"
    return str(x.get("text") or "").split(": ")[0].strip() or x.get("kind") or "Issue"


_WORDS = {
    "FontFamily": "Font family changed", "FontSize": "Font size changed",
    "FontColor": "Text colour changed", "FontStyle": "Font style changed",
    "FontWeight": "Font weight changed", "HeadingRole": "Heading level changed",
    # Applitools pairs the text it found in one flagged AREA on each side, not one element:
    # the two strings can belong to unrelated elements, so the row may not say "changed".
    "ContentTextShort": "Different text in the same area",
    "ContentTextLong": "Different text in the same area",
    "ContentGraphic": "Image changed", "LayoutBackgroundColor": "Background colour changed",
    "LayoutBorderStyle": "Border style changed",
}
# the records' defined term for a description Applitools returned with neither side's text
BLANK_WORDS = {"ContentTextLong": "Long text not returned"}


def case_only(text, pv, mv):
    """Amendment 6: a font-family stack that differs from the other side only in letter case
    (`Cambria, Palatino` against `cambria, palatino`) is not a change a visitor can see, as CSS matches family
    names case-insensitively. The issue is MARKED, never dropped here: the page's own setting hides it and says how
    many it left out (measured 2026-10-01: 3 of one run's 27 Fonts issues, none on another or another). Only
    font families -- a Text issue keeps its case, the Text check says its own rule."""
    return text == _WORDS["FontFamily"] and pv != mv and pv.casefold() == mv.casefold()


def check_of(category):
    c = str(category)
    if c.startswith("Font"):
        return "Fonts"
    if c == "HeadingRole":
        return "Headings"
    if c.startswith("ContentText"):
        return "Text"
    return "Visual"


def words_for(category):
    if category in _WORDS:
        return _WORDS[category]
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", str(category)).lower()
    return spaced[:1].upper() + spaced[1:] + " changed"


# PASSED-BASIS-LAYOUT: the match level Applitools compared under, in words; one it does not know prints as stored
MATCH_LEVEL_WORDS = {"Layout2": "Layout", "Layout": "Layout", "Strict": "Strict", "Content": "Content",
                     "Exact": "Exact", "IgnoreColors": "Ignore colors"}


def match_level_word(raw):
    return MATCH_LEVEL_WORDS.get(raw, raw)


def host(url):
    return (urlparse(url or "").hostname or "").lower()


# A directory's index.html is that directory's page. ONE normaliser (task INDEX-READINGS): the readings
# lane writes, and every reader joins, a page's stored readings by this same function.
page_path = al.page_path


def breakpoint_of(viewport):
    w = int((viewport or {}).get("width") or 0)
    return ("mobile" if w and w <= 600 else "desktop"), w


def size_of(s, labels=None):
    """A capture's screen size in the file's words, "Mobile 375" ("Desktop" when the width is not recorded); with
    `labels` ({width: label}, the run's screens), the run's own word for that width ("Nexus 10 968")."""
    bp, w = breakpoint_of(s.get("viewport"))
    if w and labels and w in labels:
        return labels[w]
    return f"{bp.title()} {w}" if w else bp.title()


def screen_label(width, envs):
    """A screen's label in Applitools' own words: the device of the run's environment whose viewport has this width
    ("Nexus 10 968"), several devices of one width joined with " / "; the class word ("Desktop 1280", "Mobile 375")
    when no environment names the width -- never an invented device (THREE-SCREENS, 10-09)."""
    devices = []
    for e in envs or []:
        if not isinstance(e, dict):
            continue
        try:
            w = int(str(e.get("viewport") or "").lower().split("x")[0])
        except ValueError:
            continue
        d = str(e.get("device") or "").strip()
        if w == width and d and d not in devices:
            devices.append(d)
    word = " / ".join(devices) or breakpoint_of({"width": width})[0].title()
    return f"{word} {width}"


def screen_keys(widths):
    """{width: key} for the run's screens (THREE-SCREENS, 10-09): a class holding one width keeps the class key
    ("desktop", "mobile") -- every older bundle, its tests and its saved links keep their keys; a class holding several
    widths keys each by class and width ("desktop-1440", "desktop-968"), so neither screen hides the other."""
    by_cls = {}
    for w in filter(None, widths):   # a capture recording no width keeps its class key, as before
        by_cls.setdefault(breakpoint_of({"width": w})[0], set()).add(w)
    return {w: (c if len(ws) == 1 else f"{c}-{w}") for c, ws in by_cls.items() for w in ws}


def _analyze_link(base, shot):
    """The Applitools UI's own link to ONE diff: the test's Analyze view naming the step,
    session and environment executions. "" unless the capture carries all three ids and
    the test link has the `/flow` shape this rewrites -- never a view built on a guess."""
    ids = [shot.get(k) for k in ("session_exec_id", "step_exec_id", "environment_exec_id")]
    parts = urlsplit(base or "")
    if not all(ids) or not parts.path.endswith("/flow"):
        return ""
    account = parse_qs(parts.query).get("accountId", [])
    query = urlencode(([("accountId", account[0])] if account else [])
                      + list(zip(("session", "step", "stepEnvironment"), ids)))
    return urlunsplit(parts._replace(path=parts.path[:-len("flow")] + "analyze", query=query))


def _step_link(bundle, shot):
    urls = {str(t.get("id")): t.get("testResultsUrl")
            for t in ((bundle.get("run") or {}).get("result") or {}).get("tests") or []
            if t.get("testResultsUrl")}
    steps = {(str(r.get("test_id")), str(r.get("ui_step"))): r.get("step_exec_id")
             for r in bundle.get("step_statuses") or [] if r.get("step_exec_id")}
    test_id = str(shot.get("test_id"))
    base, sid = urls.get(test_id), steps.get((test_id, str(shot.get("ui_step"))))
    analyze = _analyze_link(base, shot)
    if analyze:
        return analyze
    if not base or not sid:
        return ""
    return f"{base}{'&' if '?' in base else '?'}selectedStepId={sid}"


def _compared(bundle):
    """Every comparison the bundle holds with both arms: the diff captures Applitools flagged,
    then the matching captures it passed (PASSED-PAGES-FETCHED; a bundle fetched before
    those were kept has no `matching_captures` key and reads as it always did)."""
    for s in bundle.get("screenshots") or []:
        if s.get("capture") == "diff" and s.get("baseline_path"):
            yield s
    for s in bundle.get("matching_captures") or []:
        if s.get("capture") == "matching" and s.get("baseline_path"):
            yield s


def _pairs(bundle, prod, mig):
    """Comparisons of the selected sites, including historical same-site baselines.
    Cross-site pairs keep host orientation; same-site pairs use baseline then checkpoint."""
    out = []
    for s in _compared(bundle):
        ch, bh = host(s.get("checkpoint_url")), host(s.get("baseline_url"))
        if not ch or not bh or not {ch, bh} <= {prod, mig}:
            continue
        out.append((s, ch == bh or ch == mig))
    return out


def status_of(s):
    """Applitools' status for one capture, stripped; "" when it reported none."""
    return str(s.get("eyes_status") or "").strip()


def passed(s):
    """The one predicate for "Applitools passed this comparison" (VSTAT-DISTINCT)."""
    return status_of(s).lower() == "passed"


def _held(bundle, prod, mig):
    """C-new: EVERY capture of each page between the two hosts, by path -- the diff captures, those whose
    baseline screenshot the fetch could not get included (fetch_run: baseline_unavailable), and the matching ones --
    not only what `_compared`/`_pairs` admit. A page is matched only when every one of them reads Passed."""
    out = {}
    for s in [*(x for x in bundle.get("screenshots") or [] if x.get("capture") == "diff"),
              *(x for x in bundle.get("matching_captures") or [] if x.get("capture") == "matching")]:
        ch, bh = host(s.get("checkpoint_url")), host(s.get("baseline_url"))
        # round 3 C: host returns "" (never None) for a missing baseline URL -- the fetcher's shape when Applitools
        # recorded no baseline (fetch_run.py:636-651)
        if ch in (prod, mig) and (not bh or bh in (prod, mig)):
            out.setdefault(page_path(s.get("checkpoint_url")), []).append(s)
    return out


def _no_baseline(bundle):
    """Every capture `_compared` leaves out for want of a baseline screenshot: never shown, so
    About lists each as left out -- of whichever hosts, as it lists every compared capture not shown."""
    return [s for s in [*(bundle.get("screenshots") or []), *(bundle.get("matching_captures") or [])]
            if s.get("capture") in ("diff", "matching") and not s.get("baseline_path")]


def _all_paths(bundle, prod, mig):
    seen = []
    for s in bundle.get("screenshots") or []:
        for key in ("checkpoint_url", "baseline_url"):
            u = s.get(key)
            if u and host(u) in (prod, mig) and page_path(u) not in seen:
                seen.append(page_path(u))
    for r in bundle.get("step_statuses") or []:
        for u in (r.get("page_url"), (re.findall(r'"(https?://[^"]+)"', r.get("instruction_as_run") or "") or [None])[0]):
            if u and host(u) in (prod, mig) and page_path(u) not in seen:
                seen.append(page_path(u))
    return seen


def _http(bundle, prod, mig):
    """Every distinct HTTP status this run's steps recorded for a page on each site, keyed by
    (path, side). The URL is the step's page_url, or the one its navigate instruction ran; a step with no status
    code adds nothing, so a page no step reported on reads as an empty list (said "not reported"), never a guess."""
    out = {}
    for r in bundle.get("step_statuses") or []:
        code = r.get("status_code")
        u = r.get("page_url") or (re.findall(r'"(https?://[^"]+)"', r.get("instruction_as_run") or "") or [None])[0]
        side = {prod: "prod", mig: "mig"}.get(host(u)) if u else None
        if side and isinstance(code, int) and not isinstance(code, bool):
            out.setdefault((page_path(u), side), set()).add(code)
    return out


def _checkpoint_statuses(bundle, prod, mig):
    """Applitools' own status for each page's checkpoint steps, by path, from step_statuses: the
    word a page with no comparison in this bundle still carries (PASSED-PAGES-FETCHED, D).
    Only a checkpoint's status is the page's Applitools status; a navigate step's is not."""
    out = {}
    for r in bundle.get("step_statuses") or []:
        u, st = r.get("page_url"), r.get("status")
        if r.get("type") != "checkpoint" or not u or host(u) not in (prod, mig):
            continue
        if isinstance(st, str) and st.strip():
            words = out.setdefault(page_path(u), [])
            if _status_word(st) not in words:
                words.append(_status_word(st))
    return out


def note_side(row):
    """The image a note's box is drawn on, "checkpoint" or "baseline" ("only show the bug/comment
    on the side that it belongs to"). The fetcher records it as `side`; a run file fetched 10-09..10-15 records only
    `annotation_set` ("staged" is appOutputResolution, the checkpoint's; "baseline" is expectedAppOutput's). A row
    with neither predates 9ecf0833, when fetch_run.annotations_from read ONLY
    `eyes_session.appOutputResolution[].annotations` (9ecf0833^:src/fetch_run.py line 386), so it is the
    checkpoint's -- by that fact, not by a guess."""
    if row.get("side") in ("checkpoint", "baseline"):
        return row["side"]
    return "baseline" if row.get("annotation_set") == "baseline" else "checkpoint"


def _notes(bundle):
    """The live notes people drew in Applitools, by Eyes session. Each sits on the image of its own side
    (note_side): its box is in that image's pixels, and it is drawn there only. Withdrawn notes are not drawn."""
    out = {}
    for r in ((bundle.get("vendor_annotations") or {}).get("rows") or []):
        if r.get("withdrawn") or r.get("group") not in ("mismatching", "remarks"):
            continue
        box = r.get("rect") or {}
        out.setdefault((r.get("eyes_batch_id"), r.get("eyes_session_id")), []).append({
            "side": note_side(r),
            "id": r.get("annotation_id"), "group": r["group"], "caption": r.get("caption"),
            "name": r.get("name"), "r": [box.get(k) for k in ("left", "top", "width", "height")],
            "disabled": r.get("is_disabled"), "external_ids": r.get("external_ids")})
    return out


STEP_FIELDS = ("last_updated_by", "last_updated_at", "created_at", "step_status", "page")


def _note_steps(bundle):
    """Who last edited each step carrying notes, and when. These belong to the step's resolution,
    not to any one note (fetch_run: `lastUpdatedBy` is whoever last touched the step)."""
    out = {}
    for r in ((bundle.get("vendor_annotations") or {}).get("rows") or []):
        out.setdefault((r.get("eyes_batch_id"), r.get("eyes_session_id")), {k: r.get(k) for k in STEP_FIELDS})
    return out


# Report export: the record's one-word reading of the run, from record_verdict -- the PDF's own source --
# carried for every run. A custom flow's word is never more settled than any of its tests' readings
VERDICT_ORDER = ("Incomplete", "Failed", "Unresolved", "Baseline established", "Passed")


def least_settled(words):
    return min(words, key=lambda w: VERDICT_ORDER.index(w) if w in VERDICT_ORDER else -1)


FETCH_RECORDED_SINCE = "2026-10-08"      # the date the run file began to record its fetch
INCOMPLETE_MARK = " · Incomplete"


def fetch_data(bundle):
    """What the page says about how complete its run's fetch was (Python owns every word,
    PYTHON-OWNS-CLAIMS). Q1: a run file with no block reads `not recorded` and marks nothing."""
    import fetch_run
    state = fetch_run.fetch_state(bundle)
    w = (fetch_run.completeness_words(bundle.get("fetch")) if state == "partial"
         else {"missing_n": 0, "summary": "", "lines": []})
    about = {"complete": "Fetched complete: every step, screen and comparison Applitools listed was read.",
             "partial": "The run arrived incomplete: " + w["summary"] + ".",
             "not recorded": ("Whether this fetch was complete was not recorded "
                              f"(fetched before {FETCH_RECORDED_SINCE}).")}[state]
    return {"state": state, **w, "mark": INCOMPLETE_MARK if state == "partial" else "", "about": about}


def run_verdict(model):
    n = sum(model["tally"].values())
    return {"word": rv.record_verdict(model["result"], model["tally"], model["not_served"]),
            "tally": {k: v for k, v in model["tally"].items() if v},
            "basis": f"{n} authored step{'' if n == 1 else 's'}"}


# Report export: a custom flow read as executed steps, keyed test_id + ui_step, with one pair per
# environment, titled name · short id · step 1 as run, its images once per SHA
_ROW_STATE = {"passed": er.PASS, "failed": er.FAIL, "unresolved": er.UNRESOLVED, "aborted": er.ABORTED,
              "skipped": er.SKIPPED}


def _flow_counts(rows):
    st = [str(r.get("status") or "").lower() for r in rows]
    c = {"didNotRun": st.count("aborted") + st.count("skipped"), "failed": st.count("failed"),
         "unresolved": st.count("unresolved"), "passed": st.count("passed")}
    return {"didNotRun": c["didNotRun"], "other": len(st) - sum(c.values()), "failed": c["failed"],
            "unresolved": c["unresolved"], "passed": c["passed"]}


# Every flow capture's file by its SHA-256. Content-addressed, so any file entered here IS that capture: write reads
# it when the data's `src` was already popped by an earlier write
_FLOW_SRC = {}


def _claimed(name):
    """The SHA-256 a stored name `images/<sha>.png` claims, or None when it claims none."""
    stem = os.path.basename(str(name or ""))
    stem = stem[:-4] if stem.lower().endswith(".png") else stem
    return stem.lower() if re.fullmatch(r"[0-9a-fA-F]{64}", stem) else None


def _flow_image(path, images, claim=None, what=""):
    """(SHA-256, checked) of the capture at `path`, entered in `images` once; (None, False) when the data names no
    capture. A capture the data names that this computer lacks fails the build, by its path -- never "no capture". The
    bytes are checked against the digest the bundle claims for THIS reference (review I2, as
    execution_report.verify_screenshot does for the PDF): a mismatch fails the build and names the capture. `checked`
    belongs to the reference, never the image: another reference to the same bytes proves nothing about this one."""
    if not path:
        return None, False
    src = path if os.path.isabs(path) else os.path.join(ROOT, path)
    sha = _sha256_file(src)
    if claim and str(claim).lower() != sha:
        raise ValueError(f"{what}: {src} is not the capture the bundle names (claims SHA-256 {claim}, "
                         f"the file is {sha})")
    if sha not in images:
        from PIL import Image
        with Image.open(src) as im:
            w, h = im.size
        images[sha] = {"src": src, "w": w, "h": h}
        _FLOW_SRC[sha] = src
    return sha, bool(claim)


# Re-review N1: duplicated rows for one step collapse only when byte-identical; otherwise the step keeps the least
# settled of them (least conclusive wins), never whichever came first
_ROW_RANK = {"aborted": 0, "skipped": 0, "failed": 1, "unresolved": 2, "passed": 3}


def _one_row(group):
    """The row a step reads, the statuses its rows disagree on (None when they all agree byte for byte), and whether
    any of them says the page was never served."""
    ns = any(rv.page_not_served(r) for r in group)
    if all(json.dumps(r, sort_keys=True, default=str) == json.dumps(group[0], sort_keys=True, default=str)
           for r in group[1:]):
        return group[0], None, ns
    row = min(group, key=lambda r: (_ROW_RANK.get(str(r.get("status") or "").lower(), 0),
                                    0 if rv.page_not_served(r) else 1))
    return row, sorted({str(r.get("status") or "status not reported") for r in group}), ns


def _first_url(text):
    m = re.match(r'navigate to "(.+)"$', text or "")
    return m.group(1) if m else (text or "")


def _flow(bundle):
    result = (bundle.get("run") or {}).get("result") or {}
    notes, shots, images, tests, unplaced = _notes(bundle), bundle.get("screenshots") or [], {}, [], []
    for t in result.get("tests") or []:
        tid, url = t.get("id"), t.get("testResultsUrl") or None
        short = str(tid or "")[:8]
        groups = {}
        for r in bundle.get("step_statuses") or []:
            if r.get("test_id") == tid:
                groups.setdefault(r.get("ui_step"), []).append(r)
        rows, conflict, not_served = [], {}, 0
        for ui in sorted(groups, key=lambda u: u or 0):            # a duplicated row is one step
            row, statuses, ns = _one_row(groups[ui])
            rows.append(row)
            not_served += ns
            if statuses:
                conflict[ui] = statuses
        mine = [s for s in shots if s.get("test_id") == tid]
        authored = t.get("steps") or []
        flows = [i for i, s in enumerate(authored) if str(s.get("instruction", "")).startswith('run "')]
        parent = {}
        if len(flows) == 1 and len(rows) > len(authored):          # exec_positions resolves only then
            pos, size, _ = er.exec_positions(authored, len(rows) - len(authored))
            head = pos[flows[0]] + 1                               # ui_step is 1-based
            parent = {ui: head for ui in range(head + 1, head + size[flows[0]])}
        tally = collections.Counter(_ROW_STATE.get(str(r.get("status") or "").lower(), er.NOT_REPORTED) for r in rows)
        steps = []
        for r in rows:
            ui = r.get("ui_step")
            # `file` is the capture on this computer (execution_report.verify_screenshot embeds it); `path` is Applitools'
            # stored name, `images/<sha>.png`, which is the local file only when no `file` was recorded
            def cap(kind, ui=ui):
                s = next((s for s in mine if s.get("ui_step") == ui and s.get("capture") == kind), None)
                return _flow_image(s.get("file") or s.get("path"), images, _claimed(s.get("path")),
                                   f"{t.get('name')} {short} step {ui} {kind}") if s else (None, False)
            diffs = sorted((s for s in mine if s.get("ui_step") == ui and s.get("capture") == "diff"),
                           key=lambda s: str(s.get("environment") or ""))
            pairs = []
            for d in diffs:
                base, base_ok = _flow_image(d.get("baseline_file") or d.get("baseline_path"), images,
                                            d.get("baseline_export_sha256"),
                                            f"{t.get('name')} {short} step {ui} baseline ({d.get('environment')})")
                chk, chk_ok = _flow_image(d.get("file") or d.get("path"), images, d.get("export_sha256"),
                                          f"{t.get('name')} {short} step {ui} checkpoint ({d.get('environment')})")
                pairs.append({"env": d.get("environment"), "viewport": d.get("viewport"),
                              "baselineUrl": d.get("baseline_url"), "checkpointUrl": d.get("checkpoint_url"),
                              "baseline": base, "baselineChecked": base_ok, "checkpoint": chk, "checkpointChecked": chk_ok,
                              # why a pair has no baseline arm, as the fetcher wrote it; words it
                              "baselineUnavailable": d.get("baseline_unavailable"),
                              "baselineFetchAttempted": d.get("baseline_fetch_attempted"),
                              "areas": [[g.get("left"), g.get("top"), g.get("width"), g.get("height")]
                                        for g in d.get("regions") or []],
                              # the baseline arm was painted from ITS OWN regions (fetch_run.highlight); 's caption counts both
                              "baselineAreas": [[g.get("left"), g.get("top"), g.get("width"), g.get("height")]
                                                for g in d.get("baseline_regions") or []],
                              "baselineAreaCount": d.get("baseline_diff_regions"),
                              "areaCount": d.get("diff_regions"), "eyesStatus": d.get("eyes_status"),
                              "resolution": d.get("resolution"), "savedBy": d.get("saved_by"),
                              "matchLevel": d.get("match_level") or None,
                              "session": d.get("eyes_session_id"), "batch": d.get("eyes_batch_id")})
            before, before_ok = cap("before")
            after, after_ok = cap("after")
            steps.append({"ui": ui, "parent": parent.get(ui), "type": r.get("type"), "status": r.get("status"),
                          **({"rowStatuses": conflict[ui]} if ui in conflict else {}),
                          "code": r.get("status_code"), "error": r.get("error_code"),
                          "instruction": r.get("instruction"), "asRun": r.get("instruction_as_run") or None,
                          "link": er.step_link(url, r.get("step_exec_id")),
                          "before": before, "beforeChecked": before_ok, "after": after, "afterChecked": after_ok,
                          "pairs": pairs,
                          "notes": [dict(n, env=p["env"]) for p in pairs for n in notes.get((p["batch"], p["session"]), [])]})
        # a capture whose step has no executed row is kept, never dropped without trace
        placed = {r.get("ui_step") for r in rows}
        for s in mine:
            if s.get("ui_step") in placed:
                continue
            kind = s.get("capture")
            sha, sha_ok = _flow_image(s.get("file") or s.get("path"), images,
                              s.get("export_sha256") if kind == "diff" else _claimed(s.get("path")),
                              f"{t.get('name')} {short} step {s.get('ui_step')} {kind} (no executed row)")
            base, base_ok = _flow_image(s.get("baseline_file") or s.get("baseline_path"), images,
                                        s.get("baseline_export_sha256"),
                               f"{t.get('name')} {short} step {s.get('ui_step')} baseline (no executed row)")
            unplaced.append({"test": tid, "ui": s.get("ui_step"), "step": s.get("step_type"), "capture": kind,
                             "env": s.get("environment"), "sha": sha, "checked": sha_ok,
                             "baselineSha": base, "baselineChecked": base_ok, "eyesStatus": s.get("eyes_status")})
        first = rows[0] if rows else {}
        tests.append({"id": tid, "short": short, "name": t.get("name"), "status": t.get("status"), "url": url,
                      "title": " · ".join(x for x in (t.get("name") or "Test", short,
                                                     _first_url(first.get("instruction_as_run") or first.get("instruction"))) if x),
                      # a page never served makes the test Incomplete, inside a merged `run "..."` step too
                      "verdict": rv.record_verdict(t, dict(tally), not_served),
                      "counts": _flow_counts(rows), "steps": steps})
    # annotation rows read for the run, and those that join no step's pair: the cover's absence claim keys on these
    placed_keys = {(p["batch"], p["session"]) for t in tests for s in t["steps"] for p in s["pairs"]}
    return {"images": images, "tests": tests, "unplaced": {"count": len(unplaced), "items": unplaced},
            "notesRead": sum(len(v) for v in notes.values()),
            "notesUnplaced": sum(len(v) for k, v in notes.items() if k not in placed_keys)}


# BOX-OPEN-GLYPH: a page issue's box on the screenshot (a link box, an accessibility box) carries
# a small button at its top-right corner that opens the issue's card, as the issue's row in the left list does; a
# double-click on the box opens it too. Its character, its accessible name (followed by ": " and the issue's own words)
# and its tooltip are these, carried as data["boxOpen"]; the page holds none of them.
BOX_OPEN_WORDS = {"glyph": "\u203a", "label": "Open this issue",
                  "title": "Open this issue's card (or double-click its box)"}


def build(bundle, prod, mig, speed_file=None, psi_file=None, sheet_csv=None, sheet_xlsx=None, wcag=None,
          layout_threshold=None):
    layout_threshold = layout_threshold_of(LAYOUT_THRESHOLD if layout_threshold is None else layout_threshold)
    prod, mig = prod.lower(), mig.lower()
    result = (bundle.get("run") or {}).get("result") or {}
    paths = _all_paths(bundle, prod, mig)
    notes, note_steps = _notes(bundle), _note_steps(bundle)
    http = _http(bundle, prod, mig)
    cp_status = _checkpoint_statuses(bundle, prod, mig)

    # One pair per page and screen: keep the existing cross-site choice when available,
    # otherwise use the same-site baseline/checkpoint pair. Within that scope prefer normal orientation,
    # then flagged captures, then captures carrying notes.
    # /I2 + round 2 C-new: every capture the data holds of the page, at every breakpoint, shown or
    # left out, a capture without a baseline screenshot included
    # THREE-SCREENS (10-09): one screen per distinct width the run's comparisons hold, never one per class -- a
    # Nexus 10 968 and a Desktop 1440 are both "desktop", and keyed by class one of them never showed
    pairs = _pairs(bundle, prod, mig)
    keys = screen_keys({breakpoint_of(s.get("viewport"))[1] for s, _ in pairs})
    envs = result.get("environments") or []

    def screen_of(s):
        """(key, class) of a capture's screen: its width's key, else its class (a width no comparison shown holds)."""
        cls, w = breakpoint_of(s.get("viewport"))
        return keys.get(w, cls), cls

    labels = {w: screen_label(w, envs) for w in keys if w}
    chosen, held = {}, _held(bundle, prod, mig)
    for s, normal in pairs:
        path = page_path(s.get("checkpoint_url"))
        bp, _ = screen_of(s)
        # a flagged comparison is shown before a passed one of the same page (PASSED-PAGES-FETCHED)
        rank = (host(s.get("checkpoint_url")) != host(s.get("baseline_url")), normal, s.get("capture") == "diff",
                bool(notes.get((s.get("eyes_batch_id"), s.get("eyes_session_id")))))
        if (path, bp) not in chosen or rank > chosen[(path, bp)][2]:
            chosen[(path, bp)] = (s, normal, rank)
        if path not in paths:
            paths.append(path)

    issues, issue_index = [], {}

    def issue_id(kind, text, pv, mv, ungrouped=False, same_site=False):
        key = (kind, text, pv, mv, same_site)
        if key not in issue_index:
            issue_index[key] = len(issues)
            issues.append({"id": len(issues), "kind": kind, "text": text, "prod": pv, "mig": mv,
                           "pages": [], "copy": kind == "Text", "ungrouped": ungrouped,
                           "caseOnly": case_only(text, pv, mv)})
            if same_site:
                issues[-1].update(comparisonKind="same-site",
                                  key=json.dumps(["same-site", kind, text, pv, mv], ensure_ascii=False))
        return issue_index[key]

    pages = []
    for pid, path in enumerate(paths):
        tagged = False   # GENERALIZE-FIX1: an area of this page carries an Applitools text tag
        page = {"id": pid, "path": path, "state": "", "reason": "", "issues": [],
                "checks": {}, "shots": {}, "eyes": {}, "vendor": {},
                "urls": {"prod": f"{prod}{path}", "mig": f"{mig}{path}"},
                "http": {side: sorted(http.get((path, side), ())) for side in ("prod", "mig")}}
        for (cpath, bp), (s, normal, _) in sorted(chosen.items()):
            if cpath != path:
                continue
            same_site = host(s.get("checkpoint_url")) == host(s.get("baseline_url"))
            arms = {}
            for arm, img_key, reg_key, size_key in (
                    ("checkpoint", "path", "regions", "checkpoint_size"),
                    ("baseline", "baseline_path", "baseline_regions", "baseline_size")):
                side = ("mig" if arm == "checkpoint" else "prod") if normal else \
                       ("prod" if arm == "checkpoint" else "mig")
                regions = []
                for r in s.get(reg_key) or []:
                    ids, blank, gen = [], [], []
                    for d in r.get("descriptions") or []:
                        before, after = cm.normalise(d.get("baseline")), cm.normalise(d.get("checkpoint"))
                        if check_of(d.get("category")) == "Text" and (before or after):
                            # GENERALIZE-APPLITOOLS-TEXT ("generalize applitools text tagged
                            # diffs and treat them as any other non categorized applitools visual diff"): Applitools'
                            # text tag is never an issue of its own, nor its words or values -- the area is judged by
                            # its other descriptions, or, with none, is one of the catch-all's areas. Only the id the
                            # issue had is kept on the area (`gen`), so a mark saved on it is carried (loadMarks). One
                            # with neither value stays a blank line below, as it was (never drawn: clutter).
                            # GENERALIZE-FIX1: `gen` holds the retired issue's KEY here; stable_ids keeps it
                            # in the collision set and swaps in the exact id it had, so no surviving id shortens
                            pv, mv = (before, after) if normal else (after, before)
                            g = json.dumps(["Text", words_for(d.get("category")), pv, mv], ensure_ascii=False)
                            if g not in gen:
                                gen.append(g)
                            tagged = True
                            continue
                        if not before and not after:
                            # reported with neither value: nothing to compare or mark, so never an
                            # issue, but the area still says it was reported (1215 of 4720 areas
                            # on one run carry a blank ContentTextLong)
                            w = BLANK_WORDS.get(d.get("category")) or f"{words_for(d.get('category'))} (no values returned)"
                            if w not in blank:
                                blank.append(w)
                            continue
                        pv, mv = (before, after) if normal else (after, before)
                        cat = d.get("category")
                        if cat == "FontSize":
                            pv, mv = (f"{v}px" if re.fullmatch(r"[\d.]+", v) else v for v in (pv, mv))
                        i = issue_id(check_of(cat), words_for(cat), pv, mv, same_site=same_site)
                        if i not in ids:
                            ids.append(i)
                    # CASE-ONLY-AREA ("applitools marked this area as an issue, but we are
                    # not processing it as an issue"): letter case may hide a description, never an area. A font
                    # name's case draws no different pixel, so an area described only by case-only changes is, as
                    # far as anything says, undescribed -- whether or not the page ignores case
                    if not ids or all(issues[i]["caseOnly"] for i in ids):
                        ids.append(issue_id("Visual", VISUAL_UNGROUPED, "", "", ungrouped=True, same_site=same_site))
                    regions.append({"r": [r.get("left"), r.get("top"), r.get("width"), r.get("height")],
                                    "issues": ids, **({"blank": blank} if blank else {}),
                                    **({"gen": gen} if gen else {})})
                    for i in ids:
                        if i not in page["issues"]:
                            page["issues"].append(i)
                size = s.get(size_key) or {}
                key = (s.get("eyes_batch_id"), s.get("eyes_session_id"))
                arms[side] = {"painted": s.get(img_key), "session": s.get("eyes_session_id"),
                              "batch": s.get("eyes_batch_id"), "arm": arm, "img": s.get(img_key),
                              "w": size.get("width"), "h": size.get("height"), "regions": regions,
                              # an Autonomous checkpoint session holds one step, index 0
                              "index": 0,
                              "notes": [n for n in notes.get(key, []) if n["side"] == arm]}
                if any(n["side"] == arm for n in notes.get(key, [])) and key in note_steps:
                    arms[side]["noteStep"] = note_steps[key]
            _, width = breakpoint_of(s.get("viewport"))
            # the viewport height places a fixed element in the stitched screenshot (text_seen)
            page["shots"][bp] = dict(arms, width=width, vh=(s.get("viewport") or {}).get("height"))
            # Each side's URL, read by host -- never by arm name
            page["shots"][bp]["urls"] = link_lane.side_urls(s, (prod, mig))
            if host(s.get("checkpoint_url")) == host(s.get("baseline_url")):
                page["shots"][bp].update(comparisonKind="same-site", text="not compared",
                                         textReference="undecided",
                                         urls={"prod": s.get("baseline_url"), "mig": s.get("checkpoint_url")})
            # the match level Applitools compared under, the basis of its status (under Layout a Passed is not a
            # pixel match); only when the bundle recorded it, so an older bundle builds exactly as it did
            if s.get("match_level"):
                page["shots"][bp]["matchLevel"] = s["match_level"]
                # PASSED-BASIS-LAYOUT: the words the page prints beside Applitools' Passed
                page.setdefault("basis", {})[bp] = match_level_word(s["match_level"])
            page["eyes"][bp] = _step_link(bundle, s)
            page["vendor"][bp] = status_of(s)
        mine = held.get(path) or []
        # the comparisons shown first, then the rest, so the statuses read in that order
        shown_ids = {id(c[0]) for (cp, _), c in chosen.items() if cp == path}
        mine = [x for x in mine if id(x) in shown_ids] + [x for x in mine if id(x) not in shown_ids]
        # One order everywhere -- Passed last, the comparison shown first among the rest
        words_held = sorted(dict.fromkeys(status_of(x) or "not reported" for x in mine), key=lambda s: s.lower() == "passed")
        # pages.csv keeps one status per comparison -- the ones shown in
        # applitools_status, each one not shown, with its size, in left_out_applitools_status -- never the composite line
        page["vendorOut"] = [f"{status_of(x) or 'not reported'} ({size_of(x, labels)})" for x in mine if id(x) not in shown_ids]
        # round 3 I: areas on ANY capture of the page the bundle holds and this file does not show (same-site and other-site
        # ones included, each listed in About as left out), never only the two-host ones; round 4 (r3-m1): only diff and
        # matching captures, the kinds About lists, never a before/after shot
        out_areas = [x for x in [*(bundle.get("screenshots") or []), *(bundle.get("matching_captures") or [])]
                     if x.get("capture") in ("diff", "matching") and id(x) not in shown_ids
                     and page_path(x.get("checkpoint_url")) == path
                     and (x.get("regions") or x.get("baseline_regions"))]
        if page["shots"] and len(words_held) > 1:
            # the page-level status never reads more settled than the page -- every capture status, worst
            # (not passed) first, the shown ones first among equals (W9: Passed last). CUSTFIX item 1: a comparison not
            # shown is named as one, "another comparison of this page, not shown here", never "left out" (the words
            # card's term for letter case); its size and the shown ones' only when the sizes differ
            sized = len({size_of(x, labels) for x in mine}) > 1
            scopes = {}
            for x in mine:
                st = status_of(x) or "not reported"
                e = scopes.setdefault((st, id(x) in shown_ids), {"lv": [], "at": [], "n": 0})
                e["n"] += 1
                lv = match_level_word(x["match_level"]) if passed(x) and x.get("match_level") else None
                if lv and lv not in e["lv"]:
                    e["lv"].append(lv)
                if sized and size_of(x, labels) not in e["at"]:
                    e["at"].append(size_of(x, labels))
            parts = []
            for st, on in sorted(scopes, key=lambda k: (k[0].lower() == "passed", not k[1])):
                e = scopes[(st, on)]
                where = e["lv"] + ([" and ".join(e["at"])] if e["at"] else [])
                if on:
                    parts.append(st + (f" ({', '.join(where)})" if where else ""))
                else:
                    n = e["n"]
                    lead = ("another comparison of this page, not shown here" if n == 1 else
                            f"{n} other comparisons of this page, not shown here")
                    parts.append(f"{lead}: {st} ({', '.join(where + ['About this file lists ' + ('it' if n == 1 else 'them')])})")
            page["vendorAll"] = "; ".join(parts)
        if not page["shots"]:
            page["state"] = "notchecked"
            words = cp_status.get(path)
            if mine:
                # Applitools compared the page, but no comparison of it has a baseline screenshot --
                # said here and listed in About as left out, never "holds no comparison"
                page["vendor"]["step"] = " / ".join(words_held)
                page["reason"] = (f"not compared here: Applitools compared this page ({' / '.join(words_held)}), but "
                                  f"this run's data holds no baseline screenshot of "
                                  f"{'that comparison' if len(mine) == 1 else 'those comparisons'}, listed in About "
                                  f"this file as left out")
            elif words:
                # Applitools' status is printed beside ours, never replaced by "not reported" when it was reported
                page["vendor"]["step"] = " / ".join(words)
                page["reason"] = (f"not compared here: Applitools' own status for this page's checkpoint is "
                                  f"{' / '.join(words)}, but this run's data holds no copy of that comparison")
            else:
                page["reason"] = "not compared: this run holds no production-vs-migrated comparison of this page"
        elif page["issues"]:
            page["state"] = "differs"
        else:
            # Matched only when EVERY capture the run's data
            # holds of the page (each breakpoint, shown, left out, or without a baseline screenshot) reads Passed
            if all(passed(x) for x in mine):
                page["state"] = "matched"
            else:
                # no differing area in the comparisons shown, but Applitools did not pass the page -- never Matched,
                # never Unresolved. Every clause is true of this page: "no differing areas in this
                # run's data" only when no capture of it has one; otherwise the comparisons shown, and a pointer
                # to the left-out one that carries some (M2: plural when more than one breakpoint is shown)
                page["state"] = "unpassed"
                out = [x for x in mine if id(x) not in shown_ids]
                # round 3 I / round 4 (r3-m1): out_areas, the areas on captures of the page this file does not show
                areas = out_areas
                notp = [x for x in out if not passed(x)]
                shown_words = "the comparisons shown" if len(page["shots"]) > 1 else "the comparison shown"
                if areas:
                    tail = (f"no differing areas in {shown_words}; " +
                            ("another comparison of this page has some, listed in About this file as left out"
                             if len(areas) == 1 else
                             f"{len(areas)} other comparisons of this page have some, listed in About this file as "
                             f"left out"))
                else:
                    tail = "no differing areas in this run's data"
                    if notp:
                        # The comparison Applitools did not pass is not the one shown -- say where it is;
                        # "the other" when a shown one is not passed too
                        other = "other " if any(not passed(x) for x in mine if id(x) in shown_ids) else ""
                        tail += (f"; the {other}comparison Applitools did not pass is listed in About this file as "
                                 f"left out" if len(notp) == 1 else
                                 f"; {len(notp)} {other}comparisons Applitools did not pass are listed in About this "
                                 f"file as left out")
                page["reason"] = f"Applitools: {' / '.join(words_held)} — {tail}"
        # TEXT-ONLY-SPLIT: did Applitools flag any area on this page in this run's data -- on a comparison shown
        # (every area there is an issue by now, before the text lane adds its own) or on one left out. False is what
        # lets a page with differences read "text only" (diff_part, and the template's isTextOnly)
        page["areas"] = bool(page["issues"]) or bool(out_areas)
        kinds = {issues[i]["kind"] for i in page["issues"]}
        for c in CHECKS:
            if c == "Links":
                # Applitools never checks links: "nr" (not checked) until the Links lane runs
                page["checks"][c] = "nr"
            elif page["state"] == "notchecked" or c == "Markup":
                page["checks"][c] = "nr"
            elif c == "Visual":
                # an unpassed page's undescribed Visual is not evidence of a match ("nd")
                page["checks"][c] = "diff" if page["issues"] else "nd" if page["state"] == "unpassed" else "ok"
            elif c == "Text" and tagged:
                # GENERALIZE-FIX1 (review I2, ruled): Applitools tagged an area of this page as different text, which is
                # read as a visual difference, never as text -- so no source has compared this page's text: "not
                # compared" (the word About uses), never "none described", a vendor negative its data contradicts
                page["checks"][c] = "nc"
            else:
                # Found is evidence; none described is not evidence of a match ("nd").
                page["checks"][c] = "diff" if c in kinds else "nd"
        # Applitools' reading of the page, never lifted by a source of ours, and each source's own
        # reading -- what the page reads is derived from them (reading; the template's reading is the twin)
        _store_readings(page)
        for i in page["issues"]:
            issues[i]["pages"].append(pid)
        pages.append(page)

    # One comparison per page is shown; every other diff capture with a baseline is
    # listed with its Applitools status and why it was left out, so the file never reads as the run's whole inventory
    shown = {id(s) for s, _, _ in chosen.values()}
    left_out, total = [], 0
    for s in _compared(bundle):
        total += 1
        if id(s) in shown:
            continue
        ch, bh = host(s.get("checkpoint_url")), host(s.get("baseline_url"))
        path = page_path(s.get("checkpoint_url"))
        if ch == bh and ch in (prod, mig):
            kind, why = "same site", f"a same-site baseline/checkpoint comparison of {ch}; another comparison at this screen size is shown"
        elif {ch, bh} != {prod, mig}:
            kind, why = "other sites", f"it compares {bh} with {ch}, not the two sites this file compares"
        elif ch != mig:
            kind, why = "other way round", ("its baseline is the migrated site and its checkpoint production, the other way "
                                            "round from the comparison shown for this page")
        else:
            kind, why = "second", "another comparison of this page, the same way round, is shown"
        bp, cls = screen_of(s)
        # each left-out comparison names its screen size; THREE-SCREENS: and its class, which the
        # page's "Not compared ... Mobile" reads (a key may be "desktop-968")
        left_out.append({"path": path, "status": status_of(s) or "not reported", "kind": kind, "why": why,
                         "session": s.get("eyes_session_id"), "bp": bp, "cls": cls, "size": size_of(s, labels)})
    # a capture without a baseline screenshot is a comparison of the run too, never nowhere
    for s in _no_baseline(bundle):
        total += 1
        left_out.append({"path": page_path(s.get("checkpoint_url")), "status": status_of(s) or "not reported",
                         "bp": screen_of(s)[0], "cls": screen_of(s)[1], "size": size_of(s, labels), "kind": "no baseline", "why": "this run's data holds no baseline screenshot of it, so it "
                         "cannot be shown", "session": s.get("eyes_session_id")})

    # Applitools counts CHECKPOINTS, one per test step (test_id, ui_step), however many browsers
    # and screens it ran on (one run: 6 checkpoints, 12 comparisons). What this run's data holds of Applitools' flagged
    # ones is counted at that grain, status by status (G2-M2: equal totals are not the same set), from each
    # comparison's own Applitools status; a Passed comparison is not a flagged checkpoint.
    # A checkpoint whose comparisons read different statuses (one browser Failed,
    # another Unresolved or Passed) is counted ONCE, as "mixed", never under both Failed and Unresolved -- counted twice
    # it covered for a lost checkpoint and About read "all 12". Applitools' roll-up of such a checkpoint is unmeasured,
    # so it is never guessed: About takes the "cannot say" branch.
    statuses, n_flagged, held_at = {}, 0, {}
    for s in bundle.get("screenshots") or []:
        st = status_of(s).lower()
        # a diff capture without a baseline screenshot is still held (About lists it as left out)
        if s.get("capture") == "diff" and st:
            statuses.setdefault((s.get("test_id"), s.get("ui_step")), set()).add(st)
            held_at.setdefault((s.get("test_id"), s.get("ui_step")), page_path(s.get("checkpoint_url")))
            n_flagged += st in ("failed", "unresolved")
    one = [next(iter(v)) for v in statuses.values() if len(v) == 1]
    # LEAVE-OUT-PAGES §4: per page path, how many of the checkpoints counted below (Failed, Unresolved, mixed) are on it,
    # so About can say "N of them on pages left out by the reviewer" at the checkpoint grain
    held_on = collections.Counter(held_at[k] for k, v in statuses.items() if v & {"failed", "unresolved"})
    held = {"failed": one.count("failed"), "unresolved": one.count("unresolved"),
            "mixed": sum(1 for v in statuses.values() if len(v) > 1 and v & {"failed", "unresolved"}),
            "comparisons": n_flagged}

    # THREE-SCREENS: widest first (desktop before mobile, as the old alphabetical order read)
    widths = {}
    for p in pages:
        for k, s in p["shots"].items():
            widths.setdefault(k, s["width"])   # the first page's width, as before
    bps = sorted(widths, key=lambda k: (-(widths[k] or 0), k))
    # When the run's data -- the Applitools notes among it -- was read, in UTC; never the build time
    fetched = (bundle.get("report") or {}).get("fetched_at")
    fetched = _fetched_words(fetched)
    # Report export: our reading of every run, and a custom flow's executed steps
    # Each page's speed readings, a page fact never an issue (A11Y-LIFTS-PERF-BESIDE)
    readings_doc, readings_sha = speed_doc_and_sha(speed_file or speed_path(result.get("id")))
    speed = attach_speed(pages, readings_doc, result.get("id") or "")
    # Accessibility (A11Y-PERF-UI-TANDEM, 10-07): each page's facts block from the same readings file
    # A11Y-ISSUES-NEW-ONLY (a): its issues are minted after every other issue (attach_dom keeps them last)
    # WCAG setting: the pair's setting filters each stored entry once, in attach_a11y
    a11y = attach_a11y(pages, readings_doc, result.get("id") or "", issues, expected=a11y_expected(bundle), wcag=wcag)
    stamp_wcag(a11y, prod, mig)
    stamp_readings_sha(a11y, readings_sha)
    # the Performance view -- the review sheet answered per page, ours and PSI never merged
    perf = perf_view(pages, readings_doc, result.get("id") or "", bundle, prod, mig, psi_file=psi_file,
                     sheet_csv=sheet_csv, sheet_xlsx=sheet_xlsx, wcag=wcag)
    # An HTTP-error page holds no Applitools-area row of ours (the text and link passes drop theirs in attach_dom)
    issues = drop_error_page_issues({"pages": pages, "issues": issues})["issues"]
    model = er.collect(bundle)
    verdict = run_verdict(model)
    fetch = fetch_data(bundle)
    if fetch["state"] == "partial":
        verdict["word"] = least_settled([verdict["word"], "Incomplete"])
        verdict["reason"] = fetch["summary"]
    flow = _flow(bundle) if model["shape"] == "custom-flow" else None
    if flow:
        verdict["word"] = least_settled([verdict["word"], *(t["verdict"] for t in flow["tests"])])
    return {
        "run": {"id": result.get("id"), "name": result.get("name"),
                "started": result.get("started_at"), "prod": prod, "mig": mig, "fetched": fetched,
                "comparisons": total, "leftOut": left_out, "vendorTotals": vendor_totals(result), "held": held, "heldOn": dict(held_on),
                "vendorStatus": vendor_status(result),
                # What Applitools recorded each test ran with (bundle["tests_parameters"], T4a); the
                # page's About prints it, and File > Run Test... joins its select to it on the execution id
                "ranWith": ran_with(bundle, result), "tests": run_tests(result),
                # TOPBAR-ON-OVERVIEW: the run's results page in Applitools, as the bundle carries it (planResultsUrl),
                # for the Overview's Applitools ↗; absent when the bundle names none or names no http(s) address
                **({"resultsUrl": result["planResultsUrl"]} if re.match(r"https?://", str(result.get("planResultsUrl") or "")) else {}),
                "verdict": verdict,
                "breakpoints": [{"key": bp, "label": labels.get(widths[bp]) or f"{bp.title()} {widths[bp]}",
                                 "width": widths[bp], "cls": breakpoint_of({"width": widths[bp]})[0]} for bp in bps]},
        "pages": [] if flow else pages, "issues": [] if flow else issues, **({"flow": flow} if flow else {}),
        "speed": speed, "a11y": a11y, "perfSheet": perf, "fetch": fetch, "boxOpen": dict(BOX_OPEN_WORDS),
        # The generation-time threshold attach_dom mints Layout issues at
        "layout": {"threshold": layout_threshold},
    }


def run_tests(result):
    """data["run"]["tests"]: [{id, name}] of the result's tests in order, id = the test EXECUTION id (what Run Test is keyed on)."""
    return [{"id": t.get("id"), "name": t.get("name")} for t in result.get("tests") or [] if isinstance(t, dict)]


def ran_with(bundle, result):
    """data["run"]["ranWith"]: [{exec, test, values: [[name, value], ...] | None}] in result.tests order, from the bundle's
    tests_parameters ({execution id: {name: value} | None}; a secret is already "(secret)"). None when the bundle has no
    tests_parameters at all (an older bundle: About prints nothing, never "none"); values None = the read failed."""
    tp = bundle.get("tests_parameters")
    if not isinstance(tp, dict):
        return None
    return [{"exec": t["id"], "test": t.get("name"),
             "values": [[n, v] for n, v in tp[t["id"]].items()] if isinstance(tp.get(t["id"]), dict) else None}
            for t in run_tests(result)]


def psi_path(run_id):
    """out/a11y/<run8>/psi.json, where psi_lane keeps a run's PageSpeed Insights readings."""
    return os.path.join(ROOT, "out", "a11y", (run_id or "unknown")[:8], "psi.json")


def perf_view(pages, readings_doc, run_id, bundle, prod, mig, psi_file=None, sheet_csv=None, sheet_xlsx=None,
              wcag=None):
    """data["perfSheet"]: perf_sheet.sheet over the build's pages. psi.json of another run is never read (perf_sheet
    checks its run id); the review sheet is read only when given (an untracked file, no default path). Its
    "new accessibility failures" read the readings filtered by the WCAG setting `wcag` (wcag_doc), as the facts do."""
    review = rsheet.read(sheet_csv, sheet_xlsx) if sheet_csv else None
    host = lambda h: (h.split("://", 1)[-1]).split("/")[0].lower()
    out = perf_sheet.sheet(pages, wcag_doc(readings_doc, wcag), _speed_doc(psi_file or psi_path(run_id)), run_id, review=review,
                           expected=a11y_expected(bundle), hosts=(host(prod), host(mig)))
    out["review"] = review   # the served page's poll recomputes the rows from it (demo_serve.perf_poll)
    return out


# --- page speed (spec the design notes, §3, §4) ----------------------
# The build embeds what out/a11y/<run8>/a11y-perf.json holds when it runs (SPEED-NO-REBUILD: a speed run after the build
# reaches the served page through GET /api/speed). Each page carries speed_reading's readings, desktop first, as
# page["speed"] = {"desktop": reading, "mobile": reading}; data["speed"] carries the run's About lines, the per-word
# counts over every page, and the words card's speed entries ({term, def}) for the page to render. The engine's
# `machine` (the measuring computer's host name) is never embedded: speed_reading returns none of the stored runs.

def speed_path(run_id):
    """out/a11y/<run8>/a11y-perf.json, where a11y_lane keeps a run's readings."""
    return os.path.join(ROOT, "out", "a11y", (run_id or "unknown")[:8], "a11y-perf.json")


def _speed_doc(path):
    return speed_doc_and_sha(path)[0]


def stamp_readings_sha(a11y, sha):
    """data.a11y.readingsSha256, the digest of the readings file this page's accessibility was built from (the WCAG
    Apply self-check). D2: the one helper the build and a measurement refresh both record it with."""
    if isinstance(a11y, dict):
        a11y["readingsSha256"] = sha


def speed_doc_and_sha(path):
    """(doc, sha256 hex of the file's bytes) from ONE read: the readings a build uses and the digest it records
   , so the WCAG Apply self-check can tell whether the server reads the same file.
    ({}, None) when the file cannot be read; a file that is not a JSON object reads {} with its digest."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except (OSError, TypeError):
        return {}, None
    sha = hashlib.sha256(raw).hexdigest()
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}, sha
    return (doc if isinstance(doc, dict) else {}), sha


def speed_words():
    """The words card's speed entries: every word a speed reading prints, defined (the PDF-era rule: every word the
    record uses, the record defines). Bands and floors come from speed_reading, so the card never drifts from the
    reading."""
    n = sr.REPEATS
    rows = {r[0]: r for r in sr.READ}
    lcp = (f"{rows['lcp'][4] / 1000:g} s", f"{rows['lcp'][5] / 1000:g} s")
    cls = (f"{rows['cls'][4]:g}", f"{rows['cls'][5]:g}")
    tbt = (f"{rows['tbt'][4]:g} ms", f"{rows['tbt'][5]:g} ms")
    floor = sr.FLOOR
    return [
        {"term": "Speed (desktop), Speed (mobile)", "def": (
            "How fast the migrated page loads beside the production page, measured in a lab by the computer that built "
            "this file with Lighthouse, never by Applitools. Desktop is read first; mobile only when it was measured too. "
            "Speed is a fact about a page, never an issue: it adds no issue and changes no page's state or counts.")},
        {"term": sr.WORDS["not_measured"], "def": "This file holds no speed measurement of the page in that form "
                                                  "factor: it was never measured."},
        {"term": sr.WORDS["not_measured_runs"].format(detail=f"n of {n} runs completed"), "def": (
            f"A side had fewer than {n} runs of Lighthouse completed (or a completed run's figures lack one the reading "
            f"needs), so it has no median and no number is printed for either side. The reason Lighthouse gave for each "
            f"run that did not complete is shown (a page that answered with an error, a timeout).")},
        {"term": sr.WORDS["not_compared"].split(" (")[0], "def": (
            "One side's page redirected to another host (named), or its runs were measured as another form factor: "
            "no number from that side is compared.")},
        {"term": sr.WORDS["not_compared"].format(detail="HTTP error"), "def": (
            "Applitools' data shows either site answered the page with an HTTP error (4xx or 5xx), so its speed is "
            "never compared, in either form factor, whatever was measured; it counts in no slower, faster or about the "
            "same total.")},
        {"term": sr.WORDS["slower"], "def": (
            "The migrated score is lower beyond noise; or main content shown, layout shift or blocking time falls a band "
            "on migrated with its gap beyond noise; or one of them is worse beyond noise and migrated sits in its Poor "
            "band. Slower wins over faster when both hold: the record never reads better than it is.")},
        {"term": sr.WORDS["faster"], "def": (
            "The migrated score is higher beyond noise, and no read metric (score, main content shown, layout shift, "
            "blocking time) is worse beyond noise and none fell a band even inside the noise.")},
        {"term": sr.WORDS["same"], "def": (
            "Neither slower nor faster: the gaps are inside the noise of these runs, or a metric is worse while the "
            "score is better (the sentence under the line names it). It is not a claim that the two pages are equally "
            "fast.")},
        {"term": "Worse, About the same, Better", "def": (
            f"The Overview's Performance card, per form: how many pages' migrated performance score is lower than "
            f"production's by more than {floor['score']:g} points (worse), higher by as much (better), or within "
            f"\u00b1{floor['score']:g} (about the same) -- {sr.FLOOR_WORDS}. The one definition the Overview's Performance tab uses "
            f"too. A drop inside the floor still prints its number, neutral: "
            f"\u201c\u25bc6 ({sr.WITHIN})\u201d.")},
        # D3 E: "within ±10" is defined once, by the Performance words (perf_sheet.words), always in the card beside these
        {"term": "Metrics: \u2026 worse, Metrics: \u2026 better, " + sr.METRICS_SAME, "def": (
            "The metric word, a different claim from the score's: which of main content shown (LCP), layout shift "
            "(CLS) and blocking time (TBT) moved beyond noise on migrated. It decides the speed word (slower, faster, "
            "about the same) named with what decided it in the reading's details.")},
        {"term": "Metrics worse (LCP/CLS/TBT)", "def": (
            "The Overview's Page speed table's last column: how many of the compared pages have at least one of LCP, "
            "CLS and TBT worse beyond noise on migrated, whatever their score did. It is not part of the row's sum.")},
        {"term": "Compared (Page speed)", "def": (
            "The Overview's Page speed table's first column: the pages whose production and migrated speed readings "
            "were both measured and compared. Compared, Not compared and Not measured add up to the pages shown.")},
        # SPEED-DETAILS: "details" only where it says more than the cell, and it opens in place
        {"term": "details (Each page)", "def": (
            "In the Performance tab's Each page table, beside a cell's reading: opens, in place, what the cell does not "
            "already say: the reading's full line, what decided it, the engine's reasons, where and when it was "
            "measured, and each side's figures run by run. A cell with nothing more, such as one not measured or not "
            "compared, has no details. Opening it never opens the page; the page's path, at the left of its row, does.")},
        {"term": "Score", "def": ("Lighthouse's performance score, 0 to 100, its own weighting of main content shown, "
                                  "blocking time, layout shift, first content shown (FCP) and Speed Index; the number "
                                  "pagespeed.web.dev shows. It leads the reading.")},
        {"term": "Main content shown (LCP)", "def": (
            f"Largest Contentful Paint: when the page's largest text or image is drawn. Good up to {lcp[0]}, Needs "
            f"improvement up to {lcp[1]}, Poor above (Core Web Vitals).")},
        {"term": "Layout shift (CLS)", "def": (
            f"Cumulative Layout Shift: how much the page moves while it loads. Good up to {cls[0]}, Needs improvement up "
            f"to {cls[1]}, Poor above (Core Web Vitals).")},
        {"term": "Blocking time (TBT)", "def": (
            f"Total Blocking Time: how long the page cannot respond to input while it loads, the lab stand-in for "
            f"responsiveness (INP). Good up to {tbt[0]}, Needs improvement up to {tbt[1]}, Poor above (Lighthouse's "
            f"mobile bands, used for desktop and mobile alike).")},
        {"term": "First content shown (FCP)", "def": (
            "First Contentful Paint: when the page's first text or image is drawn. Shown in a reading's details as "
            "each side's median; it is part of Lighthouse's score, but on its own it never decides slower, faster or "
            "about the same.")},
        {"term": "Speed Index", "def": (
            "How quickly the page's content is visibly filled in while it loads, from Lighthouse's video of the load "
            "(seconds; lower is quicker). Shown in a reading's details as each side's median; it is part of "
            "Lighthouse's score, but on its own it never decides slower, faster or about the same.")},
        {"term": "Good, Needs improvement, Poor", "def": (
            "The band a metric falls in, by the published thresholds given with each metric. A metric falls a band when "
            "migrated's band is worse than production's.")},
        {"term": "Beyond noise", "def": (
            f"A gap counts only when the difference between migrated and production is larger than both the larger "
            f"side's spread over its runs and a floor: score {floor['score']:g} points, main content shown "
            f"{floor[sr.LCP] / 1000:g} s and {sr.LCP_FLOOR_SHARE * 100:g} % of production's, layout shift "
            f"{floor[sr.CLS]:g}, blocking time {floor[sr.TBT]:g} ms. Lab scores move by 5 to 10 points between runs on "
            f"one computer, so a smaller gap is never read as a difference.")},
        {"term": f"Median of {n} runs", "def": (
            f"Each side's figures are the middle value of its {n} runs (the runs alternate between the two sites); "
            f"the spread is the largest minus the smallest value over those runs.")},
        {"term": "Desktop, mobile", "def": (
            f"The form factor Lighthouse measured as: {sr.PRESET['desktop']}, or {sr.PRESET['mobile']}. The two are "
            f"never compared with each other.")},
        {"term": sr.BENCH, "def": sr.BENCH_DEF},
        {"term": "Lab numbers", "def": sr.LAB + " The time, the Lighthouse and Chromium versions and the form factor "
                                                "are printed with every reading."},
        *({"term": t, "def": d} for t, d in sr.REASON_TERMS),
    ]


def _speed_pages(doc, run_id):
    """The readings file's pages when it is this run's (its 8-character id, and its full id when it records one);
    else, or when the file is not the shape the engine writes, {}."""
    if not isinstance(doc, dict) or not run_id:
        return {}
    if doc.get("run") != run_id[:8] or (doc.get("run_full") and doc.get("run_full") != run_id):
        return {}
    return al.stored_pages(doc.get("pages"))   # a reading kept under an older form of the path joins its page


COMPARED = ("slower", "faster", "same")


def _speed_reading(speed, form, urls):
    """speed_reading.reading, or not measured when a malformed entry cannot be read."""
    try:
        return sr.reading(speed, form, urls=urls if isinstance(urls, dict) else None)
    except Exception:   # any error reading a malformed entry is not measured, never a crash
        return sr.reading(None, form)


def _http_error_reading(form):
    """A page either site answered with an HTTP error is never compared for speed."""
    r = sr.reading(None, form)
    r.update(key="not_compared", word=sr.WORDS["not_compared"].format(detail="HTTP error"), http_error=True,
             short="not compared (HTTP error)", ovKey=perf_sheet.OV_GAPS[0][0])   # final look F2: one split
    r["line"] = r["word"].replace("Speed:", f"Speed ({form}):", 1) + "."
    return r


def speed_of(page, form):
    """The page's `form` speed reading as every surface reads it -- the Pages table, pages.csv
    and the page's speedOf (its twin, from data.speed.httpReading). A page either site answered with an HTTP error is
    never compared, whatever reading it holds: the HTTP-error reading, else its own."""
    if http_error(page):
        return _http_error_reading(form)
    return (page.get("speed") or {}).get(form)


def attach_speed(pages, doc, run_id):
    """Set page["speed"] on every page from the readings file `doc` (a file of another run is never read) and return
    data["speed"]: {measured, about, summary, words}. Adds no issue and changes nothing else on a page. About counts
    a page for a form only when its reading compares the two sides (slower, faster, about the same), and its sentence
    pools only those pages' runs of that form."""
    stored = _speed_pages(doc, run_id)
    readings, runs = {}, {f: {"prod": {"runs": []}, "mig": {"runs": []}} for f in sr.FORMS}
    counted = {f: 0 for f in sr.FORMS}
    for p in pages:
        entry = stored.get(p["path"])
        entry = entry if isinstance(entry, dict) else {}
        speed, urls = entry.get("speed"), entry.get("urls")
        p["speed"] = {f: _speed_reading(speed, f, urls) for f in sr.FORMS}
        p["speed"] = {f: speed_of(p, f) for f in sr.FORMS}   # the one HTTP-error rule (speed_of)
        readings[p["path"]] = p["speed"]
        for f in sr.FORMS:
            if p["speed"][f]["key"] not in COMPARED:
                continue
            e = sr.form_entry(speed, f)
            counted[f] += 1
            for s in ("prod", "mig"):
                runs[f][s]["runs"] += [r for r in sr._runs(e.get(s)) if r.get("form") in (None, f)]
    about, kv = [], []
    for f in sr.FORMS:
        text = sr._where_when(runs[f], f, None)[0] if counted[f] else None
        if counted[f]:
            about.append(f"Speed ({f}): {counted[f]} of {len(pages)} pages measured." + (f" {text}" if text else ""))
            c = sr.where_when_cells(runs[f], f, None)
            kv.append({"form": f, "cells": [SPEED_OV["forms"][f], f"{counted[f]} of {len(pages)}",
                                            *((c["when"], c["lighthouse"], c["chromium"], c["machine"]) if c
                                              else ("not recorded",) * 4)]})
        else:
            about.append(f"Speed ({f}): not measured")
    measured = any(counted.values())
    return {"measured": measured, "about": about if measured else [sr.WORDS["not_measured"]],
            "summary": sr.summary(readings, [p["path"] for p in pages]), "words": speed_words(),
            # an HTTP-error page's reading, Python's, which the page's speedOf reads (speed_of's twin)
            "httpReading": {f: _http_error_reading(f) for f in sr.FORMS},
            "ov": SPEED_OV, "ovAbout": {"cols": SPEED_OV_ABOUT, "help": SPEED_OV_HELP, "rows": kv}}


# P4b ("long sentences and paragraphs are not good"): the Overview's speed card is tables. Its words: the
# counts table (one row per form, one column per word key, not_measured_runs counted as not measured, R-TALLY), the
# where/when key-value table (one row per form compared, cells cut from the About sentence by speed_reading), and each
# page's row (the reading's `short`, its `scores` as band badges and change chip, the sentence behind "details")
SPEED_OV = {
    "head": "Page speed", "caption": "Pages by metric, Lighthouse (this machine)", "formCol": "Form",
    # final look F2: the score columns (worse / about the same / better) are the Performance card's alone;
    # this table keeps the metric word's count and perf_sheet's one split of the pages never compared (OV_GAPS). The
    # metric column is drawn even at zero ("keep"), a gap column only where a row has one.
    # SPEED-CARD-SUMS: each row adds up to the pages shown -- "Compared" (a reading whose score
    # key is worse / same / better, counted as one) plus the OV_GAPS split; Metrics worse moves last, a count among the
    # compared pages that is not part of the sum, and "sums" says so under the table
    "cols": [["compared", "Compared"], *[list(c) for c in perf_sheet.OV_GAPS], ["metrics", "Metrics worse (LCP/CLS/TBT)"]],
    "keep": ["compared", "metrics"], "floor": None,
    "sums": "Rows add up to {n} pages (Metrics worse aside)",   # A short line; the words card defines both
    "countAs": {"not_measured_runs": "not_measured", "worse": "compared", "same": "compared", "better": "compared"},
    "forms": {"desktop": "Desktop", "mobile": "Mobile"},
    "none": sr.WORDS["not_measured"], "pageCol": "Page", "each": "Each page", "details": "details",
    "kvCaption": "Where and when, per form factor", "pagesCaption": "Each page: median scores, production then migrated",
}
SPEED_OV_ABOUT = ["Form", "Run pages compared", "Measured", "Lighthouse", "Chromium", sr.BENCH]
SPEED_OV_HELP = {sr.BENCH: sr.BENCH_DEF}   # A column header's "?" -- Python's definition, as the words card's


# --- accessibility (A11Y-PERF-UI-TANDEM, 10-07; brief .superpowers/sdd/perf-lane/task-a11y-s2-pins-brief.md Part 2) ---
# Every page carries page["a11y"] = a11y_reading.facts(...) from the readings file speed reads; a11y_reading computes every
# word (PYTHON-OWNS-CLAIMS). A report is named by its file name and SHA-256, never its path (R-A11Y-PATH: a path
# carries the user's home directory into a finalized file); the engine's `machine` is never embedded.

def _a11y_entry(stored, path):
    e = (stored.get(path) or {}) if isinstance(stored.get(path), dict) else {}
    e = e.get("a11y")
    return e if isinstance(e, dict) and isinstance(e.get("mig"), dict) else None


def a11y_expected(bundle):
    """The form and size this run's accessibility readings must have been taken at (A11Y-DESKTOP-DEFAULT):
    desktop, at the run's captured desktop viewport (a11y_lane.viewport) when it has one; else desktop at any size."""
    return {"form": ar.EXPECTED_FORM, **(al.viewport(bundle) or {})}


def _a11y_about(entries, expected=None):
    """ "Accessibility: Lighthouse <v>, <form> <W>x<H>, <earliest UTC time>" over the measured sides of the JUDGED
    entries only (a reading at another form or size, a11y_reading.size_reason, is not this run's); None when none."""
    entries = [e for e in entries if ar.checked_side(e, expected=expected)[0]]
    sides = [s for e in entries for s in (e["mig"],) if s.get("measured")]
    times = sorted(s["fetched"] for s in sides if isinstance(s.get("fetched"), str))
    versions = sorted({str(s["lighthouse"]) for s in sides if s.get("lighthouse")})
    # a judged side that was measured is a reading whatever its record lacks -- the band and the run
    # read measured as its pages do (never less settled than they are); the missing piece is said, never guessed
    if not sides:
        return None
    c = _a11y_about_cells(sides, times, versions)
    return f"Accessibility: Lighthouse {c[0]}, {c[1]}, {c[2]}"


A11Y_ABOUT_COLS = ["Lighthouse", "Screen", "Measured from"]   # The About sentence's pieces, as key-value cells


A11Y_ABOUT_MISSING = {"version": "(version not recorded)", "time": "time not recorded"}


def _a11y_about_cells(sides, times, versions):
    m = re.match(r"(\d{4}-\d\d-\d\d)T(\d\d:\d\d)", times[0]) if times else None
    when = (f"{m.group(1)} {m.group(2)} UTC" if m else times[0]) if times else A11Y_ABOUT_MISSING["time"]
    screens = []
    for sd in sides:
        vp = sd.get("viewport") if isinstance(sd.get("viewport"), dict) else None
        w = f"{sd.get('form') or 'unknown form'}" + (f" {vp.get('width')}x{vp.get('height')}" if vp else "")
        if w not in screens:
            screens.append(w)
    return [", ".join(versions) or A11Y_ABOUT_MISSING["version"], ", ".join(sorted(screens)), when]


def a11y_mobile_key(entry, http_err):
    """A page's mobile accessibility, for the Overview's Mobile row only (a score, never judged): scored when both
    sides have a mobile score, not_compared on an HTTP-error page, else not_measured."""
    if http_err:
        return {"key": "not_compared"}
    sc = ar.mobile_scores(entry if isinstance(entry, dict) else {})
    return {"key": "scored" if sc["prod"] is not None and sc["mig"] is not None else "not_measured"}


def wcag_entries(stored, wcag):
    """WCAG setting: ({path: page entry with its accessibility entry passed through
    wcag_levels.filter_entry}, {path: left-out ids present}) -- a new dict; the stored pages are never altered. The one
    place a check leaves the reading: every consumer (facts, rows, issues, regression, the Performance view) reads this."""
    setting = wl.normal(wcag)
    out, left = dict(stored), {}
    for path, v in stored.items():
        if isinstance(v, dict) and isinstance(v.get("a11y"), dict):
            fe, gone = wl.filter_entry(v["a11y"], setting)
            out[path] = {**v, "a11y": fe}
            left[path] = gone
    return out, left


def _a11y_titles(stored):
    """{audit id: Lighthouse's title} over every failing check either side of the stored entries records (unfiltered: a
    title is a name, never a reading)."""
    out = {}
    for v in stored.values():
        e = v.get("a11y") if isinstance(v, dict) else None
        for side in ((e.get("mig"), e.get("prod")) if isinstance(e, dict) else ()):
            for i, a in ((side.get("failing") or {}).items() if isinstance(side, dict) and isinstance(side.get("failing"), dict) else ()):
                if isinstance(a, dict) and isinstance(a.get("title"), str) and a["title"]:
                    out.setdefault(i, a["title"])
    return out


def stored_wcag(env_dir, prod, mig):
    """(setting, storeError): the site pair's stored WCAG setting (a11y_settings.entry, hosts lowercased as the server
    keys them -- review m2) and the store's own sentence when the file is there but unusable, else None."""
    s = a11y_settings.entry(env_dir, str(prod).lower(), str(mig).lower())
    return s, (a11y_settings.LAST_ERROR or None)


def stamp_wcag(a11y, prod, mig, store_error=None):
    """data.a11y.wcag as every path leaves it: the pair it was read for and, when the store was unusable, why."""
    w = (a11y or {}).get("wcag") if isinstance(a11y, dict) else None
    if isinstance(w, dict):
        w["pair"] = f"{str(prod).lower()} → {str(mig).lower()}"
        if store_error:
            w["storeError"] = store_error
        else:
            w.pop("storeError", None)
    return a11y


_UNDER = re.compile(r"(no automated checkpoint failures found|\d+ failing checkpoint checks?)")


def _under(text, label):
    """Under a setting other than the default, the checkpoint result says which setting it is under --
    as the rules Lighthouse runs at that level, never the level itself ("under WCAG 2.2 A" read as conformance)."""
    # "with the <label> rules Lighthouse runs", never "under" a level
    return _UNDER.sub(lambda m: f"{m.group(1)} with the {label} rules Lighthouse runs", text) if isinstance(text, str) else text


_CATALOG = re.compile(r'<li data-help-audit="([^"]+)"><h4>(.*?)</h4>')
_CATALOG_TITLES = None


def catalog_titles():
    """{audit id: title} from the page's own accessibility help catalog (Lighthouse 12.8.2's audit titles, every check
    Lighthouse runs), so a WCAG count line names a left-out check as the page does, never by its bare id (T5 concern 1)."""
    global _CATALOG_TITLES
    if _CATALOG_TITLES is None:
        import html as _html
        try:
            with open(TEMPLATE, encoding="utf-8") as fh:
                _CATALOG_TITLES = {i: _html.unescape(re.sub(r"<[^>]+>", "", t)).strip().rstrip(".") for i, t in _CATALOG.findall(fh.read())}
        except OSError:
            _CATALOG_TITLES = {}
    return _CATALOG_TITLES


def wcag_describe(setting, titles, manual=0):
    """data.a11y.wcag: wcag_levels.describe, plus leftOutRefs {would-be stable ref: audit id} -- the ref each left-out
    check's issue ("a11y:<id>") takes, as "A-" and the key's full SHA-256 (stable_ids prints a prefix of it), so the page
    can say a kept mark's issue is left out by the setting rather than gone, never matching on its own."""
    # A check is named by the help catalog's title -- the one the grid prints -- and only a check the catalog lacks
    # by the readings' title, with no trailing period (a failing title is the check's failing form, "...do not have...")
    w = wl.describe(setting, {**{i: str(t).strip().rstrip(".") for i, t in (titles or {}).items()}, **catalog_titles()})
    # The grid lists the manual checks Lighthouse reports beside the automated ones the count line counts; the line
    # says they are outside them (`manual`: how many this run's readings list, computed, never a literal)
    if manual:
        tail = (f" Also listed: {manual} manual {'check' if manual == 1 else 'checks'} on this run's pages, outside these "
                f"{w['of']} automated "
                f"checks: Lighthouse does not perform {'it' if manual == 1 else 'them'}, so "
                f"{'it raises' if manual == 1 else 'they raise'} no issue.")
        w["lines"] = {k: v + tail for k, v in w["lines"].items()}
    w["leftOutRefs"] = {f"A-{_ref_hash('a11y:' + i['id'])}": i["id"] for i in w["leftOut"]}
    # The words the page's WCAG picker prints, "rules" on every one (never the level alone).
    # checked: the setting IN FORCE, shown whatever the picker shows; choices: per Standard|best practice, the choice's
    # name, its "not applied" mark while it differs from the setting in force, and Apply's pending sentence
    # T6 n1: one source for the words -- wcag_rules_label
    rules = lambda k, b: wcag_rules_label({"standard": k, "bp": b})   # noqa: E731
    w["checked"] = f"Checked with {rules(w['setting']['standard'], w['setting']['bp'])}"
    w["options"] = [{**o, "rules": f"{o['label']} rules"} for o in w["options"]]
    # WCAG-MARK-SHORT (10-11): the mark beside the picker does not repeat "rules" (the select says it); where it
    # would still wrap the one-row top bar the page shows `short` and puts `title`, the choice in full, in its title
    w["choices"] = {f"{k}|{int(b)}": {"label": rules(k, b), "notApplied": f"{wcag_choice_name(k, b)} — not applied",
                                      "short": "Not applied", "title": f"{rules(k, b)} — not applied",
                                      "pending": f"Rebuilding this run with {rules(k, b)}. Nothing is checked again."}
                    for k, _ in wl.STANDARDS for b in (True, False)}
    # The rules-run fraction rides the CSV words ONCE -- the wcag_setting column's words in the
    # words card's pages.csv entry -- and the score columns are said not to follow the setting
    # "with the <label> rules", never "under WCAG"; m4: the note names its files (it follows issues.csv's words)
    w["csvNote"] = (f"pages.csv's and issues.csv's wcag_setting column names the WCAG setting every accessibility result "
                    f"and count in the row was judged with, here {wcag_rules_label(w['setting'])}: "
                    f"{wcag_rules_run(w['setting'])}. The Accessibility score production and Accessibility score migrated "
                    "columns hold Lighthouse's own score over all its checks; it does not follow the WCAG setting.")
    # The What was checked dialog marks the checks axe-core holds experimental, from TABLE's flag (Python's words)
    w["experimental"] = {i: "experimental in axe-core" for i, t in wl.TABLE.items() if t["experimental"]}
    # why the setting cannot be changed, and Apply's two answers with no
    # sentence of the server's own -- Python's words; the page picks the case (wcagWhy, wcagApply)
    w["why"] = dict(WCAG_WHY)
    return w


WCAG_WHY = {
    "noRoute": "Cannot be changed here: this review server does not offer the WCAG setting.",
    "noReason": "Cannot be changed here: the review server gave no reason.",
    "unknown": "Cannot be changed here: the review server has not said whether it offers the WCAG setting.",
    "unreached": "Cannot be changed here: the review server could not be reached.",
    "applyUnreached": ("The review server could not be reached, so whether the setting was saved is not known; the run "
                       "shown is unchanged."),
    "applyNoWords": ("The review server answered {status} and did not say whether the setting was saved; the run shown "
                     "is unchanged."),
}


def wcag_rules_label(setting):
    """ "WCAG 2.2 AA rules + best practice": the setting named by its rules, never the level alone."""
    s = wl.normal(setting)
    return f"{dict(wl.STANDARDS)[s['standard']]} rules" + (" + best practice" if s["bp"] else "")


def wcag_choice_name(standard, bp):
    """ "WCAG 2.2 AA + best practice": a choice's name beside the picker, whose select already says "rules"
    (WCAG-MARK-SHORT); "+ best practice" is never abbreviated."""
    return dict(wl.STANDARDS)[wl.normal({"standard": standard, "bp": bp})["standard"]] + (" + best practice" if bp else "")


def wcag_rules_run(setting):
    """The rules-run fraction of a setting: wcag_levels.rules_run, the one formula About and these words share."""
    return wl.rules_run(setting)


def wcag_words(setting):
    """The words card's six WCAG terms, worded for the setting in force, each flagged wcag: true.
    "rules", never "criteria"; no sentence says or implies conformance."""
    s = wl.normal(setting)
    label = wcag_rules_label(s)
    names = [o for _, o in wl.STANDARDS]
    exp = [i for i, t in wl.TABLE.items() if t["experimental"]]
    titles = catalog_titles()
    exp_names = " and ".join(f"“{titles.get(i, i)}”" for i in exp)
    bp_n = sum(v["bp"] for v in wl.TABLE.values())
    raise_n = sum(wl.raises(i, s) for i in wl.TABLE)
    # Each term carries wcag: true, so the page defines them only where it names the setting (a11yWordsCard)
    return [{**t, "wcag": True} for t in [
        {"term": "WCAG standard",
         "def": "The version and level of the Web Content Accessibility Guidelines (WCAG) whose rules decide which of "
                f"Lighthouse's automated accessibility checks can raise an issue: {', '.join(names[:-1])} or "
                f"{names[-1]} ({names[0]} unless changed). It is set in a served review and applies to every run of "
                f"the same production and migrated sites. This file's setting is the {label}. Choosing a standard is not a "
                "WCAG conformance claim: automated rules find some failures, not all."},
        {"term": "Level A / AA / AAA",
         "def": "WCAG's three levels, A the most basic. A standard at AA uses its Level A and AA rules; at AAA, its "
                f"Level A, AA and AAA rules. With the {label}, the review uses {wcag_rules_run(s)}. At AAA "
                f"Lighthouse runs {wl.aaa_run()} of axe-core's {wl.AXE_AAA} Level AAA rules."},
        {"term": "best practice",
         "def": f"Lighthouse's {bp_n} accessibility checks that no WCAG rule asks for (heading order, for one). The "
                "Best practice box decides whether they can raise an issue; it is on unless changed."},
        {"term": "can raise an issue",
         "def": "A check the WCAG setting lets count: where it fails on the migrated page, it is an accessibility "
                f"issue there. With the {label}, {raise_n} of the {len(wl.TABLE)} checks Lighthouse runs can."},
        {"term": "left out by your WCAG setting",
         "def": "A check the WCAG setting does not let raise an issue. It is neither a pass nor a failure: it is in "
                "no list, count, page state or CSV column of failures, only under Checks not run, and why, in What "
                "was checked, "
                "with its level. Lighthouse's own HTML report still lists it. A mark on its issue is kept and "
                "returns with the issue when the setting lets the check raise one again."},
        {"term": "experimental rule",
         "def": f"An axe-core rule its makers mark experimental (still being developed); Lighthouse runs it anyway. "
                f"{len(exp)} of the checks Lighthouse runs are: {exp_names}. The help for each check says "
                "“experimental in axe-core”, and What was checked marks it wherever it names one."},
    ]]


def wcag_doc(doc, wcag):
    """A readings file (a11y-perf.json) whose pages' accessibility entries are filtered by the WCAG setting (wcag_entries),
    for a reader that takes the whole file (perf_sheet.sheet); the file given is never altered."""
    if not isinstance(doc, dict) or not isinstance(doc.get("pages"), dict):
        return doc
    return {**doc, "pages": wcag_entries(doc["pages"], wcag)[0]}


def attach_a11y(pages, doc, run_id, issues=None, expected=None, wcag=None):
    """Set page["a11y"] on every page (a page absent from the file, or one either site answered with an HTTP error,
    still gets its facts: not measured / not compared (HTTP error), R-A11Y-ABSENT-HTTP) and return data["a11y"]:
    {measured, tally, words, about}. Each page's accessibility source reads whether both sides were measured.
    A11Y-ISSUES-NEW-ONLY (a): with `issues` given, one Accessibility issue per check NEW ON MIGRATED on some page
    is appended to it (add_a11y_issue), minted from the same facts the block prints so the two agree.
    A11Y-DESKTOP-DEFAULT: `expected` (a11y_expected(bundle)) is the form and size a reading must have; a reading
    at another one reads not measured with its reason, and when no reading is this run's, the Overview's and About's
    "not measured" carry the reason too.
    WCAG setting : `wcag` (the pair's stored setting; None = the default) filters every stored entry
    once, before any consumer reads it (wcag_entries); each page's facts carry leftOut [{id, level}] (the left-out checks
    present in its entry) and the returned dict carries wcag (wcag_levels.describe). The score is Lighthouse's own."""
    setting = wl.normal(wcag)
    raw = _speed_pages(doc, run_id)
    stored, left = wcag_entries(raw, setting)
    # a page whose production site answered an HTTP error has no base URL reading to compare --
    # the one source the Performance tab reads too (perf_sheet.sheet)
    stored = ar.base_http_pages(stored, pages)
    every = _a11y_titles(raw)   # describe's per-option lines name a check by Lighthouse's title whatever the setting
    label = wl.describe(setting)["label"]
    err = {p["path"] for p in pages if checkpoint_http_error(p)}
    # "N of M production pages measured" counts this run's pages only (the words say "in this run")
    ours = {p["path"] for p in pages}
    run_pages = {path: v for path, v in stored.items() if path in ours and _a11y_entry(stored, path)}
    prod = {"measured": 0, "by_audit": {}}  # Base evidence is optional regression context, never an issue gate.
    used, ids, titles = [], [], {}
    for p in pages:
        e = _a11y_entry(stored, p["path"])
        bad = p["path"] in err
        # A stored entry that is there but cannot be read is "not counted", never "not checked yet"
        held = isinstance(stored.get(p["path"]), dict) and stored[p["path"]].get("a11y") is not None
        unread = held and e is None
        try:
            if e and not isinstance(e.get("mig"), dict):     # not measured, never a crash, never clean
                e = None
            nm = ar.element_names(e["mig"], ar.failing_ids(e)) if e else {}
            f = ar.facts(e, prod=prod, names=nm, http_error=bad, expected=expected)
            f["report"] = {k: {"file": os.path.basename(v["path"]), "sha256": v["sha256"]}
                           for k, v in f["report"].items()}
        except Exception:   # a malformed entry reads not measured, never a crash (as speed's M2)
            e, nm, f, unread = None, {}, ar.facts(None, http_error=bad), held
        # The page's not-counted state as data -- the band, What was checked's lead and its rows read it
        f["reason"] = None if f.get("key") in ar.COMPARED else ar.not_counted(e, expected, http_error=bad, unreadable=unread)
        if unread:   # a record that is not one is unreadable on the base URL side too -- unless the
            # production site answered an HTTP error (base_http_pages marked that side, and the mark wins)
            raw = stored[p["path"]]["a11y"]
            f["baseReason"] = ar.not_counted(raw if ar.base_http_marked(raw) else None, expected, unreadable=True,
                                             side="prod")
            # the regression names the checkpoint by the state its reason gives (never Not checked yet)
            f["regression"] = ar.not_assessed(None, expected, http_error=bad, unreadable=True)
        # only a page whose checkpoint was judged had a check left out of the judging
        f["leftOut"] = ([{"id": i, "level": wl.level_words(i)} for i in left.get(p["path"], [])]
                        if f.get("key") in ar.COMPARED else [])
        if setting != wl.DEFAULT and f.get("key") in ar.COMPARED:
            for k in ("line", "boxedLine"):
                f[k] = _under(f.get(k), label)
            for sg in f.get("segs") or []:
                sg["label"] = _under(sg.get("label"), label)
        p["a11y"] = f
        try:
            p["a11yMobile"] = a11y_mobile_key(stored.get(p["path"]), bad)
        except Exception:   # a malformed mobile entry is not measured, never a crash
            p["a11yMobile"] = {"key": "not_measured"}
        # R-A11Y-ROW-FIELD: pages.csv's accessibility cells, computed here -- the page never parses the facts
        p["a11yRow"] = ar.row(p["path"], e, http_error=bad, expected=expected)
        # pages.csv's score cells with no figure name the side's state (a11y_cells_of), never "none"
        p["a11yRow"].update(_a11y_score_states(f, bad))
        if setting != wl.DEFAULT and f.get("key") in ar.COMPARED:
            p["a11yRow"]["accessibility"] = _under(p["a11yRow"]["accessibility"], label)
        # a page not counted is named by its state everywhere -- its mark's tooltip, its block's
        # label and its pages.csv cell print the state's row (Not checked yet, Not counted: ..., Could not be measured:
        # ..., Couldn't check (HTTP error)), never "not measured"
        if f["reason"]:
            row = f["reason"]["row"]
            f["segs"] = [{"label": row, "items": []}]
            # the head claims no desktop check of a page not counted; M5: the state's own mark
            f["head"] = ar.HEAD_UNCOUNTED
            f["line"] = f"{f['head']} {row}"
            f["mark"] = ar.STATE_MARK[f["reason"]["key"]]
            p["a11yRow"]["accessibility"] = f"Accessibility: {row}"
        # review of 4811814b M1 (RULED): the page splits no Python text -- each check's words after its plain name (the
        # page prints the name under Lighthouse's title, then these), keyed by audit id (one segment per check per page);
        # None where the text does not open with the name (the page then prints the text whole)
        if f.get("key") == "incomplete":    # judged, but not every check evaluated -- its own mark
            f["mark"] = ar.STATE_MARK["incomplete"]
        p["a11yRest"] = {i["id"]: i["text"][len(i["plain"]):] if i["text"].startswith(i["plain"]) else None
                         for s in f["segs"] for i in s["items"]}
        src = (p.get("sources") or {}).get("a11y")
        if src is not None:
            src["ran"] = f["key"] in ar.COMPARED
            src["compared"] = "compared" if src["ran"] else None
        # an HTTP-error page holds no issue of ours (ERRPAGE-NO-ISSUES; drop_error_page_issues stays last too).
        # A11Y-ISSUES-EVERY-FAILURE: every check failing on migrated on a compared page is an issue
        # there, and lifts it (checkpoint-first, 10-28) -- new, fails on both and unsettled alike; a fixed check makes none
        if issues is not None and e and not bad and f["key"] in ar.COMPARED:
            lhr = _lhr(e["mig"])
            reg = ar.regression(e, expected)
            for a in ar.checkpoint_failures(e, expected):
                a["regression"] = reg["cases"].get(a["id"], "unknown")
                # issues.csv names why the base URL is not compared -- its side's state, or the sizes
                a["unassessed"] = (f"base URL: {f['baseReason']['row']}" if f.get("baseReason") else
                                   A11Y_SIZES_DETAIL if reg["word"] == ar.NOT_ASSESSED_SIZES else None)
                x = add_a11y_issue(issues, p, a, nm, prod, both=False, desc=_a11y_desc(lhr, a["id"]))
                # where Lighthouse placed each failing element, boxed on the migrated capture; P5b R-2: a
                # malformed report (a list lhId, ...) is a report not read, never a stopped build
                try:
                    w = a11y_where(_lhr(e["mig"]), e["mig"].get("form"), a["id"], p.get("shots") or {},
                                   no_report=a11y_no_report(e["mig"]))
                except Exception:
                    w = {"bp": None, "boxes": [], "drawn": 0, "total": 0, "text": A11Y_NO_REPORT,
                         "short": A11Y_NO_REPORT}
                w["unboxed"] = a11y_unboxed_key(w, x["names"][str(p["id"])].get("total"))
                w["prodKey"] = a11y_prod_key(e, a["id"], expected)
                x.setdefault("where", {})[str(p["id"])] = w
                _place_a11y(p, x)
                if w.get("drawn"):     # P5b T-3: the block says where its elements are drawn
                    ar.boxed(f)
                    p["a11yBoxed"] = True
        if e and not bad:
            used.append(e)
        for s in f["segs"]:
            for i in s["items"]:
                if i["id"] not in titles:
                    ids.append(i["id"])
                    titles[i["id"]] = i["title"]
    about = _a11y_about(used, expected)
    manual = len(a11y_manual_ids(pages))
    # All pages' key names each mark by the tally's words for its keys, without the count -- one word per key
    keys = [[k, w.replace("{n} ", "", 1)] for k, w in ar.TALLY["order"]]
    if setting != wl.DEFAULT:    # a judged key names the setting it was judged with (never "under WCAG")
        keys = [[k, w + f" with the {label} rules Lighthouse runs" if k in ar.COMPARED else w] for k, w in keys]
    band = a11y_band(pages, stored, err, expected, None if setting == wl.DEFAULT else label,
                     left=len({x["id"] for p in pages for x in (p.get("a11y") or {}).get("leftOut") or []}))
    if about and isinstance(band.get("pages"), list) and band.get("words"):
        # a partial run's About row names its coverage and states as the band does (one source)
        counts, coverage, _ = ar.band_tally(band["pages"])
        about = ar.about_line(about, counts, coverage, band["words"])
    if not about:
        # P3 / R54 / no reading this run can count -- every sentence that says so (the band, the
        # About row, the WCAG line, the empty grid, the Check button's definition) names each page's state in the one
        # vocabulary, from the pages' own structured reasons (p.a11y.reason; nothing parses English), with how many pages
        # are in it; never "not measured", never a viewport or "0 of N" (a check that never ran is not a count)
        nw = a11y_none_words([(p.get("a11y") or {}).get("reason") for p in pages])
        tally = json.loads(json.dumps(ar.TALLY))
        tally["none"] = nw["states"]
        # No reading, so no "Checked with" -- the in-force line names the setting without claiming a check; the
        # words card still defines the setting's terms, which that line prints
        wc = wcag_describe(setting, {**every, **titles}, manual)
        wc["checked"] = " ".join(x for x in (nw["checked"], f"WCAG setting: {wcag_rules_label(setting)}") if x)
        if band.get("lines") != [A11Y_BAND_UNREAD]:   # M-a: a band that could not be computed says so
            band = {"head": A11Y_BAND_HEAD, "heads": A11Y_BAND_HEADS, "lines": [nw["band"]]}
        B = a11y_buttons(False, nw)
        # no page has a reading this run can count: only the Check set (the page falls back to it for any selection)
        B["sets"] = {"check": a11y_button_set(False, nw)}
        return {"measured": False, "tally": tally, "words": wcag_words(setting) + a11y_button_words(False, nw) + a11y_tab_words(),
                "about": [nw["about"]], "keyWords": keys, **A11Y_PAGE_WORDS, "wcag": wc, "band": band,
                "buttons": B, "checkedWords": a11y_checked_words(B, nw), "help": a11y_help(B), "ask": a11y_ask(False)}
    good = [e for e in used if ar.checked_side(e, expected=expected)[0]]
    sides = [x for e in good for x in (e["mig"],) if x.get("measured")]
    cells = _a11y_about_cells(sides, sorted(x["fetched"] for x in sides if isinstance(x.get("fetched"), str)),
                              sorted({str(x["lighthouse"]) for x in sides if x.get("lighthouse")}))
    # fix-recheck-words: the buttons' words follow the selected pages -- a selection with an unread page
    # Checks, one whose every page has a reading Rechecks -- so a run with a reading ships both sets, and its words
    # card defines both labels. The Check set's definition carries no run-wide "not checked yet" (some page has one)
    unread = {**a11y_none_words(), "notYet": ""}
    B = a11y_buttons(True)
    B["sets"] = {"recheck": a11y_button_set(True), "check": a11y_button_set(False, unread)}
    return {"measured": True, "tally": json.loads(json.dumps(ar.TALLY)),
            "words": (ar.checkpoint_words(ids, titles) + ar.head_words() + wcag_words(setting)
                      + a11y_button_words(True) + a11y_button_words(False, unread) + a11y_tab_words()), "about": [about],
            "keyWords": keys, "aboutCells": {"cols": A11Y_ABOUT_COLS, "row": cells},
            **A11Y_PAGE_WORDS, "wcag": wcag_describe(setting, {**every, **titles}, manual), "band": band,
            "buttons": B, "checkedWords": a11y_checked_words(a11y_buttons(True)),
            "help": a11y_help(a11y_buttons(True)), "ask": a11y_ask(True)}


def a11y_manual_ids(pages):
    """The manual checks the grid lists -- an id outside wcag_levels.TABLE (the automated checks Lighthouse runs)
    that a page's checkpoint or base results (its facts, what the grid reads) report as "manual"; the count line says
    they are outside its count."""
    out = set()
    for p in pages:
        f = p.get("a11y") if isinstance(p.get("a11y"), dict) else {}
        for k in ("auditResults", "baseAuditResults"):
            for i, st in ((f.get(k) or {}).items() if isinstance(f.get(k), dict) else ()):
                if i not in wl.TABLE and st == "manual":
                    out.add(i)
    return out


# The Accessibility toolbar's two check buttons -- one vocabulary. With a reading they Recheck, with
# none they Check (never "Recheck" a check that never ran); below 1280 each keeps its short word (the icons are the same);
# `label` is its name for a screen reader too. The words card defines exactly these labels (a11y_button_words).
# M-c: what the server does -- demo_serve measures at the run's captured desktop viewport (a11y_lane.viewport;
# Lighthouse's desktop preset when the bundle names none), and when the check finishes a review that can rebuild its page
# rebuilds and reloads it (offline_rebuild); a review that cannot run the check shows no button
_A11Y_SIZE = ("at the desktop size this run was captured at (Lighthouse's own desktop screen when it records no single "
              "desktop size)")
# ONE outcome, the one this review has. A review whose server can run the
# check rebuilds its page when the check finishes; the words hold if that rebuild fails (the page then says why: the
# rebuild's own sentence). A served review whose api/status has not answered is promised nothing ("unknown"). A file, a
# locked copy and a package (api/status "open": false; its server has no accessibility lane, so the check answers 501)
# cannot run the check: there the buttons, their note and their definitions are not shown, so no outcome is worded.
A11Y_OUTCOME = {"mig": {"rebuild": ("When the check finishes, the page reloads with the issues found if its rebuild "
                                    "succeeds; otherwise it says why."),
                        "unknown": "The toolbar shows the check's progress while it runs."},
                "prod": {"rebuild": ("When the check finishes, the page reloads with its regression context if its rebuild "
                                     "succeeds; otherwise it says why."),
                         "unknown": "The toolbar shows the check's progress while it runs."}}
A11Y_KINDS = ("rebuild", "unknown")
A11Y_BUTTONS = {
    True: {"mig": {"label": "Recheck checkpoint", "short": "Checkpoint", "icon": "recheck",
                   "title": "Recheck checkpoint: check the selected pages' accessibility on the migrated site again",
                   "base": ("Checks the selected pages' accessibility on the migrated site (the checkpoint) again, with "
                            f"Lighthouse {_A11Y_SIZE}.")},
           "prod": {"label": "Recheck base", "short": "Base", "icon": "recheck",
                    "title": "Recheck base: check the selected pages' accessibility on the base URL again, for regression context",
                    "base": ("Checks the selected pages' accessibility on the base URL again, for regression context only: "
                             "it adds or removes no checkpoint issue.")},
           "empty": "No recorded checks for the selected pages."},
    # with no reading the buttons Check -- a check icon, never the re-run arrow
    False: {"mig": {"label": "Check checkpoint", "short": "Checkpoint", "icon": "check",
                    "title": "Check checkpoint: check the selected pages' accessibility on the migrated site",
                    "base": ("Checks the selected pages' accessibility on the migrated site (the checkpoint), with "
                             f"Lighthouse {_A11Y_SIZE}. {{notYet}}")},
            "prod": {"label": "Check base", "short": "Base", "icon": "check",
                     "title": "Check base: check the selected pages' accessibility on the base URL, for regression context",
                     "base": ("Checks the selected pages' accessibility on the base URL, for regression context only: it "
                              "adds or removes no checkpoint issue.")},
            "empty": "{empty}"},
}
# Where the buttons cannot run, the panel says so in the words naming them (one vocabulary): a file, or Measure off
# where the buttons are shown the empty grid and What was checked's lead say what the button does, once,
# with no "in a served review" hedge; where they are not, neither names it
# the act names the size it checks at, so a page Not counted for its size reads the remedy beside it
A11Y_BUTTON_ACT = "{mig} checks the selected pages at this run's desktop size."
# where a page's state row (no closing stop) is followed by the act sentence -- a page measured at another
# size, whose remedy is the shown checkpoint button -- the two are joined by this
A11Y_ACT_JOIN = ". "
A11Y_BUTTON_NOTES = {"off": "{mig} and {prod} run while the Measure control is on."}   # A file shows no buttons, no note
A11Y_BUTTON_SHORT = "Below 1280 pixels wide it reads {short}."
# the page picker's title names the buttons only where they are shown (`file`: a file, a locked copy, a
# package -- a11yReviewKind), by the labels they have in this build
A11Y_PICKER = {"file": "Which pages the table counts",
               "served": "Which pages the table counts, and which {mig} and {prod} check"}


def a11y_ask(measured):
    """data.a11y.ask: the check confirmation and its outcomes. The verb follows the button (Recheck with a
    reading, Check with none); `then` holds one sentence per kind of review, the page picks the one it is."""
    verb, ok = ("Rechecks", "Recheck") if measured else ("Checks", "Check")
    keep = "You can keep reviewing. "
    prod = "Adds regression context using the saved checkpoint results. Checkpoint issues remain listed. "
    return {"head": f"{verb} {{what}} accessibility on {{n}} {{n|page}}, about {{m}} {{m|minute}}.",
            "what": {"mig": "checkpoint", "prod": "base URL"},
            "then": {"mig": {k: keep + A11Y_OUTCOME["mig"][k] for k in A11Y_KINDS},
                     "prod": {k: prod + A11Y_OUTCOME["prod"][k] for k in A11Y_KINDS}},
            "ok": ok, "nouns": {"page": ["page", "pages"], "minute": ["minute", "minutes"]},
            "refused": "The check did not run: the server answered {status}",
            "down": "The check did not run: the review server is not answering."}


# R54 / the no-reading sentences, one source for the band, the About row, the WCAG
# line, the empty grid and Check checkpoint's definition. They name each page's state in the one vocabulary
# (a11y_reading.NOT_COUNTED's rows), with how many of the run's pages are in it.
A11Y_NONE_NEVER = "Not checked yet: no page of this run has an accessibility reading."
A11Y_NONE_STATE = "{row} ({k} of {n} {n|page})."
A11Y_NONE_TAIL = "Nothing is counted."
A11Y_NONE_GRID = "The table lists each check once a page has a reading this run can count."


def a11y_none_words(reasons=None):
    """The no-reading words for a run none of whose readings counts. `reasons`: each page's not_counted state (None for
    a page with none); none at all, or every page never checked, is "Not checked yet"."""
    rs = [r for r in (reasons or []) if isinstance(r, dict) and r.get("row")]
    if not rs or all(r.get("kind") == "not_checked" for r in rs):
        states = A11Y_NONE_NEVER
    else:
        n, by = len(rs), {}
        for r in rs:
            by[r["row"]] = by.get(r["row"], 0) + 1
        states = " ".join(A11Y_NONE_STATE.replace("{row}", row).replace("{k}", str(k)).replace("{n}", str(n))
                          .replace("{n|page}", "page" if n == 1 else "pages") for row, k in by.items())
    # the band says the state once above the fold; the WCAG line names only the setting and the empty
    # grid only what it adds (the About section and the Check definition are read apart from the tab, and keep it)
    return {"states": states, "band": f"{states} {A11Y_NONE_TAIL}", "about": states, "checked": "",
            "empty": A11Y_NONE_GRID, "notYet": states}


def _fill_none(v, nw):
    return v.replace("{notYet}", nw["notYet"]).replace("{empty}", nw["empty"]) if isinstance(v, str) else v


def a11y_buttons(measured, nw=None):
    """data.a11y.buttons: each button's label, short word, icon, title and definitions -- `defs` one per kind of review
    (Rebuild / unknown), `def` the served-with-rebuild one -- plus the empty grid's sentence, `act` (what
    the checkpoint button does, which the page adds where the buttons are shown: O3, one outcome) and `notes`."""
    nw = nw or a11y_none_words()
    out = {}
    for k, v in A11Y_BUTTONS[bool(measured)].items():
        if not isinstance(v, dict):
            out[k] = _fill_none(v, nw)
            continue
        b = {kk: _fill_none(vv, nw) for kk, vv in v.items() if kk != "base"}
        base = _fill_none(v["base"], nw).strip()
        short = A11Y_BUTTON_SHORT.replace("{short}", b["short"])    # its short form is defined too
        b["defs"] = {w: f"{base} {short} {A11Y_OUTCOME[k][w]}" for w in A11Y_KINDS}
        b["def"] = b["defs"]["rebuild"]
        out[k] = b
    out["act"] = A11Y_BUTTON_ACT.replace("{mig}", out["mig"]["label"])
    out["actJoin"] = A11Y_ACT_JOIN
    out["notes"] = {w: t.replace("{mig}", out["mig"]["label"]).replace("{prod}", out["prod"]["label"])
                    for w, t in A11Y_BUTTON_NOTES.items()}
    out["picker"] = {w: t.replace("{mig}", out["mig"]["label"]).replace("{prod}", out["prod"]["label"])
                     for w, t in A11Y_PICKER.items()}
    return out


def a11y_button_set(measured, nw=None):
    """One of data.a11y.buttons.sets (fix-a11y-sentences): the two buttons' words for a selection that
    Checks (`measured` False) or Rechecks, and every sentence that names them -- the act sentence, the Measure-off note,
    the page picker's title, the About dialog's "What this review measures" and the check's confirmation -- so the page
    names the label the button shows for the selected pages, never the whole run's."""
    B = a11y_buttons(measured, nw)
    return {**{k: B[k] for k in ("mig", "prod", "act", "actJoin", "notes", "picker")},
            "measures": a11y_help(B)["measures"], "ask": a11y_ask(measured)}


def a11y_button_words(measured, nw=None):
    """The words card's entries for the two buttons the toolbar shows -- flagged wcag (defined where the Accessibility tab,
    and so the toolbar, is shown; a11yWordsCard's rule)."""
    B = a11y_buttons(measured, nw)
    # `button` -- a file, locked copy or package shows no button, so its words card defines none
    return [{"term": B[s]["label"], "def": B[s]["def"], "defs": B[s]["defs"], "wcag": True, "button": True}
            for s in ("mig", "prod")]


# PF4 + PF6: every word the Accessibility tab shows -- its grid's heads and statuses, What was checked's
# columns and its rows' states -- defined once, in every build (shown where the tab is: flagged wcag, a11yWordsCard's rule).
# The not-counted states are a11y_reading.NOT_COUNTED's words; the grid's "no verified result" is "No result".
A11Y_STATE_TERMS = [
    ["Not checked yet", "No accessibility check has run on this page."],
    ["Couldn't check (HTTP error)", ("The migrated site answered this page with an HTTP error, so its accessibility "
                                     "could not be checked; the page contributes no issue.")],
    ["Not counted", ("An accessibility reading of this page exists but cannot be counted: it was taken at another screen "
                     "size, it cannot be read, or its audit results are incomplete. The reason follows.")],
    # Every reachable no-reading reason -- did not finish, refused, cancelled, no browser
    ["Could not be measured", ("The check on this page gave no reading (it did not finish, was refused or was "
                               "cancelled); the reason follows.")],
    # the grid names an uncounted side by its state; there "no result" is a counted reading's gap
    # ONE meaning -- a side with no counted reading is named by its state everywhere (grid and band)
    ["No result", ("A counted reading of that page and side has no result for that check (Lighthouse did not report "
                   "it). A side with no counted reading is named by its state instead: not checked yet, not counted, "
                   "could not be measured, or couldn't check (HTTP error).")],
]
# The band's and the About dialog's result words (a11y_reading.BAND_T parts), each defined once
A11Y_RESULT_DEFS = {
    "new": "The checkpoint fails a check that passed or did not apply on the base URL. It is a checkpoint issue.",
    "both": ("Both sites fail the check. It is still a checkpoint issue; the base URL only says it is not new. More "
             "failing items on the checkpoint are not necessarily new defects."),
    # the part names the base URL side's state after it, in brackets, as the coverage clause does;
    # and says what each number counts -- failures before the bracket, pages inside it
    "base_not_measured": ("The checkpoint fails a check on a page whose base URL has no counted reading. The number "
                          "counts failures (a check failing on a page); the brackets then count the pages those "
                          "failures are on, by the base URL's state (not checked yet, not counted, could not be "
                          "measured, or couldn't check (HTTP error): the production site answered one). Whether the "
                          "failure is new is not known. The checkpoint failure is still an issue."),
    "unsettled": "The base URL could not run the check, so whether the failure is new is not known.",
    "not_comparable": "The two sites were measured at different screen sizes, so they are not compared.",
}
A11Y_RESULT_TERMS = [[w.replace("{k} ", "", 1).replace("{gaps}", ""), A11Y_RESULT_DEFS[k]] for k, w, _ in ar.BAND_T["parts"]]
A11Y_TAB_TERMS = [
    ["Accessibility", ("Automated Lighthouse checks of the checkpoint URL at this run's desktop size. Every failing check "
                       "your WCAG setting can raise is an issue; a check it leaves out raises none. Manual review is "
                       "still required.")],
    ["Check", "A Lighthouse accessibility check, named by Lighthouse's title with its id beneath."],
    # the button's short form below 1280 is defined with it
    ["What was checked", ("The button that lists the Lighthouse checks that ran on the checkpoint pages, those run only "
                          "when a page has what they test, and the checks not run, and why. Below 1280 pixels wide it "
                          "reads Checked.")],
    ["Checkpoint (migrated)", "The migrated site's page, the checkpoint Applitools compared. Its failing checks are issues."],
    ["Base URL", ("The production site's page (the base URL), checked separately for regression context. Its failures raise "
                  "no issue.")],
    # G6 words (f4f78d31 drew a second "Passed" in the words card, which is read by name): the column's count is named apart
    # from the page state Passed; UBER-PF6-PAGES-PASSED: the entry and both column heads read one label, "Pages passed"
    ["Pages passed", "How many selected pages passed the check on that side."],
    ["Failed", ("How many selected pages failed the check on that side. A failure on the checkpoint is an issue; on the base "
                "URL it is context.")],
    ["Other statuses", ("How many selected pages gave the check another result on that side: not applicable, manual — not "
                        "performed, error — not verified, informational, no result, or unknown — not verified; a page "
                        "whose side is not counted is counted under that side's state: not checked yet, not counted, "
                        "could not be measured, or couldn't check (HTTP error).")],
    ["Not on the page", "How many checked pages had nothing the check tests (Lighthouse's not applicable)."],
    ["Not applicable", "The page has nothing the check tests. It is not a pass."],
    ["Manual — not performed", "A check Lighthouse lists for a person to do; it was not performed."],
    ["Error — not verified", "Lighthouse started the check but gave no result. It is not a pass."],
    ["Informational", "Lighthouse reports it without a pass or a fail."],
    ["Unknown — not verified", "A result this review does not recognise. It is not a pass."],
] + A11Y_STATE_TERMS + A11Y_RESULT_TERMS


# the state words name accessibility state on the Performance tab too, so they are defined wherever
# the page is, not only where the Accessibility tab names the WCAG setting
A11Y_STATE_WORDS = {t for t, _ in A11Y_STATE_TERMS if t != "No result"}


def a11y_tab_words():
    return [{"term": t, "def": d, "wcag": t not in A11Y_STATE_WORDS} for t, d in A11Y_TAB_TERMS]


# PI2 + m1: What was checked's words. The page counts and fills; "{n|noun}" is the
# noun pair, singular when n is 1. Every tile says what it counts (checks, or pages); the leads name only the Check button
# the toolbar shows, and say what is true for the case (a11y_none_words)
A11Y_CHECKED = {
    "nouns": {"page": ["page", "pages"], "check": ["check", "checks"]},
    "lead": "Lighthouse checked {m} of {n} {n|page} on the checkpoint (desktop).",
    # no shown page counts -- the lead says so in the one vocabulary; the page adds buttons.act where
    # the buttons are shown (never "in a served review")
    "noneLead": "None of the {n} shown {n|page} has a reading this run can count; each is listed below with its state.",
    "neverLead": "Not checked yet: none of the {n} shown {n|page} has an accessibility reading; each is listed below.",
    "tiles": {"checked": "{n|check} ran", "when": "{n|check} run only when a page has it",
              "not": "{n|check} not run"},
    "checkedTitle": "Checked", "checkedText": ("Lighthouse ran these checks on the checked pages. Failed checks come first; "
                                               "each number counts pages."),
    "cols": ["Check", "Failed", "Pages passed", "Not on the page"],
    "unfinished": "Lighthouse could not finish it on {n} {n|page}",
    "whenTitle": "Checked only when a page has it",
    "whenText": ("Lighthouse runs these only when a page has what they test: form fields, tables, video, frames and so on. "
                 "None of the checked pages had it, so nothing was tested. A page that adds it later gets the check."),
    "notTitle": "Checks not run, and why",   # it counts checks; pages carry the state words
    # the pages no reading counts have a section of their own, apart from the checks not run
    "pagesTitle": "Pages not counted, and why",
    "groups": {"wcag": ["Left out by your WCAG setting", "Your WCAG setting leaves these checks out: they raise no issue "
                        "and are not counted as passed or failed. Lighthouse's own report for each page still lists them."],
               "manual": ["Needs a person", "Lighthouse cannot test these. Someone has to check them by hand."],
               "error": ["Lighthouse could not finish", "Lighthouse started these checks but gave no result, so they are "
                         "not a pass."],
               "informative": ["For information only", "Lighthouse reports these without a pass or a fail."],
               "unrecorded": ["Not in the reading", "These checks are in Lighthouse's list but no page's reading recorded "
                              "them."]},
    "more": "Show all {n}", "less": "Show fewer",
}


# The pages no reading counts are grouped by their state -- each group headed by the state's own word
# (A11Y_STATE_TERMS, the words its rows print) and its tile counting those pages, so a heading never names a state its
# rows do not have. [count key (p.a11y.reason.key), tile]; the heading and text are the state's term and definition.
A11Y_CHECKED_STATES = [["not_checked", "Not checked yet", "{n|page} not checked yet"],
                       ["not_counted", "Not counted", "{n|page} not counted"],
                       ["could_not", "Could not be measured", "{n|page} could not be measured"],
                       ["not_compared", "Couldn't check (HTTP error)", "{n|page}: couldn't check (HTTP error)"]]


def a11y_checked_words(buttons, nw=None):
    """data.a11y.checkedWords: A11Y_CHECKED with its no-reading lead for this build -- "Not checked yet" when no page of
    the run was ever checked (`nw`, a11y_none_words, says so), else the not-counted lead -- and the button's `act`."""
    w = json.loads(json.dumps(A11Y_CHECKED))
    if nw and nw["states"] == A11Y_NONE_NEVER:
        w["noneLead"] = w["neverLead"]
    w.pop("neverLead")
    w["act"] = buttons["act"]
    defs = dict(A11Y_STATE_TERMS)
    w["states"] = [{"key": k, "head": t, "text": defs[t], "tile": tile} for k, t, tile in A11Y_CHECKED_STATES]
    return w


def _catalog_counts():
    """(entries, automated, manual) in the page's own help catalog -- counted from the template, never a literal."""
    try:
        with open(TEMPLATE, encoding="utf-8") as fh:
            kinds = re.findall(r'class="helpmeta"><code>[^<]*</code> · (Automated|Manual review)', fh.read())
    except OSError:
        kinds = []
    return len(kinds), kinds.count("Automated"), kinds.count("Manual review")


def a11y_help(buttons):
    """data.a11y.help: the About Accessibility dialog's words -- only the buttons the toolbar shows, the
    results in the band's own words (a11y_reading.BAND_T parts), and the catalog's counts and Lighthouse version."""
    n, auto, manual = _catalog_counts()
    mig, prod = buttons["mig"]["label"], buttons["prod"]["label"]
    parts = {k: w.replace("{k} ", "", 1).replace("{gaps}", "") for k, w, _ in ar.BAND_T["parts"]}
    defs = A11Y_RESULT_DEFS
    no_fail = next(w["def"] for w in ar.checkpoint_words() if w["term"] == "No automated failures found")
    return {
        "measures": [(f"{mig} runs Lighthouse {al.VERSION} on the checkpoint URL of the selected pages; {prod} is a "
                      "separate action that adds regression context. Each checks the page loaded during that "
                      "measurement; it is separate from Applitools' visual comparison and may have been measured at a "
                      "different time."),
                     (f"Desktop checks run {_A11Y_SIZE}. Every failing desktop checkpoint check your WCAG setting can "
                      "raise is listed as an issue, even when the base URL has not been checked. Optional phone-size "
                      "measurements keep scores only; they do not create issues here.")],
        # A review that cannot run the check (a file, a locked copy, a package) shows no button, so its
        # dialog names none -- the same facts without the buttons
        "measuresFile": [(f"Lighthouse {al.VERSION} checks the checkpoint URL of each page; a check of the base URL is a "
                          "separate one that adds regression context. Each reads the page loaded during that measurement; "
                          "it is separate from Applitools' visual comparison and may have been measured at a different "
                          "time."),
                         (f"Desktop checks run {_A11Y_SIZE}. Every failing desktop checkpoint check your WCAG setting can "
                          "raise is listed as an issue, even when the base URL has not been checked. Optional phone-size "
                          "measurements keep scores only; they do not create issues here.")],
        "results": [[parts[k], defs[k]] for k in ("new", "both", "base_not_measured", "unsettled", "not_comparable")]
                   + [list(x) for x in A11Y_STATE_TERMS] + [["No automated failures found", no_fail]],
        "catalogButton": f"Browse {n} catalog entries",
        "catalogNote": (f"The catalog is not a record of completed checks. Each page's results list what passed, failed, "
                        f"was not applicable, or could not be checked. The {manual} manual checks are not performed "
                        "automatically."),
        "catalogLead": (f"{auto} automated checks and {manual} manual review prompts in the pinned Lighthouse {al.VERSION} "
                        "catalog. They say what each check looks for, not results for this run. Some checks do not apply "
                        "to every page. Manual prompts are not automatically verified."),
        "count": "{n} of {N} checks", "countNone": "{n} of {N} checks. Try another name or check ID.",
    }


# The Accessibility page's status band -- a11y_reading.summary at the
# run's size, for the WCAG setting in force (`under`: its label, None for the default), every word Python's
# (PYTHON-OWNS-CLAIMS). ALTB-CONSISTENT: the band counts the pages the
# grid counts -- the selected pages of those listed (Notes scope absolute) -- so the build gives the page each page's
# facts (summary["pages"]) and every template; the page sums the selected pages' facts and fills (a11yBandSelected,
# which is a11y_band_selected below, line for line). `lines` is the band over every page of the run.
A11Y_BAND_HEADS = {"every": "This run: every page", "selected": "Selected pages: {n} of {N}",
                   "listed": "Selected pages: {n} of the {N} listed ({T} in this run)"}
A11Y_BAND_HEAD = A11Y_BAND_HEADS["every"]
A11Y_BAND_UNREAD = ("The run's accessibility summary could not be computed from the stored readings; each page's own "
                    "accessibility result still shows.")
# the band names how many checks the WCAG setting left out of its counts (the counted pages' leftOut, the
# count the grid's left-out line gives for the same pages), so a narrow setting never reads all-clear without saying it
A11Y_BAND_LEFT = {"one": "{n} check present on this run's pages is left out by your WCAG setting and is in none of these "
                         "counts.",
                  "many": "{n} checks present on this run's pages are left out by your WCAG setting and are in none of "
                          "these counts.",
                  # A narrowed selection counts its own pages' left-out checks, so it says "these pages"
                  "oneSel": "{n} check present on these pages is left out by your WCAG setting and is in none of these "
                            "counts.",
                  "manySel": "{n} checks present on these pages are left out by your WCAG setting and are in none of "
                             "these counts."}


def _band_left(lines, left, narrowed=False):
    if left and len(lines) > 1:
        key = ("one" if left == 1 else "many") + ("Sel" if narrowed else "")
        lines[-1] += " " + A11Y_BAND_LEFT[key].replace("{n}", str(left))
    return lines


def a11y_band(pages, stored, err, expected, under, left=0):
    paths = list(dict.fromkeys(p["path"] for p in pages))
    entries = {path: {"a11y": _a11y_entry(stored, path)} for path in paths}
    try:
        # each page counted under its own state (p.a11y.reason.key), the one the page's row and tooltip say
        states = {p["path"]: ((p.get("a11y") or {}).get("reason") or {}).get("key") for p in pages}
        bstates = {p["path"]: ((p.get("a11y") or {}).get("baseReason") or {}).get("key") for p in pages}
        s = ar.summary(entries, paths, expected=expected, under=under, http_error=err,
                       states={k: v for k, v in states.items() if v}, base_states={k: v for k, v in bstates.items() if v})
    except Exception:   # summary reads an unreadable entry as not measured; anything else is said, never silent
        return {"head": A11Y_BAND_HEAD, "heads": A11Y_BAND_HEADS, "lines": [A11Y_BAND_UNREAD]}
    return {"head": A11Y_BAND_HEAD, "heads": A11Y_BAND_HEADS, "lines": _band_left(list(s["band"]), left),
            "coverage": s["coverage"], "split": s["split"], "leftOut": left, "pages": s["pages"],
            "compared": list(ar.COMPARED), "words": ar.band_words(under, s["coverage"]["size"]), "left": A11Y_BAND_LEFT}


def a11y_band_selected(band, paths, left, listed=None):
    """The band the page prints over the selected `paths` of the `listed` count (default: every page of the run),
    `left` the selected pages' left-out checks: their facts summed (a11y_reading.band_tally) and Python's templates
    filled. With every page of the run selected it is band["lines"], word for word."""
    facts = {f["path"]: f for f in band["pages"]}
    T = len(facts)
    N = T if listed is None else listed
    sel = [facts.get(p) or {"path": p, "key": "not_checked", "base": False, "fails": []} for p in paths]   # as the page
    counts, coverage, split = ar.band_tally(sel)
    H = band["heads"]
    every = set(paths) == set(facts)   # The run's own SET of pages, never a count that another set can match
    head = H["every"] if every else (H["selected"] if N == T else H["listed"])
    head = head.replace("{n}", str(len(sel))).replace("{N}", str(N)).replace("{T}", str(T))
    return {"head": head, "lines": _band_left(ar.band_lines(counts, coverage, split, band["words"]), left, not every)}


A11Y = "accessibility"     # the issues' "source" (SOURCES row "a11y")


# a regression not assessed names its cause in the band's words -- the base URL side's state ("base URL:
# Couldn't check (HTTP error)", attach_a11y's a["unassessed"]) or this, the band's not-comparable part
A11Y_SIZES_DETAIL = "not comparable (different screen sizes)"


def a11y_case(a, both=False, k=0):
    case = a.get("regression", "both" if both else "unknown")
    detail = {"new": "new vs base URL", "both": "also fails on base URL", "unsettled": "regression inconclusive",
              "unknown": a.get("unassessed") or "base URL comparison unavailable"}[case]
    return {"case": case, "lifts": True, "grain": "checkpoint failure; " + detail}


def _a11y_desc(doc, audit_id):
    """The check's description in the migrated side's raw Lighthouse report (None: unreadable or absent)."""
    a = ((doc or {}).get("audits") or {}).get(audit_id) if isinstance(doc, dict) else None
    d = a.get("description") if isinstance(a, dict) else None
    return d if isinstance(d, str) else None


def add_a11y_issue(issues, page, a, names, prod, both=False, desc=None):
    """A11Y-ISSUES-EVERY-FAILURE (supersedes NEW-ONLY (a)): file Lighthouse check `a` (an entry of the page's "new"
    list, or with `both` its "both" list: fails on migrated, and on this page's production side too) as the run's one
    Accessibility issue for that check, minting it on first sight. Per page, a11y_case says which case it is (names[page
    id]: case, lifts, grain) and a check that does not lift is listed under the page's sources.a11y.inherited by key,
    which both reading twins read.
    key "a11y:<audit id>" (stable_ids derives "A-" from it); no figure; its boxes are attach_a11y's,
    from Lighthouse's own positions (a11y_where, x["where"] per page, drawn as a11yAreas); per page the first element names
    (A11Y-ELEMENT-NAMES) under "names" keyed by page id, with the words the facts block prints for them; when the
    check fails on production elsewhere in the run, the block's "also fails on production on k of M pages measured"."""
    key = f"a11y:{a['id']}"
    x = next((x for x in issues if x.get("key") == key), None)
    if x is None:
        k = (prod or {}).get("by_audit", {}).get(a["id"], 0)
        x = {"id": len(issues), "kind": "Accessibility", "text": ar.plain(a["id"], a.get("title")),
             "title": a.get("title") or "", "prod": None, "mig": None, "pages": [], "copy": False, "ungrouped": False,
             "source": A11Y, "key": key, "caseOnly": False, "names": {},
             "prodElsewhere": None,
             "grain": "checkpoint failure"}   # P5b T-4: the page grain's one phrase
        issues.append(x)
    # A11Y-ELEMENT-VALUES: the check described -- our words and Lighthouse's sentence and link (a11y_reading.about),
    # from the first page whose migrated report has the description
    if not (x.get("about") or {}).get("lighthouse"):
        x["about"] = ar.about(a["id"], desc)
    pid, nm = page["id"], names.get(a["id"]) or {}
    n = ar._num(a.get("mig_items"))
    x["names"][str(pid)] = {"names": list(nm.get("names") or []), "total": n,
                            "text": ar._named(n, nm) if n is not None else ar._names(nm),
                            **a11y_case(a, both, (prod or {}).get("by_audit", {}).get(a["id"], 0))}
    if pid not in x["pages"]:
        x["pages"].append(pid)
    if x["id"] not in page["issues"]:
        page["issues"].append(x["id"])
    src = page["sources"]["a11y"]
    if x["id"] not in src["issues"]:
        src["issues"].append(x["id"])
    if not x["names"][str(pid)]["lifts"] and key not in src.setdefault("inherited", []):
        src["inherited"].append(key)
    return x


# accessibility drawn on the screenshots (brief-P5a-a11y-on-screens.md) ----------------------------------
# Lighthouse's desktop report holds, per failing element, node.lhId / selector / snippet / boundingRect, and a full-page
# screenshot with every node's rect (fullPageScreenshot.nodes), taken at the run's viewport. Python places each element
# on the MIGRATED capture whose width is within A11Y_WIDTH_TOL of that screenshot's, scaled by capture width / Lighthouse
# width, and crops Lighthouse's own screenshot around it as the element's evidence (a data: URI: R-A11Y-PATH, never a
# local path). The place is Lighthouse's load of the live page, not this screenshot's (A11Y_PLACE_NOTE says so).
A11Y_NO_WIDTH = "position not drawn: Lighthouse measured at another width"
# Each reason has one meaning in the record; the speed glossary's "could not be read" (no figures) is not reused here
A11Y_NO_REPORT = ("position not drawn: the file found is not Lighthouse's report recorded with the reading, "
                  "or is malformed")
# A report not on this computer is not a report Lighthouse wrote unreadably
A11Y_NO_REPORT_HERE = "position not drawn: Lighthouse's report is not on the computer that built this file"
# A reading that names no report file (or no fingerprint for it) never implies one exists elsewhere
A11Y_NO_REPORT_KEPT = "position not drawn: the reading names no Lighthouse report to take positions from"
# Positions are placed on the migrated capture only; the production side's key gives its reading's count with this reason
A11Y_PROD_UNPLACED = "position not drawn: Lighthouse positions are taken only from the migrated page's report"
# Why production's reading gives no count for a check, by production's own result for it (never read from a bare 0)
A11Y_PROD_ERROR = "Lighthouse could not evaluate this check on the production page"
A11Y_PROD_MISSING = "the reading holds no result for this check"
A11Y_PROD_MANUAL = "Lighthouse leaves this check to a person"
A11Y_PROD_SIZES = "measured at a different screen size from the migrated page's reading"
A11Y_PROD_FAIL_NO_COUNT = "production's reading fails this check and gives no count of failing elements"
A11Y_PLACE_NOTE = ("Position from Lighthouse's own load of the page, not from this screenshot; a box can sit off where "
                   "the page loaded differently.")
A11Y_CROP_LABEL = "Lighthouse's own screenshot of the migrated page"
A11Y_POSITIONS = "positions from Lighthouse"
A11Y_KEY = "an element failing an accessibility check, where Lighthouse placed it"
# The check grid opens on the checks with a failure on a selected page; the
# rest collapse to counts the page fills ({n}, one/many). "Passed or did not apply" holds only for a check whose every
# result on every measured side of every selected page is pass or not applicable; any other result (error, manual,
# informational, no result) is the second count, never folded into the first. A check the WCAG setting leaves out is in
# no row and no count -- only the left-out line says how many.
A11Y_GRID_WORDS = {
    # "counted" -- a page measured at another size is not counted, and its results are in no count
    "rest": {"one": "{n} check passed or did not apply on every counted page",
             "many": "{n} checks passed or did not apply on every counted page"},
    # the manual checks are named as the count line names them; the rest is the other not-verified
    "restManual": {"one": "{n} manual check: Lighthouse does not perform it, so it raises no issue",
                   "many": "{n} manual checks: Lighthouse does not perform them, so they raise no issue"},
    "restOther": {"one": "{n} more check with no failure, not verified on every counted page (error, informational "
                         "or no result)",
                  "many": "{n} more checks with no failure, not verified on every counted page (error, informational "
                          "or no result)"},
    # a narrow window shows the cue (the Base URL columns sit to the right of the scrolling table)
    "scrollCue": "Scroll the table sideways for the Base URL columns.",
    "leftOut": {"one": "{n} check present on these pages is left out by your WCAG setting: it is in no row and no count "
                       "(What was checked lists it).",
                "many": "{n} checks present on these pages are left out by your WCAG setting: they are in no row and "
                        "no count (What was checked lists them)."},
    "noFail": "No check failed on a selected page.",
    # The grid's heads, statuses and footnote, each word defined in A11Y_TAB_TERMS
    "title": "Pages per recorded check", "text": "Counts reflect selected pages. Checkpoint and base results remain separate.",
    "caption": "Lighthouse · {n} selected {n|page}", "nouns": {"page": ["page", "pages"]},
    "cols": {"check": "Check", "mig": "Checkpoint (migrated)", "base": "Base URL", "pass": "Pages passed", "fail": "Failed",
             "other": "Other statuses"},
    "statuses": {"na": "not applicable", "manual": "manual — not performed", "error": "error — not verified",
                 "informative": "informational", "notChecked": "no result", "unknown": "unknown — not verified",
                 # a side not counted on a page is counted under its state, in the state words
                 **{k: ar.STATE_WORD[k][0].lower() + ar.STATE_WORD[k][1:] for k in ar.STATE_WORD}},
    "footnote": ("Not applicable is not a pass. Manual checks were not performed. A side not counted on a page is "
                 "counted under its state (not checked yet, not counted, could not be measured, couldn't check (HTTP "
                 "error)); no result means a counted reading has no result for that check. Base failures provide "
                 "context; checkpoint failures are issues."),
}
A11Y_PAGE_WORDS = {"place": A11Y_PLACE_NOTE, "cropLabel": A11Y_CROP_LABEL, "key": A11Y_KEY,
                   "positions": A11Y_POSITIONS, "grid": A11Y_GRID_WORDS}   # data["a11y"]: the page's words
A11Y_WIDTH_TOL = 0.02     # the brief: refuse when the widths differ by more than 2%
A11Y_CROPS = 12           # crops per issue per page
A11Y_CROP_PAD = 24        # Lighthouse pixels of context around an element in its crop
A11Y_CROP_W = 480         # a crop is at most this wide (scaled down, never up)
_LHR_CACHE = {}


def _lhr(side):
    """The side's raw Lighthouse report, read only when its SHA-256 matches the one recorded (a digest proves origin);
    a path that has moved is looked for under images/<its folder>/ (a11y_lane.evidence_dir). None when unreadable."""
    raw, want = (side or {}).get("raw"), (side or {}).get("sha256")
    if not isinstance(raw, str) or not want:
        return None
    if want in _LHR_CACHE:
        return _LHR_CACHE[want]
    doc = None
    for f in _lhr_paths(raw):
        try:
            with open(f, "rb") as fh:
                b = fh.read()
        except OSError:
            continue
        if hashlib.sha256(b).hexdigest() == want:
            try:
                doc = json.loads(b)
            except ValueError:
                doc = None
            break
    if isinstance(doc, dict):      # A failure is never remembered (a report put back later is read)
        _LHR_CACHE[want] = doc
        return doc
    return None


def _lhr_paths(raw):
    return (ar._repo_path(raw), os.path.join(ROOT, "images", os.path.basename(os.path.dirname(raw)),
                                             os.path.basename(raw)))


def a11y_no_report(side):
    """Why the side's report gave no position: A11Y_NO_REPORT_KEPT when the reading names no report (no path or no
    fingerprint); A11Y_NO_REPORT_HERE when no file is at either place _lhr looks; A11Y_NO_REPORT when a file is there
    but is not the recorded report or cannot be read."""
    raw = (side or {}).get("raw")
    if not isinstance(raw, str) or not (side or {}).get("sha256"):
        return A11Y_NO_REPORT_KEPT
    return A11Y_NO_REPORT if any(os.path.isfile(f) for f in _lhr_paths(raw)) else A11Y_NO_REPORT_HERE


def _rect(r):
    d = r if isinstance(r, dict) else {}
    try:
        v = [float(d[k]) for k in ("left", "top", "width", "height")]
    except (KeyError, TypeError, ValueError):
        return None
    return v if v[2] > 0 and v[3] > 0 and all(x == x and abs(x) < 1e7 for x in v) else None


def _crop(img, rect):
    """Lighthouse's own screenshot around one element, as a small WebP data: URI."""
    from PIL import Image
    x, y, w, h = rect
    p = A11Y_CROP_PAD
    box = (max(0, int(x - p)), max(0, int(y - p)), min(img.width, int(x + w + p + 1)), min(img.height, int(y + h + p + 1)))
    if box[2] <= box[0] or box[3] <= box[1]:
        return None
    c = img.crop(box)
    if c.width > A11Y_CROP_W:
        c = c.resize((A11Y_CROP_W, max(1, round(c.height * A11Y_CROP_W / c.width))), Image.LANCZOS)
    if c.height > A11Y_CROP_W:
        c = c.crop((0, 0, c.width, A11Y_CROP_W))
    import base64
    import io
    b = io.BytesIO()
    c.convert("RGB").save(b, "WEBP", quality=70)
    return "data:image/webp;base64," + base64.b64encode(b.getvalue()).decode()


def _box_why(placeless, outside):
    return "; ".join(w for w in (f"{placeless} with no position in Lighthouse's report" if placeless else "",
                                 f"{outside} outside the screenshot" if outside else "") if w)


def _box_words(drawn, total, placeless, outside):
    why = _box_why(placeless, outside)
    return (f"{drawn} of {total} element{'' if total == 1 else 's'} boxed on the migrated screenshot"
            + (f" ({why})" if why else ""))


def _box_short(drawn, total, placeless, outside):
    """P5b T-5: the panel's and popover's caveat line, "12 of 12 boxed · positions from Lighthouse" (A11Y_PLACE_NOTE
    behind its i)."""
    why = _box_why(placeless, outside)
    return f"{drawn} of {total} boxed" + (f" ({why})" if why else "") + f" \u00b7 {A11Y_POSITIONS}"


def a11y_unboxed_key(where, n):
    """The issue view's key words for a page where none of the issue's elements is boxed: the reading's count of
    failing elements and why no position is drawn (where["short"]); None when any box is drawn."""
    w = where if isinstance(where, dict) else {}
    if w.get("drawn"):
        return None
    why = w.get("short") or w.get("text") or ""
    if not isinstance(n, int):
        return f"on the migrated page: {why}"
    return f"{n} failing element{'' if n == 1 else 's'} on the migrated page; {why}"


def a11y_prod_key(e, audit_id, expected=None):
    """The issue view's key words for the production side of accessibility check `audit_id`: the production reading's
    own count of failing elements and why no position is drawn there; what is none where that reading fails none; and
    why there is no count where production has no reading this file can count. Never a bare "none"."""
    side, why = ar.checked_side(e, "prod", expected=expected)
    if side is None:
        return f"no count from production's reading ({why})"
    mig, _ = ar.checked_side(e, "mig", expected=expected)
    # the sizes test regression applies: a production reading at another size than the migrated one is not compared
    if mig and (mig.get("form") != side.get("form") or mig.get("viewport") != side.get("viewport")):
        return f"no count from production's reading ({A11Y_PROD_SIZES})"
    res = (side.get("audits") or {}).get(audit_id)
    if res in ("pass", "na"):
        return "no failing elements in production's reading"
    if res != "fail":
        why = A11Y_PROD_ERROR if res == "error" else A11Y_PROD_MANUAL if res == "manual" else A11Y_PROD_MISSING
        return f"no count from production's reading ({why})"
    n = ar._num(((side.get("failing") or {}).get(audit_id) or {}).get("items"))
    if not n:
        return A11Y_PROD_FAIL_NO_COUNT
    return f"{n} failing element{'' if n == 1 else 's'} on the production page; {A11Y_PROD_UNPLACED}"


def a11y_where(doc, form, audit_id, shots, no_report=A11Y_NO_REPORT):
    """Where check `audit_id`'s failing elements sit on the migrated capture: {bp, k, boxes: [{r, label, sel, snip,
    crop?}], drawn, total, text}. `doc` is the migrated side's raw Lighthouse report (None: `no_report` says why), `form` the form
    it was taken at, `shots` the page's shots. Refused (no box, A11Y_NO_WIDTH) at another form or when no capture is
    within A11Y_WIDTH_TOL of Lighthouse's screenshot width. An element with no rect is counted, never placed."""
    none = {"bp": None, "boxes": [], "drawn": 0, "total": 0}
    if not isinstance(doc, dict):
        return {**none, "text": no_report, "short": no_report}
    d = lambda x: x if isinstance(x, dict) else {}  # noqa: E731
    items = d(d(d(doc.get("audits")).get(audit_id)).get("details")).get("items")
    items = [d(it).get("node") for it in items] if isinstance(items, list) else []
    items = [n for n in items if isinstance(n, dict)]
    fps = d(doc.get("fullPageScreenshot"))
    shot = d(fps.get("screenshot"))
    W = shot.get("width")
    none["total"] = len(items)
    ff = d(d(doc.get("configSettings"))).get("formFactor")
    # The report's own form factor is the second guard beside the entry's form
    if form != "desktop" or (ff is not None and ff != "desktop") or not isinstance(W, (int, float)) or W <= 0:
        return {**none, "text": A11Y_NO_WIDTH, "short": A11Y_NO_WIDTH}
    fits = [(abs(d(s.get("mig")).get("w", 0) - W) / W, bp) for bp, s in (shots or {}).items()
            if isinstance(d(s.get("mig")).get("w"), (int, float))]
    fits = sorted(f for f in fits if f[0] <= A11Y_WIDTH_TOL)
    if not fits:
        return {**none, "text": A11Y_NO_WIDTH, "short": A11Y_NO_WIDTH}
    bp = fits[0][1]
    arm = shots[bp]["mig"]
    k = arm["w"] / W
    img = None
    try:
        import base64
        import io
        from PIL import Image
        data = shot.get("data")
        if isinstance(data, str) and data.startswith("data:image/"):
            img = Image.open(io.BytesIO(base64.b64decode(data.split(",", 1)[1])))
            img.load()
            # A screenshot whose pixels are not the declared width x height crops nothing (boxes still drawn)
            if img.size != (shot.get("width"), shot.get("height")):
                img = None
    except Exception:   # a screenshot that does not decode leaves the boxes without crops, never a crash
        img = None
    nodes, boxes, placeless, outside = d(fps.get("nodes")), [], 0, 0
    for n in items:
        lh = n.get("lhId")
        rect = _rect(nodes.get(lh) if isinstance(lh, str) else None) or _rect(n.get("boundingRect"))
        if not rect:
            placeless += 1
            continue
        r = [round(v * k) for v in rect]
        # A box outside the screenshot on ANY side (left or top above 0, right or bottom past its edge, 1px of
        # rounding allowed) is neither drawn nor counted as boxed
        if r[0] < 0 or r[1] < 0 or (arm.get("w") and r[0] + r[2] > arm["w"] + 1) or \
                (arm.get("h") and r[1] + r[3] > arm["h"] + 1):
            outside += 1
            continue
        # A11Y-ELEMENT-VALUES: the element's values in Lighthouse's own words (a11y_reading.explain), None when none
        b = {"r": r, "lh": rect, "label": str(n.get("nodeLabel") or ""), "sel": str(n.get("selector") or ""),
             "snip": str(n.get("snippet") or ""), "why": ar.explain(audit_id, n.get("explanation"))}
        if img is not None and len(boxes) < A11Y_CROPS:
            try:
                b["crop"] = _crop(img, rect)
            except Exception:
                pass
        boxes.append(b)
    return {"bp": bp, "k": k, "lw": W, "boxes": boxes, "drawn": len(boxes), "total": len(items),
            "text": _box_words(len(boxes), len(items), placeless, outside),
            "short": _box_short(len(boxes), len(items), placeless, outside)}


def _place_a11y(page, x):
    """Put issue x's boxes for `page` on its migrated capture (arm["a11yAreas"]: {r, issues, t, k}), replacing any of
    x's there; r is scaled by the capture's width now (a clean capture fetched later may differ from the painted one)."""
    w = (x.get("where") or {}).get(str(page["id"]))
    for s in (page.get("shots") or {}).values():
        for side in ("prod", "mig"):
            a = s.get(side)
            if a and a.get("a11yAreas"):
                a["a11yAreas"] = [g for g in a["a11yAreas"] if x["id"] not in g["issues"]]
    if not w or not w.get("boxes") or w.get("bp") not in (page.get("shots") or {}):
        return
    arm = page["shots"][w["bp"]]["mig"]
    k = w["k"] = arm["w"] / w["lw"]
    arm.setdefault("a11yAreas", [])
    for i, b in enumerate(w["boxes"]):
        b["r"] = [round(v * k) for v in b["lh"]]
        arm["a11yAreas"].append({"r": b["r"], "issues": [x["id"]], "t": b["label"] or b["sel"], "k": i})


def _a11y_detach(data):
    """Take the accessibility issues off the end of data["issues"] (build mints them last) and off every page, so the
    text and link passes number theirs exactly as without them; _a11y_reattach puts them back after every other issue."""
    held = [x for x in data["issues"] if x.get("source") == A11Y]
    if not held:
        return held
    gone = {x["id"] for x in held}
    data["issues"] = [x for x in data["issues"] if x.get("source") != A11Y]
    assert all(x["id"] == n for n, x in enumerate(data["issues"])), "accessibility issues are not last"
    for p in data["pages"]:
        p["issues"] = [i for i in p["issues"] if i not in gone]
        if "a11y" in (p.get("sources") or {}):
            p["sources"]["a11y"]["issues"] = []
        for s in (p.get("shots") or {}).values():
            for side in ("prod", "mig"):
                if (s.get(side) or {}).get("a11yAreas"):
                    s[side]["a11yAreas"] = []
    return held


def _a11y_reattach(data, held):
    for x in held:
        x["id"] = len(data["issues"])
        data["issues"].append(x)
        for pid in x["pages"]:
            p = data["pages"][pid]
            p["issues"].append(x["id"])
            p["sources"]["a11y"]["issues"].append(x["id"])
            _place_a11y(p, x)


# A time with no zone is never read as this machine's local time nor labelled UTC.
# A date with no time of day prints the date alone, never a midnight it never held
def _fetched_words(fetched):
    if not fetched:
        return None
    raw = str(fetched).strip()
    try:
        # The basic form YYYYMMDD is a date alone too (fromisoformat would read it as a midnight)
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}|\d{8}", raw):
            return datetime.date.fromisoformat(raw).isoformat()
        ft = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ft.tzinfo is None:
        return ft.strftime("%Y-%m-%d %H:%M (time zone not recorded)")
    return ft.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


# FIN V4-C1 RUN-LINE-TOTALS ("Their totals, ours apart"): Applitools' half of the
# run line is the run's own checkpoint totals as Applitools reported them, never a count of the diff captures our
# fetcher saved -- a capture the fetcher drops (12 -> 11 on a live refetch of one run) must not rewrite the vendor's
# count printed beside ours. None when the bundle carries no totals; the line then says they were not recorded.
_TOTAL_ORDER = ("failed", "aborted", "unresolved", "passed")


# A count is an int and never a bool (True passed the int check and printed "1 checkpoint");
# when the printed counts fall short of the total, the rest print as "N not reported" (Unresolved is never rounded,
# nor is a shortfall); a total with no counts at all prints "statuses not reported", never a bare dash.
# "flaggedTotal" is Applitools' own failed + unresolved, known only when its counts account for the whole
# total; About takes the count it calls flagged from here, never from the diff captures our fetcher saved. (Not
# "flagged": a finalized file's data drops every key of that name, finalData in demo_page.html.)
# A negative count is not a count either.
def _count(v):
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


# G2-M1: the status words the words card defines; any other prints as "other: <word>" (the words card defines that)
_STATUS_WORDS = {"failed": "Failed", "aborted": "Aborted", "unresolved": "Unresolved", "passed": "Passed"}


def _status_word(k):
    return _STATUS_WORDS.get(str(k).lower()) or f"other: {str(k).replace('_', ' ')}"


# Counts adding up to MORE than the total say so ("over": the line prints "counts exceed the total; as
# reported"), never "do not account for every checkpoint"; a reported zero is a reported status ({"aborted": 0} prints
# "0 Aborted", never "statuses not reported"). "parts" is Applitools' Failed and Unresolved, known only when its
# counts account for the whole total exactly; About compares them, status by status, with what the run data holds.
# A count that is not a whole number of checkpoints (-3, 3.0, true) is still left
# out of the counts, and is said as Applitools gave it ("unusable": [["Failed", "-3"]]; the line prints "1 count not
# usable: -3 Failed"), never covered by "counts exceed the total; as reported" nor by "N not reported"; with one, the
# remainder is not worked out and Applitools' flagged count is not known.
def vendor_totals(result):
    cp = ((result or {}).get("totals") or {}).get("checkpoints")
    if not isinstance(cp, dict) or not _count(cp.get("total")):
        return None
    # A JSON null is not reported -- dropped, and the remainder prints; "not usable" is for a value
    # that is present but not a count
    keys = [k for k in _TOTAL_ORDER if cp.get(k) is not None] + sorted(
        k for k in cp if k not in _TOTAL_ORDER and k != "total" and cp[k] is not None)
    reported = {k: cp[k] for k in keys if _count(cp[k])}
    unusable = [[_status_word(k), json.dumps(cp[k], ensure_ascii=False)] for k in keys if not _count(cp[k])]
    counts = [[_status_word(k), c] for k, c in reported.items() if c or k in ("failed", "unresolved", "passed")]
    if reported and not counts:
        counts = [[_status_word(k), c] for k, c in reported.items()]
    whole, over = sum(reported.values()) == cp["total"] and not unusable, sum(reported.values()) > cp["total"]
    if reported and sum(reported.values()) < cp["total"] and not unusable:
        counts.append(["not reported", cp["total"] - sum(reported.values())])
    parts = {"failed": reported.get("failed", 0), "unresolved": reported.get("unresolved", 0)} if whole else None
    return {"total": cp["total"], "counts": counts, "flaggedTotal": sum(parts.values()) if parts else None,
            "over": over, "parts": parts, "unusable": unusable}


# G3-M3 ("yes"): Applitools' own one-word status for the whole run, as reported; None when not recorded
def vendor_status(result):
    st = (result or {}).get("status")
    return _status_word(st) if isinstance(st, str) and st.strip() else None


# --- The DOM lane ----------------------------------------------------------------------------
# Applitools keeps its own DOM capture of each side (images/{domId}; see
# tools/probe-dom-text-coverage.py). Measured on one run, 2026-09-28 late: the two sides'
# visible text pairs up in reading order on 88-100% of lines and never crosses, so it aligns the
# side-by-side viewer the way git aligns two files; and an area's element can be named, but only
# an element's own `id` is an identity -- a class path such as `p > strong` matched unrelated
# bold text on other pages.

def _rect(r):
    return (r.get("left") or 0, r.get("top") or 0, r.get("width") or 0, r.get("height") or 0) \
        if isinstance(r, dict) else None


def dom_lines(dom):
    """Every visible text node as (normalised text, top), top down. A text node's own first
    line box is its position, else its nearest element's; a 0x0 box is hidden, not text."""
    out = []

    def walk(node, inherited):
        if not isinstance(node, dict):
            return
        own = _rect(node.get("rect")) or inherited
        if node.get("tagName") == "#text":
            text = " ".join((node.get("text") or "").split()).lower()
            boxes = [_rect(r) for r in (node.get("rects") or []) if isinstance(r, dict)] or [own]
            b = boxes[0]
            if text and b and b[2] > 0 and b[3] > 0:
                out.append((text, b[1]))
            return
        for c in node.get("childNodes") or []:
            walk(c, own)

    walk(dom, None)
    return sorted(out, key=lambda x: x[1])


def align(prod_lines, mig_lines):
    """Pairs of [production y, migrated y] where the same text sits on both sides, in order --
    the longest common subsequence, as a line diff pairs two files. Kept strictly increasing on
    both sides, so the mapping between them never folds back and can be read either way."""
    sm = difflib.SequenceMatcher(None, [t for t, _ in prod_lines], [t for t, _ in mig_lines],
                                 autojunk=False)
    pairs = []
    for m in sm.get_matching_blocks():
        for k in range(m.size):
            p, q = prod_lines[m.a + k][1], mig_lines[m.b + k][1]
            if not pairs or (p > pairs[-1][0] and q > pairs[-1][1]):
                pairs.append([p, q])
    return pairs


# --- The page-text lane -----------------------------------------------------------------------
# Review 2026-09-29 on one run: a fixed cookie banner (in the capture at viewport state, absent
# from the stitched screenshot), an opacity-0 YouTube iframe with frame-local coordinates, and a
# top-down sort that interleaved side-by-side text all became false "differences". So the lane
# reads text in DOM order and skips what the screenshot cannot show.

def _hidden(style):
    if not isinstance(style, dict):
        return False
    if style.get("display") == "none" or style.get("visibility") == "hidden" \
            or style.get("position") == "fixed":
        return True
    try:
        return float(style.get("opacity", 1)) == 0
    except (TypeError, ValueError):
        return False


FRAME_TAGS = {"IFRAME", "FRAME", "OBJECT", "EMBED"}

# HIDDEN-HEADING-ROW: a colour with alpha 0 draws nothing. The capture holds each element's computed `color`, so a text
# node's colour is its parent element's; a text in a clear colour is a "ghost" unit, named by that tag.
_CLEAR_COLOUR = re.compile(r"^\s*(?:(?:rgba?|hsla?)\(\s*[^,/)]+?\s*(?:,\s*[^,)]+?\s*,\s*[^,)]+?\s*,|/)\s*(\+?0*\.?0+%?)\s*\)"
                           r"|transparent)\s*$", re.IGNORECASE)


def clear_colour(style):
    """True when the style's `color` is fully transparent: the keyword, or an rgba/hsla (comma or slash syntax) with alpha 0."""
    c = style.get("color") if isinstance(style, dict) else None
    return isinstance(c, str) and bool(_CLEAR_COLOUR.match(c))


def dom_text_units(dom, covers=None):
    """Every visible text node, in DOM order, as {"t", "box", "sp"}: the text NFKC-normalised,
    whitespace-collapsed and lowercased (a CSS text-transform is not in the capture, so case
    cannot be compared), with "raw" the same text in the case it was captured in, which is what is
    printed; the box the union of its line boxes. Text under display:none,
    visibility:hidden, opacity 0 or position:fixed, or inside an IFRAME/FRAME/OBJECT/EMBED
    (matched case-insensitively), is not a unit. A text node whose own `rects` exist but are
    all 0x0 is skipped, as `dom_lines` does -- it falls back to the parent's box only when
    `rects` is missing or empty. "sp" is [before, after]: whether real whitespace sat at the
    unit's edge in the DOM -- its own leading or trailing whitespace, or a whitespace-only text
    node between it and its visible neighbour -- so a space at a node's edge is still a space
    ('s node boundary flags; "<a>Log</a> in" is "log" + " in", not "log" + "in").

    With a list as `covers`, every shown position:fixed or sticky element is appended to
    it as {"box", "pos"}, and each unit carries "in": the indexes of the ones it sits inside, so an
    element never hides its own text. Without it the units are exactly as before."""
    out = []
    gap = [False]      # whitespace seen since the last unit

    def walk(node, inherited, anc=(), parent=None):
        if not isinstance(node, dict):
            return
        tag = node.get("tagName")
        tag_upper = tag.upper() if isinstance(tag, str) else None
        st = node.get("style")
        if covers is not None and isinstance(st, dict) and st.get("position") in ("fixed", "sticky") \
                and tag_upper not in FRAME_TAGS and not _hidden(dict(st, position="static")):
            r = _rect(node.get("rect"))
            if r and r[2] > 0 and r[3] > 0:
                covers.append({"box": list(r), "pos": st["position"]})
                anc = anc + (len(covers) - 1,)
        if tag_upper in FRAME_TAGS or _hidden(st):
            return
        own = _rect(node.get("rect")) or inherited
        if tag == "#text":
            raw = unicodedata.normalize("NFKC", node.get("text") or "")
            text = " ".join(raw.split()).lower()
            if not text:
                if raw:                      # whitespace-only: a space between its neighbours
                    gap[0] = True
                    if out:
                        out[-1]["sp"][1] = True
                return
            own_rects = [b for b in (_rect(r) for r in (node.get("rects") or []) if isinstance(r, dict))
                         if b]
            boxes = [b for b in own_rects if b[2] > 0 and b[3] > 0] if own_rects else \
                ([own] if own and own[2] > 0 and own[3] > 0 else [])
            if text and boxes:
                x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
                x1 = max(b[0] + b[2] for b in boxes)
                y1 = max(b[1] + b[3] for b in boxes)
                out.append({"t": text, "box": [x0, y0, x1 - x0, y1 - y0],
                            "sp": [gap[0] or raw[:1].isspace(), raw[-1:].isspace()]})
                if parent and clear_colour(parent.get("style")) and isinstance(parent.get("tagName"), str):
                    out[-1]["ghost"] = parent["tagName"].upper()       # HIDDEN-HEADING-ROW
                # The text as captured, printed; "t" (lowercased) is only what is compared and grouped
                shown = " ".join(raw.split())
                if shown.lower() == text:
                    out[-1]["raw"] = shown
                if covers is not None:
                    out[-1]["in"] = list(anc)
                gap[0] = False
            return
        for c in node.get("childNodes") or []:
            walk(c, own, anc, node)

    walk(dom, None)
    return out


def capture_complete(dom, arm, vh=None):
    """A capture whose root is not the screenshot's height, within 2px after the pixel-ratio
    scale, was cut short or taken of another state: its text is not compared. False (never a
    raise) when the root has no width or height, or `arm` carries no height.

    A page shorter than the browser window is captured at the window's height, padded below
    its root (measured: website-accessibility, root 389-599px in a 900px screenshot): when the
    screenshot is the window's height `vh` and the root fits inside it, nothing was cut."""
    root = _rect(dom.get("rect")) if isinstance(dom, dict) else None
    h = arm.get("h") if isinstance(arm, dict) else None
    if not root or not root[2] or not root[3] or not h:
        return False
    rh = root[3] * _scale(dom, arm)
    if vh and abs(h - vh) <= 2 and rh < h:
        return True
    return abs(rh - h) <= 2


def _gaps(units):
    """The units' text with every space removed, and for each gap between two of its characters
    whether a space sits there and whether a node boundary does. A boundary is a space when
    either unit's "sp" flag says real whitespace sat there; a unit without "sp" says none did."""
    chars, space, bound = [], [], []
    prev = None
    for u in units:
        edge = bool(prev and ((prev.get("sp") or (False, False))[1] or (u.get("sp") or (False, False))[0]))
        for wi, word in enumerate(u["t"].split(" ")):
            for ci, ch in enumerate(word):
                if chars:
                    first = ci == 0 and wi == 0
                    space.append((ci == 0 and wi > 0) or (first and edge))
                    bound.append(first)
                chars.append(ch)
        prev = u
    return "".join(chars), space, bound


def absorbed(prod, mig):
    """The same text split into different nodes: equal with spaces removed, and wherever one side
    has a space the other lacks, the side without it has a node boundary there. "send mail to:"
    against "send mail to" + ":" is absorbed; "log in" against "login" is not, nor is
    "<a>Log</a> in" against "Login" (the space sits at production's node edge)."""
    a, sa, ba = _gaps(prod)
    b, sb, bb = _gaps(mig)
    if a != b:
        return False
    return all(sa[k] == sb[k] or (bb[k] if sa[k] else ba[k]) for k in range(len(sa)))


# An equal run of at least this many units bounds a region: shorter runs (a lone "a" or "|" that
# happens to be a unit on both sides) are searched through, so they never cut a split in two.
ANCHOR_UNITS = 8
# The most units one side of an absorbed run may span; past it a split is reported, never hidden.
RUN_UNITS = 64


def _absorbed_runs(prod, mig):
    """The monotone set of run pairs (i, i2, j, j2) -- prod[i:i2] absorbed by mig[j:j2], a line
    identical on both sides being the one-unit case -- that covers the most units of the two
    lists. A dynamic programme over (i, j): skip a production unit, skip a migrated unit, or take
    a run pair; the run pairs from (i, j) are exactly where the two sides' space-stripped text
    ends at the same offset, found by walking both sides forward while one stays a prefix of the
    other, and each is kept only if `absorbed` holds for it. Ties go to the earliest, shortest
    run pair, so identical lines pair as a line diff pairs them."""
    n, m = len(prod), len(mig)
    sp_ = ["".join(u["t"].split()) for u in prod]
    sm_ = ["".join(u["t"].split()) for u in mig]
    best = [[0] * (m + 1) for _ in range(n + 1)]
    step = [[None] * (m + 1) for _ in range(n + 1)]
    for i in range(n, -1, -1):
        for j in range(m, -1, -1):
            if i == n or j == m:
                continue
            choice, value = None, -1
            a, b, i2, j2 = "", "", i, j
            while True:
                if a and len(a) == len(b):
                    ok = (i2 - i == 1 and j2 - j == 1 and prod[i]["t"] == mig[j]["t"]) or \
                        absorbed(prod[i:i2], mig[j:j2])
                    v = (i2 - i) + (j2 - j) + best[i2][j2]
                    if ok and v > value:
                        choice, value = (i2, j2), v
                if len(a) <= len(b) and i2 < n and i2 - i < RUN_UNITS:
                    a += sp_[i2]
                    i2 += 1
                elif len(b) < len(a) and j2 < m and j2 - j < RUN_UNITS:
                    b += sm_[j2]
                    j2 += 1
                else:
                    break
                k = min(len(a), len(b))
                if a[:k] != b[:k]:
                    break
            for alt in ((i + 1, j), (i, j + 1)):
                if best[alt[0]][alt[1]] > value:
                    choice, value = ("skip", alt), best[alt[0]][alt[1]]
            best[i][j], step[i][j] = value, choice
    runs, i, j = [], 0, 0
    while i < n and j < m:
        c = step[i][j]
        if c[0] == "skip":
            i, j = c[1]
            continue
        runs.append((i, c[0], j, c[1]))
        i, j = c
    return runs


def word_diff(a, b):
    """[op, words] runs: "=" kept, "-" production only, "+" migrated only. Words are compared ignoring letter case
    and printed as given, a kept run in production's words."""
    x, y = a.split(), b.split()
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, [w.lower() for w in x], [w.lower() for w in y],
                                                      autojunk=False).get_opcodes():
        if op == "equal":
            out.append(["=", " ".join(x[i1:i2])])
            continue
        if i2 > i1:
            out.append(["-", " ".join(x[i1:i2])])
        if j2 > j1:
            out.append(["+", " ".join(y[j1:j2])])
    return out


def _pair_block(prod, mig):
    """Inside one differing block: a production line and a later migrated line whose characters
    mostly agree (ratio >= 0.5) are one change, in order; every other line is missing or added.
    Characters, not words: "log in" and "login" share no word but are one change."""
    out, j = [], 0
    for p in prod:
        k = next((k for k in range(j, len(mig)) if difflib.SequenceMatcher(
            None, p["t"], mig[k]["t"], autojunk=False).ratio() >= 0.5), None)
        if k is None:
            out.append({"kind": "missing", "prod": p, "mig": None})
            continue
        out.extend({"kind": "added", "prod": None, "mig": m} for m in mig[j:k])
        out.append({"kind": "changed", "prod": p, "mig": mig[k]})
        j = k + 1
    out.extend({"kind": "added", "prod": None, "mig": m} for m in mig[j:])
    return out


def _joined(units):
    """Several adjacent units read as one line: their text with a space wherever `_gaps` finds
    one, their box the union of their boxes."""
    chars, space, _ = _gaps(units)
    t = chars[:1] + "".join((" " if sp else "") + c for sp, c in zip(space, chars[1:]))
    rc = "".join("".join(shown(u).split()) for u in units)
    r = rc[:1] + "".join((" " if sp else "") + c for sp, c in zip(space, rc[1:])) if len(rc) == len(chars) else t
    x0 = min(u["box"][0] for u in units)
    y0 = min(u["box"][1] for u in units)
    x1 = max(u["box"][0] + u["box"][2] for u in units)
    y1 = max(u["box"][1] + u["box"][3] for u in units)
    return {"t": t, "raw": r, "box": [x0, y0, x1 - x0, y1 - y0]}


def shown(u):
    """A unit's text as printed -- as captured when the unit kept it, else its compared form."""
    return u.get("raw") or u["t"]


def text_diffs(prod, mig):
    """What differs between two captures' visible text, line by line, in page order. A line that
    is missing here and added elsewhere with the same text is one move, never two findings, and
    no finding at all when both sides draw those words in the same place (`_drawn_in_place`).

    Case- and whitespace-blind only because `dom_text_units` lowercases and collapses its text;
    called on raw text, "Hello" against "hello" is a change.

    Split-only differences are never findings, even beside a real change:
    difflib's opcodes over the lines mark the differing blocks; consecutive differing blocks are
    joined into one region across any equal run shorter than ANCHOR_UNITS; inside a region,
    `_absorbed_runs` takes out every run pair that is only the same text split differently (and
    every identical line), and only the units left between those run pairs are paired as
    missing, added or changed. Units left over whose letters agree but whose spacing does not
    (a join or split that is not only a node split) are one `changed` line, joined."""
    sm = difflib.SequenceMatcher(None, [u["t"] for u in prod], [u["t"] for u in mig], autojunk=False)
    regions = []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            if i2 - i1 >= ANCHOR_UNITS or not regions:
                regions.append(None)          # a long anchor closes the open region
            continue
        if regions and regions[-1] is not None:
            regions[-1][1], regions[-1][3] = i2, j2
        else:
            regions.append([i1, i2, j1, j2])
    found = []
    for r in regions:
        if r is None:
            continue
        P, M = prod[r[0]:r[1]], mig[r[2]:r[3]]
        pi = mj = 0
        for i, i2, j, j2 in _absorbed_runs(P, M) + [(len(P), len(P), len(M), len(M))]:
            p_, m_ = P[pi:i], M[mj:j]
            if (len(p_) > 1 or len(m_) > 1) and p_ and m_ and _gaps(p_)[0] == _gaps(m_)[0]:
                # the same letters, spaced differently across nodes ("log" + " in" against
                # "login"): one change of the joined lines, not a change and a missing line
                found.append({"kind": "changed", "prod": _joined(p_), "mig": _joined(m_)})
            elif p_ or m_:
                found.extend(_pair_block(p_, m_))
            pi, mj = i2, j2
    added = [f for f in found if f["kind"] == "added"]
    out = []
    for f in found:
        if f["kind"] == "missing":
            twin = next((a for a in added if a["mig"]["t"] == f["prod"]["t"]), None)
            if twin:
                added.remove(twin)
                twin["kind"] = "consumed"
                if not (_drawn_in_place(f["prod"], mig) and _drawn_in_place(twin["mig"], prod)):
                    out.append({"kind": "moved", "prod": f["prod"], "mig": twin["mig"]})
                continue
        out.append(f)
    return _fold_run_on([f for f in out if f["kind"] != "consumed"], prod, mig)


# How closely a missing or added line must match a stretch of the other side's changed line to be
# read as part of it ("please email" in "... please e-mail": 0.96; an unrelated line of the same length: < 0.5)
FOLD_RATIO = 0.85


def _inside(t, big):
    """Whether line `t` appears inside `big`: as is, or as a stretch of `big`'s words that matches it at FOLD_RATIO."""
    t, big = " ".join(t.split()), " ".join(big.split())
    if not t or t == big:
        return False
    if t in big:
        return True
    w, n = big.split(), len(t.split())
    return any(difflib.SequenceMatcher(None, t, " ".join(w[i:i + k]), autojunk=False).ratio() >= FOLD_RATIO
               for k in (n - 1, n, n + 1) if k > 0 for i in range(len(w) - k + 1))


def _fold_run_on(found, prod, mig):
    """One side ran two lines together ("... other digital" +
    "content that are accessible ..." on production, one line on the migrated page; "... this site," + "please email"
    against "... this site, please e-mail"). A line reported missing (or added) that sits next to a changed line, in its
    own side's page order, and whose text appears inside the other side of that changed line is part of that change:
    it folds into it, never a "missing" line of text the other page holds. Folded only when it brings the changed
    line's two sides closer. Separator-only lines never fold (they are their own kind)."""
    pos = {"prod": {id(u): k for k, u in enumerate(prod)}, "mig": {id(u): k for k, u in enumerate(mig)}}
    units = {"prod": prod, "mig": mig}
    span = {}

    def sp(u, side):
        if id(u) in span:
            return span[id(u)]
        k = pos[side].get(id(u))
        return None if k is None else (k, k)

    def ratio(a, b):
        return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()

    again = True
    while again:
        again = False
        for f in found:
            if f["kind"] not in ("missing", "added"):
                continue
            side, other = ("prod", "mig") if f["kind"] == "missing" else ("mig", "prod")
            k = pos[side].get(id(f[side]))
            if k is None or separator_only(f[side]["t"]):
                continue
            for g in found:
                s_ = sp(g[side], side) if g["kind"] == "changed" else None
                if not s_ or k not in (s_[0] - 1, s_[1] + 1) or not _inside(f[side]["t"], g[other]["t"]):
                    continue
                a, b = min(k, s_[0]), max(k, s_[1])
                parts = [g[side], f[side]] if k > s_[1] else [f[side], g[side]]
                t = " ".join(" ".join(x["t"] for x in parts).split())
                if ratio(t, g[other]["t"]) <= ratio(g[side]["t"], g[other]["t"]):
                    continue
                r = " ".join(" ".join(shown(x) for x in parts).split())
                bx = [x["box"] for x in parts]
                x0, y0 = min(v[0] for v in bx), min(v[1] for v in bx)
                x1, y1 = max(v[0] + v[2] for v in bx), max(v[1] + v[3] for v in bx)
                g[side] = {"t": t, "raw": r if r.lower() == t else t, "box": [x0, y0, x1 - x0, y1 - y0]}
                span[id(g[side])] = (a, b)
                found.remove(f)
                again = True
                break
            if again:
                break
    return found


def _drawn_in_place(unit, other):
    """Whether the other side draws the same words over this unit's box -- at least half the
    smaller box covered. A move both of whose halves are drawn in place is only a reading-order
    change in the DOM (a header whose links come after the nav in the source but
    sit in the same top-right spot); the reader sees nothing move, so it is not a finding."""
    a = unit["box"]
    return any(o["t"] == unit["t"] and _overlap(a, o["box"]) >= min(a[2] * a[3], o["box"][2] * o["box"][3]) / 2 > 0
               for o in other)


def dom_elements(dom):
    """Every visible element below <body>, as (left, top, width, height, name); the name is
    `tag#id` when the element carries its own id, else None -- no id, no identity."""
    out = []

    def walk(node):
        if not isinstance(node, dict) or node.get("tagName") in (None, "#text"):
            return
        tag = node["tagName"]
        r = _rect(node.get("rect"))
        if tag not in ("HTML", "BODY") and r and r[2] > 0 and r[3] > 0:
            attrs = node.get("attributes") or {}
            if isinstance(attrs, list):
                attrs = {a.get("name"): a.get("value") for a in attrs if isinstance(a, dict)}
            ident = (attrs.get("id") or "").strip()
            out.append(r + (f"{tag.lower()}#{ident}" if ident else None,))
        for c in node.get("childNodes") or []:
            walk(c)

    walk(dom)
    return out


def element_at(elements, r):
    """The name of the innermost element under an area's centre, or None."""
    cx, cy = r[0] + r[2] / 2, r[1] + r[3] / 2
    best = None
    for e in elements:
        if e[0] <= cx <= e[0] + e[2] and e[1] <= cy <= e[1] + e[3] and \
                (best is None or e[2] * e[3] < best[2] * best[3]):
            best = e
    return best[4] if best else None


def _scale(dom, arm):
    # a capture's screenshot and its DOM share one pixel space on desktop; a different device
    # pixel ratio would show as a root width far from the image width
    root = _rect(dom.get("rect")) if isinstance(dom, dict) else None
    w = arm.get("w")
    return w / root[2] if root and root[2] and w and abs(w - root[2]) > 0.05 * w else 1.0


# Ruling R9 ("agreed for now"): a text area the screenshot does not show is labelled
# "in the page's text, not visible in the screenshot", never dropped. Measured on one run: the cookie
# banner (position:fixed, bottom-anchored in the 900px viewport, DOM rect top 772) is painted at the
# FOOT of the stitched screenshot, over the footer "|"; the mild page's heading box is pure white.
# Thresholds, from the 22 real crops: a covering element must hold at least half the text's box; a
# box is inkless when its grey levels span at most INKLESS (the blank heading spans 0, the faintest
# visible text 182, the "|" under the banner 217) -- far apart, so the cut sits near the blank end.
INKLESS = 24


def _placed(cover, root_h, vh):
    """Where a fixed or sticky element is painted in the stitched screenshot, in DOM pixels: a fixed
    element in the lower half of the viewport rides to the page's foot (measured: the cookie banner);
    one in the upper half, and a sticky one, sit at their own rect."""
    x, y, w, h = cover["box"]
    if cover["pos"] == "fixed" and vh and root_h and y + h / 2 > vh / 2:
        y += max(0, root_h - vh)        # a page shorter than the window is not stitched: it sits where it is
    return [x, y, w, h]


def _overlap(a, b):
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    return max(0, w) * max(0, h)


def _inkless(img, box):
    x, y, w, h = box
    x0, y0 = max(0, int(x)), max(0, int(y))
    x1, y1 = min(img.width, int(x + w + 0.999)), min(img.height, int(y + h + 0.999))
    if x1 <= x0 or y1 <= y0:
        return True          # outside the screenshot: nothing of it is painted
    lo, hi = img.crop((x0, y0, x1, y1)).getextrema()
    return hi - lo <= INKLESS


def _mark_seen(arm, covers, units, k, root_h, vh, img_dir):
    """Give each of the arm's textAreas "seen": False when a fixed or sticky element that is not its
    own ancestor covers half its box where the screenshot paints it, or when the clean screenshot
    has no ink inside the box; True otherwise, and the pixel test is skipped without a screenshot."""
    if not arm.get("textAreas"):
        return
    placed = [[v * k for v in _placed(c, root_h, vh)] for c in covers]
    own = {tuple(u["box"]): set(u.get("in", ())) for u in units}
    img = None
    png = os.path.join(img_dir, f"{arm.get('session')}-{arm.get('arm')}.png") if img_dir else None
    if png and os.path.exists(png):
        from PIL import Image
        with Image.open(png) as im:
            img = im.convert("L")
    for g in arm["textAreas"]:
        r, mine = g["r"], own.get(tuple(g["r"]), set())
        area = max(r[2] * r[3], 1e-9)
        covered = any(i not in mine and _overlap(r, c) >= area / 2 for i, c in enumerate(placed))
        g["seen"] = not covered and not (img is not None and _inkless(img, r))


def attach_dom(data, doms, img_dir=None, link_checks=None, link_rules=None, seen=None):
    """Name each area's element from its own side's capture, pair the two sides' text when both
    captures exist, and compare their visible text when both are complete. `doms` maps
    (session, arm) to a parsed capture. Shots are keyed by the page's index in data["pages"]
    (Build sets id == index; test_demo_dom's minimal pages carry no id).
    `img_dir` holds the clean screenshots "<session>-<arm>.png" the seen test reads.
    Then the link lane: `link_checks(targets) -> stored check document | None` is asked once with every
    http(s) target of every capture; its answer is data["linkCheck"] and every page's link readings read it.
    `link_rules` is this site pair's link_rules.entry ({"defaults", "rules"}); None reads every default on and no
    rules (today). It is embedded as data["linkRules"] only where it differs from that."""
    data["_seen"] = seen      # write pops it: the record of the link issues shown, never embedded
    found, hidden, seen_ctx = {}, {}, []
    for pi, p in enumerate(data["pages"]):
        for bp, shot in p["shots"].items():
            lines, units = {}, {}
            for side in ("prod", "mig"):
                a = shot[side]
                a["textAreas"] = []
                dom = doms.get((a.get("session"), a.get("arm")))
                if not dom:
                    continue
                k = _scale(dom, a)
                els = dom_elements(dom)
                for g in a.get("regions", []):
                    name = element_at(els, [v / k for v in g["r"]])
                    if name:
                        g["el"] = name
                lines[side] = [(t, y * k) for t, y in dom_lines(dom)]
                if capture_complete(dom, a, shot.get("vh")):
                    covers = []
                    units[side] = [dict(u, box=[v * k for v in u["box"]]) for u in dom_text_units(dom, covers)]
                    seen_ctx.append((a, covers, units[side], k, _rect(dom.get("rect"))[3], shot.get("vh")))
            if len(lines) == 2:
                shot["align"] = align(lines["prod"], lines["mig"])
            shot["text"] = "compared" if len(units) == 2 else "not compared"
            if shot.get("comparisonKind") == "same-site":
                # Keep captured DOMs and alignment, without choosing original-source versus
                # current-baseline text as the reference before that policy is decided.
                shot["text"] = "not compared"
                shot["textReference"] = "undecided"
                continue
            if len(units) == 2:
                # HIDDEN-HEADING-ROW: text in a transparent colour is compared apart, never against shown text
                found[(pi, bp)] = text_diffs(*[[u for u in units[sd] if not u.get("ghost")] for sd in ("prod", "mig")])
                if any(u.get("ghost") for sd in ("prod", "mig") for u in units[sd]):
                    hidden[(pi, bp)] = hidden_diffs(units["prod"], units["mig"])
                for f in found[(pi, bp)]:
                    if f["kind"] in SEPARATOR_WORDS and separator_only((f["prod"] or f["mig"])["t"]):
                        # the side without it: which of its style sheet's footer-links rules set this text as ::before/::after content?
                        other = doms.get((shot["mig" if f["prod"] else "prod"].get("session"),
                                          shot["mig" if f["prod"] else "prod"].get("arm")))
                        f["css"] = footer_rules(css_content(other, (f["prod"] or f["mig"])["t"]))
    # test_demo_dom's minimal data carries no "run" (and its pages no side URLs, no link sources): no link lane there
    found_links = _link_pass(data, doms, link_checks, link_rules) if "run" in data else {}
    if "issues" in data:
        # A11Y-ISSUES-NEW-ONLY (a): accessibility issues stay after every other issue, so none renumbers
        held = _a11y_detach(data)
        add_text_issues(data, found, hidden)
        if "run" in data:
            add_link_issues(data, found_links, seen)
            # Every shot, same-site ones included (the text lane's `continue` above skips none here)
            add_layout_issues(data, doms, threshold=(data.get("layout") or {}).get("threshold", LAYOUT_THRESHOLD))
        _a11y_reattach(data, held)
        # The text and link issues of an HTTP-error page are gone too, before any page is settled
        drop_error_page_issues(data)
        for a, covers, us, k, root_h, vh in seen_ctx:
            _mark_seen(a, covers, us, k, root_h, vh, img_dir)
        for p in data["pages"]:
            # The page-text source's own reading -- did it run, was every capture compared, its
            # check -- and the page settled from Applitools' reading and it (reading, every source on)
            t = p["sources"]["text"]
            ran = [s.get("text") for s in p["shots"].values()]
            t["ran"] = any(ran)
            t["compared"] = ("compared" if all(r == "compared" for r in ran) else "not compared") if t["ran"] else None
            if "Text" in p.get("checks", {}):
                t["check"] = _text_check(p, data["issues"])
            if "run" in data:
                _link_readings(p, data["issues"])
                _layout_reading(p)
            _settle(p)
            if http_error(p):
                unread_error_page(p)


def _link_pass(data, doms, link_checks, link_rules=None):
    """The link lane per page x breakpoint, as {(page index, bp): page_links}.
    Phase 1 collects every http(s) target of every capture so the live check is asked once; phase 2 classifies each
    shot with the stored answers. A single-host run (production and migrated one host, e.g. One run) has no
    production and migrated site to tell apart -- every link would read "on the old site" and the migrated side has no
    URL of its own (side_urls) -- so its lane does not run: every shot reads "not checked", never "not compared"."""
    hosts = (data["run"]["prod"], data["run"]["mig"])
    one_host = (hosts[0] or "").lower() == (hosts[1] or "").lower()
    ctx = []
    for pi, p in enumerate(data["pages"]):
        for bp, shot in p["shots"].items():
            urls = shot.get("urls") or {}
            side = {}
            for s in ("prod", "mig"):
                a = shot[s]
                a["linkAreas"] = []
                dom = None if one_host or shot.get("comparisonKind") == "same-site" else doms.get((a.get("session"), a.get("arm")))
                # collect reads no anchor without the side's URL, so a capture without one is never
                # complete -- its shot reads "not compared", never a silent clean "compared [0, 0]"
                side[s] = (dom, urls.get(s), _scale(dom, a) if dom else 1.0,
                           bool(dom) and bool(urls.get(s)) and capture_complete(dom, a, shot.get("vh")))
            ctx.append((pi, bp, shot, side))
    targets = []
    for _pi, _bp, _shot, side in ctx:
        pl = link_lane.collect(side["prod"][0], side["prod"][1], side["prod"][2]) if side["prod"][0] else []
        ml = link_lane.collect(side["mig"][0], side["mig"][1], side["mig"][2]) if side["mig"][0] else []
        targets.extend(link_lane.probe_targets(pl, ml))
    # nothing to ask (no capture holds an http(s) link, or a single-host run): the check is not asked at all
    doc = link_checks(list(dict.fromkeys(targets))) if link_checks and targets else None
    data["linkCheck"] = doc
    results = (doc or {}).get("results") or {}
    found = {}
    entry = link_rules or {}
    defaults = {**link_lane.DEFAULTS, **(entry.get("defaults") or {})}
    rules = [] if one_host else list(entry.get("rules") or [])
    hit_links, hit_pages, errors, page_pairs = {}, {}, {}, {}
    for pi, bp, shot, side in ctx:
        (pd, pu, pk, pc), (md, mu, mk, mc) = side["prod"], side["mig"]
        r = link_lane.page_links(pd, pu, md, mu, hosts, complete=(pc, mc), checks=results, scale=(pk, mk),
                                 defaults=defaults, rules=rules)
        shot["links"] = {"links": r["links"], "compared": list(r["compared"]) if r["compared"] else None,
                         "counts": r["counts"]}
        pairs = set()
        for rid, ls in (r.get("ruleHits") or {}).items():
            for l in ls:
                hit_links.setdefault(rid, set()).add((l["prod"], l["mig"]))
                hit_pages.setdefault(rid, set()).add(pi)
                pairs.add((l["prod"], l["mig"]))
        if pairs:
            shot["links"]["ruleMatched"] = len(pairs)
            page_pairs.setdefault(pi, set()).update(pairs)
        errors.update(r.get("ruleErrors") or {})
        found[(pi, bp)] = r
    for pi, pairs in page_pairs.items():
        data["pages"][pi]["sources"]["links"]["ruleMatched"] = len(pairs)
    if rules or entry.get("storeError") or defaults != link_lane.DEFAULTS:
        data["linkRules"] = _link_rules_data(hosts, defaults, rules, hit_links, hit_pages, errors, entry.get("storeError"))
    return found


def _link_rules_data(hosts, defaults, rules, hit_links, hit_pages, errors, store_error=None):
    """The rules in force for this run's site pair and what each matched: inside the data a
    finalized file fingerprints. `links` counts distinct (production, migrated) link pairs over the run, `pages` distinct
    pages; a rule that could not run carries `error` (its refusal sentence) and credits nothing. Present only where the
    pair has a rule or a non-default switch, so a run with neither embeds exactly the data it did before."""
    out = []
    for i, r in enumerate(rules):
        rid = r.get("id") if isinstance(r, dict) else None
        err = errors.get(rid) or errors.get(f"#{i}")
        name = f"{r.get('pattern', '')} → {r.get('replacement', '')}" if isinstance(r, dict) else ""
        n, m = len(hit_links.get(rid, ())), len(hit_pages.get(rid, ()))
        on = isinstance(r, dict) and r.get("on") is not False
        sentence = None
        if not err and on:
            sentence = (f"Matched by your rule {name}: {n} links on {m} pages (not issues)." if n
                        else f"Your rule {name} matched no link in this run.")
        out.append({**{k: r.get(k) for k in ("id", "pattern", "replacement", "form", "match", "on")
                       if isinstance(r, dict)}, "links": n, "pages": m, "sentence": sentence,
                    **({"error": err} if err else {})})
    return {"pair": link_rules.pair_key(*hosts), "defaults": dict(defaults), "rules": out,
            **({"storeError": store_error} if store_error else {})}


def add_link_issues(data, found, seen=None):
    """Append one Links issue per classify key over the run, after every text issue; box each occurrence on its own
    side in that arm's linkAreas, and file the issue under its source ("page links" or "link check") on each page.
    `found` maps (page index, breakpoint) to page_links output. stable_ids gives each an L- id.
    Verify links: with `seen` (the link-issues record), every probe issue is verifiable, one that resolved
    before and is produced again carries rebroken, and after extIssues each recorded key no longer produced is
    minted from link_seen.rows -- Resolved and Superseded rows keep their pages and boxes but are filed under
    sources.linkcheck.resolved, never in page["issues"] or a source's issues, so no existing count moves."""
    issues, index, page_reads, page_broken = data["issues"], {}, {}, {}
    held = (seen or {}).get("issues") or {}

    def mint(pid, bp, readings, e):
        page = data["pages"][pid]
        shot = page["shots"][bp]
        if e["key"] not in index:
            index[e["key"]] = len(issues)
            issues.append({"id": len(issues), "kind": "Links", "text": e["text"], "prod": e["prod"],
                           "mig": e["mig"], "label": e["label"], "basis": e["basis"], "frag": dict(e["frag"]),
                           "pages": [], "copy": False, "ungrouped": False, "source": e["source"],
                           "key": e["key"], "caseOnly": False,
                           "answers": {"prod": readings.get(e["prod"]), "mig": readings.get(e["mig"])},
                           **({"extOnly": True} if e.get("extOnly") else {}),
                           # Link rules: what Make this a rule would offer, and what differs (Python's, link_lane's)
                           **({"prefill": e["prefill"]} if e.get("prefill") else {}),
                           **({"differs": e["differs"]} if e.get("differs") else {})})
            x = issues[-1]
            if e["source"] == "link check":
                x["verify"] = True
                if e.get("derived"):
                    x.update({k: e[k] for k in ("derived", "state", "supersededByKey", "seen", "now", "head") if k in e})
                # fixed, then broken again (produced, or a derived row that reads Open) -- a Not a problem mark
                # made before the fix does not count; a Resolved or Superseded row needs no such word
                if not link_seen.settled(x) and (held.get(e["key"]) or {}).get("resolved_at"):
                    x["rebroken"] = {"resolved_at": held[e["key"]]["resolved_at"]}
                x["verifyKind"] = link_seen.verify_kind(x)   # The scopes' words
                x["verifyAddr"] = link_seen.verify_addr(x)   # what a scope's N counts
        i = index[e["key"]]
        for side in ("prod", "mig"):
            for b in e["boxes"][side]:
                # INPAGE-URL: an in-page link's box keeps the fragment it jumps to (no leading "#"), so its popover
                # can link that side's page address + "#" + target
                shot[side]["linkAreas"].append({"r": b["box"], "issues": [i], "t": e["label"],
                                                "hidden": not b["visible"],
                                                **({"target": b["target"]} if b.get("target") else {})})
        src = page["sources"]["links" if e["source"] == "page links" else "linkcheck"]
        if link_seen.settled(issues[i]):
            done = src.setdefault("resolved", [])
            if i not in done:
                done.append(i)
            if pid not in issues[i]["pages"]:
                issues[i]["pages"].append(pid)
            return
        if i not in page["issues"]:
            page["issues"].append(i)
        if i not in src["issues"]:
            src["issues"].append(i)
        if pid not in issues[i]["pages"]:
            issues[i]["pages"].append(pid)

    # LINK-EXT-FLAG: the issues only "Ignore link extensions" turned off shows (extIssues, each extOnly) are minted
    # after every other link issue, so the default issues keep the ids they had before the flag
    for field in ("issues", "extIssues"):
        for (pid, bp), r in sorted(found.items()):
            for e in r.get(field) or []:
                mint(pid, bp, r.get("readings") or {}, e)
    if seen is not None:
        checks = (data.get("linkCheck") or {}).get("results") or {}
        defaults = {**link_lane.DEFAULTS, **((data.get("linkRules") or {}).get("defaults") or {})}
        derived = link_seen.rows(seen, found, data["pages"], checks, data["run"]["prod"], defaults)
        for (pid, bp), es in sorted(derived.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
            for e in es:
                mint(pid, bp, {e["prod"]: e["answers"]["prod"], e["mig"]: e["answers"]["mig"]}, e)
    for (pid, bp), r in sorted(found.items()):
        # the link check's counts, each URL once per page: the union of the shots' readings and production-broken URLs
        page_reads.setdefault(pid, {}).update(r.get("readings") or {})
        page_broken.setdefault(pid, set()).update(r["counts"].get("production_broken_urls") or [])
    for pid, page in enumerate(data["pages"]):
        lc = page["sources"]["linkcheck"]
        reads, broken = page_reads.get(pid, {}), page_broken.get(pid, set())
        lc["notProbed"] = sum(1 for x in reads.values() if x["state"] == "not probed")
        lc["notSettled"] = sum(1 for x in reads.values() if x["state"] == "not settled")
        lc["productionBroken"] = len(broken)
        lc["targets"] = len(reads)      # The page's http(s) targets, the M of "N of M links not probed"
        # The page's Resolved and Superseded link rows, counted apart on the Links square
        # ("; N resolved", "; N superseded": final review #7 -- a Superseded link now fails another way, never "resolved")
        settled_counts(lc, data["issues"])


# The generation-time threshold -- whole pixels, default 20, at least ld.MIN_THRESHOLD. It is
# never in an issue's key and never changes a row's words: a rebuild at another threshold keeps every surviving id
LAYOUT_THRESHOLD = 20
LAYOUT_THRESHOLD_WORDS = "Layout drift threshold must be a whole number of pixels, 3 or more."
LAYOUT_NONE_WORDS = "No page structure was captured for the {arm}, so Layout is not drawn."
LAYOUT_ARM = {"prod": "baseline", "mig": "checkpoint"}


def layout_threshold_of(v):
    """`v` as the Layout drift threshold (an int of at least ld.MIN_THRESHOLD; a bool is no number), else ValueError."""
    if isinstance(v, bool) or not isinstance(v, int) or v < ld.MIN_THRESHOLD:
        raise ValueError(LAYOUT_THRESHOLD_WORDS)
    return v


def stored_layout(env_dir, prod, mig):
    """(threshold, why or None): the threshold a build with no option and no page to keep takes from the site pair's
    store (layout_threshold_for(None, None, ...)); LAYOUT_THRESHOLD when none is stored."""
    return layout_threshold_for(None, None, env_dir, prod, mig)


def stored_layout_threshold(env_dir, prod, mig):
    """The site pair's stored Layout drift threshold, else LAYOUT_THRESHOLD."""
    return stored_layout(env_dir, prod, mig)[0]


LAYOUT_USED_DEFAULT = ", so the default is used: blocks beyond {n}px"
LAYOUT_USED_KEPT = ", so blocks beyond {n}px is used (the threshold this page was built at)"


def layout_threshold_for(option, kept, env_dir, prod, mig):
    """(threshold, why or None): the threshold a build uses, strongest first -- the --layout-threshold option; the
    site pair's threshold stored in Settings (a stored value the build cannot take reads as the default); the
    threshold the page being rebuilt was built at (--layout-threshold-kept); LAYOUT_THRESHOLD. why is the store's
    sentence naming the threshold actually used, and only where the store was read and could not be used: never
    beside the option, which decided the value whatever the store holds."""
    if option is not None:
        return option, None
    n, stored, reason = a11y_settings.layout_entry(env_dir, str(prod).lower(), str(mig).lower())
    if not stored and kept is not None:
        n, used = kept, LAYOUT_USED_KEPT
    else:
        used = LAYOUT_USED_DEFAULT
    return n, (reason.replace("{used}", used.format(n=n)) if reason else None)


def stamp_layout(data, why):
    """data.layout as every build leaves it: storeError holds why the stored threshold was not used, when it was not."""
    lay = data.get("layout") if isinstance(data, dict) else None
    if isinstance(lay, dict):
        if why:
            lay["storeError"] = why
        else:
            lay.pop("storeError", None)
    return data


def layout_threshold_arg(text):
    try:
        return layout_threshold_of(int(text, 10))
    except ValueError:
        raise argparse.ArgumentTypeError(LAYOUT_THRESHOLD_WORDS) from None


def _dom_width(dom, arm, k):
    """The arm's page width in DOM pixels: its screenshot width over its pixel scale, else the capture's root width."""
    if arm.get("w"):
        return arm["w"] / k
    root = _rect(dom.get("rect"))
    return root[2] if root else 0


def _layout_shot(shot, doms):
    """One shot's Layout reading: (pairs, rows, the two arms' scales), or None with shot["layout"] = {"none": arm}
    when an arm has no captured page structure. Blocks are cut and compared in each arm's DOM pixels; the Applitools
    rectangles (screenshot pixels) are divided by their own arm's scale first."""
    dom = {s: doms.get((shot[s].get("session"), shot[s].get("arm"))) for s in ("prod", "mig")}
    for s in ("prod", "mig"):
        if not dom[s]:
            shot["layout"] = {"none": LAYOUT_ARM[s]}
            return None
    k = {s: _scale(dom[s], shot[s]) for s in ("prod", "mig")}
    width = {s: _dom_width(dom[s], shot[s], k[s]) for s in ("prod", "mig")}
    page_w = {s: (_rect(dom[s].get("rect")) or (0, 0, width[s], 0))[2] or width[s] for s in ("prod", "mig")}
    # a heading one arm has and the other writes as bold text or H4+ is promoted on the other (spec)
    keys = {s: frozenset(ld.norm(b["heading"]) for b in ld.blocks(dom[s], page_w[s])) for s in ("prod", "mig")}
    cut = {s: ld.blocks(dom[s], page_w[s], promote=keys["mig" if s == "prod" else "prod"]) for s in ("prod", "mig")}
    pairs = ld.pair(cut["prod"], cut["mig"])
    regions = {s: [[v / k[s] for v in g["r"]] for g in shot[s].get("regions") or []] for s in ("prod", "mig")}
    limits = []
    # partial ("A DOM that cannot prove it"): a capture is incomplete, or the arms differ in width or in pixel
    # scale. Both beyond the one 2px tolerance: widths compared in DOM pixels; scales differ when the gap between them,
    # carried across the wider page, moves its right edge by more than 2 screenshot pixels (scale 1 against 2 on a
    # 1440 page is 1440px; _scale already reads an image within 5% of its DOM as scale 1). The DOM roots' widths are
    # also compared arm against arm (never an image against its own DOM, so a scrollbar gap both arms share is no
    # difference): _scale snaps a root within 5% of its image to scale 1, which would hide a 1400 root in a 1440 image
    root = {s: _rect(dom[s].get("rect")) for s in ("prod", "mig")}
    if (not all(capture_complete(dom[s], shot[s], shot.get("vh")) for s in ("prod", "mig"))
            or abs(width["prod"] - width["mig"]) > ld.TOL
            or abs(k["prod"] - k["mig"]) * max(width.values()) > ld.TOL
            or (all(root.values()) and abs(root["prod"][2] - root["mig"][2]) > ld.TOL)):
        limits.append("partial")
    if any(ld.fixed_left_out(dom[s]) for s in ("prod", "mig")):
        limits.append("fixed")
    return pairs, ld.rows(pairs, regions, limits), k


def add_layout_issues(data, doms, threshold=LAYOUT_THRESHOLD):
    """Append one Layout issue per block change over the run, after every link issue, the way
    add_link_issues does. Every shot -- same-site ones included -- carries shot["layout"] (rows, cascades, repeats,
    between, limits, threshold) or {"none": arm}; every block is boxed on its own arm in layoutAreas (screenshot
    pixels), issue or not. A row is an issue when ld.is_issue says so at `threshold`; its key is its words and its two
    block names, never the threshold, so the same change on two pages is one issue with two pages. stable_ids gives
    each a Y- id."""
    threshold = layout_threshold_of(threshold)
    issues, index = data["issues"], {}
    for pid, page in enumerate(data["pages"]):
        for shot in page["shots"].values():
            for s in ("prod", "mig"):
                shot[s]["layoutAreas"] = []
            got = _layout_shot(shot, doms)
            if got is None:
                continue
            pairs, res, k = got
            shot["layout"] = {**res, "threshold": threshold}
            for row in res["rows"]:
                it = pairs[row["i"]]
                ids = []
                if ld.is_issue(row, threshold):
                    text = "; ".join(row["words"])
                    prod = ld.name(it["b"]) if it["b"] is not None else ""
                    mig = ld.name(it["c"]) if it["c"] is not None else ""
                    key = "layout|" + json.dumps([text, prod, mig], ensure_ascii=False)
                    if key not in index:
                        index[key] = len(issues)
                        issues.append({"id": len(issues), "kind": "Layout", "source": "page structure", "text": text,
                                       "prod": prod, "mig": mig, "basis": row["basis"], "key": key, "pages": [],
                                       "copy": False, "ungrouped": False, "caseOnly": False})
                    i = index[key]
                    ids = [i]
                    for lst in (page["issues"], page["sources"]["layout"]["issues"], issues[i]["pages"]):
                        v = pid if lst is issues[i]["pages"] else i
                        if v not in lst:
                            lst.append(v)
                for s, b in (("prod", it["b"]), ("mig", it["c"])):
                    if b is not None:
                        shot[s]["layoutAreas"].append({"r": [b[d] * k[s] for d in ("x", "y", "w", "h")],
                                                       "issues": list(ids), "t": ld.name(b), "row": row["i"]})


def _layout_reading(p):
    """The page structure source's reading of page `p` from its shots' shot["layout"]: ran when any
    shot was read, compared False when any shot had no page structure on an arm; its check "nr" (not checked, or never
    read), "diff" (it holds an issue), "nc" (an arm had no page structure, or the structure is partial), else "ok"."""
    L = p["sources"]["layout"]
    lays = [sh.get("layout") for sh in p["shots"].values()]
    L["ran"] = any(x is not None for x in lays)
    L["compared"] = all(x is not None and "rows" in x for x in lays) if L["ran"] else None
    partial = any(ld.LIMIT_WORDS["partial"] in (x or {}).get("limits", ()) for x in lays)
    L["check"] = ("nr" if p["state"] == "notchecked" or not L["ran"] else "diff" if L["issues"]
                  else "nc" if not L["compared"] or partial else "ok")


def _link_readings(p, issues=()):
    """The two link sources' readings of page `p` from its shots' lane results. LINK-EXT-FLAG:
    each source lists, under "extOnly", its issues that only "Ignore link extensions" turned off shows (none: no field),
    and the Links check reads without them ("check", the default) and, where the page holds one, with them
    ("checkExt")."""
    lanes = [sh.get("links") for sh in p["shots"].values() if sh.get("links")]
    read = {l["links"] for l in lanes}
    for key in ("links", "linkcheck"):
        s = p["sources"][key]
        s["ran"] = any(l["links"] != "not checked" for l in lanes)
        # the cause the page was not fully compared -- a capture incomplete ("not compared") outranks a
        # breakpoint whose captures were never read ("not checked")
        s["compared"] = (("not compared" if "not compared" in read else "not checked" if "not checked" in read
                          else "compared") if s["ran"] else None)
    L = p["sources"]["links"]
    n = [sh["links"]["compared"] for sh in p["shots"].values() if (sh.get("links") or {}).get("compared")]
    L["counted"] = [sum(a for a, _ in n), sum(b for _, b in n)] if n else None
    for key in ("links", "linkcheck"):
        s = p["sources"][key]
        ext = [i for i in s["issues"] if i < len(issues) and issues[i].get("extOnly")]
        if ext:
            s["extOnly"] = ext
        else:
            s.pop("extOnly", None)
    L["check"] = _links_check(p)
    if any(p["sources"][k].get("extOnly") for k in ("links", "linkcheck")):
        L["checkExt"] = _links_check(p, on=(EXT,))
    else:
        L.pop("checkExt", None)


def _links_check(page, on=()):
    """The Links check, ranked as ranks it (issues > not compared > not checked > compared): "nr" when the page
    was not checked or the lane did not run; "diff" when either link source holds an issue; "nc" when any capture's
    links were not compared; "nr" when any breakpoint's links were not checked (review C1: never "ok" while one
    breakpoint went unread); else "ok"."""
    srcs = page["sources"]
    if page["state"] == "notchecked" or not srcs["links"]["ran"]:
        return "nr"
    # LINK-EXT-FLAG: `on` holding EXT reads the extension-only issues too (checkExt)
    if listed(srcs["links"], on) or listed(srcs["linkcheck"], on):
        return "diff"
    read = [(sh.get("links") or {}).get("links") for sh in page["shots"].values()]
    if "not compared" in read:
        return "nc"
    if any(r != "compared" for r in read):
        return "nr"
    return "ok"


# The sources of ours that lift a page's reading --
# key, the issues' "source", the More controls flag that shows them, the check column the source fills, the pages.csv
# columns only it fills. Plan B appends links and link check (a link-check source also carries notProbed / notSettled).
# The template's SOURCES is the twin.
SOURCES = (("text", "page text", "textdiffs", "Text", ("issues_separator", "issues_hidden")),
           # Two sources under one flag and one column -- the link-check source never fills
           # the column (check stays None); the page-links source's check is the Links check (_links_check)
           ("links", "page links", "links", "Links", ()),
           # The live check's state and answer columns in issues.csv leave with it
           ("linkcheck", "link check", "links", "Links",
            ("state", "seen_answer", "seen_checked", "now_answer", "now_checked")),
           # A11Y-ISSUES-NEW-ONLY (a), R-A11Y-FLAG: checks newly failing on migrated, under the `a11y` flag; it
           # fills no check column (check None): pages.csv's Accessibility cell is a11y_reading.row's
           ("a11y", "accessibility", "a11y", "Accessibility", ()),
           # page-level blocks of the two captured page structures, under the `layout` flag
           #; it fills the Layout check column
           ("layout", "page structure", "layout", "Layout", ()))
SOURCE_KEYS = tuple(s[0] for s in SOURCES)
# LINK-EXT-FLAG (2026-10-07): "add a flag to cutomization to ignore extensions for link checks so
# xxx.html matches xxx as discussed, but maybe someone will want to flag it later." The page's `linkext` flag, ON at every
# Level, hides the link issues tagged extOnly; EXT in an `on` tuple is that flag turned OFF (they are listed). Never in
# SOURCE_KEYS, so every default reading, count and written CSV is the flag's default: extension-only issues do not exist.
EXT = "extonly"


def listed(src, on=()):
    """A source's issues as a view with `on` lists them: its extension-only ones (src["extOnly"]) only with EXT in `on`."""
    ext = src.get("extOnly") or ()
    return [i for i in src["issues"] if EXT in on or i not in ext]


def lifts(src, on=()):
    """Does the source hold an issue (as `on` lists them) that lifts the page? A11Y-INHERITED-NOT-DIFFERENCE: an
    accessibility check failing on both sites with no more elements on migrated is listed but never lifts; the build
    files those by key under src["inherited"], one per issue on the page, so the source lifts while it holds more issues
    than that. The template's liftIds is the twin (it reads the keys through ISSUES)."""
    return len(listed(src, on)) > len(src.get("inherited") or ())


def has_ext(data):
    """Does the run hold a link issue only "Ignore link extensions" turned off shows?"""
    return any(x.get("extOnly") for x in data.get("issues") or [])


# OWES-LINK-NOTPASSED (default words): what each source's issues are called in the Not passed words
NOUNS = {"text": "text differences", "links": "link issues", "linkcheck": "link issues", "a11y": "accessibility issues",
         "layout": "layout differences"}


def _not_passed(reason, nouns=("text differences",)):
    """The words "Not passed, no areas" reads with once a page Applitools did not pass was lifted by sources of ours and
    every issue they hold there is marked: never "no differing areas" -- it names what
    was marked ("text differences", "link issues", both once each), and keeps where the areas are (or are not). Text
    alone reads exactly as Plan A wrote it."""
    head, _, tail = reason.partition(" — ")
    return (f"{head} — all its {' and '.join(dict.fromkeys(nouns))} are marked not a problem, and "
            + tail.replace("no differing areas in ", "no area is flagged in ", 1))


def _store_readings(page):
    """Applitools' reading of `page` as build has just read it -- never lifted afterwards -- and
    the page-text source's reading before the lane runs (add_text_issues and attach_dom fill it)."""
    # No stored Not passed words -- reading and the template's twin compute them from the
    # sources that lift the page
    page["applitools"] = {"state": page["state"], "reason": page["reason"], "checks": dict(page["checks"])}
    page["sources"] = {"text": {"ran": False, "compared": None, "issues": [], "check": page["checks"].get("Text")},
                       # The page-links source fills the Links column; the link-check source's
                       # check stays None for ever (one column), and it carries the live check's three counts
                       "links": {"ran": False, "compared": None, "issues": [], "check": "nr", "counted": None},
                       "linkcheck": {"ran": False, "compared": None, "issues": [], "check": None,
                                     "notProbed": 0, "notSettled": 0, "productionBroken": 0},
                       # A11Y-ISSUES-NEW-ONLY (a): attach_a11y fills it; never a check column
                       "a11y": {"ran": False, "compared": None, "issues": [], "check": None},
                       # add_layout_issues fills it; "nr" until the pass reads the page
                       "layout": {"ran": False, "compared": None, "issues": [], "check": "nr"}}


def reading(page, on=None):
    """The page's reading with the sources `on` enabled. Applitools' reading (page["applitools"],
    never lifted), lifted to Unresolved while an enabled source holds an issue on the page -- a page Applitools did not
    pass keeps the words Not passed reads with once those issues are all marked (notPassed); each enabled source fills its
    own check. A source SOURCES does not list never lifts the page, whatever `on` names (pre-flight S5, Review Focus 5).
    Marks are the browser's: the template's reading is the twin, and its pageState reads the marks over it. `on` left
    out is every source SOURCE_KEYS lists when called (never the list as it stood at import)."""
    on = SOURCE_KEYS if on is None else on
    a, srcs = page["applitools"], page["sources"]
    lifting = [k for k in SOURCE_KEYS if k in on and srcs.get(k) and lifts(srcs[k], on)]
    lift = a["state"] in ("matched", "unpassed") and bool(lifting)
    checks = dict(a["checks"])
    for key, _src, _flag, col, _cols in SOURCES:
        s = srcs.get(key)
        if key in on and s and s.get("check") is not None:
            # LINK-EXT-FLAG: with extension-only issues listed, the Links check that reads them
            checks[col] = s["checkExt"] if EXT in on and "checkExt" in s else s["check"]
    return {"state": "differs" if lift else a["state"], "reason": "" if lift else a["reason"], "checks": checks,
            # Computed from the sources that lift it (nothing stored, review C2)
            "notPassed": _not_passed(a["reason"], tuple(NOUNS[k] for k in lifting))
            if lift and a["state"] == "unpassed" else None}


def links_qualifier(page):
    """Why a page whose links lift nothing is still not plainly Matched, ranked -- "not
    checked" (the lane did not run, or a breakpoint's links were never read: tested FIRST, carry), "not compared"
    (a capture's links were not compared), "not probed" / "not settled" (the live check of an http(s) target; mailto and
    tel are never probed, so link_lane never counts them); None when the links were compared and every target
    settled."""
    L, C = page["sources"]["links"], page["sources"]["linkcheck"]
    if not L.get("ran") or L.get("compared") in (None, "not checked"):
        return "not checked"
    if L["compared"] != "compared":
        return "not compared"
    if C.get("notProbed"):
        return "not probed"
    if C.get("notSettled"):
        return "not settled"
    return None


def matched_word(page, on=None, lane=True):
    """The word a page whose reading is Matched prints with the sources `on`. `lane` is
    text_lane(data): False, the page text was never compared and today's word is UNTEXT. With links off, or links
    compared and settled, today's word unchanged; else the qualifier rides on it, so a page whose links were not probed
    never reads plain Matched. Python never prints the screen's TXNC."""
    on = SOURCE_KEYS if on is None else on
    today = STATE_WORDS["matched"] if lane else UNTEXT
    q = links_qualifier(page) if ("links" in on or "linkcheck" in on) else None
    if q is None:
        return today
    if not lane:
        return ("Passed in Applitools; page text and links not checked" if q == "not checked"
                else f"{UNTEXT}; links {q}")
    return f"Passed in Applitools; links {q}"


def diff_part(page, on=None):
    """LINKS-SPLIT (replaces TEXT-ONLY-SPLIT's text_only): which part of the split a page with differences
    under the sources `on` counts in -- "visual" when Applitools flagged an area on it in this run's data, "text only"
    when page text is on and holds an issue on it, "links only" when a link source that is on holds one (a page lifted
    by its links alone, M4). None for a page reading anything but Unresolved under `on` (review I2: read from
    reading(page, on), never the stored state, so a page Matched under `on` is never "links only"), and for a page an
    HTTP error stopped (it reads Couldn't check, ERROR-PAGES). Python knows no marks: "text only" is any text
    issue; the template's twin counts an unmarked one."""
    on = SOURCE_KEYS if on is None else on
    if reading(page, on)["state"] != "differs" or http_error(page):
        return None
    if page.get("areas") is not False:
        return "visual"
    srcs = page["sources"]
    if "text" in on and srcs["text"]["issues"]:
        return "text only"
    if any(k in on and listed(srcs[k], on) for k in ("links", "linkcheck")):
        return "links only"
    # A page with no flagged area held at Unresolved by its
    # accessibility issues alone -- after text and links, as the page's diffPart ranks them
    if "a11y" in on and srcs.get("a11y") and lifts(srcs["a11y"], on):
        return "accessibility only"
    # A page with no flagged area held at Unresolved by its Layout issues alone, after the others
    if "layout" in on and srcs.get("layout") and lifts(srcs["layout"], on):
        return "layout only"
    # (unreachable with the sources above (a page Applitools reads as differing has an area; a lifted
    # page holds an issue in `on`). A fourth source that lifts a page with no area must be counted above, not dropped
    # from "N with differences" -- fail loudly rather than under-count.
    raise AssertionError(f"diff_part: page {page.get('id', page.get('path'))!r} reads Unresolved under {on!r} "
                         "through a source diff_part does not know")


PARTS = ("visual", "text only", "links only", "accessibility only", "layout only")


def diff_parts(pages, on=None):
    """{part: pages} over `pages` for every part diff_part names (PARTS), zero parts included."""
    parts = [diff_part(p, on) for p in pages]
    return {w: parts.count(w) for w in PARTS}


def diff_split(pages, on=None):
    """(pages with differences, visual, text only, links only) over `pages`, read by diff_part. The first counts every
    page with differences, accessibility only included (diff_parts holds that part); with no page accessibility only the
    three parts add up to it, as before."""
    c = diff_parts(pages, on)
    return sum(c.values()), c["visual"], c["text only"], c["links only"]


def split_words(v, t, l=0, a=0, y=0):
    """The split in the page's words, "20 visual, 18 text only, 6 links only, 2 accessibility only": a zero part left
    out, and nothing printed when every page is visual. The template's splitWords is the twin."""
    return ", ".join(w for w in (f"{v} visual" if v else "", f"{t} text only" if t else "",
                                 f"{l} links only" if l else "", f"{a} accessibility only" if a else "",
                                 f"{y} layout only" if y else "")
                     if w) if t or l or a or y else ""


def _settle(page, on=None):
    """Write reading(page, on) into the fields every Python reader of a page reads (write_csvs, widen_csvs, diff_split,
    diff_part, the console line): with every source on, the page as the written CSVs describe it."""
    r = reading(page, on)
    page["state"], page["reason"], page["checks"] = r["state"], r["reason"], r["checks"]
    if r["notPassed"]:
        page["notPassed"] = r["notPassed"]
    else:
        page.pop("notPassed", None)


_MONTHS = re.compile(r"\b(jan(uary)?|feb(ruary)?|mar(ch)?|apr(il)?|may|june?|july?|aug(ust)?|"
                     r"sep(t(ember)?)?|oct(ober)?|nov(ember)?|dec(ember)?)\b")
TEXT_WORDS = {"missing": "Text missing on migrated", "added": "Text added on migrated",
              "changed": "Text changed", "moved": "Text moved"}

# SEPARATOR-NOT-TEXT, AMENDED ("just saying it is missing is misleading"): a line only one side's
# page text holds, with no letter or digit (the footer "|" on 43 of 44 pages of one run, 4 of 6 of another), is its own
# kind, never a text difference. Measured (separator-probe.md): the migrated captures hold no "|" text anywhere and no
# border where the bar is; their stylesheets set "|" as ::before/::after content, which the page-text capture does not
# hold. A moved line is real text on both sides and stays "Text moved"; a changed line keeps its punctuation.
SEPARATOR_WORDS = {"missing": "Separator only in production's page text",
                   "added": "Separator only in migrated's page text"}


def separator_only(t):
    """A line of page text with no letter or digit: separators and punctuation only (| · • / – — - : ...)."""
    return bool(t) and not any(ch.isalnum() for ch in t)


def css_content(dom, t):
    """The selectors of the capture's style-sheet rules (its root's "css" text) that set `t`, exactly, as the content of a
    ::before or ::after, sorted. A rule in the style sheet, not proof it applies at this spot: the capture holds no
    computed `content`, and a later rule (a media query's content:none) may switch it off."""
    css = dom.get("css") if isinstance(dom, dict) else None
    if not isinstance(css, str) or not t:
        return []
    rx = re.compile(r"([^{}]*::?(?:before|after)[^{}]*)\{[^{}]*?content\s*:\s*([\"'])" + re.escape(t) + r"\2", re.IGNORECASE)
    return sorted({" ".join(m.group(1).split()) for m in rx.finditer(css)})


def footer_rules(selectors):
    """The rules that draw between footer links: a selector naming a footer and its list items (measured: both
    one run and another hold `footer .footer .footer-links li:not(:first-child)::before` and `...li:not(:last-child)::after`)."""
    return [x for x in selectors if "footer" in x.lower() and re.search(r"\bli\b", x.lower())]


def separator_detail(kind, t, footer_everywhere):
    """SEPARATOR-NOT-TEXT ruling (after the claim review and design review reviews): the Simple-level words. The style-sheet clause
    only when every page of the issue has a footer-links rule drawing this mark in the other side's capture; never a
    selector, a border or ::before/::after here (those go to Advanced and issues.csv's css_rules)."""
    here, other = ("Production's page text", "the migrated page's text") if kind == "missing" else \
        ("The migrated page's text", "production's page text")
    site = "migrated" if kind == "missing" else "production"
    mark = "the bar" if t == "|" else "the mark"
    lead = f'{here} has a "{t}" here; {other} does not. '
    look = f"look at the screenshots: if {mark} is on both, this is not a problem."
    if footer_everywhere:
        return lead + f'The {site} site\'s style sheet has a rule that draws "{t}" between footer links, which page text ' \
            f"does not record — {look}"
    return lead + f"The {site} page may draw it with its style sheet, which page text does not record — {look}"


# HIDDEN-HEADING-ROW: text the page holds in a transparent colour is its own kind, never a text
# difference (measured: the six "<page> | <section name>" lines of one customer's batch runs are one transparent H1,
# color rgba). Grouped by side and tag family (H1-H6 are "heading"; any other tag is "text"). One row lists
# each page's own text; no box, because nothing is drawn on the screenshot.
HIDDEN_WORDS = {("missing", "heading"): "Hidden heading only in production's page text",
                ("added", "heading"): "Hidden heading only in migrated's page text",
                ("missing", "text"): "Hidden text only in production's page text",
                ("added", "text"): "Hidden text only in migrated's page text"}
HIDDEN_DETAIL = {"missing": "Production's page holds this text in a transparent colour, so no one sees it; the migrated "
                            "page's text does not hold it. No box is drawn, because nothing is drawn on the screenshot.",
                 "added": "The migrated page holds this text in a transparent colour, so no one sees it; production's "
                          "page text does not hold it. No box is drawn, because nothing is drawn on the screenshot."}


def hidden_family(tag):
    return "heading" if re.fullmatch(r"H[1-6]", tag or "") else "text"


def hidden_diffs(prod, mig):
    """The transparent-colour units one side holds and the other does not: [{"kind": "missing"|"added", "family", "t",
    "raw"}]. A text the other side also holds -- hidden or shown, alone or inside a longer node -- is no difference."""
    out = []
    for side, other, kind in (("prod", "mig", "missing"), ("mig", "prod", "added")):
        there = " ".join(u["t"] for u in {"prod": prod, "mig": mig}[other])
        seen = set()
        for u in {"prod": prod, "mig": mig}[side]:
            if u.get("ghost") and u["t"] not in there and u["t"] not in seen:
                seen.add(u["t"])
                out.append({"kind": kind, "family": hidden_family(u["ghost"]), "t": u["t"], "raw": shown(u)})
    return out


def _was_key(kind, t):
    """The key the page-text lane gave this text before it had a kind of its own (a Text missing/added issue per text)."""
    return f"text|{kind}|" + json.dumps([mask(t), ""] if kind == "missing" else ["", mask(t)], ensure_ascii=False)


def mask(t):
    """The grouping form of a line: month names and digit runs masked, so "last updated
    december/2025" and "last updated may/2026" are one cause. The page shows the raw text."""
    return re.sub(r"\d+", "#", _MONTHS.sub("<month>", t))


def add_text_issues(data, found, hidden=None):
    """Append one issue per cause (kind + masked text on each side) after every Applitools issue,
    box each occurrence in its arm's textAreas, never in regions. `found` maps (page index,
    breakpoint) to text_diffs output for every shot whose two captures were compared."""
    issues, index, css_all = data["issues"], {}, {}
    for (pid, bp), fs in sorted(found.items()):
        page = data["pages"][pid]
        shot = page["shots"][bp]
        for f in fs:
            pt, mt = (f["prod"] or {}).get("t", ""), (f["mig"] or {}).get("t", "")
            # the pair is JSON-encoded: page text holds "|", so a plain join made "a|b"->"c" one key with "a"->"b|c"
            key = f"text|{f['kind']}|" + json.dumps([mask(pt), mask(mt)], ensure_ascii=False)
            # Grouped by the case-blind text, printed as captured
            pt, mt = shown(f["prod"]) if f["prod"] else "", shown(f["mig"]) if f["mig"] else ""
            sep = f["kind"] in SEPARATOR_WORDS and separator_only(pt or mt)
            if key not in index:
                index[key] = len(issues)
                x = {"id": len(issues), "kind": "Separator" if sep else "Text",
                     "text": SEPARATOR_WORDS[f["kind"]] if sep else TEXT_WORDS[f["kind"]], "prod": pt, "mig": mt,
                     "pages": [], "copy": f["kind"] == "changed", "ungrouped": False,
                     "source": "page text", "key": key, "caseOnly": False}
                if f["kind"] == "changed":
                    x["words"] = word_diff(pt, mt)
                issues.append(x)
            i = index[key]
            if sep:
                css_all[i] = css_all.get(i, True) and bool(f.get("css"))
                issues[i]["detail"] = separator_detail(f["kind"], pt or mt, css_all[i])
                issues[i]["cssRules"] = sorted(set(issues[i].get("cssRules", [])) | set(f.get("css") or []))
            for side in ("prod", "mig"):
                if f[side]:
                    shot[side]["textAreas"].append({"r": f[side]["box"], "issues": [i], "t": shown(f[side])})
            if i not in page["issues"]:
                page["issues"].append(i)
            if i not in page["sources"]["text"]["issues"]:
                page["sources"]["text"]["issues"].append(i)
            if pid not in issues[i]["pages"]:
                issues[i]["pages"].append(pid)
    for i in sorted(set(index.values())):
        _per_page_values(issues[i], data["pages"])
    _add_hidden_issues(data, hidden or {})


def _add_hidden_issues(data, hidden):
    """HIDDEN-HEADING-ROW: one issue per (side, tag family); `hidden` maps (page index, breakpoint) to hidden_diffs
    output. No box is drawn. A page's own text is its first one in breakpoint order (several on one page join with "; ");
    the issue's own prod/mig stay empty unless every page holds one text, and it never says "varies"."""
    issues, index, own, keys, first = data["issues"], {}, {}, {}, {}
    for (pid, bp), fs in sorted(hidden.items()):
        page = data["pages"][pid]
        for f in fs:
            k = (f["kind"], f["family"])
            if k not in index:
                index[k] = len(issues)
                issues.append({"id": len(issues), "kind": "Hidden", "text": HIDDEN_WORDS[k], "prod": "", "mig": "",
                               "pages": [], "copy": False, "ungrouped": False, "source": "page text",
                               "key": f"hidden|{k[0]}|{k[1]}", "caseOnly": False, "detail": HIDDEN_DETAIL[k[0]]})
            i = index[k]
            if first.setdefault((i, pid), bp) == bp and f["raw"] not in own.setdefault((i, pid), []):
                own[(i, pid)].append(f["raw"])
            keys.setdefault((i, pid), []).append(_was_key(f["kind"], f["t"]))
            if i not in page["issues"]:
                page["issues"].append(i)
            if i not in page["sources"]["text"]["issues"]:
                page["sources"]["text"]["issues"].append(i)
            if pid not in issues[i]["pages"]:
                issues[i]["pages"].append(pid)
    for (kind, family), i in index.items():
        x = issues[i]
        side = "prod" if kind == "missing" else "mig"
        vals = {pid: "; ".join(own.get((i, pid)) or []) for pid in x["pages"]}
        # the ids this row's pages had as page-text issues of their own (T- and the key's SHA-256, six hex), each with the
        # title it had, so a mark made on one still applies to that page of the row (the page's find reads `was`)
        x["was"] = {"T-" + _ref_hash(k)[:6]: TEXT_WORDS[k.split("|")[1]]
                    for k in sorted({k for (j, _), ks in keys.items() if j == i for k in ks})}
        distinct = list(dict.fromkeys(vals.values()))
        if len(distinct) == 1:
            x[side] = distinct[0]
        else:
            x["perPage"] = (f"{len(distinct)} different values, one per page" if len(distinct) == len(vals)
                            else f"{len(distinct)} different values on {len(vals)} pages")
            x["pageVals"] = {str(pid): {"prod": v, "mig": ""} if side == "prod" else {"prod": "", "mig": v}
                             for pid, v in vals.items()}


def _per_page_values(x, pages):
    """CUSTFIX item 5 (SHIP-NO-ANNOUNCE, vicky I2 / tahani 3c): an issue grouped by its masked text holds each
    page's own text. The issue prints the pair on the most pages (x["prod"], x["mig"]); x["vary"][side] lists every
    value a side holds with its page count, most first, only when that side varies; x["pageVals"][pid] is a page's own
    pair (and word diff) wherever it is not the printed one. First occurrence on the page, in breakpoint order."""
    own = {}
    for pid in x["pages"]:
        pair = {}
        for shot in pages[pid]["shots"].values():
            for side in ("prod", "mig"):
                if side not in pair:
                    t = next((a.get("t") for a in shot[side].get("textAreas") or [] if x["id"] in a["issues"]), None)
                    if t is not None:
                        pair[side] = t
        own[pid] = (pair.get("prod", x["prod"]), pair.get("mig", x["mig"]))
    _set_values(x, own)


def _set_values(x, own, revalue=False):
    """_per_page_values' tail: `own` maps each page of `x` to its (production, migrated) pair. `revalue` (Task ERRPAGE,
    an issue that lost pages): read afresh -- a single pair left is printed and nothing varies."""
    if revalue:
        x.pop("vary", None)
        x.pop("pageVals", None)
    if len(set(own.values())) < 2:
        if revalue and own:
            x["prod"], x["mig"] = next(iter(own.values()))
            if x.get("words") is not None:
                x["words"] = word_diff(x["prod"], x["mig"])
        return
    top = collections.Counter(own.values()).most_common(1)[0][0]
    x["prod"], x["mig"] = top
    if x.get("words") is not None:
        x["words"] = word_diff(*top)
    vary = {}
    for k, side in enumerate(("prod", "mig")):
        c = collections.Counter(v[k] for v in own.values())
        if len(c) > 1:
            vary[side] = [[v, n] for v, n in c.most_common()]
    if vary:
        x["vary"] = vary
    x["pageVals"] = {str(pid): dict({"prod": v[0], "mig": v[1]}, **({"words": word_diff(*v)} if x.get("words") is not None
                                                                    else {}))
                     for pid, v in own.items() if v != top}


def drop_error_page_issues(data):
    """Task ERRPAGE (ERRPAGE-NO-ISSUES, "issues from pages that are not checkable given the checkpoint
    page does not exist should be filtered from existence and definately not in "Open" issues"; ERRPAGE-PUSH1: "add
    to that filtering out not found 404 type errors"). A page either site answered with an HTTP error (http_error) reads
    Couldn't check and holds no issue of ours from any source -- Applitools-area rows, page text, page links, link check:
    an issue only on such pages is gone (ids renumbered), one that spans keeps its other pages (its per-page values read
    afresh); the page keeps no box of ours (its Applitools areas are counted in areasHeld for the CSV's flagged_areas,
    never drawn). No "not listed" count: the page's reason is the record of why. Run after each pass that adds issues
    (build, attach_dom); a run without an error page is left exactly as it was."""
    E = {i for i, p in enumerate(data["pages"]) if http_error(p)}
    if not E:
        return data
    keep, touched = [], []
    for x in data["issues"]:
        pg = [i for i in x["pages"] if i not in E or
              (x.get("source") == A11Y and not checkpoint_http_error(data["pages"][i]))]
        if x["pages"] and not pg:
            continue
        if len(pg) != len(x["pages"]):
            touched.append(x)
        x["pages"] = pg
        keep.append(x)
    new = {x["id"]: n for n, x in enumerate(keep)}
    for n, x in enumerate(keep):
        x["id"] = n
    data["issues"] = keep
    remap = lambda ids: [new[i] for i in ids if i in new]
    for pid, p in enumerate(data["pages"]):
        err = pid in E
        # an error page lists only the issues that still name it (a spanning issue keeps its good pages, not this one;
        # an accessibility issue a baseline-only error keeps names it) -- Layout drift re-pins this for Layout
        here = (lambda ids: [i for i in remap(ids) if pid in keep[i]["pages"]]) if err else remap
        p["issues"] = here(p["issues"])
        for s in (p.get("sources") or {}).values():
            s["issues"] = here(s["issues"])
            if "resolved" in s:   # Verify links: settled rows, filed only where the row still has this page
                s["resolved"] = [n for n in remap(s["resolved"]) if pid in keep[n]["pages"]]
                settled_counts(s, keep)
        for shot in p["shots"].values():
            if err:
                shot.pop("layout", None)    # an error page holds no Layout content at all: no rows, cascades or limits
            for a in (shot.get("prod"), shot.get("mig")):
                if not a:
                    continue
                if err:
                    a["areasHeld"] = a.get("areasHeld", 0) + len(a.get("regions") or [])
                    for box in ("regions", "textAreas", "linkAreas", "a11yAreas", "layoutAreas"):
                        if box in a:
                            a[box] = ([{**g, "issues": remap(g["issues"])} for g in a[box] if remap(g["issues"])]
                                      if box == "a11yAreas" and not checkpoint_http_error(p) else [])
                    continue
                for g in a.get("regions") or []:
                    g["issues"] = remap(g["issues"])
                for box in ("textAreas", "linkAreas", "a11yAreas"):
                    if box in a:
                        a[box] = [{**g, "issues": remap(g["issues"])} for g in a[box] if remap(g["issues"])]
                # Layout drift: every block keeps its box, issue or not
                if "layoutAreas" in a:
                    a["layoutAreas"] = [{**g, "issues": remap(g["issues"])} for g in a["layoutAreas"]]
    for x in touched:
        if x.get("vary") or x.get("pageVals"):
            vals = x.get("pageVals") or {}
            own = {pid: ((vals[str(pid)]["prod"], vals[str(pid)]["mig"]) if str(pid) in vals else (x["prod"], x["mig"]))
                   for pid in x["pages"]}
            _set_values(x, own, revalue=True)
    for pid in E:
        unread_error_page(data["pages"][pid])
    return data


def unread_error_page(page):
    """ERRPAGE-M (review m1 + m2): what the data of a page an HTTP error made uncheckable says -- every check column and
    every source's own check reads "nr" (the page's Couldn't check square, OVDOT.nr), and the link check's counts do not
    sit in sources as if it had been probed. Applitools' status, reason and flagged areas stay as built, and `state` too:
    the template draws the error page's captures from it (state notchecked would replace the viewer with a placeholder)
    and prints the vendor line from it. Run again after _settle in attach_dom, which re-derives checks."""
    for held in (page.get("applitools"), page):
        if held and "checks" in held:
            held["checks"] = {c: "nr" for c in held["checks"]}
    for s in (page.get("sources") or {}).values():
        if s.get("check") is not None:
            s["check"] = "nr"
        for k in ("targets", "notProbed", "notSettled", "productionBroken"):
            if k in s:
                s[k] = 0


def _text_check(page, issues):
    """differences if any text issue of ours (the vendor's text tags are no text issue since
    GENERALIZE-APPLITOOLS-TEXT); matched (ignoring letter case) only when every breakpoint's two captures were
    compared; not compared when the lane ran and could not; else the check build read (not compared on a page
    carrying a text tag, none described elsewhere)."""
    if page["state"] == "notchecked":
        return "nr"
    if any(issues[i]["kind"] == "Text" for i in page["issues"]):
        return "diff"
    ran = [s.get("text") for s in page["shots"].values()]
    if ran and all(r == "compared" for r in ran):
        return "ok"
    return "nc" if any(ran) else page["checks"]["Text"]


# --- Output ------------------------------------------------------------------------------

# With --progress the build says how far it has got, one machine line on stderr per
# step and per capture (`PROGRESS {"step": "shots", "done": k, "total": N}`), which File › Open streams to its dialog.
# Off by default, so a build run in a terminal prints what it always printed. Steps: read, shots, text, write.
PROGRESS = False


def progress(step, done=None, total=None):
    if not PROGRESS:
        return
    o = {"step": step} if done is None else {"step": step, "done": done, "total": total}
    print("PROGRESS " + json.dumps(o), file=sys.stderr, flush=True)


def _arms(data):
    return [(p, shot[side]) for p in data["pages"] for shot in p["shots"].values() for side in ("prod", "mig")]


def _counted(step, items):
    """`items`, saying `step` 0 of N first and k of N after each one is handled, a `continue` included."""
    progress(step, 0, len(items))
    for k, x in enumerate(items, 1):
        yield x
        progress(step, k, len(items))


# A run's live link check is stored at images/links-<run id>/link-checks.json;
# a run with no id is never probed and every target reads "not probed". Tests monkeypatch LINK_DIR to a tmp dir so none
# reads this machine's stored checks.
LINK_DIR = os.path.join(ROOT, "images")
LINK_BATCH = 40          # targets per probe batch; one PROGRESS line after each


def link_dir(data):
    rid = (data.get("run") or {}).get("id")
    return link_seen.store_dir(LINK_DIR, rid) if rid else None


def link_checks_for(data, mode, fetch=None, resolve=None, now=None, store=None):
    """The `link_checks(targets) -> stored check | None` the build hands attach_dom (LINKS-PROBE-ON-OPEN).
    "never" (every test, the pins, a plain build, Finalize) only reads what is stored; "once" (the menu's File › Open
    and fetch, --check-links) probes only a run never checked; "again" (--check-links-again, Check links again) probes
    whatever is stored and merges the answers in (each link keeps its earlier ones). `store` is a directory that
    overrides link_dir(data) for reading and writing. None for a run with no id and no `store`. The probe sends no Applitools key."""
    if mode not in ("never", "once", "again"):
        raise ValueError(f"link check mode {mode!r}")
    d = store or link_dir(data)
    if d is None:
        return None

    def probe(targets):
        todo = link_probe._http_targets(targets)
        start = (now or link_probe._now)()
        results = {}
        progress("links", 0, len(todo))
        for i in range(0, len(todo), LINK_BATCH):
            results.update(link_probe.check(todo[i:i + LINK_BATCH], fetch, resolve=resolve, now=now))
            progress("links", min(i + LINK_BATCH, len(todo)), len(todo))
        link_probe.store(d, results, start)
        return link_probe.load(d)

    def checks(targets):
        stored = link_probe.load(d)
        if not (mode == "never" or (mode == "once" and stored is not None)):
            stored = probe(targets)
        # The bytes of the check this build read, for the page's link-store
        # digest (write pops them; never embedded). Read again after load: the file is replaced whole (os.replace),
        # never written in place, and a build holds its run's build lock
        data["_linkChecksRaw"] = link_seen._raw(os.path.join(d, link_probe.FILE)) or b""
        return stored
    return checks


def _ids(img_dir, sid):
    """The session's immutable ids from its verified `<sid>-ids.json`, or None (absent, unverified, unparseable)."""
    import fetch_run
    raw = integrity.get(fetch_run.ids_path(img_dir, sid))
    try:
        ids = json.loads(raw) if raw else None
    except ValueError:
        return None
    return ids if isinstance(ids, dict) else None


def _session_of(a, sessions, call, account):
    if a["session"] not in sessions:
        sessions[a["session"]] = call(f"sessions/batches/{a['batch']}/{a['session']}", account)
    return sessions[a["session"]]


def _baseline_id(a, sessions, call, account, img_dir):
    """The baseline image id: the fetch's ids file when it names one (a file a diff session with no baseline id left
    behind names none and is unproven, m-b), else the session."""
    ids = _ids(img_dir, a["session"])
    if ids and ids.get("baseline_image_id"):
        return ids["baseline_image_id"]
    exp = (_session_of(a, sessions, call, account).get("expectedAppOutput") or [None])[0] or {}
    return (exp.get("image") or {})["id"]


def stored_link_rules(prod, mig, env_dir=None):
    """This site pair's link_rules.entry from link-rules.json beside .env, carrying "storeError" (the store's own
    sentence) when the file is there but unusable, so the build can say so. Never raises."""
    d = env_dir or ROOT
    e = link_rules.entry(d, prod, mig)
    if link_rules.LAST_ERROR:
        e["storeError"] = link_rules.LAST_ERROR
    return e


# the unpainted screenshot cache fetch_clean fills: <ROOT>/images/demo-clean, read when used (tests move ROOT), unless
# set (a test points it at an empty dir to build a run with none)
CLEAN_DIR = None


def clean_dir():
    return CLEAN_DIR or os.path.join(ROOT, "images", "demo-clean")


def adopt_clean(data, img_dir):
    """A build without --fetch-clean: each arm takes its unpainted screenshot (and the checkpoint its Applitools diff
    image) when one already in `img_dir` verifies; nothing is fetched, written or deleted, and no DOM is read (the text
    lane stays fetch_clean's). ("base image has visual diffs set and the toggle does not work"): with
    only the painted composite an arm keeps Applitools' areas burnt in, so Image Diff off (DIFF-PAINTED) and
    Visual off changed nothing on it. An arm with no verified copy keeps the painted image; write flags it."""
    import fetch_run
    arms = [shot.get(side) for p in data.get("pages") or [] for shot in (p.get("shots") or {}).values()
            for side in ("prod", "mig")]
    for a in arms:
        if not a or not a.get("session") or a.get("arm") not in ("baseline", "checkpoint"):
            continue
        f = fetch_run.arm_path(img_dir, a["session"], a["arm"])
        if integrity.adopt(f, integrity.png_ok, write=False) is None:
            continue
        a["img"] = f
        d = os.path.join(img_dir, f"{a['session']}-diff.png")
        if a["arm"] == "checkpoint" and integrity.adopt(d, integrity.png_ok, write=False) is not None:
            a["eyesdiff"] = d


def fetch_clean(data, img_dir, offline=False, link_checks=None, link_rules=None, seen=None):
    """Fetch the unpainted screenshots for every arm the page shows (the bundle holds the
    diff composites with Applitools' regions burnt in). Needs the read key via .env.

    `offline` takes only what `img_dir` already caches and asks Applitools nothing (no key, no
    .env read): the tests build the demo this way from the pinned bundle.

    `link_checks` (link_checks_for) is handed to attach_dom's link lane; None reads nothing stored, so every target
    reads "not probed" (never Matched for links not probed). `link_rules` (link_rules.entry) is handed to it too."""
    import fetch_run
    if offline:
        def call(*_a, **_k):
            raise LookupError("not in the local cache (offline build)")
        account = None
    else:
        import report
        report.api.resolve_env(ROOT)          # .env, then .env.settings: .env never overrides a Settings key
        account = os.environ.get("APPLITOOLS_ACCOUNT_ID")
        if not account:
            sys.exit("APPLITOOLS_ACCOUNT_ID is not set (.env); cannot fetch clean screenshots.")
        call = fetch_run.eyes_call
    if not offline:
        os.makedirs(img_dir, exist_ok=True)
    sessions = {}
    missing = 0
    for p, a in _counted("shots", _arms(data)):
        f = fetch_run.arm_path(img_dir, a["session"], a["arm"])
        # a cached arm is used only when it verifies; offline nothing is written or deleted
        if integrity.adopt(f, integrity.png_ok, write=not offline) is None:
            try:
                if a["arm"] == "checkpoint":
                    png = call(
                        f"sessions/batches/{a['batch']}/{a['session']}/steps/1/images/checkpoint", account)
                else:
                    png = call(f"images/{_baseline_id(a, sessions, call, account, img_dir)}", account)
                integrity.put(f, png)
            except Exception as exc:
                print(f"  clean {a['arm']} for {p['path']}: {fetch_run.redact(str(exc))} "
                      "-- keeping the painted image", file=sys.stderr)
                missing += 1
                continue
        a["img"] = f
        if a["arm"] == "checkpoint":
            # Applitools' own diff image, as the Eyes UI shows it: fetched, never drawn
            d = os.path.join(img_dir, f"{a['session']}-diff.png")
            if integrity.adopt(d, integrity.png_ok, write=not offline) is None:
                try:
                    png = call(
                        f"sessions/batches/{a['batch']}/{a['session']}/steps/1/images/diff", account)
                    integrity.put(d, png)
                except Exception as exc:
                    print(f"  Applitools diff image for {p['path']}: {fetch_run.redact(str(exc))}",
                          file=sys.stderr)
                    continue
            a["eyesdiff"] = d
    attach_dom(data, fetch_doms(data, img_dir, account, sessions, call, offline=offline), img_dir=img_dir, link_checks=link_checks,
               link_rules=link_rules, seen=seen)
    return missing     # the arms whose clean screenshot could not be had (offline: not on this computer)


def _parse_dom(body):
    return json.loads((gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body).decode("utf-8"))


def dom_ok(body):
    try:
        _parse_dom(body)
        return True
    except Exception:
        return False


def fetch_doms(data, img_dir, account, sessions, call=None, offline=False):
    """Applitools' DOM capture of every arm, by (session, arm), cached raw beside the clean
    screenshots. The capture is gzip labelled image/png; a capture that will not parse is
    skipped with a warning, and the viewer falls back to what it did without one. A cached capture is used only when
    it verifies; one that will not parse is deleted online and fetched once. Offline nothing is written."""
    import fetch_run
    call = call or fetch_run.eyes_call
    out = {}
    for p, a in _counted("text", _arms(data)):
        key = (a.get("session"), a.get("arm"))
        if key in out or not a.get("session"):
            continue
        f = os.path.join(img_dir, f"{a['session']}-{a['arm']}-dom.bin")
        try:
            body = integrity.adopt(f, dom_ok, write=not offline)
            if body is None:
                dom_id = (_ids(img_dir, a["session"]) or {}).get(
                    "checkpoint_dom_id" if a["arm"] == "checkpoint" else "baseline_dom_id")
                if not dom_id:
                    if a["session"] not in sessions:
                        sessions[a["session"]] = call(
                            f"sessions/batches/{a['batch']}/{a['session']}", account)
                    out0 = (sessions[a["session"]].get(
                        "actualAppOutput" if a["arm"] == "checkpoint" else "expectedAppOutput") or [None])[0] or {}
                    dom_id = (out0.get("image") or {}).get("domId")
                if not dom_id:
                    continue
                body = call(f"images/{dom_id}", account, timeout=300)
                body = body if isinstance(body, bytes) else json.dumps(body).encode()
                out[key] = _parse_dom(body)       # only a capture that parses is cached
                if not offline:
                    integrity.put(f, body)
            else:
                out[key] = _parse_dom(body)
        except Exception as exc:
            print(f"  DOM capture ({a['arm']}) for {p.get('path')}: {fetch_run.redact(str(exc))} "
                  "-- no alignment or element names from it", file=sys.stderr)
    return out


def _ref_hash(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


# Layout drift: a kind whose initial another kind already prints; Layout ids never read as Links ids
ID_PREFIX = {"Layout": "Y"}


def stable_ids(issues, pages=None):
    """Give every issue an id derived from what it IS, so two builds of the same run print the
    same ids and Adobe's ticket keeps pointing at the same issue. The key is our page-text issue's own grouping key,
    or Applitools' kind, words and two values; the id is the kind's initial and the key's SHA-256, six hex digits.
    A collision lengthens every id in it until they differ and renumbers nothing; `id` stays the internal index.
    GENERALIZE-FIX1 (review C1, ruled): with `pages`, the keys of the retired Applitools text issues that build left on
    their areas (`gen`) stay in the collision set, so every surviving id is the one it was, by construction; each area's
    `gen` then holds the exact id its retired issue had (a lengthened one included), never a prefix of it."""
    gens = [g for p in pages or () for s in p["shots"].values() if isinstance(s, dict)
            for a in (s.get("prod"), s.get("mig")) if isinstance(a, dict)
            for g in a.get("regions") or [] if g.get("gen")]
    retired = list(dict.fromkeys(k for g in gens for k in g["gen"] if k.startswith("[")))
    if retired:
        mock = [{"kind": "Text", "key": k} for k in retired]
        stable_ids(issues + mock)
        at = {m["key"]: m["ref"] for m in mock}
        for g in gens:
            g["gen"] = [at.get(k, k) for k in g["gen"]]
        return issues
    # the catch-all's id input is its frozen pre-rename words (VISUAL-DIFFERENCE), so V-6ce95e survives the rename
    keys = [x.get("key") or json.dumps([x["kind"], VISUAL_UNGROUPED_ID if x.get("ungrouped") else x["text"],
                                        x["prod"], x["mig"]], ensure_ascii=False)
            for x in issues]
    # Two issues with one key would lengthen forever -- build dedupes by key, so this is a bug if hit
    if len(set(keys)) != len(keys):
        raise ValueError("two issues share one key; stable ids would collide forever")
    # A lengthened id depends on the set it collides in, so a rebuild that adds a colliding issue lengthens a shared
    # id. ACCEPTED by the controller: at 6 hex over ~58 issues the odds are about 1e-4 per build.
    hashes = [_ref_hash(k) for k in keys]
    size = [6] * len(issues)
    while True:
        refs = [f"{ID_PREFIX.get(x['kind']) or (x['kind'] or 'I')[0].upper()}-{h[:n]}"
                for x, h, n in zip(issues, hashes, size)]
        seen = {}
        for i, r in enumerate(refs):
            seen.setdefault(r, []).append(i)
        clash = [i for g in seen.values() if len(g) > 1 for i in g]
        if not clash:
            break
        for i in clash:
            size[i] += 1
    for x, r in zip(issues, refs):
        x["ref"] = r
    return issues


def template_sha(text):
    """FINALIZE-IS-CURRENT: the fingerprint of a page template's text, the first 12 hex of its SHA-256 (UTF-8).
    A built page carries the one it was built from (run.template); demo_serve reports the one on disk now."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def embed(html, data):
    """The page with its data spliced in, still between its two markers: Finalize finds them to
    swap in a frozen copy. `</` and `<!--` are escaped so no caption can close the script, and `*/` so no text can
    write the end marker and cut the fingerprinted block short; `\\/` is a valid JSON escape.
    The run is stamped with the fingerprint of `html` unless it already carries one (FINALIZE-IS-CURRENT)."""
    run = data.get("run") if isinstance(data, dict) else None
    if isinstance(run, dict) and "template" not in run:
        data = {**data, "run": {**run, "template": template_sha(html)}}
    if isinstance(data, dict) and isinstance(data.get("pages"), list):
        # each page's HTTP error in words, Python's one parse; the page's
        # httpErr reads it and parses no code itself, so pages.csv and the page never disagree on a code like "404.0"
        # and each site's HTTP status in words (httpWords, the vendor line's title), from the same parse
        data = {**data, "pages": [{**p, "httpError": http_error(p), "httpWords": ar.http_words(p)}
                                  if isinstance(p, dict) else p for p in data["pages"]]}
    blob = (json.dumps(data, separators=(",", ":")).replace("</", "<\\/").replace("<!--", "<\\u0021--")
            .replace("*/", "*\\/"))
    return html.replace("/*__DATA__*/null/*__END__*/", "/*__DATA__*/" + blob + "/*__END__*/")


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _webp(src, sha, dest, lossless):
    """`src` (a PNG) as WebP at `dest`: lossy at WEBP_Q, or lossless for a diff image whose pixels are the evidence."""
    from PIL import Image
    tag = "lossless" if lossless else f"q{WEBP_Q}"
    cached = os.path.join(WEBP_CACHE, f"{sha}-{tag}.webp")
    if not os.path.exists(cached):
        os.makedirs(WEBP_CACHE, exist_ok=True)
        with Image.open(src) as im:
            im = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") and lossless else "RGB")
            tmp = cached + ".part"
            im.save(tmp, "WEBP", **({"lossless": True, "method": 4} if lossless else {"quality": WEBP_Q, "method": 4}))
        os.replace(tmp, cached)
    shutil.copyfile(cached, dest)


def _derive(a, png, out_dir, sha_key, webp_key, lossless):
    """The copied PNG's SHA-256 onto the arm, and its WebP copy beside it. A PNG Pillow cannot read keeps no WebP copy:
    Finalize then carries that PNG as it is, and the file says so; it never fails the build."""
    if not os.path.exists(png):
        return
    a[sha_key] = _sha256_file(png)
    rel = f"img/{os.path.basename(png)[:-4]}.webp"
    try:
        _webp(png, a[sha_key], os.path.join(out_dir, rel), lossless)
    except (OSError, ValueError, SyntaxError) as exc:       # PIL.UnidentifiedImageError is an OSError
        print(f"  no WebP copy of {os.path.basename(png)}: {exc} -- Finalize keeps the PNG", file=sys.stderr)
        return
    a[webp_key] = rel


_NOTE_KIND = {"mismatching": "bug", "remarks": "comment"}


LINK_STATE_COLS = SOURCES[SOURCE_KEYS.index("linkcheck")][4]


def link_state_cells(x, data=None):
    """Verify links (the four answer columns go in issues.csv, with a state column): an
    issue's `state` -- "resolved", "superseded by L-y" (the issue that took its place), else "open" (every issue the link
    check has not settled, whatever its mark) -- and the answers by the computer that built this file: the seen words and
    when the migrated link was checked for them, the migrated link's answer now and when. Final review #8: every
    live-check issue the record holds carries them -- a derived one (Resolved, Superseded, open on a seen record) its
    card's Seen and Now; one the check finds now the words this review shows it with, and the migrated link's answer in
    the check this file was built from (`data`), both checked at that answer's time. "none" only where the check holds
    none (an issue from another check, or a time the check did not record), never a blank."""
    st = x.get("state")
    state = ("resolved" if st == "resolved" else
             (f"superseded by {x['supersededBy']}" if x.get("supersededBy") else "superseded") if st == "superseded" else
             "open")
    seen, now = x.get("seen") or {}, x.get("now") or {}
    if not seen and not now and link_seen.is_probe(x) and data is not None:
        ans = link_seen._answer(data, x, "mig") or {}
        if ans:
            seen = {"words": x.get("text"), "mig": {"checked_at": ans.get("checked_at")}}
            now = {"mig": {"words": ans.get("words"), "checked_at": ans.get("checked_at")}}
    return {"state": state, "seen_answer": seen.get("words") or "none",
            "seen_checked": (seen.get("mig") or {}).get("checked_at") or "none",
            "now_answer": (now.get("mig") or {}).get("words") or "none",
            "now_checked": (now.get("mig") or {}).get("checked_at") or "none"}


def widen_csvs(data, out_dir):
    """"export CSV should be wide and include everything about the issues and pages"
    -- choosing the columns is a later task. The narrow columns write just wrote stay first and untouched; this
    appends the wide ones, joined on each row's first column (the page's path, the issue's id). An absent value is
    said in words, never a blank. Marks made in a browser are not here: the CSVs are written when the page is built."""
    run, pages, issues = data["run"], data["pages"], data["issues"]
    bps = [b["key"] for b in run.get("breakpoints") or []] or sorted({bp for p in pages for bp in p["shots"]})
    nr = "not reported"
    joined = lambda xs, empty="none", sep=" ": sep.join(str(x) for x in xs) if xs else empty
    run_cols = {"run_id": run.get("id") or nr, "run_name": run.get("name") or nr, "run_started": run.get("started") or nr,
                "run_fetched": run.get("fetched") or nr, "production_host": run.get("prod") or nr,
                "migrated_host": run.get("mig") or nr, "run_applitools_status": run.get("vendorStatus") or nr,
                # The WCAG setting every accessibility result and count in this file is under
                "wcag_setting": ((data.get("a11y") or {}).get("wcag") or {}).get("label") or nr}
    result = state_words(data)
    read = f" (as read {run['fetched']})" if run.get("fetched") else " (read time not recorded)"

    def shot_cols(p, bp):
        s = p["shots"].get(bp)
        if not s or not s.get("prod") or not s.get("mig"):
            return {f"{bp}_{k}": "no capture" for k in _BP_COLS}
        arms = (s["prod"], s["mig"])
        notes = [n for a in arms for n in (a.get("notes") or [])]
        kinds = [_NOTE_KIND.get(n.get("group"), n.get("group") or "note") for n in notes]
        step = next((a["noteStep"] for a in arms if a.get("noteStep")), {})
        base = [side for side, a in (("production", s["prod"]), ("migrated", s["mig"])) if a.get("arm") == "baseline"]
        v = {"applitools_status": (p.get("vendor") or {}).get(bp) or nr,
             "match_level": (p.get("basis") or {}).get(bp) or nr,
             "applitools_link": (p.get("eyes") or {}).get(bp) or nr,
             "baseline_site": base[0] if base else nr, "batch": s["mig"].get("batch") or s["prod"].get("batch") or nr,
             "production_session": s["prod"].get("session") or nr, "migrated_session": s["mig"].get("session") or nr,
             "width": s.get("width") or nr, "production_height": s["prod"].get("h") or nr,
             "migrated_height": s["mig"].get("h") or nr,
             # Applitools' count, verbatim, on an HTTP-error page whose areas are no longer drawn (areasHeld)
             "flagged_areas": sum(len(a.get("regions") or []) + a.get("areasHeld", 0) for a in arms),
             "bugs": kinds.count("bug"), "comments": kinds.count("comment"),
             "bugs_and_comments": joined([f"{k}: {n.get('caption') or '(no words)'}" for k, n in zip(kinds, notes)],
                                         sep=" | "),
             # CSV-STEP-RENAME (G2-I1): when Applitools last changed the STEP, and who --
             # one value per step, never a note's own edit
             "step_last_updated_by": step.get("last_updated_by") or (nr if notes else "none"),
             "step_last_updated_at": step.get("last_updated_at") or (nr if notes else "none"),
             "production_png_sha256": s["prod"].get("sha256") or nr, "migrated_png_sha256": s["mig"].get("sha256") or nr,
             "applitools_diff_sha256": next((a["diffsha256"] for a in arms if a.get("diffsha256")), "none")}
        return {f"{bp}_{k}": v[k] for k in _BP_COLS}

    def recorded_url(p, k):
        """PROD-URL-AS-RECORDED (10-12): the URL the run recorded for side k (a shot's, on that side's host, so
        production keeps its .html), a lone trailing "?" dropped; host + listed path only where none was recorded."""
        listed = (p.get("urls") or {}).get(k)
        if not listed:
            return None
        host = listed.split("/")[0].lower()
        for s in (p.get("shots") or {}).values():
            got = (s.get("urls") or {}).get(k)
            if got and (urlsplit(got).hostname or "").lower() == host:
                return got[:-1] if got.endswith("?") else got
        return "https://" + listed

    def page_cols(p):
        mine = [issues[i] for i in p["issues"]]
        u = p.get("urls") or {}
        c = {**run_cols, "production_url": recorded_url(p, "prod") or nr, "migrated_url": recorded_url(p, "mig") or nr,
             # Each comparison of the page this file does not show, with its status and size
             "left_out_applitools_status": joined(p.get("vendorOut") or [], sep=" | "),
             # TEXT-ONLY-SPLIT: which part of the split a page with differences counts in; any other page is
             # not part of it (a page an HTTP error stopped reads Couldn't check)
             # the sources the page was settled with (without sets data["on"]; the built data reads every source),
             # so its part never disagrees with its own result cell
             "differences": diff_part(p, data.get("on")) or "not applicable",
             "issue_ids": joined([x["ref"] for x in mine]),
             **{f"issues_{k.lower()}": sum(1 for x in mine if x["kind"] == k) for k in CHECKS},
             # a count of link issues only where the link lane ran and links are in this view -- never a
             # "0" that reads as "checked, none found", and never a blank (the Links check's own word, T4 m1)
             **({} if p["sources"]["links"]["ran"] and "links" in data.get("on", SOURCE_KEYS)
                else {"issues_links": "not checked"}),
             # Layout issues counted where the page structure was compared and Layout is in
             # this view (a partial one was compared); "not compared" where an arm had none, "not
             # checked" where it was never read or Layout is off -- never a "0" that reads as "compared, none found". An
             # HTTP-error page reads "couldn't check", as its Layout cell does
             "issues_layout": ("not checked" if "layout" not in data.get("on", SOURCE_KEYS)
                               else ERR_CELL if http_error(p)
                               else sum(1 for x in mine if x["kind"] == "Layout")
                               if p["sources"]["layout"]["compared"]
                               else "not checked" if not p["sources"]["layout"]["ran"] else "not compared"),
             # SEPARATOR-NOT-TEXT: counted apart, never in issues_text
             "issues_separator": sum(1 for x in mine if x["kind"] == "Separator"),
             # HIDDEN-HEADING-ROW: text in a transparent colour, counted apart as well
             "issues_hidden": sum(1 for x in mine if x["kind"] == "Hidden")}
        # An HTTP-error page could not be checked, so none of its issue counts reads a number ("0" reads as
        # "compared, none found"): each count a source in this view gives reads "couldn't check", as its check cells do;
        # a source's own "not checked" (its source off) stays
        if http_error(p):
            c.update({k: ERR_CELL for k, v in c.items() if k.startswith("issues_") and isinstance(v, int)})
            if "links" in data.get("on", SOURCE_KEYS):
                c["issues_links"] = ERR_CELL
        for bp in bps:
            c.update(shot_cols(p, bp))
        return c

    def issue_cols(x):
        on = [pages[i] for i in x["pages"]]
        state = link_state_cells(x, data)
        areas = sum(1 for p in pages for s in p["shots"].values() for a in (s.get("prod") or {}, s.get("mig") or {})
                    for g in a.get("regions") or [] if x["id"] in g.get("issues", []))
        return {"run_id": run_cols["run_id"], "run_name": run_cols["run_name"], "wcag_setting": run_cols["wcag_setting"],
                "text_diff": "yes" if x["kind"] == "Text" and (x.get("copy") or x.get("source") == "page text") else "no",
                # SEPARATOR-NOT-TEXT: the style-sheet rules a separator's detail rests on, never in the Simple words
                "css_rules": joined(x.get("cssRules") or [], sep=" | "),
                "flagged_areas": areas,
                # How the Layout issue's two blocks were paired; any other issue has none
                "basis": (x.get("basis") or "none") if x["kind"] == "Layout" else "not applicable",
                "page_results": joined([f"{p['path']}: {"Couldn't check" if http_error(p) else result[p['state']]}" for p in on], sep=" | "),
                # G2-M5: Applitools' status as read when the run's data was fetched, dated in the cell as the run
                # line dates it (issues.csv travels on its own, into Jira)
                "page_applitools_status": joined([f"{p['path']}: " + ((st + read) if (st := p.get("vendorAll") or
                    " / ".join(dict.fromkeys(v for v in (p.get("vendor") or {}).values() if v))) else nr) for p in on],
                    sep=" | "),
                "page_applitools_links": joined([v for p in on for v in (p.get("eyes") or {}).values() if v]),
                # Each value the issue holds across its pages, with its page count, most first
                **({"production_values": a11y_cells(data, x)[0], "migrated_values": a11y_cells(data, x)[1]}
                   if x.get("source") == A11Y else
                   {f"{name}_values": joined([f"{v or 'none'} ({n} page{'s' if n != 1 else ''})"
                                              for v, n in (x.get("vary") or {}).get(side) or [[x[side], len(x["pages"])]]],
                                             sep=" | ")
                    for side, name in (("prod", "production"), ("mig", "migrated"))}),
                **state}

    for name, key, extra in (("pages.csv", {p["path"]: p for p in pages}, page_cols),
                             ("issues.csv", {x["ref"]: x for x in issues}, issue_cols)):
        path = os.path.join(out_dir, name)
        with open(path, newline="") as fh:
            rows = list(csv.reader(fh))
        if len(rows) < 2:
            continue
        head = list(extra(key[rows[1][0]]))
        with open(path, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(rows[0] + head)
            for r in rows[1:]:
                e = extra(key[r[0]])
                w.writerow(r + [e[h] for h in head])


# a page's state in pages.csv's and issues.csv's words, the page's own STATEWORD
STATE_WORDS = {"differs": "Unresolved", "matched": "Passed", "notchecked": "Couldn't check",
               "unpassed": "Not passed, no areas"}
# OFFLINE-TEXT-NOT-CHECKED: a build without --fetch-clean never ran the page-text lane (no capture says its text was
# compared or not), so with Text differences on a page Applitools passed reads these words; the CSVs Export hands on with
# the flag off (csvs_without_text) read Matched (TEXTFLAG-SILENT); where the lane ran, their Text cell names the
# absence instead (TEXT-ABSENCE, text_absent)
UNTEXT = "Passed in Applitools; page text not checked"
# TEXT-ABSENCE (reverses TEXTFLAG-SILENT's silence): with Text differences off, pages.csv's
# Text cell reads this, never "none described" -- except where the page was not compared ("not checked"); Applitools' own
# text tags are no text difference since GENERALIZE-APPLITOOLS-TEXT, so its "differences" arm no longer arises
TEXT_ABSENT = "not compared (Text differences off)"


def text_lane(data):
    """True when the page-text lane ran for this build (a capture says its text was compared or not)."""
    return any(s.get("text") for p in data["pages"] for s in p["shots"].values())


def text_absent(data):
    """TEXT-ABSENCE: the CSVs are the flag-off copy (without(data, off) with "text" off) of a build whose text lane ran. Where the lane
    never ran there is no comparison to leave out, and UNTEXT governs."""
    return bool(data.get("textOff")) and text_lane(data)


def state_words(data):
    return STATE_WORDS if text_lane(data) or data.get("textOff") else {**STATE_WORDS, "matched": UNTEXT}
# PASSED-BASIS-LAYOUT: match_level beside the breakpoint's Applitools status, its basis
_BP_COLS = ("applitools_status", "match_level", "applitools_link", "baseline_site", "batch", "production_session",
            "migrated_session", "width", "production_height", "migrated_height", "flagged_areas", "bugs", "comments",
            "bugs_and_comments", "step_last_updated_by", "step_last_updated_at", "production_png_sha256",
            "migrated_png_sha256", "applitools_diff_sha256")



def checkpoint_http_error(page):
    return ar.side_http_error(page, "mig")     # one source with perf_sheet


def http_error(page):
    """ERROR-PAGES: "Migrated site: 404" when either site answered the page with an HTTP error
    (4xx/5xx); None when neither did. One parse with perf_sheet and the page: a11y_reading's, and embed
    ships it on each page as httpError, which the page's httpErr reads."""
    return ar.http_error(page)


def _build_stamp(template=None):
    """GENERATE-OPENS-SIMPLE ("when generating or regenerating from the python menu default to
    Simple"): each written page carries an id of its own -- the time, the template's commit when git can say it, and a
    random part -- and a served page whose id differs from the one its browser last opened opens at the default controls
    (ONE-LEVEL, the page has one set of controls; Simple and Advanced are gone).
    BUILD-VERSION: and its version, the build's UTC time to the second (v2026.10.06.143212),
    with the words of its title: the template commit it was built from; where git cannot say (a git-archive export),
    the template's fingerprint `template` (About's "page template <12 hex>"); "+local" / "with local changes" only when
    git says the template differs from that commit. The status bar prints both; it computes neither."""
    import subprocess
    import uuid
    now = datetime.datetime.now(datetime.timezone.utc)
    at = now.strftime("%Y-%m-%d %H:%M:%S UTC")
    git = ["git", "-C", os.path.dirname(TEMPLATE)]
    try:
        commit = subprocess.run(git + ["log", "-1", "--format=%h", "--", TEMPLATE],
                                capture_output=True, text=True, timeout=5).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        commit = None
    local = False
    if commit:
        try:
            local = subprocess.run(git + ["diff", "--quiet", "--", TEMPLATE], capture_output=True,
                                   timeout=5).returncode == 1
        except (OSError, subprocess.SubprocessError):
            local = False
    source = (f"page template {commit}" if commit else f"page template {template}" if template
              else "an unrecorded page template")
    return {"at": at, "commit": commit, "id": f"{at}|{commit or '-'}|{uuid.uuid4().hex[:8]}",
            "version": "v" + now.strftime("%Y.%m.%d.%H%M%S") + ("+local" if local else ""), "local": local,
            "versionTitle": f"Page built {at} from {source}" + (" with local changes" if local else "")}


def shown_status(p):
    """pages.csv's applitools_status: Applitools' status for each comparison of the page shown here (W9: Passed last).
    A page showing none, whose held comparisons left_out_applitools_status lists with their sizes, reads "none shown" --
    the statuses are said once, never in both columns (CUSTFIX report "Not applied" 5)."""
    if not p["shots"] and p.get("vendorOut"):
        return "none shown"
    return " / ".join(sorted(dict.fromkeys(v for v in p["vendor"].values() if v),
                             key=lambda v: v.lower() == "passed")) or "not reported"


# pages.csv's Links cell on every row of a view with links off
LINKS_ABSENT = "not checked in this view"
def link_check_later(lc):
    """{"n", "latest"} -- how many links of the stored check `lc` were asked again
    after its run-wide check (each entry Verify wrote carries `later`), and the newest of their times as stored -- or None
    when there is none."""
    later = [e for e in ((lc or {}).get("results") or {}).values() if isinstance(e, dict) and e.get("later")]
    if not later:
        return None
    times = [str(e["checked_at"]) for e in later if e.get("checked_at")]
    # an answer with no time or no zone is never "latest" (link_seen._when sorts it last, so it is left out here)
    timed = [t for t in times if link_seen._when(t).year < datetime.MAXYEAR]
    return {"n": len(later), "latest": max(timed, key=link_seen._when) if timed else None}


def link_checked_words(lc):
    """"Links checked <t> by the computer
    that built this file (not by Applitools)", a time with no zone taking the stored utc_offset, then "; 1 link checked
    again later, latest <t2>" / "; N links checked again later, latest <t2>" once Verify asked any link after it (ledger
    singular and plural, both defined on the words page). "" when no run-wide check is stored."""
    if not lc or not lc.get("checked_from"):
        return ""
    t = str(lc["checked_from"])
    z = "" if re.search(r"(Z|[+-]\d\d:?\d\d)$", t) else (lc.get("utc_offset") or "")
    out = f"Links checked {t}{z} by the computer that built this file (not by Applitools)"
    later = link_check_later(lc)
    if later:
        out += f"; {later['n']} link{'' if later['n'] == 1 else 's'} checked again later"
        if later["latest"]:
            out += f", latest {later['latest']}"
    return out


# pages.csv's check cells on a page an HTTP error stopped -- the page's OVDOT.nr
ERR_CELL = "couldn't check"
_LINKS_CHECK_WORDS = {"diff": "differences", "nc": "not compared", "nr": "not checked", "ok": "compared"}
# pages.csv's Layout cell -- the Layout check's word, never blank, never 0. An arm with no page
# structure reads LAYOUT_NONE_CELL; a partial structure was compared, so its cell says what was found with the limit
# beside it, never "matched" or "not compared". With Layout off the copy reads LAYOUT_ABSENT on every
# row, in TEXT_ABSENT's shape (the Global Constraint's hidden-by word)
LAYOUT_ABSENT = "not compared (Layout off)"
LAYOUT_NONE_CELL = "not compared (no page structure)"
LAYOUT_PARTIAL_DIFF = f"differences ({ld.LIMIT_WORDS['partial']})"
LAYOUT_PARTIAL_NONE = f"no issue found ({ld.LIMIT_WORDS['partial']})"


def layout_partial(page):
    """True when any shot of `page` read its page structure as partial."""
    return any(ld.LIMIT_WORDS["partial"] in ((sh.get("layout") or {}).get("limits") or ())
               for sh in page["shots"].values())


def layout_cell(page, data):
    """The pages.csv Layout cell of `page` in the view `data` reads (its data["on"])."""
    if "layout" not in data.get("on", SOURCE_KEYS):
        return LAYOUT_ABSENT
    L = page["sources"]["layout"]
    if L["check"] == "nr":
        return "not checked"
    partial = layout_partial(page)
    if L["check"] == "diff":
        return LAYOUT_PARTIAL_DIFF if partial else "differences"
    if not L["compared"]:
        return LAYOUT_NONE_CELL
    return LAYOUT_PARTIAL_NONE if partial else "matched"


def settled_counts(src, issues):
    """A source's settled link rows (`resolved`, issue ids), counted by state: `resolvedN` the Resolved ones,
    `supersededN` the Superseded ones (final review #7: never one count -- a Superseded link is not fixed)."""
    rows = [issues[n] for n in src.get("resolved") or []]
    src["resolvedN"] = sum(1 for x in rows if x.get("state") == "resolved")
    src["supersededN"] = sum(1 for x in rows if x.get("state") == "superseded")


def links_cell(page):
    """The pages.csv Links cell with links on: the Links check's word, then each non-zero count of the live check --
    "; N of M links not probed" (M the page's http(s) targets), "; K not settled", "; P production links broken, not an
    issue here", "; R resolved" (its Resolved link rows), "; S superseded" (its Superseded ones)."""
    lc = page["sources"]["linkcheck"]
    out = _LINKS_CHECK_WORDS[page["sources"]["links"]["check"]]
    if lc.get("notProbed"):
        out += f"; {lc['notProbed']} of {lc['targets']} links not probed"
    if lc.get("notSettled"):
        out += f"; {lc['notSettled']} not settled"
    if lc.get("productionBroken"):
        out += f"; {lc['productionBroken']} production links broken, not an issue here"
    # A page whose only link issues resolved reads compared, with "N resolved" among its
    # counts -- a Resolved or Superseded row is never one of the page's issues
    if lc.get("resolvedN"):
        out += f"; {lc['resolvedN']} resolved"
    if lc.get("supersededN"):
        out += f"; {lc['supersededN']} superseded"
    return out


# (R-COLS, R-A11Y-COLS): pages.csv's speed block sits right after the Links
# column -- the desktop eleven, then the same eleven for mobile only when any page holds a mobile reading (is_reading:
# D5, a key other than not_measured and not an HTTP-error page's not_compared, the Overview's rule) -- and the three
# accessibility columns follow it. R-NO-BLANK-SPEED: a cell with no number, runs or time reads "none", never "" or 0. The page's speedCells /
# FACT_COLS are the twin (the page rewrites the speed block from the readings a poll brings); no column names the machine
SPEED_COLS = ("Speed (desktop)", "Score production", "Score migrated", "LCP production (s)", "LCP migrated (s)",
              "CLS production", "CLS migrated", "TBT production (ms)", "TBT migrated (ms)", "Speed runs", "Speed measured")
A11Y_COLS = ("Accessibility", "Accessibility score production", "Accessibility score migrated")
# (figure in reading["sides"][side], decimal places; None = the score as given)
_SPEED_FIGS = (("score", None), ("lcp_s", 1), ("cls", 2), ("tbt_ms", 0))


def _speed_cols(form):
    return [f"Speed ({form})"] + [c if form == "desktop" else f"{c} ({form})" for c in SPEED_COLS[1:]]


def _num_cell(v, places=None):
    """A figure as pages.csv prints it: "none" when there is none (R-NO-BLANK-SPEED: never "", never 0); half up at `places` on the float's exact
    value, as the page's toFixed rounds, so the twins agree on a tie; the score as given (87, not 87.0)."""
    import decimal
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
        return "none"
    v = 0.0 if v == 0 else v   # -0.0 is 0, never "-0.0"
    # no exponent form (1e-07 is 0.0000001), as the page prints it -- below 1e21: at fixed places 1e21 and up is out of
    # range (the page's toFixed prints 1e+22, this prints digits and raises from about 1e26); Lighthouse never emits one
    if places is None:
        return format(decimal.Decimal(repr(float(v))), "f").removesuffix(".0") if float(v).is_integer() else format(decimal.Decimal(repr(float(v))), "f")
    q = decimal.Decimal(v).quantize(decimal.Decimal(1).scaleb(-places), rounding=decimal.ROUND_HALF_UP)
    return str(abs(q) if q == 0 else q)   # m-B: a tiny negative rounding to zero prints as 0 prints here (0.0, never -0.0)


def speed_cells(r):
    """One form's eleven pages.csv cells from its speed reading: the word without "Speed: ", the eight figures (empty
    when the reading has no median), the runs and when the measuring ended (empty when not said). m1: a
    score cell with no figure, on a reading that compares nothing, names the Speed column's state; m1: in
    that column's own words and case ("not measured", "not compared (HTTP error)"), pages.csv's word columns being lower
    case; the other figures keep "none"."""
    r = r if isinstance(r, dict) else {}
    word = r.get("word") or sr.WORDS["not_measured"]
    word = word[len("Speed: "):] if word.startswith("Speed: ") else word
    sides = r.get("sides") if isinstance(r.get("sides"), dict) else None
    figs = [_num_cell(((sides or {}).get(s) or {}).get(k), n) if sides else "none"
            for k, n in _SPEED_FIGS for s in ("prod", "mig")]
    if r.get("key", "not_measured") not in COMPARED:
        figs[:2] = [word if c == "none" else c for c in figs[:2]]
    return [word, *figs, r.get("runs") or "none", r.get("measured_to") or "none"]


def is_reading(r):
    """A form's reading counts as one -- for the mobile columns and the Overview's mobile line --
    when its key is not not_measured and it is not an HTTP-error page's not_compared (that page was never measured)."""
    r = r if isinstance(r, dict) else {}
    return r.get("key", "not_measured") != "not_measured" and not r.get("http_error")


def _speed_forms(pages):
    return ["desktop"] + (["mobile"] if any(is_reading(speed_of(p, "mobile")) for p in pages) else [])


def _a11y_score_states(f, bad):
    """What pages.csv's two accessibility score cells say when they hold no figure -- the side's
    state word (a11y_reading.STATE_WORD: Not checked yet, Not counted, Could not be measured, Couldn't check (HTTP
    error)); a base URL that is counted but whose page is not compared (its checkpoint answered an HTTP error) says Not
    compared (HTTP error), the Score distribution's word for that cause."""
    st = lambda r: ar.STATE_WORD.get((r or {}).get("key")) if isinstance(r, dict) else None   # noqa: E731
    return {"production_state": st(f.get("baseReason")) or (perf_sheet.OV_GAPS[0][1] if bad else None),
            "migrated_state": st(f.get("reason"))}


def _score_cell(v, state):
    c = _num_cell(v)
    return state if c == "none" and state else c


def a11y_cells_of(page):
    """The page's three accessibility cells from page.a11yRow (R-A11Y-ROW-FIELD): the word without "Accessibility: "
    (R-A11Y-CELL), the two scores; a score with no figure names its side's state, else "none"."""
    r = page.get("a11yRow") or ar.row(page.get("path"), None, http_error=bool(http_error(page)))
    w = r.get("accessibility") or ""
    return [w[len("Accessibility: "):] if w.startswith("Accessibility: ") else w,
            _score_cell(r.get("production_score"), r.get("production_state")),
            _score_cell(r.get("migrated_score"), r.get("migrated_state"))]


def write_csvs(data, out_dir):
    """pages.csv and issues.csv, narrow columns first, then the wide ones (widen_csvs). LINK-EXT-FLAG: the files
    are the flag's default view -- a run holding extension-only link issues is written from without(data), where
    they do not exist (the page carries the flag-off copy as csvExt)."""
    if has_ext(data):
        data = without(data, ())
    issues = data["issues"]
    with open(os.path.join(out_dir, "pages.csv"), "w", newline="") as fh:
        w = csv.writer(fh)
        # Applitools' own status beside the record's reading, never instead of it
        forms = _speed_forms(data["pages"])
        at = CHECKS.index("Links") + 1
        # The Layout column follows the Links block (Links, speed, accessibility)
        facts = [c for f in forms for c in _speed_cols(f)] + list(A11Y_COLS) + ["Layout"]
        w.writerow(["page", "result", "applitools_status", "reason", *CHECKS[:at], *facts, *CHECKS[at:], "issues",
                    "applitools", "http_production", "http_migrated"])
        absent = text_absent(data)
        for p in data["pages"]:
            # ERROR-PAGES: a page either site answered with an HTTP error reads Couldn't check, and says why
            err = http_error(p)
            cells = ([c for f in forms for c in speed_cells(speed_of(p, f))] + a11y_cells_of(p)   # I-CSV: speed_of
                     + [ERR_CELL if err else layout_cell(p, data)])
            # Markup is never compared by this file; on a compared page that is "not compared"
            # (P4-W4), "not checked" meaning the page itself was not compared
            # An HTTP-error page's every check cell reads the page's own
            # square, "couldn't check" -- never Applitools' "differences" nor links "not probed" on a 404
            chk = [ERR_CELL if err else
                   (LINKS_ABSENT if "links" not in data.get("on", SOURCE_KEYS) else links_cell(p))
                   if c == "Links" else
                   (TEXT_ABSENT if c == "Text" and absent and p["checks"][c] not in ("diff", "nr") else
                    "matched, ignoring letter case" if c == "Text" and p["checks"][c] == "ok" else
                    # Applitools passed it at Layout -- not a pixel match
                    "matched (Layout)" if c == "Visual" and p["checks"][c] == "ok"
                    and "Layout" in (p.get("basis") or {}).values() else
                    "not compared" if c == "Markup" and p["state"] != "notchecked" else
                    {"ok": "matched", "diff": "differences", "nd": "none described",
                     "nr": "not checked", "nc": "not compared"}[p["checks"][c]])
                   for c in CHECKS]
            w.writerow([p["path"], "Couldn't check" if err else
                        # A Matched page's word carries the links qualifier; with Text
                        # differences off the text word is "Matched"; read under the sources the copy holds
                        (matched_word(p, on=data.get("on", SOURCE_KEYS), lane=text_lane(data))
                         if not data.get("textOff") else
                         matched_word(p, on=data.get("on", SOURCE_KEYS), lane=True)) if p["state"] == "matched" else
                        state_words(data)[p["state"]],
                        # The status of each comparison shown, never the composite line;
                        # the ones not shown are in left_out_applitools_status beside it (W9: Passed last)
                        shown_status(p),
                        # G2-M3 / G3-R7-2: never a blank -- a compared page has no reason, said "none"
                        err or p["reason"] or "none",
                        *chk[:at], *cells, *chk[at:],
                        ERR_CELL if err else len(p["issues"]), " ".join(v for v in p["eyes"].values() if v),
                        *[" ".join(map(str, (p.get("http") or {}).get(side) or [])) or "not reported"
                          for side in ("prod", "mig")]])
    with open(os.path.join(out_dir, "issues.csv"), "w", newline="") as fh:
        w = csv.writer(fh)
        # Amendment 6: case_only says "yes" on a font family that differs only in letter case; the page's setting
        # may hide such a row, the CSV always lists it
        w.writerow(["id", "issue", "type", "check", "production", "migrated", "pages", "page_paths", "source", "case_only"])
        # A Resolved or Superseded row is a row here, never dropped; its `state` column
        # (widen_csvs, link_state_cells) says it is no open issue
        for x in sorted(issues, key=lambda x: -len(x["pages"])):
            # G2-M3 / G3-R7-2: a value the screen prints as "(none)" reads "none", never a blank cell
            # An accessibility issue's production cell gives each page's production key, its migrated cell the
            # elements named on each page
            a11y = x.get("source") == A11Y
            # OVSORT: `type` after `issue`, as the Overview's table reads them
            w.writerow([x["ref"], f"{x['text']} — {VISUAL_UNGROUPED_MEANS}" if x.get("ungrouped") else x["text"], issue_type(x), x["kind"],
                        *(a11y_cells(data, x) if a11y else (x["prod"] or "none", x["mig"] or "none")), len(x["pages"]),
                        " ".join(data["pages"][i]["path"] for i in x["pages"]), x.get("source", "applitools"),
                        # G3-M5 (proofread a8ddf8a): never blank -- yes or no, the column defined in the words card
                        "yes" if x.get("caseOnly") else "no"])
    widen_csvs(data, out_dir)


def a11y_cells(data, x):
    """An accessibility issue's issues.csv production and migrated cells: each page's production key (production's
    own count of failing elements with its unit, or why there is none), and the elements named on each page. Review of d0ac2220 M1 (RULED): the wide production_values /
    migrated_values columns carry these same words, never a "none (1 page)" beside named elements."""
    # production: each page's production key (a11y_prod_key) -- production's own count with its unit, or why none
    prod = "; ".join(f"{data['pages'][i]['path']}: {k}" for i in x["pages"]
                     if (k := ((x.get("where") or {}).get(str(i)) or {}).get("prodKey")))
    return ((prod or x.get("prodElsewhere") or "none"),
            "; ".join(f"{data['pages'][i]['path']}"
                      + (f" ({g})" if (g := (x['names'].get(str(i)) or {}).get('grain')) else "")
                      + f": {(x['names'].get(str(i)) or {}).get('text') or 'none'}"
                      + (f" ({w['text']})" if (w := (x.get("where") or {}).get(str(i))) else "")
                      for i in x["pages"]) or "none")


def without(data, off, ext=False):
    """A copy of `data` as the view with the sources
    `off` turned off reads it -- no issue of theirs (ids renumbered), no box of theirs, data["on"] the sources left on,
    and each page settled under them (reading(page, on=data["on"])). LINK-EXT-FLAG: `ext` False (the flag's
    default, "Ignore link extensions" on) leaves out every extOnly issue as if never found; True keeps them as ordinary
    link issues (the Links check the one that reads them). Either way the copy carries no extOnly tag."""
    import copy
    d = copy.deepcopy({k: v for k, v in data.items() if k not in ("csv", "csvExt")})
    gone = {s[1] for s in SOURCES if s[0] in off}
    keep = [x for x in d["issues"] if x.get("source") not in gone and (ext or not x.get("extOnly"))]
    new = {x["id"]: n for n, x in enumerate(keep)}
    for n, x in enumerate(keep):
        x["id"] = n
        x.pop("extOnly", None)
    d["issues"] = keep
    d["on"] = tuple(k for k in SOURCE_KEYS if k not in off)
    d["textOff"] = "text" in off   # OFFLINE-WORDS: with page text off the CSVs read Matched, never the page-text words
    remap = lambda ids: [new[i] for i in ids if i in new]
    for p in d["pages"]:
        p["issues"] = remap(p["issues"])
        for k, s in p["sources"].items():
            s["issues"] = [] if k in off else remap(s["issues"])
            if "resolved" in s:   # The settled rows follow their new ids; none with their source off
                s["resolved"] = [] if k in off else remap(s["resolved"])
                settled_counts(s, keep)
            s.pop("extOnly", None)
            if "checkExt" in s:
                chk = s.pop("checkExt")
                if ext:
                    s["check"] = chk
        _settle(p, on=d["on"])
        if "a11y" in off and p.pop("a11yBoxed", None):    # P5b T-3: no box drawn, so the block says so again
            ar.unboxed(p.get("a11y"))
        for shot in p["shots"].values():
            for a in (shot.get("prod"), shot.get("mig")):
                if a:
                    for g in a.get("regions") or []:
                        g["issues"] = remap(g.get("issues", []))
                    for box, keys in (("textAreas", ("text",)), ("linkAreas", ("links", "linkcheck")),
                                      ("a11yAreas", ("a11y",)), ("layoutAreas", ("layout",))):
                        if box in a:
                            # a box of a source turned off goes with it; a box of a source left on keeps its place,
                            # its issues renumbered (a links box shared by both link sources goes only once both are off)
                            a[box] = ([] if all(k in off for k in keys) else
                                      [{**g, "issues": remap(g["issues"])} for g in a[box]
                                       if not g["issues"] or remap(g["issues"])])
    return d


def without_text(data):
    """TEXTFLAG: the copy with page text off and every other source on -- without(data, ("text")). Kept by name
    for the tests that still call it (tests/test_demo_links_reading.py, test_demo_per_source.py, the source pins)."""
    return without(data, ("text",))


def csvs_for_sources(data, on):
    """The text of pages.csv and issues.csv as File > Export hands them on with
    only the sources `on` turned on -- the twin of the page's csvForSources. Written from without(data, off), without
    the off sources' own columns (SOURCES field 5); pages.csv's Text cell reads TEXT_ABSENT where the lane ran and Text
    is off, its Links cell LINKS_ABSENT on every row with links off; issues.csv holds no row of an off source. The
    files on disk stay whole."""
    import io
    import tempfile
    off = tuple(k for k in SOURCE_KEYS if k not in on)
    cols = {c for s in SOURCES if s[0] in off for c in s[4]}
    with tempfile.TemporaryDirectory(prefix="csv-sources-") as tmp:
        # LINK-EXT-FLAG: EXT in `on` is "Ignore link extensions" off -- the extension-only issues listed
        write_csvs(without(data, off, ext=EXT in on), tmp)
        out = {}
        for name in ("pages.csv", "issues.csv"):
            with open(os.path.join(tmp, name), newline="") as fh:
                rows = list(csv.reader(fh))
            drop = {j for j, h in enumerate(rows[0]) if h in cols} if rows else set()
            buf = io.StringIO()
            w = csv.writer(buf)
            for r in rows:
                w.writerow([v for j, v in enumerate(r) if j not in drop])
            out[name] = buf.getvalue()
    return out


def csvs_without_text(data):
    """The CSVs File > Export hands on with Text differences off and
    every other source on -- a Custom set, or a file finalized with it off (tests/test_demo_export_sources.py holds the
    page's twin equal byte for byte): csvs_for_sources(data, ("links", "linkcheck", "a11y")). It is no longer Simple's:
    TEXT-IN-SIMPLE-2 ("add Text to Simple") put Text differences on at every Level, so Simple
    hands on the written files as Regular does."""
    return csvs_for_sources(data, ("links", "linkcheck", "a11y", "layout"))


def issue_count_words(data):
    """The CLI line's issue count. X2: the issues the page lists (Ignore link extensions and letter case at their
    defaults), never the extension-only or letter-case-only ones it hides, nor an issue on no page. Review 070c0527 m4
    named Simple's smaller count while Simple had Text differences off; TEXT-IN-SIMPLE-2 put
    them on at every Level, so every Level lists every source and the line names one number. ONE-LEVEL
    retired the Levels, so the line names the number alone. Verify links a Resolved or Superseded row is
    never open and never Not a problem, so it is no issue of the line."""
    shown = [x for x in data["issues"] if x["pages"] and not x.get("extOnly") and not x.get("caseOnly")
             and not link_seen.settled(x)]
    return f"{len(shown)} issues"


LINK_STORE_LABEL = "Link check fingerprint"
LINK_STORE_WORDS = ("The SHA-256 of the stored link check and the record of the link issues this page showed "
                    "(link-checks.json and link-issues-seen.json, joined by one 0 byte), as this page was built from "
                    "them. It shows the links as this page read them: Save locked copy… compares it with the stored "
                    "ones and says so in its dialog when they differ, and saves this page as it was read.")


def link_store_stamp(sha):
    """DATA.linkStore, the digest of the
    link store this page was built from and its words; About prints both, so a locked copy names the check it shows."""
    return {"sha256": sha, "label": LINK_STORE_LABEL, "words": LINK_STORE_WORDS}


def write(data, out_dir):
    seen = data.pop("_seen", None)
    os.makedirs(os.path.join(out_dir, "img"), exist_ok=True)
    for p, a in _counted("write", _arms(data)):
        src = a["img"] if os.path.isabs(a["img"]) else os.path.join(ROOT, a["img"])
        name = f"{a['session']}-{a['arm']}{'-painted' if a['img'] == a['painted'] else ''}.png"
        shutil.copyfile(src, os.path.join(out_dir, "img", name))
        if a.get("painted") and a["img"] == a["painted"]:
            # no unpainted screenshot on this computer: Applitools' areas are part of the picture, and the page says
            # Image Diff cannot turn them off
            a["paintedOnly"] = True
        if a.get("painted") and a["img"] != a["painted"]:
            # DIFF-PAINTED: the painted capture rides beside the clean one; Image Diff shows it
            pname = f"{a['session']}-{a['arm']}-painted.png"
            psrc = a["painted"] if os.path.isabs(a["painted"]) else os.path.join(ROOT, a["painted"])
            if os.path.exists(psrc):
                shutil.copyfile(psrc, os.path.join(out_dir, "img", pname))
                a["paintedImg"] = f"img/{pname}"
        a["img"] = f"img/{name}"
        a.pop("painted", None)
        # The fingerprint of the PNG this capture is made from, and a WebP copy for
        # Finalize's Compact file; the working page keeps showing the PNG
        _derive(a, os.path.join(out_dir, "img", name), out_dir, "sha256", "webp", lossless=False)
        if a.get("eyesdiff"):
            dname = f"{a['session']}-diff.png"
            shutil.copyfile(a["eyesdiff"], os.path.join(out_dir, "img", dname))
            _derive(a, os.path.join(out_dir, "img", dname), out_dir, "diffsha256", "diffwebp", lossless=True)
            a["eyesdiff"] = f"img/{dname}"
    stable_ids(data["issues"], data["pages"])
    triage_reach.annotate(data)   # triage panel §6: box ids, reach, counterparts
    link_seen.after_ids(data)     # Verify links §7-8: supersededBy, earlier, stillOpen read the final refs and bids
    for x in data["issues"]:
        x["type"] = issue_type(x)   # OVSORT: the page's Type column and Group by Type read these words
    # Report export: each unique flow capture copied once, with its WebP copy for the Report
    for sha, im in ((data.get("flow") or {}).get("images") or {}).items():
        name = f"flow-{sha[:16]}.png"
        dest = os.path.join(out_dir, "img", name)
        shutil.copyfile(im.pop("src", None) or _FLOW_SRC[sha], dest)
        im["img"] = f"img/{name}"
        _derive(im, dest, out_dir, "pngSha", "webp", lossless=False)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    data["run"]["generated"] = stamp
    if isinstance(data.get("linkCheck"), dict):
        # The links Verify asked after the run-wide check, and the check's time in
        # words (the page prints DATA.linkCheck.words)
        lc = data["linkCheck"]
        lc.pop("later", None)
        lc.pop("words", None)
        later = link_check_later(lc)
        if later:
            lc["later"] = later
        words = link_checked_words(lc)
        if words:
            lc["words"] = words
    checks_raw = data.pop("_linkChecksRaw", None)
    data.pop("linkStore", None)
    if seen is not None:      # every build writes the record of what its page shows; only a served one is promoted
        rec = link_seen.save(out_dir, link_seen.updated(seen, data, stamp))
        # The digest of the store this page was built from -- the check it read
        # and the record it wrote, which a served swap promotes byte for byte -- so Save locked copy can tell a tab
        # loaded before the store changed (it says so and still saves: SAVE-NEVER-REFUSED)
        # a build that never read the check (no link lane ran, or it asked no link) stamps no digest, so
        # Save locked copy never compares a check this page did not read
        if checks_raw is not None:
            with open(rec, "rb") as fh:
                data["linkStore"] = link_store_stamp(link_seen.digest(checks_raw, fh.read()))
    # the steps demo_serve.py may write notes to: the checkpoint of every capture shown
    targets = {(a["batch"], a["session"], a["index"]) for p in data["pages"]
               for shot in p["shots"].values() for a in (shot["prod"], shot["mig"])
               if a["arm"] == "checkpoint" and a["batch"] and a["session"]}
    # Report export: a custom flow's pairs, read again at export (fetch_run reads each at step index 0)
    targets |= {(p["batch"], p["session"], 0) for t in (data.get("flow") or {}).get("tests") or []
                for s in t["steps"] for p in s["pairs"] if p["batch"] and p["session"]}
    targets = sorted(targets)
    with open(os.path.join(out_dir, "notes-targets.json"), "w") as fh:
        json.dump([{"batch": b, "session": s, "index": i} for b, s, i in targets], fh)

    write_csvs(data, out_dir)
    # NOTES-SCOPE-ABSOLUTE: the page carries its two CSVs' text, so Export under Marked Issues can hand on
    # only the rows the list holds -- a file opened directly cannot read its neighbours. The written files stay whole
    csvs = {}
    for name in ("pages.csv", "issues.csv"):
        with open(os.path.join(out_dir, name), newline="") as fh:
            csvs[name] = fh.read()
    with open(TEMPLATE) as fh:
        html = fh.read()
    with open(os.path.join(out_dir, "index.html"), "w") as fh:
        # With a source of ours off, the page rewrites these from the per-source readings (csvForSources)
        # LINK-EXT-FLAG: and, only where the run holds an extension-only link issue, the two files as "Ignore link
        # extensions" turned off reads them (every source on) -- the base Export rewrites with that flag off
        ext = {"csvExt": csvs_for_sources(data, (*SOURCE_KEYS, EXT))} if has_ext(data) else {}
        fh.write(embed(html, {**data, "csv": csvs, **ext,
                              "build": _build_stamp((data.get("run") or {}).get("template") or template_sha(html))}))


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("bundle")
    ap.add_argument("--production", required=True, help="production host, e.g. www.example.com")
    ap.add_argument("--migrated", required=True, help="migrated host")
    ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--fetch-clean", action="store_true",
                    help="fetch unpainted screenshots from Eyes (read key in Settings or .env)")
    ap.add_argument("--offline", action="store_true",
                    help="with --fetch-clean: use only the screenshots already on this computer and ask Applitools "
                         "nothing (Apply link rules); how many were missing is written to clean-missing.json")
    ap.add_argument("--progress", action="store_true",
                    help="say each step and each screenshot on stderr as PROGRESS lines (File › Open's dialog reads them)")
    # Neither flag probes nothing and reads what is stored
    chk = ap.add_mutually_exclusive_group()
    chk.add_argument("--check-links", action="store_true",
                     help="check every link on both sites live when this run has never been checked (File › Open, fetch)")
    chk.add_argument("--check-links-again", action="store_true",
                     help="check every link on both sites live again, replacing the stored check (Check links again)")
    # the Performance view's inputs (the review sheet is an untracked file: no default path)
    ap.add_argument("--link-store", help="the directory holding this run's link-checks.json and link-issues-seen.json "
                    "(default images/links-<run id>)")
    ap.add_argument("--speed-file", help="the run's a11y-perf.json (default out/a11y/<run8>/a11y-perf.json)")
    ap.add_argument("--psi-file", help="the run's psi.json (default out/a11y/<run8>/psi.json)")
    ap.add_argument("--sheet-csv", help="the review sheet as CSV: its PSI scores, labelled as the sheet's")
    ap.add_argument("--sheet-xlsx", help="the same sheet as .xlsx: its PSI report links")
    ap.add_argument("--layout-threshold", type=layout_threshold_arg, default=None, metavar="N",
                    help=f"Layout drift threshold: a page block is a Layout issue when it moved or changed size by more "
                         f"than N whole pixels (at least {ld.MIN_THRESHOLD}); beats the one stored in Settings for this "
                         f"site pair, else {LAYOUT_THRESHOLD}")
    ap.add_argument("--layout-threshold-kept", type=layout_threshold_arg, default=None, metavar="N",
                    help=argparse.SUPPRESS)   # the page's own threshold, used when none is stored
    return ap


def main(argv=None):
    a = build_parser().parse_args(argv)
    global PROGRESS
    PROGRESS = a.progress
    progress("read")
    with open(a.bundle) as fh:
        bundle = json.load(fh)
    lt = layout_threshold_for(a.layout_threshold, a.layout_threshold_kept, ROOT, a.production, a.migrated)
    data = build(bundle, a.production, a.migrated, speed_file=a.speed_file, psi_file=a.psi_file,
                 sheet_csv=a.sheet_csv, sheet_xlsx=a.sheet_xlsx, wcag=(wc := stored_wcag(ROOT, a.production, a.migrated))[0],
                 layout_threshold=lt[0])
    stamp_wcag(data.get("a11y"), a.production, a.migrated, wc[1])   # An unusable WCAG store is said
    stamp_layout(data, lt[1])                                       # And so is an unusable stored threshold
    seen_dir = a.link_store or link_dir(data)
    seen = link_seen.load(seen_dir, (data.get("run") or {}).get("id")) if seen_dir else None   # unreadable: stops here
    if a.fetch_clean:
        mode = "again" if a.check_links_again else "once" if a.check_links else "never"
        missing = fetch_clean(data, clean_dir(), offline=a.offline,
                              link_checks=link_checks_for(data, mode, store=a.link_store),
                              link_rules=stored_link_rules(a.production, a.migrated), seen=seen)
    else:
        adopt_clean(data, clean_dir())
        data["_seen"] = seen
    write(data, a.out)
    if a.fetch_clean and a.offline:
        with open(os.path.join(a.out, "clean-missing.json"), "w") as fh:
            json.dump({"n": missing}, fh)
    n = len(data["pages"])
    d, v, t, l = diff_split(data["pages"])
    parts = diff_parts(data["pages"])
    a11y_only, layout_only = parts["accessibility only"], parts["layout only"]
    u = sum(1 for p in data['pages'] if p['state'] == 'unpassed')
    # unpassed pages are counted; the word holds a comma, so that line joins with "; "
    # TEXT-ONLY-SPLIT, LINKS-SPLIT: "N with differences — V visual, T text only, L links only", its commas
    # joined with "; " too
    sp = split_words(v, t, l, a11y_only, layout_only)
    count = issue_count_words(data)
    print((f"{n} pages: {d} with differences{f' — {sp}' if sp else ''}; {u} not passed, no areas; "
           f"{count}" if u else
           f"{n} pages; {d} with differences — {sp}; {count}" if sp else
           f"{n} pages, {d} with differences, {count}") + f" -> {os.path.join(a.out, 'index.html')}")


if __name__ == "__main__":
    main()
