"""The custom-flow working view's model.

Pure Python, no rendering. Every status, count, verdict and definition the flow page prints
is computed here from `er.collect` and the raw bundle, so the PDF and the page cannot drift.
"""
import re

import execution_report as er
import protocol_report as pr
import step_values
from record_verdict import record_verdict

_FLOW_RE = re.compile(r'^run\s+"[^"]*"\s*$')
_SPAN_RE = re.compile(r"^(\d+)\s*[–-]\s*(\d+)$")
_NOT_COUNTED_RE = re.compile(r"Navigate step (\S+) was skipped and is not counted")
PASS = er.PASS


def _span(row_id):
    m = _SPAN_RE.match(str(row_id))
    if m:
        return int(m.group(1)), int(m.group(2))
    return (int(row_id), int(row_id)) if str(row_id).isdigit() else (None, None)


def _size(sz):
    if isinstance(sz, dict) and sz.get("width") and sz.get("height"):
        return f'{sz["width"]}×{sz["height"]}'
    return None


def _regions(cap):
    """The differing regions Applitools reported, as plain rectangles; [] where none carries geometry
    or the environment did not differ."""
    if cap.get("eyes_status") == "Passed" or not isinstance(cap.get("regions"), list):
        return []
    out = []
    for r in cap["regions"]:
        try:
            out.append({k: int(r[k]) for k in ("left", "top", "width", "height")})
        except (KeyError, TypeError, ValueError):
            continue
    return out


# A crop is cut around regions that sit near each other; regions further apart than this many
# pixels (vertically) are separate findings with their own crop, and no more than CLUSTER_LIMIT are made.
CLUSTER_GAP = 120
CLUSTER_LIMIT = 4


def region_clusters(regions, gap=CLUSTER_GAP, limit=CLUSTER_LIMIT):
    """Group differing regions into at most `limit` clusters, top to bottom.

    Regions whose vertical extents are within `gap` pixels of the cluster so far join it; if more than
    `limit` clusters remain, the two closest neighbours merge until `limit` are left. Returns
    [{"left","top","width","height","count"}] -- each the bounding rectangle of its regions, so a crop
    around it never cuts a region."""
    boxes = sorted(((r["left"], r["top"], r["left"] + r["width"], r["top"] + r["height"]) for r in regions),
                   key=lambda b: (b[1], b[0]))
    groups = []                                   # [l, t, r, b, n]
    for l, t, r, b in boxes:
        if groups and t <= groups[-1][3] + gap:
            g = groups[-1]
            g[0], g[2], g[3], g[4] = min(g[0], l), max(g[2], r), max(g[3], b), g[4] + 1
        else:
            groups.append([l, t, r, b, 1])
    while len(groups) > max(1, limit):
        i = min(range(len(groups) - 1), key=lambda k: groups[k + 1][1] - groups[k][3])
        a, b2 = groups[i], groups.pop(i + 1)
        groups[i] = [min(a[0], b2[0]), a[1], max(a[2], b2[2]), max(a[3], b2[3]), a[4] + b2[4]]
    return [{"left": l, "top": t, "width": r - l, "height": b - t, "count": n} for l, t, r, b, n in groups]


def _env(cap, link):
    return {
        "label": cap.get("environment"),
        "status": cap.get("eyes_status") or er.NOT_REPORTED,
        "checkpoint_file": cap.get("file") or cap.get("path"),
        "baseline_file": cap.get("baseline_file") or cap.get("baseline_path") or None,
        "batch": cap.get("eyes_batch_id") or None,
        "session": cap.get("eyes_session_id") or None,
        "match_level": cap.get("match_level") or None,
        "link": link,
        "digest_verdict": cap.get("digest_verdict"),
        "capture_size": _size(cap.get("checkpoint_size")),
        "export_sha256": cap.get("export_sha256") or None,
        "baseline_export_sha256": cap.get("baseline_export_sha256") or None,
        "baseline_unavailable": cap.get("baseline_unavailable"),
        "regions": _regions(cap),
    }


