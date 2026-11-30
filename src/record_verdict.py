"""Run-level verdict and the rules that keep the record from rounding an ambiguity.

Pure functions over the Get Results `result` dict, the row tally and row shots. No
ReportLab here; execution_report.py renders what these return.
"""
from execution_report import PASS, FAIL, UNRESOLVED, ABORTED, SKIPPED, NOT_REPORTED, \
    PASS_OR_SKIPPED, INDETERMINATE


def _int(v):
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def comparison_basis(result):
    """What Applitools compared, read from `results` directly.

    `steps_existing` is the number of screens that had a baseline to be compared
    against; `steps_added` the number saved as new baselines. `steps_existing == 0`
    is the fact that a run compared nothing — a zero that a truthiness filter drops,
    which is why this does not go through api_counts.
    """
    r = (result or {}).get("results") or {}
    return {"total": _int(r.get("total")), "passed": _int(r.get("passed")),
            "failed": _int(r.get("failed")), "unresolved": _int(r.get("unresolved")),
            "new": _int(r.get("steps_added")), "existing": _int(r.get("steps_existing")),
            "compared": _int(r.get("steps_existing"))}


COMPARISONS_SOURCE = "Derived: Eyes comparisons in the bundle (matching and diff captures)"


def screens_basis(model):
    """`comparison_basis` for the sentences and the fact strip, where a count the vendor
    did not return is never printed as a count.

    `results.steps_existing` is the reported number of screens compared, and wins when
    present. Where it is absent the number is Derived from the Eyes comparisons the bundle
    carries (`model["eyes_comparisons"]`: diff captures plus `matching_captures`), and
    where there are none either it is None -- Not reported, never 0. `new` and `total`
    are None when their own keys are absent. One run: steps_existing absent,
    nine comparisons in the bundle; the record printed "0 of 9".
    """
    model = model or {}
    result = model.get("result") or {}
    r = result.get("results") or {}
    b = dict(comparison_basis(result))
    comps = model.get("eyes_comparisons") or []
    if "steps_existing" in r:
        b["compared_source"] = "results.steps_existing"
    elif comps:
        b["compared"] = b["existing"] = len(comps)
        b["compared_source"] = COMPARISONS_SOURCE
    else:
        b["compared"] = b["existing"] = None
        b["compared_source"] = NOT_REPORTED
    if "steps_added" not in r:
        b["new"] = None
    if "total" not in r:
        b["total"] = None
    b["differing_reported"] = "failed" in r or "unresolved" in r
    return b


MATRIX_WORD = {"unresolved": "Differs", "accepted": "Accepted", "failed": "Rejected",
               "rejected": "Rejected", "passed": "Matched"}


def session_word(shot):
    """The coverage-matrix word for one Eyes comparison shot."""
    res = str(shot.get("resolution") or shot.get("eyes_status") or "").lower()
    return MATRIX_WORD.get(res, "Differs")


def session_verdicts(shots):
    """One coverage-matrix word per Eyes comparison the row carries."""
    return [session_word(sh) for sh in shots or [] if sh.get("capture") == "diff"]


def checkpoint_outcome(status, shots):
    """The Unresolved rule.

    Autonomous rolls a checkpoint whose comparison is undecided up to `failed`. Eyes,
    which performed the comparison, says `Unresolved`. The first-hand verdict is the
    more specific fact, so when every session is Unresolved the step reads Unresolved.
    One rejected session is a Fail. The roll-up is returned as a note so the row can
    print both — the record's CONFLICTING EVIDENCE discipline applied where the
    conflict is explicable rather than alarming.
    """
    verdicts = session_verdicts(shots)
    if not verdicts or status != FAIL:
        return status, None
    if "Rejected" in verdicts:
        return FAIL, None
    if all(v == "Differs" for v in verdicts):
        n = len(verdicts)
        return UNRESOLVED, (f"Reported (Eyes): {n} comparison{'s' if n != 1 else ''} "
                            f"await a human verdict. Autonomous roll-up: failed.")
    return status, None


ROLLUP_NOTE = ("Reported (Autonomous): failed. This step makes no comparison and the "
               "following checkpoint captured the page, so the failure recorded here is "
               "that checkpoint's roll-up, which awaits a human verdict.")


NOT_SERVED_FROM = 400


