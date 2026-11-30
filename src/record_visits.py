"""Page visits, the coverage matrix, deviations and the detail policy. Pure functions."""
from execution_report import PASS, FAIL, UNRESOLVED, ABORTED, SKIPPED, \
    PASS_OR_SKIPPED, INDETERMINATE, NOT_REPORTED, MAX_DRAWN_PER_ROW

# Most conclusive-against first. Did-not-run words outrank Fail: an aborted or skipped
# step is not a failure. Fail and Unresolved outrank every vague state: a vague word must
# never hide a failure or an unresolved comparison. Every vague state outranks Pass: an
# unknown never reads as a pass. Do not collapse this to a single "Incomplete" word.
_SEVERITY = [ABORTED, SKIPPED, FAIL, UNRESOLVED, NOT_REPORTED, INDETERMINATE,
             PASS_OR_SKIPPED, PASS]


def _worst(statuses):
    for s in _SEVERITY:
        if s in statuses:
            return s
    return NOT_REPORTED


def _label(ids):
    return ids[0] if len(ids) == 1 else f"{ids[0]}-{ids[-1]}"


def _kind(row_or_shot):
    return str(row_or_shot.get("step_type") or "").strip().lower()


def _visit(rows):
    cps = [r for r in rows if _kind(r) == "checkpoint"]
    url = None
    if cps:
        t = str(cps[-1].get("text") or "").strip()
        url = t if t.startswith(("http://", "https://")) else None
    ids = [str(r["id"]) for r in rows]
    return {"steps": rows, "url": url, "ids": ids, "label": _label(ids),
            "status": _worst([r["status"] for r in rows]),
            "shots": [sh for r in rows for sh in (r.get("shots") or [])]}


def page_visits(methods):
    """Fold a scan's steps into page visits.

    A maximal run of consecutive openpage steps followed by one checkpoint is one visit
    and takes the checkpoint's URL. A trailing openpage, an orphan checkpoint or a step
    of any other type is a visit of its own. A URL is never inferred for a step that has
    none: the record states what Applitools reported, and an openpage step reports no
    instruction text.
    """
    out, pending = [], []
    for m in methods or []:
        for r in m.get("rows") or []:
            kind = _kind(r)
            if kind == "openpage":
                pending.append(r)
            elif kind == "checkpoint":
                out.append(_visit(pending + [r]))
                pending = []
            else:
                out.extend(_visit([p]) for p in pending)
                pending = []
                out.append(_visit([r]))
        out.extend(_visit([p]) for p in pending)
        pending = []
    return out


def _drawable(sh):
    return bool(sh.get("file")) and sh.get("render", True) and not sh.get("alert")


def _regions(sh):
    try:
        return int(sh.get("diff_regions") or 0)
    except (TypeError, ValueError):
        return 0


def visit_picture(visit):
    """The one picture a visit shows.

    A comparison (diff) outranks every context capture, and among comparisons the one
    with the most regions is the most informative. Without a comparison: the after, then
    the before, of any step that is not an openpage. The openpage before frame — the
    pre-navigation state, and on a scan the same image on every visit — is never drawn,
    but a non-checkpoint step's own capture (e.g. a user action) is real evidence.
    """
    shots = [sh for sh in visit["shots"] if _drawable(sh)]
    diffs = [sh for sh in shots if sh.get("capture") == "diff"]
    if diffs:
        return max(diffs, key=_regions)
    for cap in ("after", "before"):
        for sh in shots:
            if sh.get("capture") == cap and _kind(sh) != "openpage":
                return sh
    return None


_CELL_SEVERITY = ["Rejected", "Differs", "Accepted", "Matched"]


def _worst_cell_word(words):
    for w in _CELL_SEVERITY:
        if w in words:
            return w
    return words[0]


def _finding_sort_key(f):
    try:
        return (0, int(f[1:]), f)
    except (ValueError, TypeError, IndexError):
        return (1, len(f), f)


def _derived_word(b):
    """The one word a set of comparison counters leaves for every cell, or None.

    Derivation is only sound where the counters admit exactly one answer: every
    comparison passed, and every one of them was either against an existing baseline
    (Matched) or saved as new (New). Any mixture, failure or unresolved leaves more than
    one answer and must not be derived.
    """
    if b["total"] and b["passed"] == b["total"] and b["failed"] == 0 and b["unresolved"] == 0:
        if b["new"] == b["total"] and b["existing"] == 0:
            return "New"
        if b["existing"] == b["total"] and b["new"] == 0:
            return "Matched"
    return None