def _envs(comparisons, row):
    lo, hi = _span(row["id"])
    if lo is None:
        return [_env(c, row.get("link")) for c in comparisons if str(c.get("ui_step")) == str(row["id"])]
    return [_env(c, row.get("link")) for c in comparisons
            if str(c.get("ui_step")).isdigit() and lo <= int(c["ui_step"]) <= hi]


def _inner_basis(st):
    """The basis of an inner step's status: Reported when it comes from Applitools' per-step execution record
    (the same record the rows' Reported names), else Not reported. Nothing else is claimed."""
    if not str(st.get("status") or "").strip():
        return er.NOT_REPORTED
    return "Reported" if str(st.get("source") or "").startswith("step-executions") else er.NOT_REPORTED


def _inner(bundle, row, test_id=None, values=None):
    lo, hi = _span(row["id"])
    if lo is None:
        return []
    uncounted = {str(n) for n in _NOT_COUNTED_RE.findall(str(row.get("detail") or ""))}
    out = []
    for st in bundle.get("step_statuses") or []:
        n = st.get("ui_step")
        if test_id is not None and st.get("test_id") != test_id:
            continue                                # another test's step, even at the same position
        if isinstance(n, int) and lo < n <= hi:     # lo is the flow's own step, not one of the steps inside it
            out.append({"ui_step": n,
                        "text": st.get("instruction_as_run") or st.get("instruction"),
                        "status": er.STATUS_WORDS.get(str(st.get("status") or "").strip().lower(), er.NOT_REPORTED),
                        "counted": str(n) not in uncounted,
                        "basis": _inner_basis(st),
                        "values": _inner_values((values or {}).get((test_id, n)))})
    return sorted(out, key=lambda i: i["ui_step"])


def _inner_values(entry):
    """An inner row already prints its as-run text, so its values carry no Ran as; nothing else left is None."""
    entry = step_values.without_stated(entry)       # the page prints the inner step's text: no echo
    if not entry:
        return None
    entry = dict(entry, ran_as=None)
    return entry if entry["lines"] or entry["blocks"] else None


def _flow_basis(basis, row, inner):
    """The PDF's roll-up phrase counts the flow step among its own inner steps; the page counts the rows it shows."""
    lo, hi = _span(row["id"])
    kept = [b for b in basis.split(" · ") if not b.startswith("rolls up")]
    if inner and lo is not None:
        words = {}
        for i in inner:
            if i["counted"]:
                w = _count_word(i["status"])
                words[w] = words.get(w, 0) + 1
        bits = [f"{n} {w}" for w, n in words.items()]
        nc = sum(1 for i in inner if not i["counted"])
        if nc:
            bits.append(f"{nc} not counted")
        first, last = inner[0]["ui_step"], inner[-1]["ui_step"]
        where = f"position {first}" if first == last else f"positions {first}–{last}"
        kept.insert(1, f"flow: {where} inside it: " + ", ".join(bits))
    return _positions(" · ".join(kept))


def _positions(text):
    """The page numbers by position everywhere; the PDF's shared sentences say 'step N'."""
    if text is None:
        return None
    return re.sub(r"\bsteps (?=\d)", "positions ", re.sub(r"\bstep (?=\d)", "position ", text))


_STEP_NAME_RE = re.compile(r"\bStep (\d+)\s*$")


def _position_note(row):
    """Said where the row's position number is not the number in the step's own name, else None."""
    m = _STEP_NAME_RE.search(str(row.get("text") or ""))
    rid = str(row["id"])
    if m and rid.isdigit() and m.group(1) != rid:
        return f'Position {rid}; "Step {m.group(1)}" is the number in this step\'s own name.'
    return None


def _count_word(status):
    return {er.PASS: "passed", er.FAIL: "failed"}.get(status, str(status).lower())


def is_flow_row(row):
    """A row is a reusable flow when its text is exactly `run "<name>"`. The PDF reads this same rule."""
    return bool(_FLOW_RE.search(str(row.get("text") or "")))