def page_not_served(row):
    """Did this step's own page fail to be served? `status_code` comes straight from the
    step-executions record and is the only first-hand evidence of retrieval the bundle
    carries. Absent or unparseable means UNKNOWN, never "served" and never "failed" —
    most bundles predate the field, and an inference either way would be a claim."""
    code = row.get("status_code")
    try:
        return int(code) >= NOT_SERVED_FROM
    except (TypeError, ValueError):
        return False


def attribute_rollups(rows):
    """An openpage step inherits its checkpoint's Unresolved reading.

    Autonomous reports the step that opened a page as `failed` when the checkpoint that
    follows it is undecided. The evidence chain says that is a roll-up, not a finding of
    its own: the openpage step performs no comparison — it carries no `diff` shot — and
    the very next step, the checkpoint, captured the page, which it could not have done
    had the page failed to load. So the only failure in the visit is the checkpoint's,
    and the checkpoint's comparison awaits a human verdict.

    Where that chain holds, the openpage step reads Unresolved and the roll-up is printed
    on the row as a note, so both facts remain visible — the record's CONFLICTING
    EVIDENCE discipline applied where the conflict is explicable. Everything else is left
    alone: a checkpoint that a human rejected leaves its openpage at Fail, and an
    openpage that carries a comparison of its own is reporting first-hand.

    THE PREMISE HAS ONE KNOWN FALSIFIER, and it is guarded here (2026-09-21u). A page that
    returns 404 is still CAPTURED — the checkpoint photographs the error page — so
    "it captured the page" is not evidence the page loaded. Where the step's own
    `status_code` says the page was never served, the reported failure is first-hand and
    the roll-up does not fire. Measured on one run: 6 of 6 such rows were being
    laundered, and the record then printed "Steps failed 0 of 24" over a source holding 12.

    This direction of rounding is the easy one to miss. Fail → Unresolved reads as LESS
    settled and so looks conservative; it is not. It promises the reader that a human can
    adjudicate a comparison against a page that was never there. `NOT_SERVED_FROM` is a
    floor, not a list: absence of the field leaves every older bundle's behaviour exactly
    as it was, because absence is not failure.

    Mutates `rows` in place and returns the same list.
    """
    rows = rows if rows is not None else []
    for i, r in enumerate(rows):
        if r.get("step_type") != "openpage" or r.get("status") != FAIL:
            continue
        if any(sh.get("capture") == "diff" for sh in r.get("shots") or []):
            continue
        if page_not_served(r):
            continue
        nxt = rows[i + 1] if i + 1 < len(rows) else None
        if not nxt or nxt.get("step_type") != "checkpoint" or nxt.get("status") != UNRESOLVED:
            continue
        r["status"] = UNRESOLVED
        r["detail"] = f"{r.get('detail') or ''} {ROLLUP_NOTE}".strip()
    return rows


IGNORED_NAVIGATE_NOTE = ("is not counted in this row's result, because every other step "
                         "in this flow ran")


def ignorable_navigate_skips(kids):
    """The ui steps of skipped navigate steps a reusable flow's roll-up may leave out.

    On one run: "if the other steps in the flow ran then the
    skip of the url step can be ignored." Its step 3, the first step inside "run Login",
    navigates to the URL step 1 had just opened, and Applitools recorded it `skipped`;
    the roll-up then read Skipped and the run verdict Incomplete, over two real
    Unresolved findings.

    Narrow on purpose: only a `skipped` step of type `openpage`, and only when every
    OTHER step inside the flow has a result of its own (passed, failed or unresolved).
    An aborted navigate, a skipped step of any other type, or a skipped navigate beside
    another step that did not run still holds the flow back. Reads `type` (bundle) or
    `step_type` (older fixtures)."""
    def kind(k):
        return str(k.get("type") or k.get("step_type") or "").strip().lower()

    def word(k):
        return str(k.get("status") or "").strip().lower()

    ran = {"passed", "pass", "failed", "fail", "unresolved"}
    nav = [k for k in kids if kind(k) == "openpage" and word(k) == "skipped"]
    if len(nav) != 1:
        return set()
    if not all(word(k) in ran for k in kids if k is not nav[0]):
        return set()
    return {nav[0].get("ui_step")}


INCOMPLETE_STATES = (ABORTED, SKIPPED, PASS_OR_SKIPPED, INDETERMINATE, NOT_REPORTED)

