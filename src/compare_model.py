"""Page / Comparison / Occurrence / Defect, and the comparability gate that decides which
of them a run is allowed to assert.

Spec: the design notes

Pure data. No rendering, no I/O, no network — the point of the split is that the gate can be
probed by construction rather than read, which is what CLAUDE.md requires of verdict logic.

The rule the whole module exists to enforce: **no defect is emitted from a comparison that
did not compare.** A page that was not served has no visual differences. Its rectangles are
still reported, as capture metadata, because suppressing them would hide evidence — but they
are never counted as defects, which is the lie the record exists to prevent.
"""
import hashlib
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import execution_report as er

#: §4.4 — "ids are stable across re-runs of the same pair list, so two runs can be diffed".
#:
#: Every id here used to encode RANK (`sorted(...)` then `enumerate`, or a running
#: counter), and rank is a property of the set, not of the thing in it: fixing one of five
#: defects between runs moved `D0004` off a `FontFamily` finding and onto the
#: `Unclassified` one, and dropping a single screenshot re-pointed 44 of 44 surviving
#: occurrence ids. Both measured on one run. An id that encodes rank CANNOT be stable,
#: because rank changes when the set does — which is exactly what a re-run does.
#:
#: So an id is derived from what the thing IS: a page from its path, a comparison from its
#: path and breakpoint, a defect from the `defect_key` §3.2 already settled as what decides
#: that two rows are the same defect, an occurrence from that key at that comparison. The
#: ROW ORDER still carries the ranking the id used to, so nothing is lost to the reader.
#:
#: 10 hex digits, letter-prefixed: §4.4 requires an id Excel cannot coerce, and a bare hex
#: hash reads as scientific notation (`1.2E+45`). Uniqueness is asserted at build.
ID_DIGITS = 10


def _id(prefix, *parts):
    """A content-derived, run-independent id. Same thing, same name, every run."""
    # `\x00` cannot occur in a path, a breakpoint or a defect key, so no two different
    # part tuples can join to the same string — a separator that can appear in the parts
    # would make ("a|b", "c") and ("a", "b|c") the same id.
    joined = "\x00".join("" if p is None else str(p) for p in parts)
    return f"{prefix}-{hashlib.sha256(joined.encode('utf-8')).hexdigest()[:ID_DIGITS]}"

# --- The states of §3.1 ----------------------------------------------------------------

MATCHED = "Matched"
DIFFERS_UNRESOLVED = "Differs — awaiting verdict"
DIFFERS_REJECTED = "Differs — rejected"
BASELINE_ESTABLISHED = "Not compared — baseline established"
REDIRECTED = "Redirected — final URL differs"
NOT_RUN = "Not run"
#: The page x breakpoint has no observation on the migrated host whose Eyes capture
#: compares the migrated host against production — the only captures there are inverted
#: (Eyes checkpoint on production) or compare one host with itself. Such a capture is not
#: the migration comparison, so nothing was compared and none of its rectangles is a defect.
NOT_PAIRED = "Not compared — pairing not proven"
#: A checkpoint step whose status `step_passed` does not
#: read as a pass, and which carries no capture. The fetcher records a capture only where
#: Eyes found differences, so a passed step with none is the normal shape of Matched; a
#: failed or unresolved step with none is evidence of nothing that was compared or of what
#: differed. Never Matched; gated like every not-compared state; rung Incomplete.
NO_CAPTURE = "Not compared — step did not pass, no capture"

#: The §2 / CSV wording for a side the operator's mapping declared no host for.
NO_HOST_SUPPLIED = "No host supplied for this side"

#: The basis of every Matched cell, stating only what the bundle holds.
#: `fetch_run.eyes_diffs` records a capture only for a session that has a baseline and does
#: not match it; a matching session, one with no baseline and one whose fetch failed are
#: counted on stderr and NOT persisted. So "no capture" has several causes the bundle
#: cannot tell apart, and the basis says so rather than naming one.
MATCHED_BASIS = ("checkpoint step passed; no new baseline reported; no differing capture "
                 "recovered at this breakpoint; the bundle does not record why")

#: Where a row's `vendor_status` came from. The same word arrives from
#: two places in two spellings -- the Eyes session's own status ("Passed") on a capture,
#: and Autonomous' status for the checkpoint step ("passed") where there is no capture.
SOURCE_EYES_SESSION = "Eyes session status"
SOURCE_STEP = "checkpoint step status"

#: States in which the record may emit a visual defect. Every other state emits none.
COMPARED = (DIFFERS_UNRESOLVED, DIFFERS_REJECTED)

#: The fallback name for the side under test, used when nobody has declared an estate.
#:
#: `current`, not `checkpoint`: the vendor already uses `checkpoint` for a step type, and
#: it applies to steps on BOTH arms (6 each in one run). A record that reused the word
#: to mean "the non-baseline side" would redefine a term that appears with a different
#: meaning in the data it quotes.
CURRENT = "current"
BASELINE = "baseline"

#: Provenance of the production/migrated labels.
#:
#: `Evidenced` is deliberately not issuable yet. No Applitools payload names an estate
#: role: every field of all 42 Eyes session records across the three bundles that are not baseline-only was
#: enumerated and none does. The operator supplies the mapping, so the record says
#: `Supplied` and never vouches for it as observed.
EVIDENCED = "Evidenced"
SUPPLIED = "Supplied"
NOT_REPORTED = "Not reported"


def not_retrieved(code, arm):
    return f"Not retrieved — HTTP {code} ({arm})"


def no_response(arm):
    return f"Not retrieved — no response ({arm})"


# --- Defect classes of §3.3 -------------------------------------------------------------

AVAILABILITY = "Availability"
MISSING_PAGE = "Missing page"
FORMATTING = "Formatting & style"
STRUCTURE = "Structure"
CONTENT = "Content"
UNCLASSIFIED = "Unclassified"
OTHER = "Other"

_FORMATTING_CATEGORIES = {"FontSize", "FontFamily", "FontColor"}
_CONTENT_CATEGORIES = {"ContentTextShort", "ContentTextLong"}


def _is_formatting(category):
    return category in _FORMATTING_CATEGORIES or str(category).startswith("Layout")


def defect_class(category, region_categories=()):
    """Which class a described difference belongs to.

    The category set is open (§1.2): an unrecognised category routes to `Other` and is
    printed verbatim. It is never dropped and never forced into a class it does not
    belong to.

    `HeadingRole` is `Structure` only where a visual change co-occurs in the same region —
    a heading level that changed with nothing visible alongside it is not evidence the
    reader can act on, so it is not promoted.
    """
    if category == "HeadingRole":
        return STRUCTURE if any(_is_formatting(c) for c in region_categories) else OTHER
    if _is_formatting(category):
        return FORMATTING
    if category in _CONTENT_CATEGORIES:
        return CONTENT
    return OTHER


# --- Normalisation and keying (§3.2) -----------------------------------------------------

def normalise(value):
    """Regularise whitespace and quoting; colours to hex.

    `execution_report._value` is deliberately NOT reused here even though it is the
    repo's normaliser. It truncates a font stack to its first family, which §3.2 forbids
    for the defect key, and it applies `_short` display truncation — a key that silently
    shortens is a key that silently merges two defects. `_colour` alone is shared, so the
    same colour still reads as the same words wherever it came from.
    """
    return er._colour(" ".join(str(value if value is not None else "").split()))


def first_family(value):
    """The first family of a font stack — the font the page actually asked for.

    This is the `root_cause_key` half of §3.2: it lets the register report "4 defects,
    1 root cause" without the key itself destroying the distinction between two fallback
    stacks that are two CSS rules and two fixes.
    """
    v = normalise(value)
    v = v.split(",", 1)[0] if "," in v else v
    return v.strip().strip('"\'')


def _empty_long_text(category, before, after):
    """`ContentTextLong` with both sides empty is the API declining to return the text.

    Under §3.2's keys all of them collapse to a single defect spanning every comparison,
    giving it 100% coverage so it sorts first — announcing "text changed, from unknown to
    unknown". The reader does nothing differently after reading it, so it is a coverage
    limitation with a count, never a register row.
    """
    return category == "ContentTextLong" and not before and not after