def _partial_derived_word(b, visits, envs):
    """G3-C1: the one word a test's counters leave for its passed, uncaptured cells, or None.

    `_derived_word` settles a test only when every comparison passed. A test that mixes
    passes with differing comparisons can still settle its passed cells: when every cell
    of the test either holds exactly one differing Eyes comparison in a table column
    (Differs or Rejected, which needs a baseline to compare against) or belongs to a
    checkpoint the step itself reports passed and holds no comparison, and the counters
    tie out — cells == total, passed cells == passed, differing cells == failed +
    unresolved — then the passed cells are exactly the test's passes. They are Matched
    when nothing was saved as new, and New when the passes equal the new baselines and
    the differing cells used every existing one. Any other shape leaves more than one
    answer and returns None.
    """
    if not envs or not b["total"]:
        return None
    passed_cells = differing_cells = 0
    for v in visits:
        diffs = [sh for sh in v["shots"] if sh.get("capture") == "diff"]
        if any(sh.get("environment") not in envs for sh in diffs):
            return None
        by_env = {}
        for sh in diffs:
            by_env.setdefault(sh["environment"], []).append(sh)
        if any(len(s) != 1 for s in by_env.values()):
            return None
        from record_verdict import session_word
        if any(session_word(s[0]) not in ("Differs", "Rejected") for s in by_env.values()):
            return None
        # "each against an existing baseline" is evidenced only
        # by the shot's own baseline arm. A differing shot with no arm, one the fetcher
        # could not retrieve, or one Eyes itself calls New settles nothing.
        for sh in diffs:
            if (not sh.get("baseline_path") or sh.get("baseline_unavailable")
                    or str(sh.get("eyes_status") or "").lower() == "new"
                    or str(sh.get("resolution") or "").lower() == "new"):
                return None
        uncovered = len(envs) - len(by_env)
        if uncovered and not (v["status"] == PASS
                              and any(_kind(r) == "checkpoint" for r in v["steps"])):
            return None
        passed_cells += uncovered
        differing_cells += len(by_env)
    if (passed_cells == 0 or passed_cells + differing_cells != b["total"]
            or passed_cells != b["passed"]
            or differing_cells != b["failed"] + b["unresolved"]):
        return None
    if b["new"] == 0 and b["existing"] == b["total"]:
        return "Matched"
    if b["new"] == b["passed"] and b["existing"] == differing_cells:
        return "New"
    return None


def _ordinal(n):
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _sum_bases(bases):
    # Materialised: the comprehension below walks `bases` once per key, so a generator
    # would be exhausted by the first key and every later key would sum to zero.
    bases = list(bases)
    keys = ("total", "passed", "failed", "unresolved", "new", "existing", "compared")
    return {k: sum(b[k] for b in bases) for k in keys}


def _matching_for(model, meth, visit):
    """The `matching_captures` (Eyes comparisons that matched their baseline) belonging to
    this visit: same test, one of the visit's step numbers. A capture with no test id is
    attributed only when the run has a single test -- step numbers restart in every test."""
    ids = {str(i) for i in visit["ids"]}
    single = len(model.get("methods") or []) == 1
    out = []
    for c in model.get("eyes_comparisons") or []:
        if c.get("capture") != "matching" or str(c.get("ui_step")) not in ids:
            continue
        tid = c.get("test_id")
        if (str(tid) == str(meth.get("test_id")) if tid and meth.get("test_id") else single):
            out.append(c)
    return out