# The run verdict's precedence, least conclusive first, at the grain of one row:
# anything incomplete > Fail > Unresolved > Pass.
_ROW_PRECEDENCE = INCOMPLETE_STATES + (FAIL, UNRESOLVED, PASS)


def least_conclusive(statuses):
    """The least conclusive of several step results, by the same precedence the run
    verdict uses. A row that rolls up a reusable flow must never read as more settled
    than the least settled step inside it."""
    statuses = [s for s in statuses if s]
    if not statuses:
        return None
    return min(statuses, key=lambda s: _ROW_PRECEDENCE.index(s)
               if s in _ROW_PRECEDENCE else -1)


def unexplained_conflict(result, tally):
    """Does the API count a failure or an abort that no row accounts for?

    The record reads the run from the rows, which are first-hand: a row says what a step
    did. The `results` counters are the vendor's own arithmetic over the same run, so
    where they report something the rows do not, the evidence disagrees with itself and
    the record must say so rather than believe whichever half reads better.

    What accounts for what is not symmetric. A failure is accounted for by a row that
    reads `Fail` — or `Unresolved`, which is a failure the comparison could not settle:
    that is a site scan whose `results.failed = 18` is fully explained by 12 rows awaiting a
    human verdict. An abort is accounted for ONLY by a row in an incomplete state; a
    failed row explains a failure and explains no abort at all.

    `results.unresolved` accounts for nothing: it is a counter, not a row. An earlier
    version of this module relied on cascade position for this check and was shadowed
    exactly there — an unexplained failure riding alongside a non-zero `results.unresolved`
    returned on that branch and never reached the guard. Hence a named condition,
    evaluated above every branch it must not be shadowed by.
    """
    counts = (result or {}).get("results") or {}
    rows_incomplete = any(tally.get(k) for k in INCOMPLETE_STATES)
    rows_failing = bool(tally.get(FAIL) or tally.get(UNRESOLVED))
    if _int(counts.get("aborted")) and not rows_incomplete:
        return True
    if _int(counts.get("failed")) and not rows_failing:
        return True
    return False


def record_verdict(result, tally, not_served=0):
    """The record's own one-word reading of the run, printed beside the vendor's status.

    Precedence is least-conclusive-first — Incomplete > Failed > Unresolved > Baseline
    established > Passed — because a record must never read as more settled than it is.

    `Baseline established` is the reading the vendor has no word for: a run that compared
    nothing (`steps_existing == 0`, every screen saved as new) reports `passed` because
    every step executed, which is not the same fact as every page matching an approved
    appearance. The record says which one it is.

    Two guards exist because an omission must never fall toward the settled word. A run
    that reported no steps at all has not passed anything; and an `unexplained_conflict`
    — an API-counted failure or abort that no row accounts for — is Incomplete, whichever
    branch below would otherwise have claimed it. Both are tested here rather than left to
    cascade position, because position is what let the second one be shadowed once already.
    That site scan is not caught: its `results.failed` is EXPLAINED — its rows carry `UNRESOLVED`
    because Eyes, which performed the comparison, says the difference awaits a human.

    `not_served` is the third such guard (2026-09-21u): the count of steps whose own
    `status_code` says the page was never retrieved. It is passed rather than derived from
    `tally` on purpose — the ROWS keep Applitools' first-hand `Fail`, because the record
    prints the vendor's status and never instead of it, and this is the derived reading
    laid beside it.
    """
    b = comparison_basis(result)
    if sum(tally.values()) == 0:
        return "Incomplete"
    if any(tally.get(k) for k in INCOMPLETE_STATES) or unexplained_conflict(result, tally):
        return "Incomplete"
    # A page that was never served is a step that did not do what it set out to do, so the
    # run has not established what it claims to (u). Sits with the other
    # two omission guards rather than in cascade position, for the reason stated above:
    # position is what let one of them be shadowed once already. `not_served` defaults to
    # 0, so every bundle predating `status_code` keeps exactly the verdict it had.
    if not_served:
        return "Incomplete"
    if tally.get(FAIL):
        return "Failed"
    if tally.get(UNRESOLVED) or b["unresolved"]:
        return "Unresolved"
    if b["compared"] == 0 and b["new"] > 0:
        return "Baseline established"
    return "Passed"


def _n(n, one, many=None):
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _duration(ms):
    from execution_report import fmt_duration
    return fmt_duration(ms)