# --- Records -----------------------------------------------------------------------------

@dataclass
class Comparison:
    comparison_id: str
    page_id: str
    page_path: str
    breakpoint: str
    viewport_size: dict
    url_baseline: str = None
    url_current: str = None
    arm_labelling: str = NOT_REPORTED
    url_production: str = None
    url_migrated: str = None
    http_status_baseline: int = None
    http_status_current: int = None
    state: str = None
    vendor_status: str = None
    #: SOURCE_EYES_SESSION or SOURCE_STEP; None where there is no status.
    vendor_status_source: str = None
    evidence_basis: str = None
    diff_regions_total: int = 0
    diff_regions_classified: int = 0
    diff_regions_unclassified: int = 0
    baseline_size: dict = None
    checkpoint_size: dict = None
    regions: list = field(default_factory=list)
    long_text_unreturned: int = 0
    defect_count: int = 0
    device: str = None
    browser: str = None
    browser_version: str = None
    os: str = None
    evidence_url: str = None
    evidence_image: str = None
    evidence_sha256: str = None
    compared_at: str = None
    #: With arms, the production observation's own state. A production page that was
    #: not served is reported, and moves the run verdict, whatever this row's state reads.
    baseline_state: str = None
    #: With arms, the reported capture itself names Eyes' checkpoint on
    #: the migrated host and its baseline on production. Where it does not, the row's
    #: baseline and current URLs come from the operator's declared arms alone.
    pairing_evidenced: bool = False
    #: With arms, the least conclusive `Not retrieved` state of ANY
    #: production observation of this page x breakpoint, whichever one same-side selection
    #: made the baseline. A production page not served is never silenced by a sibling.
    baseline_not_retrieved: str = None
    #: The states this cell contributes to the verdict and page 1 -- its own
    #: reading (the least conclusive of its observations, which is `state`) and every
    #: `Not retrieved` state any of its observations carries, either side, arms or not.
    row_states: list = field(default_factory=list)
    #: Every capture of this page x breakpoint whose Eyes session
    #: status is Passed although it carries differing regions -- what the API returned,
    #: never the fetcher's "accepted" inference. Each is {"regions": N, "saved_by": the
    #: session's savedBy or None}. Not a verdict: the state never reads it.
    eyes_passed: list = field(default_factory=list)
    #: Every OTHER capture of this page x breakpoint -- a duplicate, a capture
    #: not compared (reversed, inverted, baseline arm, set aside) -- everything in the group
    #: holding a capture that is not the one this comparison reports, least conclusive first.
    #: Each is {host, test_id, ui_step, eyes_status}: the Eyes session status as Applitools
    #: returned it. A step observation without a capture is not a capture and is not listed.
    other_captures: list = field(default_factory=list)


@dataclass
class Occurrence:
    occurrence_id: str
    comparison_id: str
    page_path: str
    breakpoint: str
    defect_class: str
    category: str
    before: str
    after: str
    defect_key: tuple
    root_cause_key: tuple
    #: The FIRST rectangle carrying this change, and how many carry it. An occurrence is
    #: not a rectangle: `_visual` folds every rectangle with the same
    #: (category, before, after) into one. Exporting a single rectangle as `region_left`
    #: would print one of several coordinates as if it were the location of the finding,
    #: so the geometry is named as an example and travels with its count.
    example_region: dict = None
    region_count: int = 0
    #: How many described differences the EXAMPLE rectangle carries. One rectangle is
    #: evidence for several defects, so this is the specificity of the geometry, not a
    #: property of this defect: a rectangle carrying seven descriptions crops to a picture
    #: that corroborates all seven equally and this one in particular not at all. The
    #: renderer ranks figures on it (`compare_report.figure_source`).
    example_region_descriptions: int = 0


@dataclass
class Defect:
    defect_id: str
    defect_key: tuple
    root_cause_key: tuple
    defect_class: str
    category: str
    baseline_value: str
    checkpoint_value: str
    occurrence_ids: list
    pages_affected: int
    pages_in_scope: int
    coverage_pct: float


@dataclass
class Model:
    comparisons: list
    occurrences: list
    defects: list
    pages: list
    #: Checkpoint steps the model could not give a page identity — no resolved
    #: `page_url`, no URL-shaped `instruction`, no Eyes tag. They are NOT comparisons and
    #: never become defects, but they are counted, because a run whose steps mostly could
    #: not be placed and a run that found nothing produce the same empty register and mean
    #: opposite things. §3.1's gate suppresses; this says how much it suppressed.
    unplaced: int = 0
    #: Observations that were another capture of the same page and breakpoint, not the
    #: one its row reports (the least conclusive) nor its baseline arm. Their
    #: rectangles leave the record, and the count says how many did.
    duplicate_captures: int = 0
    #: The declared arms, through `host_of`; None when nobody declared any.
    arms: dict = None
    #: Every capture of the compared pages, accounted for. `captures` = `reported`
    #: (the capture a comparison reports) + `duplicates` + the sum of `not_compared`, which
    #: counts each capture that is not a comparison of the page by why it is not.
    #:
    #: Despite the key's name, `captures` here counts OBSERVATIONS -- a checkpoint
    #: step at a breakpoint, with or without a capture. `no_capture` holds the same four
    #: buckets for the observations that carry no capture, so a reader-facing count of
    #: captures is `captures - no_capture["total"]`. Print through
    #: `compare_report.capture_split`, never from the top-level keys.
    capture_accounting: dict = None
    #: Eyes session status (as returned; None where the bundle holds none) ->
    #: the number of captures of the pages in scope carrying it, reported or not.
    capture_statuses: dict = field(default_factory=dict)
    #: Page path -> [(host, URL verbatim, "checkpoint"/"baseline", capture shape)]
    #: for every URL a capture of that page names. The record prints a URL only from here
    #: or from a step; it never builds one.
    observed_urls: dict = field(default_factory=dict)


# --- Reading the bundle --------------------------------------------------------------------

def _viewport(v):
    """`viewport` is a dict on `screenshots[]` but a "WxH" string on
    `run.result.environments[]`. Both arrive here; a parse that assumes one shape produces
    a confident false negative, which is how a real signal was "refuted" once already."""
    if isinstance(v, dict):
        w, h = v.get("width"), v.get("height")
    elif isinstance(v, str) and "x" in v.lower():
        w, h = v.lower().split("x", 1)
    else:
        return None
    try:
        return {"width": int(w), "height": int(h)}
    except (TypeError, ValueError):
        return None


def _rect(region):
    """The four numbers of one diff rectangle, or None if the region carries no geometry."""
    try:
        return {k: int(region[k]) for k in ("left", "top", "width", "height")}
    except (KeyError, TypeError, ValueError):
        return None


def resolved(url):
    """Is this URL a usable page IDENTITY, or only a description of one?

    `step_snapshot.page_url` comes back from a `custom_flow_test` as an UNEXPANDED
    template — `https://www.example.com/{locale}/index.html`, byte-identical for three
    different locales (measured live 2026-09-17). Believing it would key three pages as
    one, which is the same class of error as putting a measurement in a defect key: the
    record would report one page where the run visited three.
    """
    return "://" in url and "{" not in url and "}" not in url


def breakpoint_of(viewport):
    v = _viewport(viewport)
    return f"{v['width']}×{v['height']}" if v else "Not reported"


def _issue_status(result):
    """Resolved URL -> raw HTTP status, from `run.result.issues[]`.

    `issues[]` is a RUN-level list. Indexing it by step number marks passing tests failed
    in a multi-test run, so it is keyed here by the fully RESOLVED url it carries, which
    names the arm directly and needs no step arithmetic.
    """
    out = {}
    for issue in result.get("issues") or []:
        params = issue.get("params") or {}
        url, code = params.get("url"), params.get("statusCode")
        if url and code is not None:
            try:
                out[url] = int(code)
            except (TypeError, ValueError):
                pass
    return out