def coverage_matrix(model, envs):
    """One row per page visit (or checkpoint step for a flow), one column per environment.

    A cell is Reported where an Eyes session exists for that (step, environment); where a
    visit carries more than one session for the same environment the most conclusive word
    wins (Rejected > Differs > Accepted > Matched), never whichever shot happened last.

    Otherwise the cell is Derived only when the run totals leave exactly one answer for
    every comparison AND the visit itself is a passing checkpoint: all passed with nothing
    existing means New; all passed with everything existing means Matched. A visit that was
    skipped or aborted reads Not run instead — the step never produced a comparison to derive
    from; so does a visit that never reached a checkpoint, but only when its own status is
    Pass — a no-checkpoint visit in any other word (e.g. a failed non-checkpoint step) must
    not read as the benign Not run, so it reads Not reported instead. Anything else with no
    Eyes session reads Not reported. A diff shot whose environment is not one of the table's
    columns is never silently folded into Derived: it is counted as unplaced and its visit's
    uncovered cells read Not reported.

    The basis is stated once under the table, never per cell.
    """
    from record_verdict import comparison_basis, session_word
    run_basis = comparison_basis(model["result"])
    # A row's Findings cell must list only findings whose diff shots belong to
    # THIS row's own visit — matching on the bare step id (`findings_by_step`) is wrong
    # whenever more than one method exists, because a site scan's step ids restart at 1 in
    # every test (the applitools-issues-not-per-test class of bug): one site scan's second test
    # (no Eyes session of its own at all) inherited the first test's F1...F24 purely by
    # sharing step numbers "1".."12" with it. `findings_by_shot` keys by the actual diff
    # shot object each finding touched, which is unique across the whole run.
    fbshot = (model.get("findings") or {}).get("findings_by_shot") or {}
    # SG: a visit is carried with the method it came from so its Derived basis is that
    # test's own counters. `page_visits` already resets between methods, so building it
    # per method and concatenating is identical to calling it once over all of them.
    visits = []
    for meth in model["methods"]:
        own = (page_visits([meth]) if model.get("shape") == "site-scan"
               else [_visit([r]) for r in meth.get("rows") or [] if _kind(r) == "checkpoint"])
        visits.extend((v, meth) for v in own)
    rows = []
    any_reported = any_derived = any_not_run = any_not_reported = False
    unplaced = {}
    derived_bases = {}
    derived_cells = {}
    unsettled_scopes = set()
    # SG: one basis per METHOD, not per visit. A test's counters describe the test once;
    # summing them again for each of its visits multiplied one run's 18 by its 6 visits.
    bases = {id(m): (comparison_basis(m) if m.get("results") else run_basis)
             for m in model["methods"]}
    # G3-C1: a test whose counters settle its passed cells even though some of its
    # comparisons differ. Per-test only: run totals mix tests and never settle a cell.
    partial = {}
    for m in model["methods"]:
        if m.get("results") and _derived_word(bases[id(m)]) is None:
            partial[id(m)] = _partial_derived_word(
                bases[id(m)], [v for v, mm in visits if mm is m], envs)
    any_partial = False
    for v, meth in visits:
        per_test = bool(meth.get("results"))
        b = bases[id(meth)]
        derived = _derived_word(b) or partial.get(id(meth))
        any_partial = any_partial or (partial.get(id(meth)) is not None)
        placed_words = {}
        has_unplaced = False
        for sh in v["shots"] + _matching_for(model, meth, v):
            if sh.get("capture") not in ("diff", "matching"):
                continue
            env_label = sh.get("environment")
            word = session_word(sh)
            if env_label and env_label in envs:
                placed_words.setdefault(env_label, []).append(word)
            else:
                key = env_label or "(environment not stated)"
                unplaced[key] = unplaced.get(key, 0) + 1
                has_unplaced = True
        by_env = {e: _worst_cell_word(ws) for e, ws in placed_words.items()}
        has_checkpoint = any(_kind(r) == "checkpoint" for r in v["steps"])
        visit_derived = (derived if not has_unplaced and has_checkpoint and v["status"] == PASS
                          else None)
        not_run = not has_unplaced and (v["status"] in (ABORTED, SKIPPED)
                                         or (not has_checkpoint and v["status"] == PASS))
        cells = {}
        for e in envs:
            if e in by_env:
                cells[e] = (by_env[e], "Reported")
                any_reported = True
            elif visit_derived:
                cells[e] = (visit_derived, "Derived")
                any_derived = True
                derived_bases[id(meth)] = (b, per_test)
                derived_cells[id(meth)] = derived_cells.get(id(meth), 0) + 1
            elif not_run:
                cells[e] = ("Not run", "Reported")
                any_not_run = True
            else:
                cells[e] = ("Not reported", "Not reported")
                any_not_reported = True
                unsettled_scopes.add("test" if per_test else "run")
        finds = sorted({f for sh in v["shots"] if sh.get("capture") == "diff"
                       for f in fbshot.get(id(sh), [])}, key=_finding_sort_key)
        rows.append({"label": v["label"], "url": v["url"], "cells": cells, "findings": finds})
    notes = []
    if any_reported:
        notes.append("Reported cells are the Eyes session status for that checkpoint in that "
                     "environment.")
    if any_derived:
        # SG: the note quotes the counters the derivation ACTUALLY used. Quoting the run
        # total beside cells derived from one test's totals ("18 of 36" over 18 derived
        # cells) asks the reader to reconcile a number the derivation never consulted.
        d = _sum_bases(b for b, _ in derived_bases.values())
        if not any(pt for _, pt in derived_bases.values()):
            scope = "run totals"
        elif len(derived_bases) == 1:
            scope = "totals of the test they fall in"
        else:
            scope = "totals of the tests they fall in"
        if any_partial:
            # One clause per test, in the order
            # its rows appear, with that test's own counters -- a pooled "12 of 18" names a
            # denominator printed nowhere else -- and the differing-comparison reasoning
            # only on a test that actually derived that way.
            n_tests = len(model["methods"])
            parts = []
            for i, m in enumerate(model["methods"], 1):
                if id(m) not in derived_bases:
                    continue
                tb = bases[id(m)]
                k = derived_cells[id(m)]
                word = _derived_word(tb) or partial.get(id(m))
                head = (f"the {_ordinal(i)} of {n_tests} tests, \u201c{m.get('id') or ''}"
                        f"\u201d: {tb['passed']} of {tb['total']} screens passed and "
                        f"{tb['new']} {'was' if tb['new'] == 1 else 'were'} saved as new")
                if partial.get(id(m)) is not None:
                    other = tb["total"] - tb["passed"]
                    others = ("its other screen is the differing comparison shown, made "
                              "against an existing baseline" if other == 1 else
                              f"its other {other} screens are the differing comparisons "
                              f"shown, each made against an existing baseline")
                    parts.append(
                        f"{head}; {others}, so its {k} Derived "
                        f"{'cell reads' if k == 1 else 'cells read'} {word}")
                else:
                    parts.append(f"{head}, which leaves one answer, {word}, for each of its "
                                 f"{k} Derived {'cell' if k == 1 else 'cells'}")
            notes.append("Cells marked Derived are checkpoints Applitools reports passed "
                         "with no comparison in this record; each follows from the totals "
                         "of its own test, in the order the tests' rows appear: "
                         + "; ".join(parts) + ".")
        else:
            notes.append(f"Derived cells follow from the {scope}: {d['passed']} of "
                         f"{d['total']} screens passed with {d['existing']} compared against "
                         f"an existing baseline and {d['new']} saved as new, which leaves one "
                         f"answer for every cell.")
    if any_not_run:
        notes.append("Not run cells are pages whose step was skipped or aborted, or whose visit "
                     "passed without a checkpoint; no comparison was made there.")
    if any_not_reported:
        # SG: name the counters that were actually consulted. "The run totals do not
        # settle them" was false of one run's 18 withheld cells: the run totals were never
        # the right scope, and the test's own totals settled them completely.
        scope = ("the run totals do not settle them" if unsettled_scopes == {"run"} else
                 "the totals of the test they fall in do not settle them either")
        notes.append("Not reported cells hold no Eyes comparison in this record for that "
                     f"checkpoint in that environment, and {scope}.")
    if unplaced:
        n = sum(unplaced.values())
        notes.append(f"{n} Eyes comparison{'s' if n != 1 else ''} "
                     f"{'falls' if n == 1 else 'fall'} in environments that are "
                     f"not columns of this table: {', '.join(unplaced)}.")
    if not notes:
        notes.append("No cell could be established from the data available.")
    return {"columns": list(envs), "rows": rows, "basis_note": " ".join(notes),
            "unplaced": unplaced}