def _checkpoint_urls(model):
    """{(host, path, query)} of every checkpoint step's URL; empty where any is not
    URL-shaped. The query string is part of the URL: `/x?lang=en` and `/x?lang=fr` are two
    URLs of one path, and are counted so."""
    import re
    out = set()
    for m in (model or {}).get("methods") or []:
        for r in m.get("rows") or []:
            if str(r.get("step_type") or "").lower() != "checkpoint":
                continue
            hit = re.match(r"https?://([^/?#]+)([^?#]*)(\?[^#]*)?", str(r.get("text") or ""),
                           re.I)
            if not hit:
                return set()
            out.add((hit.group(1).lower(), hit.group(2) or "/", hit.group(3) or ""))
    return out


def _url_grains(urls):
    """(hosts, paths, ignored): the path count once each spelling difference that merges
    two URLs is ignored, and the names of the differences that did merge some. Each is
    named only where it changed the count, so the label never claims an alias it did not
    apply ("/x/" and "/x" were reported merged by "a trailing .html")."""
    import re
    hosts = {h for h, _, _ in urls if h}
    ignored = []
    keys = {(p, q) for _, p, q in urls}
    steps = (("the query string", lambda p, q: (p, "")),
             ("a trailing .html", lambda p, q: (re.sub(r"\.html?$", "", p, flags=re.I) or "/", q)),
             ("a trailing slash", lambda p, q: (p.rstrip("/") or "/", q)))
    for name, fold in steps:
        folded = {fold(p, q) for p, q in keys}
        if len(folded) < len(keys):
            ignored.append(name)
        keys = folded
    return hosts, {p for p, _ in keys}, ignored


def _pass_split(model, tally):
    """(passing steps that are not checkpoints, passing checkpoints), or None unless the
    rows add up to the tally's Pass count exactly."""
    rows = [r for m in (model or {}).get("methods") or [] for r in m.get("rows") or []]
    passing = [r for r in rows if r.get("status") == PASS]
    if not passing or len(passing) != tally.get(PASS):
        return None
    ck = sum(1 for r in passing if str(r.get("step_type") or "").lower() == "checkpoint")
    return (len(passing) - ck, ck) if ck and len(passing) - ck else None


def not_served_phrase(model, n_steps):
    """The one wording of "how many pages were not served", for every surface.

    Rows and executed steps are different units. A test whose rows cannot be matched to
    its executed steps (two or more reusable flows) counts its unserved pages in executed
    steps (`not_served_unattributed`), so that part is never divided by the row total:
    "10 of 5 steps" is impossible arithmetic in front of an auditor."""
    total = int((model or {}).get("not_served") or 0)
    loose = int((model or {}).get("not_served_unattributed") or 0)
    heads = []
    if total - loose:
        heads.append(f"{total - loose} of {n_steps} steps did not retrieve their page")
    if loose:
        heads.append(f"{loose} executed step{'s' if loose != 1 else ''} in a test whose rows "
                     "cannot be matched to its executed steps did not retrieve "
                     f"{'their' if loose != 1 else 'its'} page")
    return "; ".join(heads)