def _status_of(step, url, from_issues):
    """The raw HTTP status for one step, and what established it.

    The per-step `status_code` the fetcher records is primary: it is correctly attributed
    to its test and its arm. The run-level issues list is the fallback for bundles fetched
    before the fetcher recorded it — which is every bundle in hand.
    """
    if step.get("status_code") is not None:
        try:
            return int(step["status_code"]), "step-executions status_code"
        except (TypeError, ValueError):
            pass
    if url in from_issues:
        return from_issues[url], "run issues statusCode"
    return None, None


def _observations(bundle):
    """One record per (arm, page, breakpoint) that the run actually attempted."""
    result = (bundle.get("run") or {}).get("result") or {}
    from_issues = _issue_status(result)

    steps = {}
    for s in bundle.get("step_statuses") or []:
        steps[(s.get("test_id"), s.get("ui_step"))] = s

    diffs = {}
    #: (test_id, ui_step) -> the arm URLs Eyes resolved for that step.
    #:
    #: `expectedAppOutput[0].tag` is the baseline's URL and `actualAppOutput[0].tag` the
    #: checkpoint's — verified 18/18 on one run and 12/12 on another. This is the
    #: only place a `custom_flow_test`'s real page identity appears: the step itself
    #: carries `"Locale - Step 2"`, and its `page_url` an unexpanded template.
    #: Every environment of a step carries the same pair, so the first is taken and a
    #: later disagreement would mean two pages under one step, which is not a thing the
    #: run can produce.
    tags = {}
    for sh in bundle.get("screenshots") or []:
        if sh.get("capture") == "diff":
            diffs[(sh.get("test_id"), sh.get("ui_step"),
                   breakpoint_of(sh.get("viewport")))] = sh
            tags.setdefault((sh.get("test_id"), sh.get("ui_step")),
                            (sh.get("checkpoint_url"), sh.get("baseline_url")))

    # `browser_versions` is a top-level bundle map {browser name: version}; the
    # environments list carries the name but not the version.
    versions = bundle.get("browser_versions") or {}
    test_urls = {t.get("id"): t.get("testResultsUrl") for t in result.get("tests") or []}
    compared_at = result.get("started_at")

    envs = []
    for e in result.get("environments") or []:
        envs.append((breakpoint_of(e.get("viewport")), e))
    if not envs:
        envs = [(bp, {}) for bp in sorted({k[2] for k in diffs})] or [("Not reported", {})]

    # `steps_added` / `steps_existing` count (step x environment) SLOTS, and they are
    # reported per TEST as well as per run. The per-test copy is the finer grain and is
    # preferred: on a multi-test run, one test that established every baseline and another
    # that compared every step share a run header in which neither is visible.
    #
    # Neither grain names WHICH steps were added, so these counters are carried onto every
    # observation rather than resolved here. Deciding a step's state from them is
    # `state_of`'s job, and what it is allowed to conclude from them is the whole of C1.
    run_counts = result.get("results") or {}
    test_counts = {t.get("id"): (t.get("results") or {}) for t in result.get("tests") or []}

    out, unplaced = [], 0
    for (test_id, ui_step), step in steps.items():
        if step.get("type") != "checkpoint":
            continue
        # In order of how directly each names the page the run REQUESTED:
        #   1. `page_url` — the resolved requested URL the fetcher records;
        #   2. `instruction` — URL-shaped only on a `url_list_test`; a `custom_flow_test`
        #      reads "Locale - Step 2" there;
        #   3. the Eyes checkpoint tag — what Eyes CAPTURED, one inference further from
        #      the step, and the only identity a custom-flow step has at all.
        # A candidate that is not `resolved` is skipped rather than believed, so an
        # unexpanded `{locale}` template never becomes a page.
        checkpoint_tag, baseline_tag = tags.get((test_id, ui_step), (None, None))
        url = next((u for u in (step.get("page_url"), step.get("instruction"),
                                checkpoint_tag) if u and resolved(u)), "")
        if not url:
            # Dropped, but COUNTED. A run that could not place a third of its steps must
            # not read as a run that found nothing -- silence here is what turned
            # one run's 12 aborted steps into three header-only CSVs.
            unplaced += 1
            continue
        status, basis = _status_of(step, url, from_issues)
        counts = test_counts.get(test_id) or run_counts
        for bp, env in envs:
            diff = diffs.get((test_id, ui_step, bp))
            out.append({
                "test_id": test_id, "ui_step": ui_step, "url": url,
                "host": urlsplit(url).netloc, "path": urlsplit(url).path,
                "breakpoint": bp, "viewport": _viewport(env.get("viewport"))
                                              or _viewport((diff or {}).get("viewport")),
                "http_status": status, "status_basis": basis,
                "final_url": step.get("final_url"),
                "error": step.get("error"),
                "step_status": step.get("status"),
                "steps_added": counts.get("steps_added") or 0,
                "steps_existing": counts.get("steps_existing") or 0,
                "steps_total": counts.get("total") or 0,
                "diff": diff,
                "device": env.get("device"), "browser": env.get("browser"),
                "os": env.get("os"),
                "browser_version": versions.get(env.get("browser")),
                # The per-step deep link the UI itself displays; `step_link` returns None
                # rather than a half-formed URL, which is what a record meant to be
                # audited needs.
                "evidence_url": er.step_link(test_urls.get(test_id),
                                             step.get("step_exec_id")),
                "evidence_image": (diff or {}).get("path"),
                "evidence_sha256": (diff or {}).get("export_sha256"),
                "compared_at": compared_at,
                # The baseline arm as Eyes resolved it. A one-armed run (no sibling step
                # holds the other side) still compared against something, and withholding
                # a known value is not the honest reading of "printed only when known".
                "eyes_baseline_url": baseline_tag if resolved(baseline_tag or "") else None,
            })
    return out, unplaced


# --- The comparability gate (§3.1) ----------------------------------------------------------

def state_of(obs, arm):
    """The state of one comparison, decided before any region is read.

    **Corroborating signals may move a comparison only toward a less conclusive state,
    never out of one.** In particular a checkpoint that is not viewport-sized is not
    evidence that the page was served — the absence of a corroborator is not a pass. Read
    two-directionally, a soft-404 served on a long error page clears the gate and ships its
    garbage rectangles as the defect register, which is precisely the inversion this record
    exists to prevent. Nothing below consults the capture extent.
    """
    if obs["step_status"] in ("aborted", "skipped"):
        return NOT_RUN, "step status"

    status = obs["http_status"]
    if status is not None and status >= 400:
        return not_retrieved(status, arm), obs["status_basis"]
    if status is None and obs["error"]:
        return no_response(arm), "step error, no status"

    final = obs.get("final_url")
    if final and final != obs["url"]:
        return REDIRECTED, "final_url differs from requested"

    if obs["diff"] is None:
        # A step Applitools did not report as passed, with nothing captured, is not
        # a comparison that found no difference. Checked before the counters below, so
        # it is never read as a match or a new baseline either.
        if not step_passed(obs["step_status"]):
            return NO_CAPTURE, (f"checkpoint step {_status_word(obs['step_status'])}; no "
                                "capture of it at this breakpoint")
        # Nothing came back for this step. Two different things produce that silence: a
        # comparison that found no differing rectangles, and a baseline the run ADDED, which
        # was never compared against anything. The run says how many slots it added; it does
        # not say which. So the counter may only ever withhold a pass, never manufacture one
        # -- a step that MIGHT be new is reported as one, because `Not compared` overstates
        # nothing while `Matched` asserts a comparison the record cannot show happened.
        #
        # This is the whole of C1. The gate used to read `steps_added > 0 and existing == 0`,
        # a flag over the WHOLE RUN, so a mixed run (one run: 6 added, 12 existing) read
        # False and printed a green `Matched` on six cells whose steps carry no Eyes session
        # and no diff capture at all.
        added = obs.get("steps_added") or 0
        if not added:
            return MATCHED, MATCHED_BASIS
        if not (obs.get("steps_existing") or 0):
            return BASELINE_ESTABLISHED, "run added every step; nothing to compare against"
        total = obs.get("steps_total") or 0
        return BASELINE_ESTABLISHED, (
            f"run added {added} of {total} step results and does not say which" if total
            else f"run added {added} step results and does not say which")

    return capture_reading(obs["diff"])