def _step(bundle, comparisons, row, test_id=None, values=None):
    flow = is_flow_row(row)
    envs = _envs(comparisons, row)
    if any(e["session"] for e in envs):
        kind = "applitools"
    elif row["status"] != PASS:
        kind = "local"
    else:
        kind = None
    inner = _inner(bundle, row, test_id, values) if flow else []
    basis = pr.basis_line(row)
    if flow:
        basis = _flow_basis(basis, row, inner)
    return {"id": str(row["id"]), "text": row.get("text"), "status": row["status"],
            "basis": basis, "note": _positions(pr.skip_note(row.get("detail"))),
            "position_note": _position_note(row),
            "flow": flow, "inner": inner,
            "envs": envs, "target_kind": kind,
            "values": step_values.without_stated((values or {}).get((test_id, _span(row["id"])[0])))}


def _folds(steps):
    folds, run = [], []

    def flush():
        if not run:
            return
        if len(run) == 1:
            folds.append({"kind": "step", "ids": [run[0]["id"]], "label": None})
        else:
            ids = [s["id"] for s in run]
            first, last = _span(ids[0])[0], _span(ids[-1])[1]
            where = f"{first}–{last}" if first is not None and last is not None else f"{ids[0]}–{ids[-1]}"
            folds.append({"kind": "fold", "ids": ids,
                          "label": f"{where} · {len(run)} steps · Pass"})
        run.clear()

    for s in steps:
        if s["status"] != PASS:
            flush()
            folds.append({"kind": "step", "ids": [s["id"]], "label": None})
        elif s["flow"]:
            flush()
            first, last = _span(s["id"])
            n = sum(1 for i in s["inner"] if not i["counted"])
            where = f"{first}–{last}" if first is not None else s["id"]
            tail = f" · {n} not counted" if n else ""
            folds.append({"kind": "fold", "ids": [s["id"]],
                          "label": f'{where} {s["text"]} · Pass{tail}'})
        else:
            run.append(s)
    flush()
    return folds


def _plural(n, one, many):
    return f"{n} {one if n == 1 else many}"


def counts_line(bundle, steps):
    """'25 steps: 22 passed, 2 unresolved, 1 not counted. 9 comparisons: 7 Passed, 2 Unresolved.'

    A step is a position in the run: a plain row is one; a flow row is its own step plus each step inside it."""
    own = {st.get("ui_step"): st for st in bundle.get("step_statuses") or []}
    words, total, uncounted = {}, 0, 0
    for s in steps:
        lo, _hi = _span(s["id"])
        hi_lo = _span(s["id"])
        pos = [(s["status"], True)] * (hi_lo[1] - hi_lo[0] + 1 if hi_lo[0] is not None else 1)
        if s["flow"]:
            st = own.get(lo)
            first = er.STATUS_WORDS.get(str((st or {}).get("status") or "").strip().lower(), er.NOT_REPORTED)
            pos = [(first, True)] + [(i["status"], i["counted"]) for i in s["inner"]]
        for status, counted in pos:
            total += 1
            if counted:
                w = _count_word(status)
                words[w] = words.get(w, 0) + 1
            else:
                uncounted += 1
    order = sorted(words, key=lambda w: (w != "passed", w))
    bits = [f"{words[w]} {w}" for w in order] + ([f"{uncounted} not counted"] if uncounted else [])
    envs = {}
    for s in steps:
        for e in s["envs"]:
            envs[e["status"]] = envs.get(e["status"], 0) + 1
    n = sum(envs.values())
    cmp_bits = [f"{envs[k]} {k}" for k in sorted(envs, key=lambda k: (k != "Passed", k))]
    return (f"{_plural(total, 'step', 'steps')}" + (f": {', '.join(bits)}. " if bits else ". ")
            + f"{_plural(n, 'comparison', 'comparisons')}" + (f": {', '.join(cmp_bits)}." if n else "."))