def conclusion_paragraphs(model, n_pages, n_envs):
    """Plain sentences, assembled from data, the same way for every run."""
    result, tally = model["result"], model["tally"]
    b = screens_basis(model)
    f = model.get("findings") or {}
    n_steps = sum(tally.values())
    executed = n_steps - sum(tally.get(k, 0) for k in (ABORTED, SKIPPED))
    app = result.get("application") or "the application"
    verdict = record_verdict(result, tally, (model or {}).get("not_served", 0))
    out = []

    # `n_pages` counts checkpoint VISITS. Where a run visits a URL more
    # than once (one run: 24 visits of 12 URLs, 6 paths on 2 hosts) "visited 24 pages"
    # reads as 24 different pages, so the sentence names both grains.
    urls = _checkpoint_urls(model)
    if urls and len(urls) < n_pages:
        # The two hosts of a migration can spell one page "/x.html" and "/x"; counted
        # raw that is two paths, so the aliased count is given beside it, labelled with
        # exactly the differences that were ignored to reach it.
        hosts, paths, ignored = _url_grains(urls)
        if ignored:
            where = (f" on {_n(len(hosts), 'host')}; {_n(len(paths), 'path')} once "
                     + " and ".join(ignored) + (" is" if len(ignored) == 1 else " are")
                     + " ignored")
        else:
            where = f": {_n(len(paths), 'path')} on {_n(len(hosts), 'host')}"
        s1 = (f"This run made {n_pages} page visits ({_n(len(urls), 'distinct URL')}{where}) "
              f"of {app} in ")
    else:
        s1 = f"This run visited {_n(n_pages, 'page')} of {app} in "
    s1 += (f"{_n(n_envs, 'browser environment')} and completed in "
           f"{_duration(result.get('duration'))}.")
    if n_steps == 0:
        s1 += " No steps were reported for this run."
    elif executed == n_steps and tally.get(PASS) == n_steps:
        s1 += f" All {n_steps} steps executed and passed."
    else:
        parts = [f"{v} {k.lower()}" for k, v in tally.items() if v]
        # "36 pass" read as 36 verified steps. It is 24 steps that make
        # no comparison and 12 checkpoints, and a checkpoint passes when its screen was
        # saved as a new baseline too. The split is printed only where it ties out.
        split = _pass_split(model, tally)
        if split and parts and parts[0].endswith(" pass"):
            other, ck = split
            parts[0] += (f" ({_n(other, 'step that is not a checkpoint', 'steps that are not checkpoints')}"
                         f" and {'compares' if other == 1 else 'compare'} nothing, "
                         f"and {_n(ck, 'checkpoint')})")
        s1 += f" Of {n_steps} steps: {', '.join(parts)}."
        # Printed only where the new baselines fit inside the passes.
        # With more new baselines than passes ("of the 1 screens ... passed, 3 were saved
        # as new") the totals do not describe one population, and the clause would be
        # refuted by its own numbers, so it is withheld rather than truncated.
        if (b["compared"] and b["new"] and tally.get(PASS)
                and isinstance(b["passed"], int) and b["passed"] >= b["new"]):
            matched = b["passed"] - b["new"]
            # Page 1 carries the fact strip again, so the clause is short.
            s1 += (" Of the "
                   f"{_n(b['passed'], 'screen')} Applitools reports passed, {b['new']} "
                   + ("was saved as a new baseline" if b["new"] == 1 else
                      "were saved as new baselines")
                   + " and compared nothing"
                   + (f", and {matched} matched a baseline" if matched else "") + ".")
    # An unexplained verdict is worse than no verdict. `not_served` can push a run to
    # Incomplete, so the reason is stated in the same breath -- without it page 1 reads
    # "Incomplete" beside "visited N pages" and the two sentences contradict each other.
    n_unserved = (model or {}).get("not_served", 0)
    if n_unserved:
        s1 += (f" {not_served_phrase(model, n_steps)}: the site "
               f"returned no page to compare. Nothing about the appearance of those pages "
               f"is established by this run.")
    out.append(s1)

    if b["compared"] is None:
        out.append("Applitools does not report how many screens were compared against a "
                   "baseline, and the bundle carries no comparison to count.")
    elif b["compared"] == 0 and (b["new"] or 0) > 0:
        out.append(f"No baseline existed for these pages, so Applitools performed no visual "
                   f"comparison: all {b['new']} captured screens were saved as new baselines and "
                   f"none was compared against a reference. A passing result here means every "
                   f"step executed without error, not that any page matched a previously "
                   f"approved appearance.")
    elif b["compared"]:
        differing = b["failed"] + b["unresolved"]
        s2 = f"{_n(b['compared'], 'screen')} compared against existing baselines"
        if b["compared_source"] == COMPARISONS_SOURCE:
            s2 += " (counted from the Eyes comparisons in the bundle; Applitools reports no count)"
        if b["new"]:
            s2 += f", and {b['new']} saved as new baselines"
        s2 += f"; {_n(differing, 'differs', 'differ')}" if differing else "; all matched"
        if differing and tally.get(UNRESOLVED) and not tally.get(FAIL):
            s2 += (" and it awaits a human verdict — it has not been accepted or rejected"
                   if differing == 1 else
                   f" and all {differing} await a human verdict — "
                   f"none has been accepted or rejected")
        s2 += "."
        out.append(s2)
        if f.get("promoted") is not None:
            total = len(f.get("promoted", [])) + len(f.get("demoted", []))
            if total:
                # A signature is counted in the direction it was
                # compared, so "distinct change" overclaimed on a run comparing both ways
                # round; and the promotion rule is not "more than one page".
                s3 = (f"{_n(total, 'change signature')} found, {len(f['promoted'])} of "
                      f"them listed under Findings.")
                # No deduplicated figure -- the pairing it rested on
                # merged changes the bundle shows are two. The direction rule is stated
                # where it applies, and the count stays the one the record can defend.
                if f.get("both_ways"):
                    s3 += (" This run compared some pages both ways round; A \u2192 B "
                           "and B \u2192 A are counted separately, once in each direction.")
                out.append(s3 + " See Findings.")
    else:
        out.append("Applitools reports no screens for this run.")

    vendor = str(result.get("status") or "").strip()
    out.append(f"Applitools status: {vendor.title() if vendor else NOT_REPORTED}. "
               f"Record verdict: {verdict}.")
    return out