def _status_word(value):
    """A vendor status as this record compares it: stripped and lower-cased."""
    return str(value or "").strip().lower() or "status not reported"


def step_passed(status):
    """Only "passed" is a pass. A status this
    record does not recognise, or none at all, is not one -- the less settled reading."""
    return _status_word(status) == "passed"


def capture_reading(diff):
    """THE classification of a diff capture's Eyes status -- (state, basis).

    `state_of` takes its state and basis from here and `_differs` asks this same function
    whether the state is a difference, so the two cannot drift: there is no second list of
    statuses that "differ" and no second flag that "passes". R135: a capture record Eyes
    passed still carries differing rectangles, so it reads awaiting a verdict here, and
    therefore it also stops a passed sibling reading Matched -- the record never reads
    more settled than its own reading of a capture."""
    vendor = str(diff.get("eyes_status") or "").strip().lower()
    if vendor == "unresolved":
        return DIFFERS_UNRESOLVED, "Eyes session Unresolved"
    if vendor in ("failed", "rejected"):
        # M-4: the status Applitools returned, as it returned it. No field names a reviewer.
        return DIFFERS_REJECTED, f"Eyes session {str(diff.get('eyes_status')).strip()}"
    return DIFFERS_UNRESOLVED, f"Eyes session {vendor or 'status not reported'}"


#: Least conclusive FIRST, in the order of the record's own verdict
#: ladder (`compare_report.LADDER`). `Not run` and `Redirected` rise to Incomplete there,
#: above Not retrieved, so they rank first here too; a test asserts the two orders agree.
#: Both `Not retrieved` forms share one rank; they carry the code and arm, so they are
#: matched by prefix.
_NOT_RETRIEVED = "Not retrieved"
_CONCLUSIVENESS = (NOT_PAIRED, NO_CAPTURE, NOT_RUN, REDIRECTED, _NOT_RETRIEVED,
                   DIFFERS_REJECTED, DIFFERS_UNRESOLVED,
                   BASELINE_ESTABLISHED, MATCHED)


def conclusiveness(state):
    """The rank of a `state_of` result: 0 is least conclusive. An unknown state ranks 0,
    so a state added later and not placed here falls toward the less settled reading."""
    if str(state).startswith(_NOT_RETRIEVED):
        state = _NOT_RETRIEVED
    return _CONCLUSIVENESS.index(state) + 1 if state in _CONCLUSIVENESS else 0


def _least_conclusive(candidates, side):
    """The least conclusive of `candidates`; ties by (test_id, ui_step).

    A step that did not pass and left no capture is not a capture, so it is never
    chosen over an observation that is one -- it would silence that capture's
    differences. It is not dropped: `build` adds its reading to the cell, so the
    cell still reads it."""
    def key(o):
        step = o.get("ui_step")
        return (conclusiveness(state_of(o, side)[0]), str(o.get("test_id") or ""),
                step if isinstance(step, (int, float)) else -1)
    pool = [o for o in candidates if state_of(o, side)[0] != NO_CAPTURE] or candidates
    return min(pool, key=key) if pool else None


_DEFAULT_PORTS = {"http": {"80"}, "https": {"443"}, "": {"80", "443"}}


def host_of(value):
    """The ONE host every comparison of hosts goes through — a capture's Eyes URLs,
    a step's URL and the declared arms keys alike. Lower-cased, a trailing dot stripped,
    and a DEFAULT port stripped (:80 on http, :443 on https, either with no scheme); any
    other port is part of the host. Two spellings of one host compared as raw text is how
    a Failed comparison was dropped as "not oriented" and a passed sibling read Matched."""
    raw = str(value or "").strip()
    scheme = ""
    if "//" in raw:
        try:
            parts = urlsplit(raw)
        except ValueError:
            # a malformed URL (`https://[::1`) is a host this record cannot read. It
            # never aborts the build; it compares as its own lower-cased text, which no
            # declared host matches, so it fails toward not paired.
            return raw.lower()
        scheme, netloc = (parts.scheme or "").lower(), parts.netloc
    else:
        netloc = raw.split("/", 1)[0]
    netloc = netloc.rsplit("@", 1)[-1]
    host, port = netloc, ""
    if netloc.startswith("[") and "]" in netloc:
        # A bracketed IPv6 literal carries its port AFTER the bracket.
        end = netloc.index("]") + 1
        host, rest = netloc[:end], netloc[end:]
        port = rest[1:] if rest.startswith(":") else ""
    elif netloc.count(":") == 1:
        host, port = netloc.split(":")
    host = host.rstrip(".")
    host = host.lower() if host.startswith("[") else _ascii_host(host)
    if port and port not in _DEFAULT_PORTS.get(scheme, set()):
        return f"{host}:{port}"
    return host


def _ascii_host(host):
    """Each label in its ASCII (punycode) form, lower-cased. An operator types
    `bücher.example` where Eyes records `xn--bcher-kva.example`; compared as text, the two
    are different hosts and a Failed capture drops as 'not oriented'. A label IDNA cannot
    encode (empty, over 63 characters) is kept, lower-cased, as it was."""
    out = []
    for label in host.split("."):
        try:
            out.append(label.encode("idna").decode("ascii").lower())
        except UnicodeError:
            out.append(label.lower())
    return ".".join(out)


def _role(arms, host):
    """The role `arms` (already normalised by `build`) gives a host, or None."""
    return (arms or {}).get(host_of(host))


def _capture_hosts(o):
    """(Eyes checkpoint host, Eyes baseline host) of an observation's diff capture, both
    through `host_of`, or None where the capture names neither — a bundle fetched before
    the fetcher recorded the Eyes tags (the sample runs, now kept outside git in AER_FIXTURES/samples). A capture naming
    only one gives "" for the other, which no declared host matches."""
    d = o.get("diff") or {}
    ck, bl = d.get("checkpoint_url"), d.get("baseline_url")
    if not ck and not bl:
        return None
    return (host_of(ck) if ck else ""), (host_of(bl) if bl else "")


def _reads_capture(o, side):
    """Whether this observation's state is decided by its capture. A step that did not
    run, a page not served and a redirect are decided before any capture is read, so the
    capture's orientation cannot move them."""
    return o.get("diff") is not None and state_of(o, side)[0] in COMPARED


def _oriented(o, arms):
    """The capture counts only when Eyes compared the migrated host (checkpoint)
    against production (baseline). A capture naming no host is judged by the step's host
    alone, as before C1."""
    hosts = _capture_hosts(o)
    if hosts is None:
        return True
    ck, bl = hosts
    return arms.get(ck) == "migrated" and arms.get(bl) == "production"


def _pairs_declared_hosts(o, arms):
    """The capture compares a host declared migrated with one declared production,
    in EITHER orientation."""
    hosts = _capture_hosts(o)
    return bool(hosts) and {arms.get(hosts[0]), arms.get(hosts[1])} == {"migrated",
                                                                         "production"}


def _differs(o):
    """This observation carries a capture whose Eyes status differs — whatever its
    hosts, however it is tagged, whatever its own step's state. R132: "differs" is
    `capture_reading`'s, the classification `state_of` reads a capture through. R135:
    every capture record `state_of` reads as Differs counts -- an Eyes "Passed" among
    them -- so a capture never reads as more settled here than it does on its own row."""
    d = o.get("diff")
    return d is not None and capture_reading(d)[0] in COMPARED


def _suspect(o, orientation):
    """No arms: a capture comparing one host with itself, or the reverse of the run's
    dominant (checkpoint host, baseline host) pair, is not taken where another exists."""
    if not _reads_capture(o, CURRENT):
        return False
    hosts = _capture_hosts(o)
    if hosts is None:
        return False
    ck, bl = hosts
    return ck == bl or (orientation is not None and (bl, ck) == orientation)


def _dominant_orientation(observations):
    """The (checkpoint host, baseline host) pair most of the run's cross-host captures
    carry, or None where there is none or two pairs tie. It chooses between captures of
    one page; it never labels a side."""
    counts = {}
    for o in observations:
        hosts = _capture_hosts(o)
        if hosts and hosts[0] and hosts[1] and hosts[0] != hosts[1]:
            counts[hosts] = counts.get(hosts, 0) + 1
    if not counts:
        return None
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
        return None
    return ranked[0][0]