def headline(model_driver, verdict, steps):
    """The verdict line: the verdict, then each step that sets it once, by position, with the environments in which
    Applitools reports it so. Falls back to the PDF's driver for other verdicts, and to the bare verdict."""
    if verdict in ("Failed", "Unresolved"):
        want = er.FAIL if verdict == "Failed" else er.UNRESOLVED
        envword = "Failed" if verdict == "Failed" else "Unresolved"
        parts = []
        for s in steps:
            if s["status"] != want:
                continue
            title = f' ("{s["text"]}")' if s.get("position_note") else ""
            labels = list(dict.fromkeys(e["label"] for e in s["envs"] if e["status"] == envword and e["label"]))
            if len(labels) > 1 or any("," in x for x in labels[1:]):
                labels = [f'"{x}"' for x in labels]
            parts.append(f'position {s["id"]}{title}' + (f' in {" and ".join(labels)}' if labels else ""))
        if parts:
            if len(parts) > 3:
                parts = parts[:3] + [f"{len(parts) - 3} more positions"]
            return f"{verdict}: " + "; ".join(parts)
    return f"{verdict}: {_positions(model_driver)}" if model_driver else str(verdict)


#: Strings the page's script prints; Python owns them, the script only renders them.
TEXTS = {"notes_unread": "Notes could not be read from Applitools",
         "local_unread": "Notes kept with this record could not be read"}

#: This page's own definitions. They replace the PDF's text for the same term (the PDF names a page 1, a
#: Reconciliation line and a generator, none of which this page has) and add the terms only this page prints.
FLOW_DEFINITIONS = [
    ("Pass", "The step ran and passed. For a checkpoint, Applitools' pass covers a screen that matched its baseline "
             "and one saved as a new baseline, which compared nothing. Each Pass is printed with what established "
             "it; where that is not known it reads Not reported."),
    ("Baseline", "The reference image Applitools had stored for this checkpoint and compared it against. Where "
                 "Applitools reported differing regions, the outlines on the Baseline and on the Checkpoint were "
                 "drawn by the tool that fetched this run from Applitools, not by Applitools; no field in the run "
                 "says who, if anyone, approved the baseline."),
    ("Unresolved", "A visual checkpoint found a difference that awaits a human verdict: not a pass and not a "
                   "failure. As a run verdict: at least one comparison awaits a verdict, none is reported Failed and "
                   "nothing makes the run Incomplete. A run is Incomplete when no step reported, a step aborted, "
                   "was skipped (other than Not counted) or did not report, a page was not served, or a failure "
                   "belongs to no step. The verdict shown is the least conclusive one that applies: Incomplete, then "
                   "Failed, then Unresolved, then Baseline established, then Passed."),
    ("Skipped", "The step never ran, usually a conditional branch that was not taken. A flow row with a skipped "
                "step inside it says which. A skipped navigate step inside a flow whose other steps all ran is "
                "Not counted."),
    ("Eyes", "Applitools Eyes, the visual comparison engine that Applitools Autonomous runs underneath. Where a "
             "baseline is stored for a checkpoint, it compares the checkpoint's screen with it; where none is, the "
             "screen becomes the baseline (New) and nothing is compared."),
    ("Checkpoint", "A step that asks Eyes to compare the screen at that moment with its baseline. The image "
                   "captioned Checkpoint is the screen Eyes saved for that step in that environment."),
    ("Crop", "Part of the Baseline and of the Checkpoint image, cut out around regions Applitools reported as "
             "differing and cut at the same position on both so the two can be compared. The cut is made only "
             "from an image whose bytes matched their recorded digest and changes no pixel; the Full image is "
             "the whole capture."),
    ("Digest", "The SHA-256 fingerprint recorded for an image when the run was fetched, or for a crop when this copy "
               "was built. A matching digest shows the image's bytes are the ones that were recorded; it proves "
               "origin, not attribution: where the bytes came from, not who made or approved them."),
    ("Full image", "The whole Baseline and Checkpoint images, uncropped, behind the Full image control under "
                   "a crop. A printed copy leaves them out."),
    ("Environment", "One browser, device and window size in which Eyes ran a checkpoint, named as Applitools names "
                    "it. A step with a checkpoint has one comparison for each environment."),
    ("Comparison", "One checkpoint in one environment: Eyes compared its screen with the baseline or, where none "
                   "existed, saved the screen as the baseline (New) and compared nothing. Its status is the Eyes "
                   "session status."),
    ("New", "For one comparison: no baseline existed for this checkpoint in this environment, so Eyes saved the "
            "capture as the baseline and compared nothing."),
    ("Passed (comparison)", "For one comparison: Eyes matched this checkpoint's screen to its baseline in this "
                            "environment, at the match level shown. It says nothing about any other environment or step."),
    ("Unresolved (comparison)", "For one comparison: Eyes found a difference from the baseline in this environment "
                                "and no one has accepted or rejected it. It is neither a pass nor a failure."),
    ("Failed (comparison)", "For one comparison: Eyes found a difference from the baseline in this environment and "
                            "Applitools marked it failed."),
    ("Match level", "How strictly Eyes was set to compare a checkpoint with its baseline, as Applitools returned it "
                    "for that environment."),
    ("Dynamic", "A match level, named as Applitools returned it. This record does not restate what it tolerates."),
    ("Strict", "A match level, named as Applitools returned it. This record does not restate what it tolerates."),
    ("Capture", "The width and height, in pixels, of the checkpoint image Eyes saved. It need not equal the window "
                "size in the environment's name: a capture can be the whole length of the page."),
    ("Position", "The number at the left of a row: where the step falls in this run, counting every step in the run, "
                 "including those inside a flow. It need not match a number in the step's own name; where a row's "
                 "title ends in \"Step N\" and N is not the position, the row says so."),
    ("Flow", "A reusable group of steps, run as one step named run \"…\". Its row spans the flow's own step and the "
             "steps inside it; the steps inside it are listed under the row."),
    ("Not counted", "A navigate step that was skipped inside a flow whose other steps all ran. It is left out of the "
                    "flow's result and out of the passed count, and is still shown with its own status."),
    ("Open in Applitools", "A link that opens this step of the run in Applitools. Every environment of a step carries "
                           "the same link."),
]