def fact_strip(model, n_pages, n_envs):
    """(label, value, source) — every number with its denominator and where it came from.

    Screen counts and step counts are different populations and are never mixed: the
    screens rows all denominate in `results`, so `compared - differing` is the number
    that matched and agrees with the conclusion; the steps rows all denominate in the
    row tally. Two sources had to be corrected against the brief's text. Rows reading
    Unresolved are not purely `Eyes session status` — `attribute_rollups` promotes
    `openpage` rows that carry no Eyes comparison at all — and `FAIL` is the status of
    ANY failed step, so calling it a rejected comparison would claim a human saw it.
    """
    result, tally = model["result"], model["tally"]
    b = screens_basis(model)
    f = model.get("findings") or {}
    n_steps = sum(tally.values())
    executed = n_steps - sum(tally.get(k, 0) for k in (ABORTED, SKIPPED))
    of_total = f" of {b['total']}" if b["total"] is not None else ""
    if b["compared"] is None:
        compared = (NOT_REPORTED, "results.steps_existing absent; no Eyes comparison in the bundle")
        differing = (NOT_REPORTED, "no count of screens compared to denominate it")
    else:
        compared = (f"{b['compared']}{of_total}",
                    f"{b['compared_source']} / results.total" if of_total else b["compared_source"])
        if not b["differing_reported"]:
            differing = (NOT_REPORTED, "results.failed and results.unresolved absent")
        elif b["compared"] == 0:
            differing = ("—", "results.failed + results.unresolved, of " + b["compared_source"])
        else:
            differing = (f"{b['failed'] + b['unresolved']} of {b['compared']}",
                         "results.failed + results.unresolved, of " + b["compared_source"])
    return [
        # The number is checkpoint visits; a URL visited twice counts twice.
        ("Checkpoint visits", str(n_pages), "step-executions: checkpoint steps"),
        ("Environments", str(n_envs), "result.environments and Eyes comparison captures"),
        ("Steps executed", f"{executed} of {n_steps}", "step-executions"),
        ("Screens compared",) + compared,
        ("New baselines", NOT_REPORTED if b["new"] is None else str(b["new"]),
         "results.steps_added" if b["new"] is not None else "results.steps_added absent"),
        ("Screens differing",) + differing,
        ("Steps awaiting a human verdict", f"{tally.get(UNRESOLVED, 0)} of {n_steps}",
         "row status after the Unresolved rule (Eyes verdicts and their roll-ups)"),
        # The SOURCE cell named `step-executions` while the VALUE came from the row tally
        # after this record's own reclassification. On one run that printed "0 of 24"
        # while step-executions held twelve `failed` -- a number attributed to a source
        # that contradicted it. The cell now names what actually established the value.
        ("Steps failed", f"{tally.get(FAIL, 0)} of {n_steps}",
         "row status after the roll-up and Unresolved rules"),
        ("Steps whose page was not served",
         f"{(model.get('not_served') or 0) - (model.get('not_served_unattributed') or 0)} of {n_steps}"
         + (f" + {model['not_served_unattributed']} executed "
            f"step{'s' if model['not_served_unattributed'] != 1 else ''} not matched to a row"
            if model.get("not_served_unattributed") else ""),
         "step-executions: status_code at or above 400"),
        # "site-wide / page-specific" mislabelled 17 of the 18 promoted
        # (they are shared) and 1 of the 83 (a text change on two step numbers). The split
        # is where each is listed, which is what the numbers count.
        ("Findings listed / in Screen index",
         f"{len(f.get('promoted', []))} / {len(f.get('demoted', []))}", "Eyes diff regions"),
    ]