# --- Assembly ----------------------------------------------------------------------------------

# A trailing file extension on a URL path -- `.html`, `.aspx`, `.php`. Bounded to 1-5
# characters so a path segment carrying a dot for another reason (`/v1.2/spec`) is not
# mistaken for one.
_PATH_EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,5}$")


def _extension_aliases(paths):
    """Map `/a/b.html` to `/a/b` where BOTH were observed in the same run.

    A migration off a `.html`-serving stack onto an extensionless one serves one page at
    two paths, and Autonomous expresses it as a single URL row parameterised over two base
    URLs and a `fileextension` variable. Keying the page on the raw path splits the two
    arms of one comparison into two pages: the record then counts one page as two and
    prints the baseline arm's own regression check as a second page that Matched, which
    reads as "half the migration is clean".

    The rule is deliberately narrow, and the narrowness is the point. It merges two paths
    only when they differ by nothing but a trailing extension AND both were actually
    observed in this run -- so it never invents a page that was not visited. Paths that
    differ by more than that are left alone, which is what keeps a locale run's
    `/us/en/index.html` and `/br/pt/index.html` three distinct pages rather than one.
    """
    observed = set(paths)
    bare = {p for p in observed if not _PATH_EXTENSION.search(p)}
    return {p: _PATH_EXTENSION.sub("", p) for p in observed
            if _PATH_EXTENSION.search(p) and _PATH_EXTENSION.sub("", p) in bare}


def _other_capture_order(o):
    """Least conclusive first -- by `capture_reading`'s rank, then a Passed session
    after every other status of that rank (it is the most settled word Applitools has),
    then by status, test and step."""
    status = _status_word(o["diff"].get("eyes_status"))
    step = o.get("ui_step")
    return (conclusiveness(capture_reading(o["diff"])[0]), status == "passed", status,
            str(o.get("test_id") or ""), step if isinstance(step, (int, float)) else -1,
            o["host"])


def other_capture_groups(c):
    """[(Eyes session status or None, [capture, ...])] of a comparison's other
    captures, least conclusive first, in `build`'s own order. The one grouping the PDF,
    the HTML and the CSV all print."""
    groups = {}
    for o in getattr(c, "other_captures", None) or []:
        groups.setdefault(o.get("eyes_status"), []).append(o)
    return list(groups.items())


def _pair(group, arms, orientation=None):
    """Decide which arm of a page x breakpoint is the checkpoint and which the baseline.

    baseline and checkpoint are the primitives. `url_production` / `url_migrated`
    encode a per-run fact as a column name, and §1.1's hazard means that mapping is not
    guaranteed for any future run — whichever arm reaches a fresh baseline key first owns
    the baseline. So the labels are populated only from a supplied, evidenced labelling,
    and the state names the observed role otherwise.

    C1. A run can hold several executions of one test, so a group can hold
    several observations on one host. The comparison is the LEAST CONCLUSIVE qualifying
    one, never the last or the first. With arms, a qualifying observation is on the
    migrated host and, where its state comes from its capture, that capture has Eyes'
    checkpoint on the migrated host and its baseline on production. A group with no
    qualifying observation but an inverted or self-comparison capture is not paired; the
    fifth return value says so (the basis), and is None otherwise.
    """
    labels = {o["host"]: _role(arms, o["host"]) for o in group}
    supplied = bool(arms) and any(labels.values())

    checkpoint = baseline = unpaired = None
    #: The captures R123 set aside the row for -- counted under their own reason.
    set_aside = []
    if supplied:
        migrated = [o for o in group if labels.get(o["host"]) == "migrated"]
        production = [o for o in group if labels.get(o["host"]) == "production"]
        qualifying = [o for o in migrated
                      if not _reads_capture(o, "migrated") or _oriented(o, arms)]
        baseline = _least_conclusive(production, "production")
        if qualifying:
            checkpoint = _least_conclusive(qualifying, "migrated")
            # R123. A capture that returned no difference is not a pass
            # while ANY other capture of this page x breakpoint differs -- whatever its
            # hosts, its tagging or its step's state: the record would read more settled
            # than that capture. R117's own reach (a capture pairing the two declared
            # hosts, read as differing) is kept, so nothing reads more settled than it did.
            if state_of(checkpoint, "migrated")[0] in (MATCHED, BASELINE_ESTABLISHED):
                set_aside = [o for o in group if o is not checkpoint
                             and (_differs(o)
                                  or (_reads_capture(o, labels.get(o["host"]) or CURRENT)
                                      and _pairs_declared_hosts(o, arms)))]
            if set_aside:
                unpaired = ("the migrated capture returned no difference, but another "
                            "capture of this page differs")
        elif migrated:
            # The migrated observation is the current arm; its capture is not.
            checkpoint = _least_conclusive(migrated, "migrated")
            unpaired = ("no migrated-host capture compares the migrated host against "
                        "production: its captures are the other way round, compare one "
                        "host with itself, or name only one of the two")
        else:
            # Nothing ran on the migrated host, so nothing was compared. Production
            # alone is never Matched or Baseline established. R127: where the migrated
            # host shows up at all, it is only inside a capture that does not compare it
            # against production, and the basis says so rather than "no observation".
            unpaired = _migrated_seen_basis(group, arms)
        # N-2: on a row with nothing reported there is no reported capture to duplicate;
        # `_account` counts each of its captures as not compared, by its own reason.
        duplicates = 0 if unpaired else sum(
            1 for o in group if o is not checkpoint and o is not baseline
            and not any(o is x for x in set_aside))
        return checkpoint, baseline, SUPPLIED, duplicates, unpaired, set_aside
    # A flagged (self or inverted) capture is passed over only for an unflagged
    # observation that itself reads its capture as differing. Beside nothing but passes,
    # the least conclusive of the whole group stands, so a Failed self or inverted
    # capture is never hidden behind a Matched sibling. Labelling is unchanged.
    plain = [o for o in group if not _suspect(o, orientation)]
    prefer = any(_reads_capture(o, CURRENT) for o in plain)
    checkpoint = _least_conclusive(plain if prefer else group, CURRENT)
    ordered = sorted(group, key=lambda o: o["host"])
    # An arm pair is two DIFFERENT urls. Where two tests captured the SAME page at the
    # same breakpoint -- one run ran `/cn/zs/index.html` from two tests -- the
    # second observation is another capture of one page, not the other side of a
    # comparison, and taking it as the baseline printed the page as its own baseline.
    # Found by reading the generated CSV; the model, the schema and the suite were all
    # content with it.
    other = next((o["url"] for o in ordered
                  if o is not checkpoint and o["url"] != checkpoint["url"]), None)
    baseline = _least_conclusive([o for o in group if o["url"] == other], CURRENT)

    # Whatever is left is neither the checkpoint nor the baseline arm: another capture of
    # this page x breakpoint, whose rectangles leave the record with the observation.
    # Counted, never silent.
    duplicates = sum(1 for o in group if o is not checkpoint and o is not baseline)
    return checkpoint, baseline, NOT_REPORTED, duplicates, None, []


#: The shape of a capture that names the host supplied as migrated, in the words the
#: basis prints. Chosen per capture, so the basis names only the kinds that are there.
def _shape(o, arms):
    hosts = _capture_hosts(o)
    if hosts is None:
        return None
    ck, bl = hosts
    if not ck or not bl:
        return "one-URL"
    if ck == bl:
        return "self"
    roles = (arms.get(ck), arms.get(bl))
    if roles == ("migrated", "production"):
        return "oriented"
    if roles == ("production", "migrated"):
        return "inverted"
    return "another pairing"