COMPARISON_STATUS_FALLBACK = ("For one comparison: the status Eyes returned for this checkpoint in this "
                              "environment, printed as Applitools returned it. This record does not restate what it means.")


def comparison_term(word):
    return f"{word} (comparison)"


def definitions(extra_statuses=()):
    """(term, meaning): the PDF's list with this page's own text in place of the terms it rewrites, then the terms
    only this page prints."""
    own = dict(FLOW_DEFINITIONS)
    renamed = {"baseline": "Baseline"}                  # the page prints "Baseline"; the PDF's list says "baseline"
    out = [(renamed.get(t, t), own.pop(renamed.get(t, t), m)) for t, _k, m in pr.printed_definitions()]
    out += list(own.items())
    have = {t for t, _m in out}
    for w in extra_statuses:                          # a status word with no definition of its own
        if comparison_term(w) not in have and w not in ("New", er.NOT_REPORTED):
            out.append((comparison_term(w), COMPARISON_STATUS_FALLBACK))
    return out


def flow_model(bundle):
    model = er.collect(bundle)
    verdict = record_verdict(model["result"], model["tally"], model.get("not_served", 0))
    values = step_values.by_step(bundle)
    steps = [_step(bundle, model["eyes_comparisons"], r, m.get("test_id"), step_values.for_method(m, values))
             for m in model["methods"] for r in m["rows"]]
    rid = str(model["result"].get("id") or "")
    return {
        "run": rid[:8],
        "run_id": rid,
        "test": model["result"].get("name"),
        "verdict": verdict,
        "driver": pr.verdict_driver(model, verdict),
        "headline": headline(pr.verdict_driver(model, verdict), verdict, steps),
        "counts_line": counts_line(bundle, steps),
        "texts": TEXTS,
        "vendor_status": str(model["result"].get("status", "Not reported")).title(),
        "definitions": definitions(sorted({e["status"] for st in steps for e in st["envs"]})),
        "steps": steps,
        "folds": _folds(steps),
    }