def deviations(model, screen_selection, capabilities):
    """Everything an approver must see dispositioned, in one table.

    The Limitation rows are nearly always present, which keeps "no deviations were
    recorded" — a claim an auditor will test — from ever printing on a record whose
    inputs had known gaps.
    """
    from record_verdict import comparison_basis
    t, out = model["tally"], []

    def add(item, source, disposition, kind):
        out.append({"item": item, "source": source, "disposition": disposition, "kind": kind})

    for i in model.get("issues") or []:
        code = i.get("code") or ""
        message = i.get("message") or ""
        params = i.get("params")
        params = params if isinstance(params, dict) else {}
        url = params.get("url") or ""
        core = (f"{code}: {message}".strip(": ") if (code or message)
               else "Execution issue reported without a message")
        # SF: the URL goes first, the vendor's code and message once after it — a run
        # with several failing URLs used to repeat ~40 words of identical boilerplate per
        # row with the one thing that differs between them, the URL, last and wrapping
        # mid-token; an auditor scanning the column now sees the difference immediately.
        label = f"{url} — {core}" if url else core
        add(label, "Get Results issues[]", "Open — Vendor-reported execution issue", "open")

    n = t.get(UNRESOLVED, 0)
    if n:
        add(f"{n} comparison{'s' if n != 1 else ''} Unresolved, awaiting a human verdict",
            "Eyes session status",
            "Open — requires verdict before acceptability can be declared", "open")
    n = t.get(FAIL, 0)
    if n:
        # The Eyes session status as returned, not a reviewer's act.
        add(f"{n} comparison{'s' if n != 1 else ''} reported Failed or "
            f"step{'s' if n != 1 else ''} failed",
            # "defect" is a word the ER does not define, and no field
            # names who failed it or why.
            "Eyes session status / step-executions",
            "Open — Fail; no reviewer or reason recorded", "open")
    n = sum(t.get(k, 0) for k in (ABORTED, SKIPPED, PASS_OR_SKIPPED, INDETERMINATE, NOT_REPORTED))
    if n:
        add(f"{n} step{'s' if n != 1 else ''} did not execute or did not report an outcome",
            "step-executions / run totals", "Open — not a verification", "open")

    # RETRACTED 2026-09-18 (the product owner), third and final removal 2026-09-21u. Two rows stood
    # here: a bare `baseline_size != checkpoint_size` mismatch row, and a "no capture
    # extent" row that existed only to qualify its denominator.
    #
    # The predicate is ANTI-correlated with the defect it is named after -- it fired on
    # 12 of 12 comparisons on BOTH healthy bundles, so the record told a clean run to
    # "resolve capture settings before judging the regions below the fold". A caveat is a
    # claim, and this one was never established.
    #
    # The 2026-09-16 retraction reached the spec and `compare_report.py`; the 2026-09-18
    # one reached `execution_report.py` and was recorded as discharged IN FULL. Neither
    # reached this file, because both were verified by reading the spec rather than by
    # grepping the codebase for the predicate -- and three tests in `test_deviations.py`
    # asserted the row's PRESENCE, so the suite stayed green BECAUSE the withdrawn claim
    # shipped. Those tests now assert its absence.
    #
    # The sizes themselves are observations and stay: `execution_report` prints them per
    # screen. Show the three sizes, let the reader compare them, derive nothing.

    from record_verdict import screens_basis
    b = screens_basis(model)
    if b["compared"] is None:
        add("Applitools does not report how many screens were compared, and the bundle "
            "carries no comparison to count",
            "results.steps_existing absent; no Eyes comparison in the bundle",
            "Informational — this record cannot establish whether anything was compared",
            "informational")
    elif b["compared"] == 0:
        if (b["new"] or 0) > 0:
            noun = ("screen saved as a new baseline" if b["new"] == 1
                    else "screens saved as new baselines")
            add(f"No baseline existed: {b['new']} {noun} and nothing was compared",
                "results.steps_existing = 0", "Informational — this run cannot evidence a match",
                "informational")
        else:
            add("No comparison was made: the run reports no screens compared and none saved "
                "as new",
                "results.steps_existing / steps_added",
                "Informational — this run cannot evidence a match", "informational")

    # `rendered` is what --screens marked selectable; `drawn`
    # is what the build actually put ink on, which for a site scan (no step table) can be
    # zero even when `rendered` is not. Fall back to `rendered` only for a caller that
    # never set `drawn` (pre-B2 unit models).
    drawn = screen_selection.get("drawn", screen_selection.get("rendered", 0)) if screen_selection else 0
    if screen_selection and screen_selection.get("total", 0) > drawn:
        k = screen_selection["total"] - drawn
        key = screen_selection.get("key") or screen_selection.get("label")
        add(f"{k} screen{'s' if k != 1 else ''} listed in the Screen index but not embedded "
            f"(--screens {key})",
            "generator",
            f"Informational — digests recorded in the Screen index; at most {MAX_DRAWN_PER_ROW} "
            "screens per step are embedded in any build",
            "informational")

    if not capabilities.get("timestamps"):
        add("Per-step timestamps are not carried in this run bundle",
            "run bundle (step_statuses)",
            "Limitation — run-level start time and duration only; recoverable from "
            "step-executions", "limitation")
    if not capabilities.get("initiator"):
        add("The person or job that initiated the run is not carried in this run bundle",
            "run bundle",
            "Limitation — attribute via the scheduler or CI record; recoverable from "
            "plan-executions", "limitation")
    add("Per-step statuses, browser versions and screens come from an endpoint Applitools does "
        "not document", "step-executions", "Limitation — see Provenance", "limitation")
    return out