def _migrated_seen_basis(group, arms):
    """Why a page x breakpoint with no step on the host
    supplied as migrated is not paired -- from the shapes of the captures that name that
    host, so it is never false of them. A capture on a production step can compare the
    migrated host against production; it is still not an observation of the migrated
    host, and the basis says that rather than 'only in captures that do not compare it'."""
    shapes = [_shape(o, arms) for o in group
              if "migrated" in {arms.get(h) for h in (_capture_hosts(o) or ())}]
    if not shapes:
        return "no observation of this page on the host supplied as migrated"
    others = sorted({k for k in shapes if k != "oriented"})
    if "oriented" not in shapes:
        return ("no step ran on the host supplied as migrated; that host appears only in "
                "captures that do not compare it against production (" + ", ".join(others)
                + ")")
    return ("no step ran on the host supplied as migrated; a capture taken on a step on "
            "another host compares it against production, but a comparison is reported "
            "only from a step on the migrated host"
            + (f"; other captures name it too ({', '.join(others)})" if others else ""))


def build(bundle, arms=None):
    """Build the model from one run bundle.

    `arms` maps a host to `"production"` or `"migrated"`. It is an input rather than a
    derivation because no bundle evidences it: §1.1 established the mapping for the
    site-scan run by reading the full Eyes session record live, and the embedded session is
    trimmed. Absent it, the record names the observed role and says the labelling is
    `Not reported`, rather than asserting a side it cannot evidence.
    """
    observations, unplaced = _observations(bundle)

    aliases = _extension_aliases(o["path"] for o in observations)
    groups = {}
    for o in observations:
        groups.setdefault((aliases.get(o["path"], o["path"]), o["breakpoint"]), []).append(o)

    page_ids = {path: _id("P", path) for path in sorted({p for p, _ in groups})}

    orientation = _dominant_orientation(observations)
    comparisons, occurrences = [], []
    duplicate_captures = 0
    observed = {}
    capture_statuses = {}
    accounting = {"captures": 0, "reported": 0, "duplicates": 0, "not_compared": {},
                  "no_capture": {"total": 0, "reported": 0, "duplicates": 0,
                                 "not_compared": {}}}
    arms = {host_of(h): r for h, r in (arms or {}).items()} or None
    for (path, bp), group in sorted(groups.items()):
        checkpoint, baseline, labelling, duplicates, unpaired, set_aside = _pair(
            group, arms, orientation)
        # `_account` returns how many of `_pair`'s duplicates it counted as a
        # self-comparison instead, so the two counts of dropped captures stay one number.
        duplicate_captures += duplicates - _account(
            accounting, group, checkpoint, baseline, unpaired, arms, orientation, set_aside)
        # A production-side 404 means the baseline is an error page and every region
        # points the wrong way, which is a different finding from a migrated-side 404 and
        # must not share its wording. So where the operator has declared the mapping, the
        # state says which ESTATE was not served -- the sentence the reader acts on. With
        # no declaration there is no source, and it falls back to the observed role.
        #
        # This is the record's own honesty ladder, not a departure from it: print the
        # value and label what established it. `arm_labelling` carries that label, and it
        # never reads `Evidenced`, because Applitools evidences no estate role.
        side = (_role(arms, checkpoint["host"]) if checkpoint and labelling == SUPPLIED
                else None) or CURRENT
        # The row's capture metadata (viewport, device, the Applitools step link): the
        # current arm where one ran; else, on a NOT_PAIRED row with nothing on the
        # migrated host, the production observation.
        row = checkpoint or baseline
        if unpaired:
            # R115/R122. No capture here is the migration comparison, so none of it is
            # carried onto the row -- its rectangles, counts, image and Eyes baseline
            # describe another pairing. The arms are the observations' own URLs.
            state, basis, diff = NOT_PAIRED, unpaired, {}
        else:
            state, basis = state_of(checkpoint, side)
            diff = checkpoint["diff"] or {}
        #: The capture's own reading, which alone decides whether its rectangles become
        #: defects. The cell's printed state can be less conclusive than it.
        capture_state = state

        c = Comparison(
            comparison_id=_id("C", path, bp), page_id=page_ids[path], page_path=path,
            breakpoint=bp, viewport_size=row.get("viewport"),
            # The sibling step's URL where a second arm ran; otherwise the baseline as
            # Eyes resolved it, which is the only source a one-armed run has -- except on
            # a NOT_PAIRED row, whose captures are not the comparison.
            url_baseline=(baseline["url"] if baseline
                          else None if unpaired else checkpoint.get("eyes_baseline_url")),
            url_current=checkpoint["url"] if checkpoint else None,
            arm_labelling=labelling,
            http_status_baseline=baseline["http_status"] if baseline else None,
            http_status_current=checkpoint["http_status"] if checkpoint else None,
            state=state, vendor_status=diff.get("eyes_status")
                                       or (checkpoint or {}).get("step_status"),
            vendor_status_source=(SOURCE_EYES_SESSION if diff.get("eyes_status")
                                  else SOURCE_STEP if (checkpoint or {}).get("step_status")
                                  else None),
            evidence_basis=basis,
            diff_regions_total=diff.get("diff_regions") or 0,
            diff_regions_classified=diff.get("classified_regions") or 0,
            diff_regions_unclassified=diff.get("unclassified_regions") or 0,
            baseline_size=diff.get("baseline_size"),
            checkpoint_size=diff.get("checkpoint_size"),
            regions=diff.get("regions") or [],
            device=row.get("device"), browser=row.get("browser"),
            browser_version=row.get("browser_version"),
            os=row.get("os"),
            evidence_url=row.get("evidence_url"),
            evidence_image=diff.get("path"),
            evidence_sha256=diff.get("export_sha256"),
            compared_at=row.get("compared_at"))

        if labelling == SUPPLIED:
            if baseline:
                c.baseline_state = state_of(baseline, "production")[0]
            unserved = [o for o in group if _role(arms, o["host"]) == "production"
                        and state_of(o, "production")[0].startswith("Not retrieved")]
            if unserved:
                c.baseline_not_retrieved = state_of(
                    _least_conclusive(unserved, "production"), "production")[0]
            c.pairing_evidenced = bool(
                checkpoint and checkpoint.get("diff") is not None
                and _capture_hosts(checkpoint) is not None and _oriented(checkpoint, arms))
            for o in group:
                if _role(arms, o["host"]) == "migrated":
                    c.url_migrated = o["url"]
                elif _role(arms, o["host"]) == "production":
                    c.url_production = o["url"]

        #: Every capture of this page x breakpoint -- reported or not -- whose
        #: Eyes session status is Passed. Read from `eyes_status`, the API's own field, not
        #: from `resolution`, which is the fetcher's inference from it.
        passed = []
        for o in group:
            d = o.get("diff") or {}
            if str(d.get("eyes_status") or "").strip().lower() == "passed":
                item = {"regions": d.get("diff_regions") or 0,
                        "saved_by": d.get("saved_by") or None}
                if item not in passed:
                    passed.append(item)
        c.eyes_passed = sorted(passed, key=lambda x: (x["saved_by"] is None,
                                                      x["saved_by"] or "", x["regions"]))
        # No capture leaves the row silently. Reads only the capture's own
        # status; the row's state, cell and verdict are decided above and do not move.
        reported = checkpoint if (checkpoint is not None and not unpaired) else None
        others = [o for o in group if o.get("diff") and o is not reported]
        c.other_captures = [
            {"host": o["host"], "test_id": o.get("test_id"), "ui_step": o.get("ui_step"),
             "eyes_status": str(o["diff"].get("eyes_status") or "").strip() or None}
            for o in sorted(others, key=_other_capture_order)]
        for o in group:
            if o.get("diff"):
                k = str(o["diff"].get("eyes_status") or "").strip() or None
                capture_statuses[k] = capture_statuses.get(k, 0) + 1
        comparisons.append(c)
        # Every URL a capture of this page names, verbatim, with where it was seen.
        for o in group:
            d = o.get("diff") or {}
            shape = _shape(o, arms) if (arms and d) else None
            for key, arm in (("checkpoint_url", "checkpoint"), ("baseline_url", "baseline")):
                if d.get(key):
                    seen = observed.setdefault(path, [])
                    item = (host_of(d[key]), d[key], arm, shape)
                    if item not in seen:
                        seen.append(item)

        def arm_of(o):
            if labelling == SUPPLIED:
                return _role(arms, o["host"]) or CURRENT
            if (baseline is not None and o["url"] == baseline["url"]
                    and (checkpoint is None or o["url"] != checkpoint["url"])):
                return BASELINE
            return CURRENT

        # EVERY observation of this page x breakpoint
        # that was not served -- either side, arms or not, whichever one selection kept --
        # emits its availability occurrence once and contributes its rung. An aborted
        # sibling ranks less conclusive and is selected; the 404 is still heard.
        # Once per side: two production observations not served (a 404 and a 500) are one
        # finding -- that side's page was not served -- and the least conclusive of them
        # stands for both, as R125 had it.
        unserved, heard = [], set()
        for o in sorted(group, key=lambda o: (conclusiveness(state_of(o, arm_of(o))[0]),
                                              str(o.get("test_id") or ""),
                                              str(o.get("ui_step")))):
            arm = arm_of(o)
            st, b = state_of(o, arm)
            if st.startswith("Not retrieved") and arm not in heard:
                heard.add(arm)
                unserved.append((st, b))  # the state names the arm
        # One reading per cell -- the least conclusive of the capture's reading, the
        # production baseline's where a production page was not served, and every
        # page not served. Every surface prints this; ties keep the capture's reading.
        readings = [(state, basis)]
        if c.baseline_not_retrieved and c.baseline_state and baseline is not None:
            readings.append((c.baseline_state,
                             f"{state_of(baseline, 'production')[1]} (production observation)"))
        readings += unserved
        # Every step of this page x breakpoint that did not pass and left no
        # capture, either side, arms or not -- selection never keeps one over a capture,
        # so its reading joins the cell's here. R147: with arms, a production step that
        # never ran contributes Not run, exactly as a production page not served does.
        for o in group:
            arm = arm_of(o)
            st, b = state_of(o, arm)
            if o is not checkpoint:
                b = f"{b} ({arm} observation)"
            if st == NO_CAPTURE or (st == NOT_RUN and labelling == SUPPLIED
                                    and arm == "production"):
                if (st, b) not in readings:
                    readings.append((st, b))
        c.state, c.evidence_basis = min(readings, key=lambda r: conclusiveness(r[0]))
        c.row_states = [c.state] + [u for u, _ in unserved if u != c.state]
        for st, _ in unserved:
            occurrences.append(_availability(c, st))

        if capture_state not in COMPARED:
            # The gate. The rectangles stay on the row as capture metadata; not one of
            # them becomes a defect.
            continue

        occurrences += _visual(c)

    for c in comparisons:
        c.defect_count = sum(1 for o in occurrences
                             if o.comparison_id == c.comparison_id
                             and o.defect_class != AVAILABILITY)

    pages = sorted({c.page_path for c in comparisons})
    model = Model(comparisons=comparisons, occurrences=occurrences,
                  defects=_collapse(occurrences, len(pages)), pages=pages,
                  unplaced=unplaced, duplicate_captures=duplicate_captures,
                  capture_accounting=accounting, observed_urls=observed,
                  capture_statuses=capture_statuses,
                  arms=arms if any(c.arm_labelling == SUPPLIED for c in comparisons)
                  else None)
    _assert_ids_are_identities(model)
    a = model.capture_accounting
    if a["captures"] != a["reported"] + a["duplicates"] + sum(a["not_compared"].values()):
        raise ValueError(f"capture accounting does not add up: {a}")
    if sum(model.capture_statuses.values()) != a["captures"] - a["no_capture"]["total"]:
        raise ValueError(f"capture statuses do not add up: {model.capture_statuses} "
                         f"against {a}")
    n = a["no_capture"]
    if n["total"] != n["reported"] + n["duplicates"] + sum(n["not_compared"].values()):
        raise ValueError(f"step-observation accounting does not add up: {a}")
    return model


# --- The URL each side of a page prints ----------------------------

FROM_MAPPING = "from the supplied mapping"
_SHAPE_WORDS = {"oriented": "a capture", "inverted": "an inverted capture",
                "self": "a self-comparison capture", "one-URL": "a one-URL capture",
                "another pairing": "a capture of another pairing"}


def side_url(model, path, role):
    """(URL, basis, linkable) for the `role` ("production" / "migrated") side of `path`
    under a Supplied mapping -- the ONE rule §2 and the CSV both print.

    The record never constructs a URL. A side a step ran on prints that step's URL (the
    model's own arm), labelled from the mapping where no reported capture pairs it that
    way round. A side no step ran on prints a URL the bundle OBSERVED on the declared
    host -- a capture's checkpoint or baseline tag, verbatim -- and says where it was
    seen; it is not linked, because no step shows the page is there. Where nothing was
    observed, the declared host alone, labelled declared. Where the mapping declares no
    host for the side, `NO_HOST_SUPPLIED`, and no URL at all."""
    rows = [c for c in model.comparisons if c.page_path == path]
    own = next((u for c in rows for u in
                ([c.url_baseline] if role == "production" else [c.url_current]) if u), None)
    if own:
        evidenced = any(getattr(c, "pairing_evidenced", False) for c in rows)
        return own, (None if evidenced else FROM_MAPPING), True
    declared = {r: h for h, r in (model.arms or {}).items()}
    host = declared.get(role)
    if not host:
        return None, NO_HOST_SUPPLIED, False
    seen = sorted((u, arm, shape) for h, u, arm, shape in model.observed_urls.get(path, ())
                  if h == host)
    if seen:
        url, arm, shape = seen[0]
        return url, (f"observed as the {arm} of {_SHAPE_WORDS.get(shape, 'a capture')}; "
                     f"{FROM_MAPPING}"), False
    return host, f"declared host; no URL of this page was observed on it; {FROM_MAPPING}", False


#: Why a capture is not the comparison a row reports, and not a duplicate of it.
INVERTED = "inverted"
#: The no-arms word for the same shape. With no mapping declared
#: nothing says which site is production, so the capture is described by what it holds:
#: its Eyes baseline and checkpoint hosts are the reported comparison's, swapped.
REVERSED = "reversed"
SELF_COMPARISON = "self-comparison"
ONE_URL = "one Eyes URL"
PRODUCTION_ONLY = "production only"
SET_ASIDE = "no difference beside a differing capture"
#: The differing capture R123 set a row aside for. It is not a duplicate: nothing on
#: its row is reported, so there is no reported capture for it to duplicate.
DIFFERING_BESIDE_PASS = "differing capture beside a passed one"
BASELINE_ARM = "baseline arm"
#: The baseline side's step carries an Eyes comparison of its own, which the row
#: does not report. "Baseline arm" alone says it has none.
BASELINE_ARM_COMPARED = "baseline arm with its own comparison"
OTHER_PAIRING = "another pairing"
#: N-2: a capture carrying an Eyes comparison of its own, on a row where nothing
#: is reported. There is no reported comparison for it to be the baseline arm of.
OWN_COMPARISON_NOT_PAIRED = "own comparison on a page not paired"


def _why_not_compared(o, arms, orientation, unpaired):
    """The reason one capture is not a comparison of its page, from its own shape.
    A production capture with no Eyes comparison of its own is the baseline arm of a
    reported comparison, or -- on a row nothing was paired on -- production captured alone.
    "baseline arm" is never said of a capture that carries a comparison of its own.
    N-2: nor of any capture on a row with nothing reported -- there is no reported
    comparison for it to be the other side of."""
    why = _shape_reason(o, arms, orientation, unpaired)
    if unpaired and why in (BASELINE_ARM, BASELINE_ARM_COMPARED):
        return OWN_COMPARISON_NOT_PAIRED if o.get("diff") is not None else PRODUCTION_ONLY
    return why


def _shape_reason(o, arms, orientation, unpaired):
    has_diff = o.get("diff") is not None
    hosts = _capture_hosts(o) if has_diff else None
    if hosts is None:
        if has_diff:
            # A capture naming no Eyes URL (the tracked legacy fixtures): its own
            # comparison, orientation unknown.
            return BASELINE_ARM_COMPARED
        if not arms:
            return BASELINE_ARM
        role = _role(arms, o["host"])
        if role == "production":
            return PRODUCTION_ONLY if unpaired else BASELINE_ARM
        return SET_ASIDE if role == "migrated" else OTHER_PAIRING
    ck, bl = hosts
    if not ck or not bl:
        return ONE_URL
    if ck == bl:
        return SELF_COMPARISON
    if arms:
        return (INVERTED if (arms.get(ck), arms.get(bl)) == ("production", "migrated")
                else BASELINE_ARM_COMPARED if _oriented(o, arms) else OTHER_PAIRING)
    return REVERSED if (bl, ck) == orientation else BASELINE_ARM_COMPARED


def _is_other_self_comparison(o, checkpoint, arms, orientation, unpaired):
    """Whether `o` compares one host with itself while the reported capture does not."""
    if o.get("diff") is None:
        return False
    if _shape_reason(o, arms, orientation, unpaired) != SELF_COMPARISON:
        return False
    return not (checkpoint is not None and checkpoint.get("diff") is not None
                and _shape_reason(checkpoint, arms, orientation, unpaired)
                == SELF_COMPARISON)


def _account(acc, group, checkpoint, baseline, unpaired, arms, orientation, set_aside=()):
    """Place every observation of one page x breakpoint in exactly one bucket.

    An observation with no capture is counted a second time under
    `acc["no_capture"]`, in the same bucket, so the printed counts can keep captures and
    step observations without a capture apart.

    Returns how many observations it placed under a self-comparison that `_pair` counted
    as duplicates."""
    moved = 0
    for o in group:
        subs = [acc] + ([acc["no_capture"]] if not o.get("diff") else [])
        acc["captures"] += 1
        if not o.get("diff"):
            acc["no_capture"]["total"] += 1
        if o is checkpoint and not unpaired:
            key, why = "reported", None
        elif o is not checkpoint and o is not baseline and any(o is x for x in set_aside):
            # The capture R123 set this row aside for. The baseline arm keeps its
            # own shape's reason (inverted, self...), which is equally true of it.
            key, why = "not_compared", DIFFERING_BESIDE_PASS
        elif (o is not checkpoint and o is not baseline and not unpaired
              and _is_other_self_comparison(o, checkpoint, arms, orientation, unpaired)):
            # A capture comparing one site with itself is a different
            # comparison, not another capture of the reported one. 86ad6fc7 step 4 on
            # one run (patients against patients, 21 regions) was counted a duplicate.
            key, why = "not_compared", SELF_COMPARISON
            moved += 1
        elif o is not checkpoint and o is not baseline and not unpaired:
            key, why = "duplicates", None
        else:
            key, why = "not_compared", _why_not_compared(o, arms, orientation, unpaired)
        for a in subs:
            if why is None:
                a[key] += 1
            else:
                a["not_compared"][why] = a["not_compared"].get(why, 0) + 1
    return moved


def _assert_ids_are_identities(model):
    """A content-derived id is an identity only if two different things cannot share one.

    This fails the build rather than emitting the record, because a collision does not
    look like an error downstream — it looks like one defect where there were two, or one
    occurrence carrying another's evidence. The record's whole contract is that a row
    means what it says; a silently merged row breaks it in the direction that under-reports.
    """
    for what, issued in (("comparison", [c.comparison_id for c in model.comparisons]),
                         ("occurrence", [o.occurrence_id for o in model.occurrences]),
                         ("defect", [d.defect_id for d in model.defects])):
        if len(issued) != len(set(issued)):
            clash = sorted({i for i in issued if issued.count(i) > 1})
            raise ValueError(
                f"{what} id collision on {len(clash)} id(s): {clash[:5]}. Two different "
                f"{what}s hashed to one name — widen compare_model.ID_DIGITS.")


def _occurrence_id(c, key):
    """An occurrence IS a defect key seen at one page and breakpoint.

    Keyed on the comparison's CONTENT, not its id, so it survives a re-run for the same
    reason the comparison id does. Measured unique on both real bundles (47/47 and 18/18);
    `build` asserts it, because a collision would silently merge two rows of the register.
    """
    return _id("O", c.page_path, c.breakpoint, *key)


def _availability(c, state=None):
    """The page's defect is that it was not served. `state` names the arm's own state
    where it is not the row's (a NOT_PAIRED row whose production page was not served)."""
    state = state or c.state
    after = state.split("—", 1)[1].strip() if "—" in state else state
    key = (AVAILABILITY, "", after)
    return Occurrence(occurrence_id=_occurrence_id(c, key), comparison_id=c.comparison_id,
                      page_path=c.page_path, breakpoint=c.breakpoint,
                      defect_class=AVAILABILITY, category=AVAILABILITY,
                      before="", after=after, defect_key=key, root_cause_key=key)


def _visual(c):
    """One occurrence per distinct (category, before, after) in a comparison.

    Deduplicated within the comparison: many rectangles carrying the same change are one
    occurrence of it here, which is the first half of the fan-in.
    """
    folded, unclassified = {}, 0
    for region in c.regions:
        descriptions = region.get("descriptions") or []
        categories = [d.get("category") for d in descriptions]
        if not descriptions:
            unclassified += 1
            continue
        for d in descriptions:
            category = d.get("category")
            before, after = normalise(d.get("baseline")), normalise(d.get("checkpoint"))
            if _empty_long_text(category, before, after):
                c.long_text_unreturned += 1
                continue
            key = (category, before, after)
            if key in folded:
                # Same change, another rectangle. The occurrence keeps the FIRST
                # rectangle as its example and counts the rest; it never grows a second
                # geometry, and it never becomes a second occurrence.
                folded[key]["count"] += 1
                continue
            root = ((first_family(d.get("baseline")), first_family(d.get("checkpoint")))
                    if category == "FontFamily" else (before, after))
            folded[key] = {"d": d, "categories": categories, "region": region,
                           "count": 1, "root": root}

    out = []
    for key, f in folded.items():            # insertion order = first appearance
        category, before, after = key
        out.append(Occurrence(
            occurrence_id=_occurrence_id(c, key), comparison_id=c.comparison_id,
            page_path=c.page_path, breakpoint=c.breakpoint,
            defect_class=defect_class(category, f["categories"]), category=category,
            before=before, after=after, defect_key=key,
            root_cause_key=(category,) + f["root"],
            example_region=_rect(f["region"]), region_count=f["count"],
            example_region_descriptions=len(f["categories"])))

    if unclassified:
        # A finding, not a gap — emitted once per comparison with a count, never once per
        # region.
        #
        # The COUNT IS NOT IN THE KEY. §3.2 keys a defect on (category, before, after), and
        # putting a per-comparison measurement in `after` fragmented one coverage
        # limitation into one defect per distinct count — four on one run, inflating a
        # five-finding register to eight and scoping the largest fragment `Single page`,
        # which reads as a page-specific defect when it is the same API gap as the rest.
        # The count travels on the occurrence, in `region_count`, and sums onto the defect.
        key = (UNCLASSIFIED, "", "cause not attributable")
        out.append(Occurrence(
            occurrence_id=_occurrence_id(c, key), comparison_id=c.comparison_id,
            page_path=c.page_path, breakpoint=c.breakpoint,
            defect_class=UNCLASSIFIED, category=UNCLASSIFIED,
            before="", after=key[2], defect_key=key, root_cause_key=key,
            region_count=unclassified))
    return out


def _collapse(occurrences, pages_in_scope):
    """Occurrences -> defects, on `(category, before, after)`.

    Every defect carries its denominator: "50 pages" means nothing without "of how many".
    """
    by_key = {}
    for o in occurrences:
        by_key.setdefault(o.defect_key, []).append(o)

    defects = []
    for key, group in sorted(by_key.items(), key=lambda kv: str(kv[0])):
        affected = len({o.page_path for o in group})
        defects.append(Defect(
            defect_id=_id("D", *key), defect_key=key,
            root_cause_key=group[0].root_cause_key,
            defect_class=group[0].defect_class, category=group[0].category,
            baseline_value=key[1], checkpoint_value=key[2],
            occurrence_ids=[o.occurrence_id for o in group],
            pages_affected=affected, pages_in_scope=pages_in_scope,
            coverage_pct=round(100.0 * affected / pages_in_scope, 1)
                         if pages_in_scope else 0.0))
    return defects
