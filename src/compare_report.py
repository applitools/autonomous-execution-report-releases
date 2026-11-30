"""The page comparison report — the PDF of §5.

Spec: the design notes, §6.

The CSVs are the requirement; this is what makes it a record. It reads `compare_model` and
decides nothing about the data: the comparability gate, the defect keys and the ids are all
settled before a flowable is built. What this module owns is what §4.4 handed it — the
register's ORDER and its row numbers — and the three presentation rules below.

**The register's order is load-bearing, because the sort key is degenerate.** §5.4 orders
by pages affected. On the volume case (one run: 58 defects over 3 pages) that key takes
three values, and 55 of the 58 rows tie at "1 of 3 pages". A sort that ties leaves the
order to the input sequence, which is the bundle's own dict ordering — so the same estate
re-fetched would renumber the register and no two runs could be compared by eye. The key
therefore falls all the way through to `defect_id`, which `bbe5589` made content-derived
precisely so that a tiebreak on it survives a re-run.

**The row number is not the id, and the id is not a rank.** §4.4 records the cost of
content-derived ids: `D-d8f40cc0c1` does not tell the reader this is the largest defect,
where `D0001` did. The register prints its own row numbers so the reader can say "row 12"
inside this document, and `defect_id` beside them as the key that survives between runs.
The two must never converge, because a number that is also an identity is the bug that
moved `D0004` onto a different KIND of finding between two runs.

**What the record could not establish is ordered above what it could.** `Unclassified` is
not a lesser defect to be listed after the real ones — it is the record saying it could not
attribute a cause to 852 rectangles. CLAUDE.md gives that the space, so `CLASS_ORDER` puts
the three unestablished classes first. A register sorted the other way buries the largest
single limitation of the run under 48 translated strings.

**A figure is cropped to the finding its caption names, or there is no figure.** A
full-page diff of a 1095x5081 capture scaled to fit seven inches is a picture of
"everything differs", which tells the reader nothing and is exactly what the element test
forbids. The crop is derived, so the chain is stated rather than asserted: the SOURCE image
is re-hashed against the digest recorded when it was composed, and the crop box is printed
beside the figure so a reader can reproduce it.
"""
import argparse
import collections
import datetime as dt
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass

from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import (
    BaseDocTemplate, CondPageBreak, Flowable, Frame, Image, KeepTogether, PageTemplate,
    Paragraph, Spacer,
)

import compare_export as ce
from urllib.parse import urlsplit

import compare_model as cm
import execution_report as er
import figure_crop as fc

# --- The verdict ladder of §5 item 1 --------------------------------------------------------

#: Two rungs this record has that no comparison state spells on its own.
INCOMPLETE = "Incomplete"
NOT_RETRIEVED = "Not retrieved"
#: The §7 term for Applitools' per-comparison (Eyes session)
#: statuses, defined apart from the same words as the run's status.
EYES_SESSION_STATUSES = "Unresolved / Failed / Passed"
#: The four words page 1, the page matrix and the CSV print for the captures a
#: comparison does not report.
OTHER_CAPTURE = "other capture"
OTHER_CAPTURES_COLUMN = "other_captures"
HTTP_STATUS_BASELINE_HOST_COLUMN = "http_status_baseline_host_this_run"
RUN_STARTED_AT_COLUMN = "run_started_at"
LONG_TEXT_NOT_RETURNED = "long text not returned"
CAPTURES_AWAITING = "diff capture awaiting a verdict in Applitools"
COMPARISONS_AWAITING = "comparison awaiting a verdict"

#: Least conclusive FIRST. The ladder is the one place a record can silently read as more
#: settled than it is, so it is written in the direction it is read.
#:
#: `Not retrieved` outranks both `Differs` states deliberately (§5): a run whose pages were
#: never served is less conclusive than one that compared and found differences. A run that
#: 404'd on half its pages and differed on the rest must not report `Differs`, which sounds
#: like a comparison happened everywhere.
LADDER = (INCOMPLETE, NOT_RETRIEVED, cm.DIFFERS_REJECTED, cm.DIFFERS_UNRESOLVED,
          cm.BASELINE_ESTABLISHED, cm.MATCHED)

#: Comparison state -> ladder rung. `Not retrieved — HTTP 404 (current)` and
#: `Not retrieved — no response (current)` both carry the estate and the code, which the
#: rung does not; they are matched by prefix below.
#:
#: `Not run` and `Redirected` rise to `Incomplete` rather than to a rung of their own. Both
#: mean the record cannot settle what happened to that page — a step that did not execute,
#: or a page other than the one requested — and §5's ladder defines no rung for either.
#: Mapping them upward can only make the record read LESS settled, which is the safe
#: direction; inventing a rung for them would assert a reading the spec has not made.
_RUNG = {cm.MATCHED: cm.MATCHED,
         cm.BASELINE_ESTABLISHED: cm.BASELINE_ESTABLISHED,
         cm.DIFFERS_UNRESOLVED: cm.DIFFERS_UNRESOLVED,
         cm.DIFFERS_REJECTED: cm.DIFFERS_REJECTED,
         cm.NOT_RUN: INCOMPLETE,
         cm.REDIRECTED: INCOMPLETE,
         cm.NOT_PAIRED: INCOMPLETE,
         cm.NO_CAPTURE: INCOMPLETE}


def _row_states(c):
    """The states one comparison contributes to the run verdict: its own, and its
    production page's where that page was not served — never silenced beside a Matched
    or differing cell."""
    if getattr(c, "row_states", None):
        # The model's own list -- the cell's reading and every page not served.
        return list(c.row_states)
    base = getattr(c, "baseline_state", None)
    # The Not retrieved rung comes from ANY production observation not served, not
    # only the one selection made the baseline. Where one was not served, the production
    # side also contributes the selected baseline's state, which R136 makes the less
    # conclusive of the two (an aborted step beside a 404 reads Not run -> Incomplete).
    unserved = getattr(c, "baseline_not_retrieved", None)
    out = [c.state]
    if unserved:
        for s in (base, unserved):
            if s and s not in out:
                out.append(s)
    return out


def rung(state):
    """The ladder rung one comparison state sits on.

    An unrecognised state returns `Incomplete` rather than being skipped. A state added to
    `compare_model` later and not mapped here must make the record read less settled, never
    disappear from the verdict — an omission that falls toward the settled word is the one
    failure mode a verdict ladder cannot survive.
    """
    if str(state).startswith(NOT_RETRIEVED):
        return NOT_RETRIEVED
    return _RUNG.get(state, INCOMPLETE)


def compare_verdict(states):
    """The record's own one-word reading, printed BESIDE the vendor's status, never
    instead of it. Least conclusive wins.

    Accepts a `Model` or any iterable of states, so the renderer and a probing test reach
    the same function by the route each finds natural.
    """
    if hasattr(states, "comparisons"):
        states = [x for c in states.comparisons for x in _row_states(c)]
    states = list(states)
    if not states:
        # An empty register is not a pass. One run exported nothing for a month and
        # meant the opposite of nothing being wrong.
        return INCOMPLETE
    rungs = {rung(s) for s in states}
    for word in LADDER:
        if word in rungs:
            return word
    return INCOMPLETE


#: Each state stated three ways — word, glyph, colour — so the matrix survives a greyscale
#: print and a reader who cannot see colour (WCAG 1.4.1). Only ✓ ✗ ? + – ● ❍ draw through
#: ReportLab's built-in font path; every other geometric shape renders as a solid black
#: square. See `execution_report.STATUS_GLYPH` — probe any glyph added later the same way.
GLYPH = {cm.MATCHED: "✓", cm.DIFFERS_UNRESOLVED: "●", cm.DIFFERS_REJECTED: "✗",
         cm.BASELINE_ESTABLISHED: "+", NOT_RETRIEVED: "❍", cm.NOT_RUN: "–",
         cm.REDIRECTED: "?", INCOMPLETE: "?"}

#: `Not compared — baseline established` stays in INK. It is not a pass and must never
#: borrow the pass colour: nothing was compared.
COLOR = {cm.MATCHED: er.RESULT_COLORS[er.PASS],
         cm.DIFFERS_UNRESOLVED: er.RESULT_COLORS[er.UNRESOLVED],
         cm.DIFFERS_REJECTED: er.RESULT_COLORS[er.FAIL],
         cm.BASELINE_ESTABLISHED: er.INK,
         NOT_RETRIEVED: er.RESULT_COLORS[er.FAIL],
         cm.NOT_RUN: er.RESULT_COLORS[er.ABORTED],
         cm.REDIRECTED: er.RESULT_COLORS[er.INDETERMINATE],
         INCOMPLETE: er.RESULT_COLORS[er.ABORTED]}


def state_glyph(state):
    return GLYPH.get(rung(state), "?")


def state_color(state):
    return COLOR.get(rung(state), er.INK)


# --- The register ----------------------------------------------------------------------------

#: Exception-report discipline on the class axis: what the record could NOT establish
#: first, what it could second. `Availability` and `Missing page` mean the page was never
#: served, and `Unclassified` means the run returned rectangles with no cause — all three
#: are limits on what this record can say, and CLAUDE.md gives those the space. The
#: classified defects follow in decreasing specificity of what the reader can act on.
CLASS_ORDER = (cm.AVAILABILITY, cm.MISSING_PAGE, cm.UNCLASSIFIED,
               cm.STRUCTURE, cm.FORMATTING, cm.CONTENT, cm.OTHER)

#: How many rows of a class earn a detail block when nothing in that class reaches a
#: second page. Without it a run whose every defect is page-specific —
#: which is most of a locale or content migration — ships with no figure at all.
DETAIL_PER_CLASS = 3

#: The same MUTED the rest of the document uses, for inline <font> markup inside a cell.
MUTED_HEX = f"#{er.MUTED.hexval()[2:]}"


@dataclass
class RegisterRow:
    """One line of §5.4, and the unit the whole document references.

    `number` is this document's own; `defect.defect_id` is the between-run key. They are
    different things and are printed as different columns.
    """
    number: int
    defect: object
    occurrences: list
    regions: int
    breakpoints: int
    #: §3.4 — a count of breakpoints means nothing without "of how many". Denominates what
    #: the run ATTEMPTED, on the same convention as `pages_in_scope`: a breakpoint whose
    #: comparisons all 404'd is still in scope.
    in_scope_breakpoints: int
    example: object
    #: The unabbreviated values, printed ONLY when the abbreviation this row prints is not
    #: unique in the register. `er._value` prints a FontFamily value's first entry and
    #: `_short` truncates a long one, so two defects §3.2 deliberately keeps apart ("same
    #: rename, different fallback stacks: two CSS rules, two fixes, two defects") read as
    #: one finding: one run rows 3 and 4 both printed `font family Futura LT W01 →
    #: Futura <brand>` over two different pictures, which reads as the FIGURE being
    #: wrong when the figure is right and the words are incomplete. None on a row whose
    #: abbreviation already stands alone — 56 of one run's 58 rows.
    distinguisher: str = None


def register_key(defect):
    """A TOTAL order over defects, stable across a re-run of the same estate.

    Every component before the last is a rank the reader can see on the row, so the order
    is explicable. The last is `defect_id`, which exists only to break the ties the visible
    ranks leave — 55 of one run's 58 rows tie on every visible rank there is. It is
    content-derived, so the tiebreak is a property of the defect and not of the set it
    arrived in, which is the whole reason `bbe5589` changed how ids are made.
    """
    klass = CLASS_ORDER.index(defect.defect_class) if defect.defect_class in CLASS_ORDER \
        else len(CLASS_ORDER)
    return (klass, -defect.pages_affected, -len(defect.occurrence_ids),
            str(defect.category), str(defect.baseline_value or ""),
            str(defect.checkpoint_value or ""), defect.defect_id)


def _abbreviated(row):
    """The finding as the ABBREVIATION prints it — the text collisions are detected on.

    Values only, without the tiebreak, so the tiebreak cannot feed itself. A row whose
    class carries no before/after pair (`Availability`, `Unclassified`) prints a sentence
    rather than an abbreviation and is keyed here on what makes it unique, so it never
    collides with a value-bearing row.
    """
    d = row.defect
    if d.defect_class == cm.UNCLASSIFIED:
        return f"{cm.UNCLASSIFIED}\x00{row.regions}"
    if d.defect_class == cm.AVAILABILITY:
        return f"{cm.AVAILABILITY}\x00{d.checkpoint_value}"
    return (f"{er.category_words(d.category)}\x00"
            f"{er._value(d.category, d.baseline_value)}\x00"
            f"{er._value(d.category, d.checkpoint_value)}")


def _in_full(defect):
    """The unabbreviated values the defect was KEYED on, or None if it was keyed on none.

    Whitespace normalised and nothing else: the point of printing it is that the reader
    can tell this defect from the one beside it, which a second abbreviation would defeat.
    """
    before = " ".join(str(defect.baseline_value or "").split())
    after = " ".join(str(defect.checkpoint_value or "").split())
    return f"{before} \u2192 {after}" if before or after else None


def register_rows(model):
    """Every defect, in register order, numbered from 1.

    Every defect: the register mirrors `defects.csv`, because the PDF travels alone and a
    row it omits is a row the sealed record does not carry. What volume changes is which
    rows get a FIGURE (`detail_rows`), never which rows exist.
    """
    by_occurrence = {o.occurrence_id: o for o in model.occurrences}
    by_comparison = {c.comparison_id: c for c in model.comparisons}
    in_scope_breakpoints = len({c.breakpoint for c in model.comparisons})

    rows = []
    for n, d in enumerate(sorted(model.defects, key=register_key), start=1):
        occurrences = [by_occurrence[i] for i in d.occurrence_ids if i in by_occurrence]
        example = by_comparison.get(occurrences[0].comparison_id) if occurrences else None
        rows.append(RegisterRow(
            number=n, defect=d, occurrences=occurrences,
            # Additive WITHIN a defect only. One rectangle can carry several descriptions,
            # so summing `region_count` ACROSS defects double-counts: the comparisons of
            # one run report 1920 rectangles where its occurrences sum to 1069. The
            # record prints the vendor's own `diff_regions_total` for any site-wide total.
            regions=sum(o.region_count for o in occurrences),
            breakpoints=len({o.breakpoint for o in occurrences}),
            in_scope_breakpoints=in_scope_breakpoints,
            example=example))

    # The same discipline as `register_key`: print the rank the reader can see, then only
    # what is needed to break the ties it leaves. A defect key is unique by construction,
    # so a collision here is always the abbreviation's, never the model's — and the fix is
    # to print the values the key actually holds, not to merge the rows.
    collisions = collections.Counter(_abbreviated(r) for r in rows)
    for r in rows:
        if collisions[_abbreviated(r)] > 1:
            r.distinguisher = _in_full(r.defect)
    return rows


def detail_rows(rows, per_class=DETAIL_PER_CLASS):
    """Which defects earn a detail block and a cropped figure.

    Everything that reaches more than one page, plus the top `per_class` of each class
    that nothing else has taken. §5 said "above a coverage threshold", which does not
    survive the volume case: with 55 of 58 defects at exactly 33% coverage a threshold
    admits either three or all fifty-eight. The rule is stated on the two axes the reader
    actually reads — reach, then rank within a kind of finding.

    Returned in register order, so the reader follows one order through the document.
    """
    chosen = {r.number for r in rows if r.defect.pages_affected > 1}
    # The quota is ADDITIONAL to the rows that qualified by reach, never a cap on them.
    # Counting the qualifiers toward it inverts the rule exactly where it matters: a class
    # that already has reach would lose detail blocks BECAUSE it had reach, so the classes
    # the reader most needs illustrated would get the fewest figures.
    added = {}
    for r in rows:                              # already in register order
        if r.number in chosen:
            continue
        klass = r.defect.defect_class
        if added.setdefault(klass, 0) < per_class:
            added[klass] += 1
            chosen.add(r.number)
    return [r for r in rows if r.number in chosen]


def figure_refs(rows, per_class=DETAIL_PER_CLASS):
    """defect_id -> the figure reference printed in the report, for `figure_ref` in §4.2.

    Only defects that will actually carry a picture appear. A defect selected for a detail
    block but with no drawable rectangle — every `Availability` defect, since no rectangle
    says "the page was not served" — gets no entry, because a reference to a figure that
    was never drawn sends the reader looking for something that is not there.

    The reference names the ROW, not the id: the row number is what the document prints
    beside the figure, and the id deliberately carries no position.
    """
    return {r.defect.defect_id: f"Figure {r.number}"
            for r in detail_rows(rows, per_class) if figure_source(r)}


# --- The crop ---------------------------------------------------------------------------------

#: The crop geometry lives in `execution_report` now: both records crop the same kind of
#: picture, and two copies of an empirical constant drift while only one stays measured.
#: Re-exported under the names this module's callers and tests already use.
CROP_MIN_W = er.CROP_MIN_W
CROP_MIN_H = er.CROP_MIN_H
CROP_PAD = er.CROP_PAD
crop_box = er.crop_box

#: How tall a figure may be drawn. EMPIRICAL, and this constant is the only place the
#: measurement is recorded: a figure that cannot follow the figure before it on the same
#: page strands the whole tail of that page. Six of one run's findings pages rendered
#: 36-41% blank at 3.4in (244.8pt) because of it. Measured on the raster, the packing flips
#: between 236pt (16 pages, 6 blank) and 233pt (14 pages, 1 blank); 230.4pt is clean. It is
#: not derivable — the budget arithmetic predicts 239pt, and shrinking the picture shifts
#: every later break, so the boundary is a property of the whole section, not of one figure.
#: Only half the fix: at this height with the provenance still bound into the figure, all
#: six pages stay blank. Raise it only after re-measuring `test_no_findings_page_is_left_a
#: _third_blank` against the volume bundle.
MAX_FIGURE_H = 3.2 * inch

#: The aspect cap that decides the crop BOX, named so the HTML card can pass the identical
#: value. This is NOT a new measurement: it is `MAX_FIGURE_H` over the record's own content
#: width (letter minus two 0.7in margins), which is what `_figure` has always passed. It is
#: shared because the two records must illustrate a finding with the SAME PICTURE; the
#: height budget around it is not shared, because a browser has a scrollbar and a page
#: does not.
FIGURE_MAX_ASPECT = MAX_FIGURE_H / (letter[0] - 2 * (0.7 * inch))

#: A figure narrower than this is a thumbnail: neither the highlight rectangle nor the
#: colour or glyph the caption names survives it. ~40% of the content column.
MIN_FIGURE_W = 196.0

#: The height a figure may take when MAX_FIGURE_H would otherwise squeeze it below
#: MIN_FIGURE_W. It is reached only by a crop that is both narrow and tall -- a mobile
#: capture whose differing region covers most of the viewport, where there is nothing
#: left to crop away and the choice is a taller figure or an unreadable one. Empirical,
#: like every packing constant here: raised until the worst real figure on both bundles
#: cleared MIN_FIGURE_W, and no higher, because the blank-page guard is the other side
#: of this trade.
MAX_FIGURE_H_TALL = 5.0 * inch

#: The room a section must have left before it is worth opening on this page: its own
#: rule and heading (~40pt) plus enough body to say something. Empirical, like every
#: packing constant here, and measured on all four records rather than derived -- asking
#: too little leaves the orphan this exists to prevent, asking too much strands a page,
#: so the value is only defensible as a measured band.
#:
#: Measured 2026-09-18, page counts 6 / 10 / 14 / 9 throughout the safe band:
#: <= 1.0in       -- one run still strands `4. Findings in detail` (p2) and
#:                     `7. Definitions` (p11).
#:   1.1in - 1.75in -- both orphans cleared and no record changes length.
#: 2.0in          -- one run grows to 7 pages; at 2.5in another goes to 10.
#: 1.4in is the middle of that band, so neither edge is one prose edit away.
SECTION_OPENING = 1.4 * inch


#: Moved to `figure_crop` so both records cut the same way. Re-exported here under the
#: name this module's callers and tests already import.
write_crop = fc.write_crop


def figure_source(row, by_comparison=None):
    """The occurrence whose rectangle makes the most SPECIFIC figure for this defect.

    Ranked by how few described differences the rectangle carries, then by area. Ranking by
    area alone — which this did — actively selects against the caption: one rectangle is
    evidence for several defects (`region_count` is per-defect, not additive), so the
    largest rectangle on a page is typically a composite carrying many descriptions, and
    every defect sharing it crops to the same picture. Figures 51, 52 and 54 of one run
    were one award badge under three different captions. Size is the tiebreak among equally
    specific rectangles, because a reader still has to see the thing.

    `by_comparison` restricts the ranking to occurrences that can actually be DRAWN. The
    docstring claimed that before the code did it: it checked only that the rectangle was a
    dict, so it could hand `_figure` an occurrence whose comparison has no image on disk,
    and `_figure` would return nothing rather than fall back to an occurrence that had one.
    `chosen_exemplar` learned this on one run; this had not.
    """
    def drawable(o):
        if by_comparison is None:
            return True
        c = by_comparison.get(o.comparison_id)
        return bool(c and c.evidence_image and os.path.exists(c.evidence_image))

    best = None
    for o in row.occurrences:
        rect = o.example_region
        if not isinstance(rect, dict) or not drawable(o):
            continue
        area = int(rect.get("width") or 0) * int(rect.get("height") or 0)
        # Fewest descriptions first; largest area breaks the tie.
        rank = (int(o.example_region_descriptions or 0), -area)
        if best is None or rank < best[0]:
            best = (rank, o)
    return best[1] if best else None


def undrawn_reason(row, by_comparison, noun="defect", ending="crop"):
    """Why a row with regions carries no figure, from the data.

    This used to be one sentence for every cause: "no rectangle returned for any of them".
    On one run the 556 regions of row 1 all carry left/top/width/height -- Applitools
    returned every rectangle and described none -- and in a build with no evidence folder
    the same sentence fired on 18 of 18 rows, blaming the run for a file missing on disk.
    Three causes, three sentences; each is checked, none is assumed."""
    regions = int(getattr(row, "regions", 0) or 0)
    occ = list(getattr(row, "occurrences", None) or [])
    if any(isinstance(o.example_region, dict) for o in occ):
        # A described rectangle exists; only the image to crop it from is missing.
        # One example rectangle is evidence that A rectangle exists,
        # not that every region has one, so the sentence claims only the first.
        return (f"{_n(regions, 'region')} reported for this {noun}; Applitools returned a "
                "rectangle to crop to, but the comparison image is not in this build's "
                "evidence folder, so there is no figure.")
    undescribed = with_rect = 0
    seen = set()
    for o in occ:
        c = (by_comparison or {}).get(o.comparison_id)
        if c is None or c.comparison_id in seen:
            continue
        seen.add(c.comparison_id)
        for r in c.regions or []:
            if r.get("descriptions"):
                continue
            undescribed += 1
            if all(isinstance(r.get(k), (int, float)) for k in ("left", "top", "width",
                                                                 "height")):
                with_rect += 1
    if undescribed and with_rect == undescribed:
        return (f"{_n(regions, 'region')} reported for this {noun} with no description from "
                "Applitools. Their rectangles were returned, but none can be tied to a "
                "named change, so no figure is drawn.")
    if with_rect:
        return (f"{_n(regions, 'region')} reported for this {noun} with no description from "
                f"Applitools; {with_rect} of the {undescribed} carry a rectangle, but none "
                "can be tied to a named change, so no figure is drawn.")
    return (f"{_n(regions, 'region')} reported for this {noun} and no rectangle returned "
            f"for any of them, so there is nothing to {ending}.")


# --- Exceptions (§5.3) ------------------------------------------------------------------------

def long_text_counts(model):
    """The long-text sentinel on the reported comparisons: descriptions suppressed by
    `compare_model._empty_long_text` (the model's own count), and regions whose every
    description is one, which therefore reach no row and are not Unclassified either."""
    regions_only = 0
    for c in model.comparisons:
        for r in c.regions or []:
            ds = r.get("descriptions") or []
            if ds and all(cm._empty_long_text(d.get("category"), cm.normalise(d.get("baseline")),
                                              cm.normalise(d.get("checkpoint"))) for d in ds):
                regions_only += 1
    return {"descriptions": sum(getattr(c, "long_text_unreturned", 0) or 0
                                for c in model.comparisons),
            "regions_only": regions_only}


def exception_lines(model):
    """Everything the record could not establish, in sentences.

    §5.3 covers every comparison whose state is none of `Matched`, `Differs — awaiting
    verdict` or `Differs — rejected`. R6: `Differs` is not a defined state — §3.1 defines
    two — so a differing comparison is NOT an exception, and reading it as one emptied the
    register in an earlier draft.

    `unplaced` and `duplicate_captures` belong here and nowhere else. On one run every
    comparison differs, so the state half of this section is empty while 6 steps and 3
    captures left the record — and silence about that is precisely the defect that made
    that run export nothing at all. Both are printed even at zero: a reader who cannot
    tell "none" from "not checked" has to assume the worse one.
    """
    lines = []
    by_state = {}
    for c in model.comparisons:
        for state in _row_states(c):
            if state in (cm.MATCHED,) + cm.COMPARED:
                continue
            by_state.setdefault(state, []).append(c)

    for state in sorted(by_state, key=lambda s: LADDER.index(rung(s))):
        group = by_state[state]
        pages = sorted({c.page_path for c in group})
        lines.append(f"{state} — {_n(len(group), 'comparison')} across "
                     f"{_n(len(pages), 'page')}: {', '.join(pages[:6])}"
                     + (f", and {len(pages) - 6} more" if len(pages) > 6 else "") + ".")

    # §3 opens on "comparisons that produced no verdict", so it
    # names every one -- a comparison awaiting a verdict is an exception, not a pass.
    awaiting = [c for c in model.comparisons if c.state == cm.DIFFERS_UNRESOLVED]
    if len(awaiting) > 1 and len(awaiting) == len(model.comparisons):
        # Every comparison: naming them all again repeats §2's page list, so say "all".
        lines.append(f"All {len(awaiting)} comparisons of this record hold no verdict "
                     f"({cm.DIFFERS_UNRESOLVED}): every page listed in §2, at every "
                     "breakpoint.")
    elif awaiting:
        n = len(awaiting)
        lines.append(f"{n} of the {_n(len(model.comparisons), 'comparison')} "
                     f"{'holds' if n == 1 else 'hold'} no verdict ({cm.DIFFERS_UNRESOLVED}): "
                     + "; ".join(f"{path} at {_and(bps)}" for path, bps in _by_page(awaiting))
                     + ".")

    # The API's facts about a Passed capture that still carries
    # differing regions -- its status, its region count, its savedBy -- never "accepted",
    # which is the fetcher's inference from the status. Never taken as a verdict.
    for c in model.comparisons:
        for p in getattr(c, "eyes_passed", None) or []:
            who = (f"last saved by {p['saved_by']}" if p["saved_by"]
                   else "the bundle does not name who last saved it")
            lines.append(
                f"Applitools reports the comparison of {c.page_path} at {c.breakpoint} "
                f"Passed despite {_n(p['regions'], 'differing region')}; {who}. This "
                "record does not take that status as a verdict on the difference, and "
                f"reads that comparison as {c.state}.")

    lines.append(
        f"Steps that could not be placed on a page: {model.unplaced}. A checkpoint step "
        "reaches this record only if its page can be identified — from the step's own "
        "resolved URL, a URL-shaped instruction, or the Eyes session tag. A step that "
        "carries none of the three is not a comparison and never becomes a defect, and "
        "its rectangles are not in any count below.")
    acc = getattr(model, "capture_accounting", None) or {}
    total = acc.get("captures")
    dropped = ("Where the run captured the same page at the same breakpoint more than "
               "once, the least conclusive capture is the one reported and the others' "
               "rectangles leave the record.")
    if total is None:
        line = (f"Captures dropped as duplicates: {model.duplicate_captures}. {dropped} "
                "This says how many did.")
    else:
        # Every capture is accounted for, so the three numbers add up to the total,
        # and the paragraph OPENS with that accounting. The reasons are defined
        # under "capture not reported", not here, so the sentence stays one paragraph.
        # Captures and step observations without a capture are counted
        # apart -- a passed step with nothing captured is not a capture.
        split = capture_split(acc)
        cap, wo = split["captures"], split["without"]
        total, reported, nc, dup = cap["total"], cap["reported"], cap["nc"], cap["duplicates"]
        line = ((f"Of the {_n(total, 'capture')} of these pages, {reported} "
                 f"{'is' if reported == 1 else 'are'} reported as a comparison, {nc} "
                 f"{'was' if nc == 1 else 'were'} not reported as "
                 f"{'a comparison' if nc == 1 else 'comparisons'}"
                 + (f" ({cap['reasons']})" if cap["reasons"] else "")
                 + f", and {dup} of {total} captures "
                 f"{'was' if dup == 1 else 'were'} dropped as duplicates. ") if total
                else "The run holds no capture of these pages. ")
        if wo["total"]:
            r2, nc2, d2 = wo["reported"], wo["nc"], wo["duplicates"]
            line += (f"Of the {_n(wo['total'], 'step observation')} without a capture, "
                     f"{r2} {'is' if r2 == 1 else 'are'} reported as a comparison, {nc2} "
                     f"{'was' if nc2 == 1 else 'were'} not reported as "
                     f"{'a comparison' if nc2 == 1 else 'comparisons'}"
                     + (f" ({wo['reasons']})" if wo["reasons"] else "")
                     + f", and {d2} {'was' if d2 == 1 else 'were'} dropped as "
                     "duplicates. ")
        else:
            line += "The run holds no step observation without a capture. "
        line += dropped
    lines.append(line)
    return lines


def _by_page(comparisons):
    """[(page, [breakpoints])] in the order the comparisons came."""
    out = {}
    for c in comparisons:
        out.setdefault(c.page_path, []).append(c.breakpoint)
    return list(out.items())


def _and(items):
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def capture_split(acc):
    """`capture_accounting` split into captures and step observations without a
    capture, each as {total, reported, duplicates, nc, reasons}. The model's top-level
    keys count every observation; this is the only place a printed count comes from."""
    def part(a):
        why = dict(a.get("not_compared") or {})
        return {"total": a.get("total", a.get("captures", 0)),
                "reported": a.get("reported", 0), "duplicates": a.get("duplicates", 0),
                "not_compared": why, "nc": sum(why.values()),
                "reasons": ", ".join(f"{n} {r}" for r, n in sorted(
                    why.items(), key=lambda kv: (-kv[1], kv[0]))) if why else ""}
    acc = acc or {}
    wo = acc.get("no_capture") or {"total": 0}
    everything = part(acc)
    without = part(wo)
    captures = {k: everything[k] - without[k]
                for k in ("total", "reported", "duplicates")}
    captures_why = {r: n - without["not_compared"].get(r, 0)
                    for r, n in everything["not_compared"].items()
                    if n - without["not_compared"].get(r, 0)}
    return {"captures": part({"total": captures["total"], "reported": captures["reported"],
                              "duplicates": captures["duplicates"],
                              "not_compared": captures_why}),
            "without": without}


def _short_test(test_id):
    """The first eight characters of a test id -- enough to find it in Applitools."""
    return str(test_id)[:8] if test_id else "not reported"


def _capture_ref(o):
    step = o.get("ui_step")
    return (f"test {_short_test(o.get('test_id'))}, "
            f"step {'not reported' if step is None else step}, on {o.get('host')}")


def _status_phrase(status):
    return (f"{status} in Applitools" if status
            else "with no Eyes session status in the bundle")


def other_capture_lines(c):
    """One line per Eyes-session-status group of the comparison's other
    captures -- every capture of its page x breakpoint it does not report. Never a bare
    count: each capture is named by test, step and host."""
    total = len(getattr(c, "other_captures", None) or [])
    noun = "Other capture" if total == 1 else "Other captures"
    return [f"{noun}: {len(items)} {_status_phrase(status)} — "
            + "; ".join(_capture_ref(o) for o in items) + "."
            for status, items in cm.other_capture_groups(c)]


def captures_awaiting_sentence(model, where):
    """The reader's Eyes to-do list beside the record's own count. None
    unless at least one other capture is Unresolved in Applitools -- otherwise the rows
    already show all of it. `where` names the place each row lists its other captures."""
    statuses = getattr(model, "capture_statuses", None) or {}
    total = sum(statuses.values())
    if not total:
        return None
    # Only when at least one OTHER capture -- one no row reports -- is
    # Unresolved in Applitools. Then the rows' own states under-show the Eyes work, and
    # §5 has a list to point at. The count is every Unresolved capture, however spelt.
    others = [o for c in model.comparisons for o in getattr(c, "other_captures", None) or []]
    if not any(cm._status_word(o.get("eyes_status")) == "unresolved" for o in others):
        return None
    u = sum(n for st, n in statuses.items() if cm._status_word(st) == "unresolved")
    k = sum(1 for c in model.comparisons if c.state == cm.DIFFERS_UNRESOLVED)
    return (f"{u} of the {_n(total, 'diff capture')} {'awaits' if u == 1 else 'await'} a "
            f"verdict in Applitools (Eyes session Unresolved), beside "
            f"{_n(k, 'comparison')} awaiting a verdict; {where} lists each comparison's "
            "other captures.")


# --- Prose helpers ---------------------------------------------------------------------------

def linked(text, href):
    """`text` as a link to `href`, or as plain text when there is nowhere to go.

    A dead link is worse than plain text: it asserts a destination that is not there, and
    a reader who follows one and lands nowhere stops trusting the other forty-nine. Every
    page this record names has a URL on its comparison, so the fallback is for the
    one-armed case where it genuinely does not.
    """
    if not href:
        return er.esc(text)
    return f'<link href="{er.esc(href)}" color="{er.LINK_HEX}">{er.esc(text)}</link>'


def _n(n, one, many=None):
    return f"{n} {one if n == 1 else (many or one + 's')}"


def page_states(model):
    """Page -> the least conclusive state any of its breakpoints reached.

    A page can 404 at one breakpoint and match at another. The record reports the page by
    its least conclusive breakpoint, for the same reason the run verdict works that way:
    a page summary must never read as more settled than its worst comparison.
    """
    out = {}
    for c in model.comparisons:
        for state in _row_states(c):
            best = out.get(c.page_path)
            if best is None or LADDER.index(rung(state)) < LADDER.index(rung(best)):
                out[c.page_path] = state
    return out


def conclusion_counts(model):
    """§5.1's five numbers, each counting PAGES by their least conclusive breakpoint.

    Stated that way because the alternative — counting a page once per bucket it touches —
    makes the numbers overlap, and a reader who adds them and does not reach the total has
    to guess which count is the wrong one.
    """
    states = page_states(model)
    compared = sum(1 for s in states.values()
                   if rung(s) in (cm.MATCHED,) + cm.COMPARED)
    return [
        ("Pages in scope", len(model.pages)),
        ("Pages compared", compared),
        # A page any of whose observations was not served is counted here, even
        # where a less conclusive state (a step that did not run) reads first.
        ("Pages not retrieved", len({c.page_path for c in model.comparisons
                                     if any(rung(x) == NOT_RETRIEVED
                                            for x in _row_states(c))})),
        ("Pages differing", sum(1 for s in states.values() if rung(s) in cm.COMPARED)),
        ("Defects in the register", len(model.defects)),
    ]


# --- Definitions (§5.7) -------------------------------------------------------------------

#: Every word this record uses, defined in this record. The PDF travels alone, and half
#: these terms are this document's own coinages — `comparison state`, `occurrence`,
#: `unplaced` — while the other half are Applitools' words used with a narrowed meaning.
#: Only the terms a given record actually printed are rendered, so the section cannot
#: define something the reader never saw.
#: The one term that names a limit of the DOCUMENT rather than of the run. It is defined
#: only when the record printed it -- see `uses_glyph_escape`.
GLYPH_ESCAPE_TERM = "<U+XXXX>"


def uses_glyph_escape(values):
    """Does this record contain a character no font it can reach is able to draw?

    Asked of the values the record will print, not of the rendered page, so the term is
    defined in the same build that prints it.
    """
    return any(er.drawing_font(ch) is None
               for v in values for ch in str(v if v is not None else ""))


DEFINITIONS = [
    (GLYPH_ESCAPE_TERM, "how this record prints a character it cannot draw",
     "A character no font available to this record can draw is printed as its Unicode "
     "code point in angle brackets \u2014 <U+041D> for \u041d \u2014 and never as a box or a "
     "blank. The record prints what it was given or says it could not; it does not "
     "substitute a character the run never produced. The CSV export beside this record "
     "carries every value in full."),
    (cm.MATCHED, "comparison state",
     # R156 (replaces R146's "recorded no differing region", which the bundle does not
     # hold): `fetch_run.eyes_diffs` persists a capture only for a session with a
     # baseline that does not match; a match, a missing baseline and a failed fetch all
     # leave the same absence, and none of the three is recorded.
     "Applitools reports the checkpoint step passed (its status for the step as a whole, "
     "not for this breakpoint alone) and reports no new baseline added in the step's "
     "test, and no differing capture of this page at this breakpoint was recovered, so "
     "this record holds no image of it. The record does not hold why no capture exists: "
     "Applitools found no difference, or the capture could not be fetched."),
    (cm.DIFFERS_UNRESOLVED, "comparison state",
     "Compared; differences were found and this record holds no verdict on them. "
     "Applitools reports the comparison unresolved, or reports a status this record does "
     "not take as a verdict on the difference (Passed on a comparison that still carries "
     "differing regions among them). Not a pass and not a failure."),
    (cm.DIFFERS_REJECTED, "comparison state",
     # M-4: the bundle holds Applitools' status Failed and no field naming a reviewer.
     "Compared; differences were found and Applitools reports the comparison Failed. No "
     "field in the bundle names a reviewer, so this record does not say that a person "
     "rejected them."),
    (cm.BASELINE_ESTABLISHED, "comparison state",
     "No baseline existed, so the capture was saved as one and nothing was compared. A "
     "run in this state establishes no pass."),
    (NOT_RETRIEVED, "comparison state / verdict",
     "The page was not served — an HTTP status of 400 or more, or no response at all. No "
     "comparison happened, so no visual defect is emitted from it, whatever rectangles "
     "the run returned."),
    (cm.NOT_RUN, "comparison state",
     "The step aborted or was skipped; it never executed."),
    (cm.NOT_PAIRED, "comparison state",
     "No capture of this page shows Applitools comparing the migrated site (checkpoint) "
     "against the production site (baseline). Either the page was captured on the "
     "production site alone; or its captures on the migrated site were the other way "
     "round, compared one site with itself, or name only one of the two sites; or a "
     "capture without a difference stands beside another capture of the same page that "
     "differs, whichever sites that capture compares. Nothing is reported as compared, and no visual "
     "defect is emitted from these captures. A production page that was not served is "
     "still reported as not served."),
    (cm.NO_CAPTURE, "comparison state",
     "A checkpoint step of this page at this breakpoint did not pass \u2014 Applitools "
     "reported another status, which the comparison's evidence_basis in the CSV export "
     "names \u2014 and the run holds no capture of that step, so nothing shows what was "
     "compared or what differed. The record does not read it as Matched. No visual "
     "defect is emitted from that step."),
    ("Not passed, no capture", "comparison state, as the page matrix abbreviates it",
     "The page matrix's cell wording for " + cm.NO_CAPTURE + "."),
    ("Pairing not proven", "comparison state, as the page matrix abbreviates it",
     "The page matrix's cell wording for " + cm.NOT_PAIRED + "."),
    # The matrix cell abbreviates the long states (_matrix_word) because the column is
    # narrow. The record tells the reader every state in the matrix is defined here, so
    # the abbreviation has to be here too, not only the state it abbreviates.
    ("Differs (no verdict)", "comparison state, as the page matrix abbreviates it",
     "The page matrix's cell wording for " + cm.DIFFERS_UNRESOLVED + ". Compared; "
     "differences were found and this record holds no verdict on them."),
    ("Differs (rejected)", "comparison state, as the page matrix abbreviates it",
     "The page matrix's cell wording for " + cm.DIFFERS_REJECTED + "."),
    ("Baseline set", "comparison state, as the page matrix abbreviates it",
     "The page matrix's cell wording for " + cm.BASELINE_ESTABLISHED + ". No baseline "
     "existed, so the capture was saved as one and nothing was compared."),
    # Applitools' own run status, printed beside this record's derived verdict. It is a
    # word the record uses, so the record defines it; the PDF travels alone.
    ("Eyes", "Applitools product name",
     "Applitools Eyes, the visual comparison engine Autonomous runs underneath. A run's "
     "captures are compared by Eyes against a stored baseline, and the differing "
     "rectangles this record calls regions are Eyes' own output. Where this record says "
     "a difference was detected from \u201cEyes diff regions\u201d, that is what "
     "reported it."),
    ("Passed", "Applitools run status",
     "Applitools' own status for the run. It means no test in the run reported a "
     "difference awaiting a verdict. It is the vendor's word, printed beside this "
     "record's verdict, never instead of it."),
    ("Failed", "Applitools run status",
     "Applitools' own status for the run: at least one test reported a failure."),
    ("Unresolved", "Applitools run status",
     "Applitools' own status for the run: differences were found and are awaiting a "
     "human verdict. It is not a pass and not a failure, and this record never rounds "
     "it to either."),
    ("Aborted", "Applitools run status",
     "Applitools' own status for the run: it did not complete."),
    (cm.REDIRECTED, "comparison state",
     "The final URL differed from the one requested, so the page compared is not the page "
     "asked for."),
    (INCOMPLETE, "verdict",
     "At least one comparison did not run, redirected, could not show that the migrated "
     "site was compared against production (" + cm.NOT_PAIRED.split(" — ")[1] + "), has "
     "a checkpoint step that did not pass and left no capture, or is in a state this "
     "record has no rung for. The record cannot claim the run was "
     "complete."),
    (cm.AVAILABILITY, "defect class",
     "The page was not served. The finding is the absence of the page, not its appearance."),
    (cm.MISSING_PAGE, "defect class",
     "The page was expected by the pair list and no capture of it exists."),
    (cm.UNCLASSIFIED, "defect class",
     "Applitools returned differing rectangles and no description of what differs in them. "
     "This is a limit of what the run can attribute, not a page-specific defect."),
    (cm.STRUCTURE, "defect class", "Layout or element structure differs."),
    (cm.FORMATTING, "defect class", "Typography or colour differs — font family, size or colour."),
    (cm.CONTENT, "defect class", "Text content differs."),
    (cm.OTHER, "defect class",
     "A described difference outside the classes above — an image source, a link target "
     "or a similar attribute."),
    ("comparison", "unit",
     # "compared once" -- one run compared one page at one breakpoint
     # in three Eyes sessions, and this record's own §3 counts them.
     "One page at one breakpoint as this record reports it: one capture, even where the "
     "run compared the page more than once; the other captures are listed, not counted as "
     "comparisons. A page visited at three breakpoints is three comparisons."),
    ("occurrence", "unit",
     "One defect seen at one comparison. Every rectangle carrying the same category and "
     "the same before/after values folds into ONE occurrence, which carries the first "
     "rectangle as an example and counts the rest."),
    ("region", "unit",
     "One rectangle Applitools marked as differing. A region is not a defect: one defect "
     "commonly spans many, and one region can carry several described differences, so "
     "region counts are exact within a defect and must not be summed across defects."),
    ("breakpoint", "unit",
     "The viewport the page was rendered at, written width×height."),
    ("pages in scope", "denominator",
     "The pages this run attempted. A page whose every comparison returned 404 is still "
     "in scope: a count without its denominator says nothing."),
    ("breakpoints in scope", "denominator",
     "The breakpoints this run attempted, on the same convention as pages in scope."),
    ("row number", "reference",
     "This document's own numbering of the register, for reference inside this document. "
     "It is not an identity and changes whenever the register does."),
    ("defect id", "reference",
     "The key that identifies a defect BETWEEN runs. It is derived from the defect's own "
     "content, so the same finding carries the same id in a later run of the same estate "
     "— and, deliberately, carries no rank."),
    ("baseline / current", "arm",
     "The two sides compared. Baseline is the reference Applitools had stored \u2014 no "
     "field says who, if anyone, approved it; current is the side "
     "under test. Neither word on its own asserts which is production: where the arm "
     "labelling is Supplied, page 1 names the host supplied as production (the baseline) "
     "and the host supplied as migrated (current); see Supplied."),
    (cm.SUPPLIED, "arm labelling",
     "The operator declared which estate is production and which is migrated. The record "
     "prints the declaration and labels it as declared."),
    (cm.NO_HOST_SUPPLIED, "arm labelling",
     "The operator's mapping declared a host for only one of the two sides, production "
     "or migrated. The other side's column has no host to print, and the record does not "
     "guess one."),
    (cm.NOT_REPORTED, "arm labelling",
     "Nobody declared the mapping, and no Applitools payload names an estate role. The "
     "production and migrated columns are empty rather than guessed."),
    ("unplaced step", "coverage limit",
     "A checkpoint step whose page could not be identified from its resolved URL, a "
     "URL-shaped instruction or its Eyes session tag. It is not a comparison and never "
     "becomes a defect."),
    ("capture", "unit",
     "What Applitools returned for one checkpoint step at one breakpoint where it compared "
     "the step against a baseline and the two did not match: the image, its differing "
     "regions and the Eyes session's status. The bundle this record is built from holds "
     "one only in that case."),
    ("step observation without a capture", "unit",
     "A checkpoint step at a breakpoint the run lists, for which the bundle holds no "
     "capture: it holds Applitools' status for the step where one was reported, and no "
     "image or differing region. Every comparison read from a step's status alone rests "
     "on one."),
    (cm.SOURCE_EYES_SESSION, "vendor_status source (CSV export)",
     "The comparison's vendor_status is the Eyes session's own status for the capture, "
     "as Applitools returned it (for example Passed or Unresolved)."),
    (cm.SOURCE_STEP, "vendor_status source (CSV export)",
     "The comparison's vendor_status is Autonomous' status for the checkpoint step, as "
     # A capture whose Eyes session carried no status also takes the step's status, so
     # this says what the bundle lacks, not that there is no capture.
     "Applitools returned it (for example passed or failed); the bundle holds no Eyes "
     "session status for this comparison."),
    ("duplicate capture", "coverage limit",
     "Another capture of the same page and breakpoint, not the capture reported for that "
     "comparison (or, likewise, another step observation without a capture). "
     "Where a page was captured more than once at one breakpoint, the least conclusive "
     "capture is the one reported, and the others' rectangles leave the record."),
    ("capture not reported", "coverage limit", None),
    # The row lists what selection did not report, and page 1 counts the
    # reader's Eyes to-do list beside the record's own count.
    (OTHER_CAPTURE, "coverage limit",
     "A capture of the same page and breakpoint as a comparison that is not the capture "
     "that comparison reports \u2014 one the record dropped as a duplicate or did not "
     "report as a comparison. Each is listed under the comparison's cell in the page matrix (in the HTML "
     "record, \u201cWhat differs, page by page\u201d), by the Eyes session status "
     "Applitools returned for it, its test (the first eight characters of the test id), "
     "its step number and the host it was captured on, least conclusive first. Listing it "
     "moves nothing: the comparison's state is still read from the capture it reports. A "
     "step observation without a capture is not a capture and is never listed."),
    # The column was `http_status_baseline`, and on one run its 200 is
    # the status of a sibling step's load of the baseline host in this run -- not of the
    # image Eyes compared against, whose capture time the bundle does not carry.
    (HTTP_STATUS_BASELINE_HOST_COLUMN, "column (CSV export)",
     "comparisons.csv: the HTTP status this run got when one of its own steps loaded the "
     "baseline address. It is not a property of the baseline image Applitools compared "
     "against, which was stored earlier, at a time the run does not report. Empty where "
     "no step of this run loaded the baseline address."),
    # The column was `compared_at`, and every row held the run's start.
    (RUN_STARTED_AT_COLUMN, "column (CSV export)",
     "comparisons.csv: the time the run started, as Applitools reports it, printed on "
     "every row. The run bundle carries no per-comparison time, so no row says when its "
     "own comparison was made."),
    # The sentinel `compare_model._empty_long_text` suppresses, counted
    # in §3 so a reader knows those descriptions exist and why no row carries them.
    (LONG_TEXT_NOT_RETURNED, "coverage limit",
     "A difference Applitools classed as long text that differs, returned with neither "
     "the baseline text nor the checkpoint text. Nothing says what differs, so it is "
     "counted under the register and is in no row; a region carrying only such "
     "descriptions is in no row either."),
    (OTHER_CAPTURES_COLUMN, "column (CSV export)",
     "comparisons.csv: every other capture of the comparison's page and breakpoint that "
     "is not the one the row reports, grouped by the Eyes session status Applitools "
     "returned — \"Status: test X, step N, on host\", captures of one status "
     "separated by \";\", status groups by \" | \" — empty where there is none. "
     "A step observation without a capture is never listed."),
    (CAPTURES_AWAITING, "count",
     "A capture \u2014 what Applitools returned for one checkpoint step at one breakpoint "
     "where it compared the step against a baseline and the two did not match \u2014 "
     "whose Eyes session status, as Applitools returned it, is Unresolved: Applitools "
     "found differences and records no verdict on them. The top of the record counts "
     "these over every capture of the pages in scope, reported as a comparison or not, so "
     "the count is the number of Eyes sessions awaiting a person's verdict in Applitools. "
     "It prints only when at least one other capture (one no comparison reports) is "
     "Unresolved: only then do the comparisons' own states show less Eyes work than there "
     "is, and the page matrix lists those captures under their comparisons' cells."),
    (COMPARISONS_AWAITING, "count",
     "A comparison whose state is Differs — awaiting verdict. Counted once per page "
     "and breakpoint, however many captures that page and breakpoint holds."),
    # The same three words are Applitools' run status (above) and
    # its status for ONE Eyes session -- one comparison of one checkpoint step at one
    # breakpoint. The record quotes the second in §3, in §7 and in the CSV's vendor_status.
    (EYES_SESSION_STATUSES, "Eyes session status (one comparison)",
     "Applitools' status for one Eyes session \u2014 the comparison of one checkpoint step "
     "at one breakpoint against its baseline \u2014 as Applitools returned it, and as the "
     "CSV export's vendor_status prints it where vendor_status_source reads Eyes session "
     "status. Unresolved: "
     "Applitools found differences and records no verdict on them. Failed: Applitools "
     "reports the session failed; no field in the bundle names a reviewer or says why. "
     "Passed: Applitools reports the session passed; where the session still carries "
     "differing regions this record does not take that as a verdict. Used of a single "
     "comparison, these words say nothing about the run's status."),
    ("verified", "verification",
     # The composite is drawn by this record's fetch from Applitools'
     # screen and regions; a digest proves origin, not attribution to the run.
     "The image file embedded was re-hashed and matched the digest recorded when it was "
     "composed, so the picture shown is the image this record's fetch composed from "
     "Applitools' screen and regions, unaltered since."),
]


#: Every reason a capture is not compared, glossed. §7 prints
#: only the reasons the record counted, so a no-arms record never prints "inverted" --
#: a word that presupposes a production side nobody declared.
NOT_COMPARED_REASONS = [
    (cm.INVERTED, "Eyes compared production against the migrated site"),
    (cm.REVERSED, "its Eyes baseline and checkpoint hosts are those of the reported "
                  "comparison, the other way round"),
    (cm.SELF_COMPARISON, "one site against itself"),
    (cm.ONE_URL, "only one of the two sites named"),
    (cm.PRODUCTION_ONLY, "taken on production with nothing paired against it"),
    (cm.BASELINE_ARM, "the other side of a reported comparison, with no Eyes comparison of "
                      "its own"),
    (cm.BASELINE_ARM_COMPARED, "the other side of a reported comparison, whose step "
                               "carries an Eyes comparison of its own that is not the one "
                               "reported"),
    (cm.DIFFERING_BESIDE_PASS, "a capture that differs, beside a capture of the same page "
                               "that returned no difference; nothing on that page is "
                               "reported as compared"),
    (cm.SET_ASIDE, None),
    (cm.OWN_COMPARISON_NOT_PAIRED, "a capture carrying an Eyes comparison of its own, on a "
                                   "page where no comparison is reported, so it is the other "
                                   "side of nothing"),
    (cm.OTHER_PAIRING, "any other pair of sites"),
]


def not_compared_meaning(reasons=None):
    """The "capture not reported" definition, listing `reasons` (all when None).

    This was "capture not compared", and the three reversed captures of
    one run are Unresolved Eyes sessions with 139, 1213 and 371 regions -- Applitools DID
    compare them. The record's selection did not report them; it never knew whether
    Applitools compared a capture, so the term says only what the record did."""
    listed = [(r, g) for r, g in NOT_COMPARED_REASONS if reasons is None or r in reasons]
    head = ("A capture \u2014 or a step observation without a capture, counted apart "
            "\u2014 of a page at a breakpoint that is neither the capture reported for that "
            "comparison (or the step observation reported in its place) nor a duplicate of "
            "it. Applitools may have compared it; this record does not report it as a "
            "comparison of the page. Counted by why")
    if not listed:
        return head + "; this record counted none."
    items = [f"{r} ({g})" if g else r for r, g in listed]
    tail = items[0] if len(items) == 1 else ", ".join(items[:-1]) + ", or " + items[-1]
    return f"{head}: {tail}."


DEFINITIONS[:] = [(t, k, not_compared_meaning() if t == "capture not reported" else m)
                  for t, k, m in DEFINITIONS]


def defined_term(state):
    """The §7 term a printed state is defined under: every `Not retrieved — …` form is
    defined once, as its rung."""
    return NOT_RETRIEVED if str(state).startswith(NOT_RETRIEVED) else state


def definition(term):
    """THE text of a term, for every surface that prints it -- this record's
    §7 and the HTML page alike. None where this record does not define the term."""
    for t, _, meaning in DEFINITIONS:
        if t == term:
            return meaning
    return None


#: The words a reader arrives with, which this record does NOT use (
#: "Deliberately not carried over"). Every other entry above defines a term the record
#: printed; these four are here for the opposite reason. A requirement is commonly written
#: in one of these words, and a reader who cannot find it in the glossary is left with two
#: readings — that the requirement was missed, or that the estate is clean on it. So each
#: says what this record measures instead, and the one thing the run cannot observe says
#: plainly that its silence is not a negative result.
#:
#: They are labelled `requirement vocabulary` rather than given a kind of their own so the
#: `Kind` column carries the distinction the reader needs: an alias is not a state, a class
#: or a unit this record emits.
ALIAS_KIND = "not used here — requirement vocabulary"

ALIAS_DEFINITIONS = [
    ("Pass / Fail", ALIAS_KIND,
     "Not used. This record does not grade a page pass or fail: a page is compared at "
     "each breakpoint, and every comparison carries a state — the comparison states "
     "listed in this table are the ones this run produced, and the page matrix shows "
     "which page carries which. Several of the states a run can produce mean nothing was "
     "compared at all, so a two-valued column could only carry them by rounding them to "
     "one side."),
    ("Standardization", ALIAS_KIND,
     "Not used. The word names an intent — a change toward a common design — and this "
     "record reports observations: the measured before and after values of each "
     "difference, and the defect class it falls in, defined in this table wherever this "
     "run produced one. Whether a given change was intended is not something the run "
     "establishes."),
    ("Markup difference", ALIAS_KIND,
     "Not used, and not observable here. A difference is detected only where the rendered "
     "pixels differ, and a described cause is attached to a differing region, so a change "
     "to a page's markup that leaves it looking identical produces no region, no "
     "description and no row in this record. The absence of such findings is therefore "
     "not evidence that none occurred — this record cannot see them either way."),
    ("Defect clustering", ALIAS_KIND,
     "Not used. In testing practice the term means defects concentrating in a few modules "
     "— a count per area of a site, which is a different measurement from the one this "
     "record makes. Where one cause shows on many pages, this record reports one defect "
     "carrying its occurrences, with pages affected out of pages in scope beside it."),
]


def terms_used(model, rows, details, vendor_status=None):
    """Only what this record actually printed."""
    used = {"comparison", "region", "breakpoint", "pages in scope", "row number",
            "defect id", "baseline / current", "unplaced step", "duplicate capture",
            "capture not reported", "capture", "step observation without a capture"}
    # The CSV's vendor_status_source values, where a row carries one.
    used |= {c.vendor_status_source for c in model.comparisons
             if getattr(c, "vendor_status_source", None)}
    if any(getattr(c, "vendor_status_source", None) == cm.SOURCE_EYES_SESSION
           for c in model.comparisons):
        used.add(EYES_SESSION_STATUSES)
    # Page 1 prints both counts where an other capture is Unresolved,
    # and a row prints its other captures by Eyes session status.
    if captures_awaiting_sentence(model, "") is not None:
        used |= {CAPTURES_AWAITING, COMPARISONS_AWAITING, EYES_SESSION_STATUSES}
    if model.comparisons:
        used.add(OTHER_CAPTURES_COLUMN)
        used.add(HTTP_STATUS_BASELINE_HOST_COLUMN)
        used.add(RUN_STARTED_AT_COLUMN)
    if sum(getattr(c, "long_text_unreturned", 0) or 0 for c in model.comparisons):
        used.add(LONG_TEXT_NOT_RETURNED)
    if any(getattr(c, "other_captures", None) for c in model.comparisons):
        used |= {OTHER_CAPTURE, EYES_SESSION_STATUSES}
    used |= {rung(x) for c in model.comparisons for x in _row_states(c)}
    used |= {c.state for c in model.comparisons if not str(c.state).startswith(NOT_RETRIEVED)}
    used |= {d.defect_class for d in model.defects}
    used |= {c.arm_labelling for c in model.comparisons}
    used |= {_matrix_word(c.state) for c in model.comparisons}
    # Printed in §2 (and the CSV) for a side a Supplied mapping declared no host for.
    if model.arms and {"production", "migrated"} - set(model.arms.values()):
        used.add(cm.NO_HOST_SUPPLIED)
    used.add("Eyes")
    # Conditional like every other term: a record that drew every character it was given
    # must not define an escape it never printed.
    if uses_glyph_escape([v for d in model.defects
                          for v in (d.baseline_value, d.checkpoint_value, d.category)]):
        used.add(GLYPH_ESCAPE_TERM)
    used.add(compare_verdict(model))
    if vendor_status:
        used.add(str(vendor_status).title())
    if rows:
        used.add("occurrence")
        used.add("breakpoints in scope")
    if details:
        used.add("verified")
    # The aliases are appended unconditionally and LAST: they answer a question the
    # reader's requirement raises, not one this record's own pages raise, so they belong
    # after every term the record used and never in front of one.
    out = [(t, k, m) for t, k, m in DEFINITIONS if t in used]
    acc = getattr(model, "capture_accounting", None) or {}
    counted = set((acc.get("not_compared") or {})) | set(
        ((acc.get("no_capture") or {}).get("not_compared") or {}))
    out = [(t, k, not_compared_meaning(counted) if t == "capture not reported" else m)
           for t, k, m in out]
    if cm.SUPPLIED not in used:
        # A record with no Supplied entry never points the reader at one.
        out = [(t, k, _SUPPLIED_CLAUSE.sub(".", m)) if t == "baseline / current" else
               (t, k, m) for t, k, m in out]
    return out + ALIAS_DEFINITIONS


#: The clause of "baseline / current" that refers to the Supplied entry.
_SUPPLIED_CLAUSE = re.compile(r": where the arm labelling is Supplied, .*; see Supplied\.$")


# --- Reading order ---------------------------------------------------
#
# "the report should start with overview and then more details as you read down. optionally
# the most detailed 'in the weeds' could be optional via a flag."
#
# This is what answers the 58-row wall, and it is deliberately NOT a grouping. Two
# independent reviews killed two grouping keys: the first collapsed nothing (`root_cause_key`
# equals the defect key except for FontFamily), and the second — the baseline half of it —
# is the merge was CORRECTED to forbid ("same rename, different fallback stacks:
# two CSS rules, two fixes, two defects"), and invents a root cause on the categories no
# bundle exercises ("FontSize 14" is not a cause, it is the commonest size on the site).
#
# So nothing is merged and no row is lost. `register_rows` still emits every defect, and its
# contract — a row the PDF omits is a row the sealed record does not carry — is untouched.
# What moves is the wall: behind the findings the reader acts on, instead of in front of
# them. The tier below it is droppable because it is an ENUMERATION; the tiers above it are
# the report, and the back matter is the contract and the evidence chain.

#: What a reader deciding this afternoon needs, in the order they need it.
OVERVIEW_SECTIONS = ("Conclusion", "Scope and method", "Exceptions")
#: The findings themselves, each with the picture that shows it.
DETAIL_SECTIONS = ("Findings in detail", "Page matrix")
#: The complete enumeration. Every defect, one line each — the part `--abridged` drops.
WEEDS_SECTIONS = ("Defect register",)
#: Never weeds. The PDF travels alone, so the glossary is the contract with the reader;
#: provenance is the tamper-evidence chain and is appended unnumbered after these.
BACK_MATTER_SECTIONS = ("Definitions",)


def section_plan(weeds=True):
    """`[(number, name)]` in reading order — the single source of every section heading.

    Numbers are POSITIONS, not identities, so an abridged record numbers 1..6 with no gap
    rather than printing a 7 the reader will hunt for. Cross-references in prose are
    resolved through `section_number` against this same plan, because the last time a
    section number was written into a sentence by hand the sentence outlived the number.
    """
    names = OVERVIEW_SECTIONS + DETAIL_SECTIONS
    names += WEEDS_SECTIONS if weeds else ()
    names += BACK_MATTER_SECTIONS
    return list(enumerate(names, start=1))


def section_number(name, weeds=True):
    """The number a section carries in this build, or None if this build omits it."""
    for n, candidate in section_plan(weeds=weeds):
        if candidate == name:
            return n
    return None


# --- Sections ------------------------------------------------------------------------------

def _p(text, s, style="body"):
    return Paragraph(text, s[style])


def _arms_line(model):
    """One sentence naming what was compared to what, for page 1.

    Baseline and current are the OBSERVED roles. The record still does not say which
    estate is production -- no Applitools payload names an estate role, and §2 says so --
    but "compared against" is a fact the bundle carries, and a reader who cannot see it
    on page 1 cannot tell what the document is about.

    Where the two arms' paths differ only by a file extension the sentence says so: that
    is why one page is served at two paths, and an unexplained pair of near-identical
    URLs reads as a mistake in a document about a migration.
    """
    if getattr(model, "arms", None) and any(c.arm_labelling == cm.SUPPLIED
                                             for c in model.comparisons):
        # R119. The operator declared the mapping, so the sentence says so -- as supplied,
        # never as evidenced, and without claiming any page was compared: which ones were
        # is the matrix's job.
        def hosts(role):
            return ", ".join(f"<b>{er.esc(h)}</b>" for h, r in sorted(model.arms.items())
                             if r == role) or "no host"
        n = len({x.page_path for x in model.comparisons})
        return (f"The operator supplied the hosts for this run: {hosts('production')} "
                f"(production, the baseline) and {hosts('migrated')} (migrated, the "
                f"current side), over {_n(n, 'page')}. That mapping is supplied, not "
                "evidenced: no Applitools payload names an estate role. A page is reported "
                "as compared only where Applitools compared the migrated host against "
                "production.")
    base = {urlsplit(c.url_baseline).netloc for c in model.comparisons if c.url_baseline}
    cur = {urlsplit(c.url_current).netloc for c in model.comparisons if c.url_current}
    if len(base) != 1 or len(cur) != 1 or base == cur:
        return None
    b, c = base.pop(), cur.pop()

    paths = {urlsplit(x.url_baseline).path for x in model.comparisons if x.url_baseline}
    paths |= {urlsplit(x.url_current).path for x in model.comparisons if x.url_current}
    tail = ""
    if len(paths) == 2:
        short, long = sorted(paths, key=len)
        if long != short and cm._PATH_EXTENSION.fullmatch(long[len(short):] or " "):
            tail = (f" The same page is served at <b>{er.esc(short)}</b> on one arm and "
                    f"<b>{er.esc(long)}</b> on the other \u2014 the two arms differ by a "
                    "file extension as well as by host, and are counted here as one page.")

    n = len({x.page_path for x in model.comparisons})
    return (f"Compared <b>{er.esc(c)}</b> (current) against <b>{er.esc(b)}</b> "
            f"(baseline), over {_n(n, 'page')}. Which estate is production and which is "
            "migrated is not asserted: no Applitools payload names an estate role, and "
            "nobody declared the mapping for this run." + tail)


#: How many defects the conclusion's headline table carries.
HEADLINE_ROWS = 5


#: Counts the headline sentence says in words. Beyond `HEADLINE_ROWS` nothing needs one.
_COUNT_WORDS = ("no", "one", "two", "three", "four", "five")


def _count(n, noun="defect"):
    return f"{_COUNT_WORDS[n] if n < len(_COUNT_WORDS) else n} {noun}{'' if n == 1 else 's'}"


def headline_rows(rows, n=HEADLINE_ROWS):
    """The defects the conclusion prints: the `n` reaching the most pages.

    NOT `rows[:n]`. `register_key` orders by CLASS first and reach second, which is right
    for §6 — a reader scans the register for the KIND of finding they can act on. Sliced
    for page 1 it produced the opposite of what page 1 claims: on one run two defects
    reaching 3 of 3 and 2 of 3 pages fell at register rows 50 and 51, behind four
    `Content` defects reaching 1 of 3, under a sentence saying the printed five reached
    the most. Reach ranks here; the register's own order breaks the ties it leaves, so the
    class severity order still decides WHICH of a tied group is shown.
    """
    return sorted(rows, key=lambda r: (-r.defect.pages_affected, r.number))[:n]


def headline_lead(rows, top):
    """The sentence above the headline table -- a claim about what the list IS.

    "Reaching the most pages" is a ranking claim, and it is true only when the rows
    printed are separated from the rest by reach. Two things can make it false, and both
    occur in the bundles in hand: every defect reaching the same number of pages (a
    one-page record, always), and a tie straddling the cut at row `n` — 53 of one run's
    defects reach the one page its last two printed rows reach, so which two appeared is
    register order, not severity. In each case the sentence says which list this is. The
    reverse understates the record and is equally wrong, so the qualifier is conditional:
    a table that IS a ranking says so plainly.
    """
    n = len(top)
    omitted = [r for r in rows if r not in top]
    if not omitted:
        return ("The only defect in the register." if n == 1 else
                f"All {_count(n)} in the register, in the register's own order.")

    worst = min(r.defect.pages_affected for r in top)
    if len({r.defect.pages_affected for r in rows}) == 1:
        return (f"The first {_count(n)} in the register. Every defect in this record was "
                f"found on the same {_n(worst, 'page')}, so this is the register's own "
                f"order, not a ranking by reach.")

    lead = f"The {_count(n)} reaching the most pages."
    tied_out = [r for r in omitted if r.defect.pages_affected == worst]
    if tied_out:
        tied_in = sum(1 for r in top if r.defect.pages_affected == worst)
        lead += (f" The last {_count(tied_in, 'row')} tie with {len(tied_out)} "
                 f"further defects at {_n(worst, 'page')} each, so which of those "
                 f"{tied_in + len(tied_out)} appear here is the register's own order, "
                 f"not a ranking by reach.")
    return lead + " <b>Row</b> is the register row, so these are not consecutive."


def conclusion_section(model, bundle, s, width, rows, register_no=6):
    """§5.1 — five numbers, the top of the register, and the verdict beside the vendor's.

    Nothing else is allowed on this page. A record is an exception report: what the reader
    does this afternoon is decided here, and everything that competes with it costs them
    the decision.
    """
    result = (bundle.get("run") or bundle).get("result") or {}
    verdict = compare_verdict(model)
    vendor = str(result.get("status") or er.NOT_REPORTED).title()

    lead = _sentence(model, rows)
    arms = _arms_line(model)
    out = [_verdict_block(verdict, lead, s, width)]
    if arms:
        out += [_p(arms, s), Spacer(1, 6)]
    counts = conclusion_counts(model)
    compared = dict(counts)["Pages compared"]
    # "differing" carries its denominator -- the pages that were compared.
    # With no page compared there is no denominator, and "0 of 0 compared" beside a
    # vendor Passed reads as "nothing differs"; it says the count does not apply.
    def fact(k, v):
        if k != "Pages differing":
            return str(v)
        return (f"{v} of {compared} compared" if compared
                else "not applicable — no page was compared")
    out += [er.fact_list([(k, er.esc(fact(k, v))) for k, v in counts]
                        + [("Applitools status", er.esc(vendor)),
                           ("Record verdict", er.esc(verdict))], s, width),
            Spacer(1, 8)]

    top = headline_rows(rows)
    if top:
        lead = headline_lead(rows, top)
        out.append(_p(lead + (f" The full register, and what each row means, follows in "
                              f"§{register_no}." if register_no else
                              " The full register is not carried by this abridged copy "
                              "\u2014 see the note above."), s))
        data = [[Paragraph(h, s["colhead"]) for h in
                 ("Row", "Defect id", "Class", "Finding", "Pages")]]
        for r in top:
            data.append([Paragraph(str(r.number), s["cell"]),
                         Paragraph(er.esc(r.defect.defect_id), s["mono"]),
                         Paragraph(er.esc(r.defect.defect_class), s["cell"]),
                         Paragraph(_finding(r, s), s["cell"]),
                         Paragraph(f"{r.defect.pages_affected} of "
                                   f"{r.defect.pages_in_scope}", s["cell"])])
        out.append(er.data_table(data, [30, 70, 78, width - 300, 52], separators=True))
    return out


def _sentence(model, rows):
    """The one sentence the verdict block carries. Assembled from data, never adjectival."""
    counts = dict(conclusion_counts(model))
    n_pages, compared = counts["Pages in scope"], counts["Pages compared"]
    missing, differing = counts["Pages not retrieved"], counts["Pages differing"]
    bps = len({c.breakpoint for c in model.comparisons})
    parts = [f"{_n(n_pages, 'page')} in scope at {_n(bps, 'breakpoint')} "
             f"({_n(len(model.comparisons), 'comparison')})."]
    if missing:
        parts.append(f"{_n(missing, 'page was', 'pages were')} not retrieved, so nothing "
                     f"was compared on {'it' if missing == 1 else 'them'}.")
    if compared:
        cmp_differing = sum(1 for c in model.comparisons
                            if rung(c.state) == cm.DIFFERS_UNRESOLVED
                            or rung(c.state) == cm.DIFFERS_REJECTED)
        parts.append(f"{compared} of {_n(n_pages, 'page')} compared" +
                     (f", {differing} of {compared} differing." if differing
                      else ", none differing."))
        if cmp_differing:
            # The denominator is what RAN, not what was in scope. A run that compared 12
            # of its 18 slots and found all 12 differing reads as "12 of 18" against the
            # scope count — two thirds, on a page where every comparison differed. A rate
            # is measured at the grain of the thing it is a rate of.
            # Page 1 says which differing comparisons still
            # await a verdict -- Unresolved is never rounded into the headline's word.
            split = [(n, st) for st in (cm.DIFFERS_REJECTED, cm.DIFFERS_UNRESOLVED)
                     for n in [sum(1 for c in model.comparisons if c.state == st)] if n]
            if len(split) == 1:
                which = (f"it reads {split[0][1]}" if cmp_differing == 1
                         else f"all {cmp_differing} read {split[0][1]}")
            else:
                which = " and ".join(f"{n} read {st}" for n, st in split)
            parts.append(f"{cmp_differing} of the {compared_count(model)} comparisons "
                         f"that ran differ: {which}.")
    awaiting = captures_awaiting_sentence(
        model, f"§{section_number('Page matrix')}")
    if awaiting:
        parts.append(awaiting)
    unpaired = sum(1 for c in model.comparisons if c.state == cm.NOT_PAIRED)
    if unpaired:
        # A verdict of Incomplete over "compared 0, differing 0" must say why.
        parts.append(f"{cm.NOT_PAIRED}: {unpaired} of "
                     f"{_n(len(model.comparisons), 'comparison')}.")
    if rows:
        parts.append(f"{_n(len(rows), 'defect')} in the register.")
    if model.unplaced or model.duplicate_captures:
        acc = getattr(model, "capture_accounting", None)
        if acc:
            # Page 1 accounts for every capture, not only the dropped ones, so
            # "12 dropped" is never read against a total the reader has to guess. C1c:
            # the total names captures and step observations without one apart.
            # One clause per unit, so each reconciles on its
            # own line -- reported + dropped + not compared = that unit's total.
            split = capture_split(acc)
            clauses = []
            for part, unit in ((split["captures"], "capture"),
                               (split["without"], "step observation")):
                if not part["total"]:
                    continue
                noun = _n(part["total"], unit).split(" ", 1)[1]
                if unit == "step observation":
                    noun += " without a capture"
                r = part["reported"]
                clauses.append(f"the {part['total']} {noun}, {r} "
                               f"{'was' if r == 1 else 'were'} reported as "
                               f"{'a comparison' if r == 1 else 'comparisons'}, "
                               f"{part['duplicates']} dropped as duplicates and "
                               f"{part['nc']} not reported")
            parts.append(f"{_n(model.unplaced, 'step')} could not be placed on a page."
                         + (" Of " + "; of ".join(clauses) + "; see §3." if clauses
                            else " See §3."))
        else:
            parts.append(f"{_n(model.unplaced, 'step')} could not be placed on a page and "
                         f"{_n(model.duplicate_captures, 'capture')} were dropped as "
                         f"duplicates; see §3.")
    return " ".join(parts)


def _verdict_block(word, sentence, s, width):
    """The record's verdict in four channels — position, size, glyph and colour.

    `execution_report.verdict_block` is not reused because its glyph and colour maps are
    keyed on the execution record's vocabulary, and this record's states are different
    words. Everything else — the two rules, the measure, the type — is the same furniture.
    """
    from reportlab.platypus import HRFlowable
    # The indent comes from the styles this document was handed, not from `er.CONTENT_X`.
    # It was written here as a literal, so `prose_styles` -- which moved `body` and `lead`
    # off the 92pt inset -- could not reach it, and the verdict became the one visibly
    # inset thing on page 1: the biggest type in the document, and the first line every
    # reader sees, aligned with nothing under it.
    vs = ParagraphStyle("cv", parent=s["verdict"], textColor=COLOR.get(word, er.INK),
                        leftIndent=s["lead"].leftIndent)
    out = [HRFlowable(width=width, thickness=2, color=er.RULE_HEAVY, spaceBefore=6,
                      spaceAfter=9, hAlign="LEFT"),
           Paragraph(er.esc(f"{GLYPH.get(word, '–')} {word}"), vs)]
    if sentence:
        out.append(Paragraph(er.esc(sentence), s["lead"]))
    out.append(HRFlowable(width=width, thickness=0.5, color=er.RULE_HEAVY, spaceBefore=9,
                          spaceAfter=4, hAlign="LEFT"))
    return KeepTogether(out)


def compared_count(model):
    """How many comparisons actually compared — matched or differing alike.

    A comparison happened whether or not it found anything, so `Matched` counts. Nothing
    else does: a baseline established, a page never served and a step that never ran are
    all states in which no measurement was taken.
    """
    return sum(1 for c in model.comparisons if rung(c.state) in (cm.MATCHED,) + cm.COMPARED)


def scope_sentence(model):
    """§2's opening sentence, which must not assert a comparison that did not happen.

    This sentence read "This record covers 6 pages COMPARED at 3 breakpoints" on a baseline-only run's
    record, eleven lines under "Pages compared 0" — on the one run the whole document
    exists for, where nothing was compared at all. The word was doing grammatical work in
    a sentence about scope and it read as a claim about the run.

    A count with its denominator cannot be misread that way, so the sentence states what
    was attempted and then what was measured, and never uses "compared" as an adjective on
    the pages.
    """
    bps = sorted({c.breakpoint for c in model.comparisons})
    n = len(model.comparisons)
    k = compared_count(model)
    # "compared" says what each comparison rests on. A differing state is read
    # from a capture; Matched from a passed checkpoint step with no capture.
    basis = ""
    if k:
        on_capture = sum(1 for c in model.comparisons if rung(c.state) in cm.COMPARED)
        basis = (f": {on_capture} on a differing capture and {k - on_capture} on a "
                 "checkpoint step that passed with no differing capture recovered")
    return (f"This record covers {_n(len(model.pages), 'page')} at "
            f"{_n(len(bps), 'breakpoint')} \u2014 {', '.join(bps)} \u2014 giving "
            f"{_n(n, 'comparison')}, of which {k} of {n} were compared{basis}. One "
            "comparison is one page at one breakpoint.")


def scope_section(model, s, width, number=2):
    """§5.2 — the pair list, the breakpoints, and what "compared" means here."""
    out = [er.section(f"{number}. Scope and method", s, width)]
    bps = sorted({c.breakpoint for c in model.comparisons})
    labelling = sorted({c.arm_labelling for c in model.comparisons})
    out.append(_p(er.esc(scope_sentence(model)), s))
    # With arms supplied, §2's "Compared" carries the clause page 1 states, so
    # the two never define the word differently.
    pairing = (" With the arms supplied, a page is reported as compared only where "
               "Applitools compared the migrated host against production."
               if cm.SUPPLIED in labelling else "")
    # A Matched comparison is counted as compared, but the bundle holds no
    # capture of it -- only the step's passed status -- so the rule says so.
    matched = (" A comparison read Matched rests on Applitools' passed status for its "
               "checkpoint step: this record holds no capture of it, so it does not hold "
               "the measurement itself (see Matched in §7)."
               if any(rung(c.state) == cm.MATCHED for c in model.comparisons) else "")
    out.append(_p("<b>Compared</b> means Applitools held a stored baseline for that "
                  "page at that breakpoint and measured the current capture against it. A "
                  "page that was never served, or for which no baseline existed, was not "
                  "compared, and no visual defect is emitted from it however many "
                  "differing rectangles the run returned." + matched + pairing
                  + " That rule is why "
                  "§3 comes before the register: a defect list computed over pages that "
                  "were never fetched is a lie.", s))
    if cm.SUPPLIED in labelling:
        out.append(_p("Which estate is production and which is migrated was <b>declared by "
                      "the operator</b>, not observed: no Applitools payload names an "
                      "estate role. The record prints the declaration and labels it as "
                      "declared.", s))
    else:
        out.append(_p("<b>Nobody declared which estate is production and which is "
                      "migrated</b>, and no Applitools payload names an estate role. The "
                      "two sides are therefore named only as the record observed them — "
                      "baseline and current — and the production and migrated columns of "
                      "the exported data are empty rather than guessed.", s))

    data = [[Paragraph(h, s["colhead"]) for h in
             ("Page", "Baseline", "Current", "Breakpoints")]]
    baseline = {c.page_path: c.url_baseline for c in model.comparisons}
    current = {c.page_path: c.url_current for c in model.comparisons}
    at = {}
    for c in model.comparisons:
        at.setdefault(c.page_path, []).append(c.breakpoint)
    # Under a Supplied mapping BOTH columns follow ONE rule,
    # `cm.side_url`, which the CSV prints too. The record never constructs a URL: a side
    # no step ran on prints a URL the bundle observed on the declared host, verbatim,
    # unlinked, with where it was seen -- else the declared host alone, labelled declared,
    # else (no host declared) one defined wording. "Not reported" is printed only where
    # the record defines it.
    supplied = {c.page_path for c in model.comparisons if c.arm_labelling == cm.SUPPLIED}

    def url_cell(path, url, role):
        if path in supplied:
            url, basis, linkable = cm.side_url(model, path, role)
            if url is None:
                return Paragraph(er.esc(basis), s["cell"])
            text = linked(url, url) if linkable else er.esc(url)
            if basis:
                text += f" <i>({er.esc(basis)})</i>"
            return Paragraph(text, s["cell"])
        return Paragraph(linked(url or "Not reported", url), s["cell"])

    for path in model.pages:
        data.append([Paragraph(linked(path, current.get(path)), s["cell"]),
                     url_cell(path, baseline.get(path), "production"),
                     url_cell(path, current.get(path), "migrated"),
                     Paragraph(str(len(at.get(path, []))), s["cell"])])
    out.append(Spacer(1, 4))
    out.append(er.data_table(data, scope_table_columns(width), separators=True))
    return out


def scope_table_columns(width):
    """§2's four column widths, named so the header arithmetic can be tested.

    The last column holds a count -- one or two digits -- but its HEADER is
    `Breakpoints`, which is the widest string in the row: 45.1pt in the `colhead` face
    plus `data_table`'s 8pt of padding on each side, so 61.1pt. It had 38pt, and so every
    record this project has rendered printed `Breakp` over `oints` on page 2.

    A column must therefore be sized by the wider of its header and its cells, never by
    its cells alone. The 24pt comes from the two URL columns rather than from the page
    column, because those two already wrap every URL they carry and losing 12pt each
    changes where they wrap, not whether; taking it from the page column would have
    reflowed the identity the rest of the record joins on. The measure is unchanged --
    these still sum to `width`.
    """
    return [width - 358, 148, 148, 62]


def exceptions_section(model, s, width, number=3):
    """§5.3 — every comparison that did not compare, and every capture that left."""
    out = [er.section(f"{number}. Exceptions", s, width)]
    out.append(_p("Comparisons that produced no verdict, and evidence that did not reach "
                  "this record. This section precedes the register because a defect list "
                  "computed over pages that were never fetched is a lie.", s))
    for line in exception_lines(model):
        out.append(_p(er.esc(line), s))
    return out


def long_text_sentence(model):
    """The long-text sentinel was counted in the model and printed
    nowhere; its descriptions are in no row and not in Unclassified. Printed once, under
    the register, which is where a reader checks whether everything reached a row. (It
    was drafted for §3; there it shifted every later break of §4, and one run left a
    findings page a third blank.)"""
    lt = long_text_counts(model)
    if not lt["descriptions"]:
        return None
    line = (f"Not in any row: {lt['descriptions']} described differences on the reported "
            f"comparisons are {LONG_TEXT_NOT_RETURNED}, long text with neither value "
            "returned by Applitools, so nothing says what differs there")
    if lt["regions_only"]:
        line += (f"; {_n(lt['regions_only'], 'region')} "
                 f"{'carries' if lt['regions_only'] == 1 else 'carry'} nothing else, so "
                 f"{'is' if lt['regions_only'] == 1 else 'are'} not in Unclassified either")
    return line + "."


def register_section(rows, s, width, number=6, model=None):
    """§5.4 — every defect, one line each, grouped by class and numbered.

    Grouped because the volume case is 58 rows and a reader scans for the KIND of finding
    they can act on before they scan for its size. Numbered because §4.4 made the id
    content-derived and therefore unscannable as a rank; the number is this document's
    own reference and the id is the key that survives to the next run.
    """
    out = [er.section(f"{number}. Defect register", s, width)]
    if not rows:
        out.append(_p("No defect is emitted by this run. That is not the same as every "
                      "page matching — see §1 for what was compared and §3 for what was "
                      "not.", s))
        return out

    out.append(_p(f"All {len(rows)} defects, grouped by class and ordered within each "
                  "class by the number of pages reached. <b>Row</b> is this document's own "
                  "numbering; <b>defect id</b> is the key that identifies the same finding "
                  "in a later run of this estate. <b>Regions</b> counts the differing "
                  "rectangles this defect spans — exact within a row, and never to be "
                  "summed down the column, because one rectangle can carry several "
                  "described differences.", s))
    lt = long_text_sentence(model) if model is not None else None
    if lt:
        out.append(_p(er.esc(lt), s))

    head = ("Row", "Defect id", "Finding", "Pages", "Breakpoints", "Regions")
    widths = [30, 70, width - 336, 52, 68, 46]
    data = [[Paragraph(h, s["colhead"]) for h in head]]
    extra, bands = [], []
    last = None
    for r in rows:
        if r.defect.defect_class != last:
            last = r.defect.defect_class
            bands.append(len(data))
            n = sum(1 for x in rows if x.defect.defect_class == last)
            data.append([Paragraph(f"<b>{er.esc(last)}</b> &mdash; {_n(n, 'defect')}",
                                   s["cell"])] + [""] * (len(head) - 1))
        data.append([
            Paragraph(str(r.number), s["cell"]),
            Paragraph(er.esc(r.defect.defect_id), s["mono"]),
            Paragraph(_finding(r, s), s["cell"]),
            Paragraph(f"{r.defect.pages_affected} of {r.defect.pages_in_scope}", s["cell"]),
            Paragraph(f"{r.breakpoints} of {r.in_scope_breakpoints}", s["cell"]),
            Paragraph(str(r.regions), s["cell"]),
        ])
    for i in bands:
        extra += [("SPAN", (0, i), (-1, i)),
                  ("TOPPADDING", (0, i), (-1, i), 9),
                  ("LINEABOVE", (0, i), (-1, i), 0.4, er.RULE_HEAVY)]
    out.append(er.data_table(data, widths, separators=True, extra=extra))
    return out


def _finding(row, s):
    """The change itself, in the reader's words, on one line.

    `category_words` and `_value` are reused from the execution record rather than
    reimplemented: the reader who has both documents must not meet `ContentTextShort` in
    one and "text" in the other, and `_value` already knows that a FontFamily value is a
    fallback stack whose first entry is the only part that changed.
    """
    d = row.defect
    if d.defect_class == cm.UNCLASSIFIED:
        # Applitools returns a description or nothing, never a cause.
        return (f"{_n(row.regions, 'region')} differ with no description returned by the API "
                "&mdash; a limit of what this run can attribute")
    if d.defect_class == cm.AVAILABILITY:
        return er.esc(f"The page was not retrieved \u2014 {d.checkpoint_value}")
    before = er._value(d.category, d.baseline_value)
    after = er._value(d.category, d.checkpoint_value)
    words = er.category_words(d.category)
    if not before and not after:
        change = "changed; the API returned neither value"
    elif not before:
        change = er.esc(after)
    else:
        change = f"{er.esc(before)} &rarr; {er.esc(after)}"
    line = f'<font color="{MUTED_HEX}">{er.esc(words)}</font>  {change}'
    if row.distinguisher:
        # Below the abbreviation, not instead of it: the first entry is still the change
        # worth reading, and the full value is only there to say which rule carries it.
        line += (f'<br/><font size="7" color="{MUTED_HEX}">in full: '
                 f'{er.esc(row.distinguisher)}</font>')
    return line


def detail_section(model, rows, s, width, figures_dir, drawn=None, number=4):
    """§5.5 — one block per defect that earns a figure, and a figure cropped to it.

    What earns one: everything reaching more than one page, plus the
    top `DETAIL_PER_CLASS` of each class. §5 said "above a coverage threshold", which does
    not survive the volume case — with 55 of 58 defects at exactly 33% coverage a
    threshold admits either three rows or all fifty-eight.

    The figure is cropped to the rectangle its caption names. A full-page diff scaled to
    fit the measure is a picture of "everything differs", which tells the reader nothing
    they can act on; caption and figure are sourced from the same occurrence, so the
    picture shows the finding the sentence is about.
    """
    chosen = detail_rows(rows)
    out = [er.section(f"{number}. Findings in detail", s, width)]
    if not chosen:
        out.append(_p("No defect in this run carries an occurrence the record can "
                      "illustrate.", s))
        return out
    by_comparison = {c.comparison_id: c for c in model.comparisons}
    # Figure numbers are register row numbers, so the sequence has gaps wherever a row
    # earned no figure -- the first figure in the record may be "Figure 2", and an
    # auditor who is not told will hunt for a Figure 1 that was never printed. The
    # binding is worth keeping: it is what lets a figure be traced to its register row.
    #
    # The sentence below and the "N figures were embedded" line in the back matter are two
    # claims about ONE set, and they disagreed: nine named against eight embedded on
    # one run, five against four on another. The enumeration was derived from the
    # rows that earned a BLOCK, the count from the figures actually DRAWN, and a row can
    # earn a block and no picture -- register row 1 of one run is the 706-region
    # `Unclassified` defect, which has no drawable rectangle, so `_figure` returns nothing
    # for it. Exactly the hunt the sentence exists to prevent, caused by the sentence.
    #
    # So the blocks are built FIRST and the sentence is written from what they produced.
    # Deriving both from one computation is what makes them unable to diverge again; a
    # predicate that re-decided which rows are drawable would be the same defect rewritten,
    # since `_figure` can also decline after a failed re-hash or an unusable crop box.
    blocks, figures = [], []
    for r in chosen:
        mine = []
        blocks += _detail_block(r, by_comparison, s, width, figures_dir, mine)
        if mine:
            figures.append(r.number)
        if drawn is not None:
            drawn.extend(mine)
    # The selection rule always applies; the cropping convention describes figures, so it
    # is printed only where figures exist. One run suppresses every comparison, earns a
    # detail row and embeds nothing, and told the reader "each figure is cropped to the
    # rectangle its caption names" -- the same defect as the enumeration's, one layer up,
    # and corrected three pages later by back matter the reader has no reason to reach.
    lead = (f"{_n(len(chosen), 'defect')} of {len(rows)}, in register order: every "
            # `detail_rows` takes the first further rows in register
            # order, which is not size order within a class ("the largest" was false).
            "defect reaching more than one page, and the first "
            f"{DETAIL_PER_CLASS} further rows of each class in register order.")
    if figures:
        lead += (" Each figure is cropped to the rectangle its caption names, and the "
                 "crop box is printed so it can be reproduced from the source image.")
    out.append(_p(lead, s))

    # A number missing from the roster means one of TWO things, and the sentence used to
    # give one reason for both: "the numbering skips rows that earned no figure". On
    # one run the gaps are rows 1, 5 and 6 -- row 1 IS detailed here and had no
    # drawable rectangle, while 5 and 6 never reached this section at all. A reader who
    # misses Figure 5 was told row 5 earned no figure, and went hunting for a Row 5 block
    # that was never printed: the same hunt the sentence exists to prevent, one row over.
    undrawn = [r.number for r in chosen if r.number not in set(figures)]
    if figures and figures != list(range(1, len(figures) + 1)):
        gap = ("A figure carries the number of its register row, not its position in "
               "this section, so that any figure can be traced to the row it "
               f"illustrates: this record prints "
               f"{', '.join('Figure ' + str(n) for n in figures)}. A register row "
               "absent from that list was either not selected for this section, by the "
               "rule above")
        # The reason is the block's own, never one cause for every row.
        gap += ((", or is detailed here with no figure, for the reason its block gives ("
                 f"{', '.join('row ' + str(n) for n in undrawn)}).") if undrawn
                else ".")
        out.append(_p(gap, s))
    return out + blocks


def _detail_block(row, by_comparison, s, width, figures_dir, drawn=None):
    d = row.defect
    page_urls = {c.page_path: c.url_current for c in by_comparison.values()}
    pages = sorted({o.page_path for o in row.occurrences})
    head = (f"Row {row.number} &middot; <font face='Courier' size='8'>"
            f"{er.esc(d.defect_id)}</font> &middot; {er.esc(d.defect_class)}")
    out = [CondPageBreak(2.2 * inch), Paragraph(head, s["h3"]),
           _p(er.esc(ce.description(d, row.breakpoints, row.regions)), s),
           _p("<b>Pages</b> " + ", ".join(linked(p, page_urls.get(p))
                                          for p in pages[:12])
              + (f", and {len(pages) - 12} more" if len(pages) > 12 else "")
              + f". <b>Detected from</b> {er.esc(ce.detection_basis(d, row.example))}."
              if row.example else "<b>Pages</b> " + ", ".join(
                  linked(p, page_urls.get(p)) for p in pages), s)]
    fig = _figure(row, by_comparison, s, width, figures_dir, drawn)
    if not fig and figure_source(row, by_comparison) is None:
        # Not silence. The register credits this row with regions and §7 defines a region
        # as one rectangle Applitools marked as differing, so the record has already told
        # the reader those rectangles exist -- row 1 of one run is credited 706 of
        # them. Every occurrence of that defect carries `example_region is None`: the
        # count and the geometry come from different fields. Saying so is the missing half
        # of the enumeration sentence's promise, and it is prose about the finding, so it
        # belongs to the block and not to `_figure`, whose contract is a bound figure or
        # nothing. The other empty returns have other causes and must not borrow this one.
        fig = [_p(undrawn_reason(row, by_comparison)
                  + " The finding is the sentence above.", s, "small")]
    out += fig
    # The page-break hint stays outside; heading, description and the Pages line are one
    # unit. `out[:3]` left the Pages line loose, so a block could break between what a
    # finding IS and where it was found.
    return [out[0], KeepTogether(out[1:4])] + out[4:]


def _figure(row, by_comparison, s, width, figures_dir, drawn=None):
    """One cropped picture, with the chain that makes it evidence rather than decoration.

    A defect with no drawable rectangle gets no picture and no placeholder: the finding is
    the sentence, the picture is corroboration, and a dead frame corroborates nothing.
    """
    occurrence = figure_source(row, by_comparison)
    if not occurrence:
        return []
    c = by_comparison.get(occurrence.comparison_id)
    if not c:
        return []

    result = fc.crop_for_finding(
        image=c.evidence_image, digest=c.evidence_sha256,
        region=occurrence.example_region, directory=figures_dir,
        stem=f"{row.defect.defect_id}-{c.comparison_id}",
        max_w=width, max_h=MAX_FIGURE_H, max_aspect=MAX_FIGURE_H / float(width),
        min_w=MIN_FIGURE_W, max_h_tall=MAX_FIGURE_H_TALL)

    if isinstance(result, fc.FigureDeclined):
        # The kinds are not interchangeable. A failed re-hash is the one the record must
        # SAY, because the reader is owed the reason an image it expected is absent; the
        # others are silence, and `_detail_block` owns the one sentence that is not.
        if result.kind == "unverified":
            # `result.reason` is `verify_screenshot`'s note, written for the path where a
            # figure IS drawn beneath it -- it calls the file "embedded" and points the
            # reader at "the image below". Both are false of a decline: nothing was
            # embedded here, and what is below is the NEXT finding's caption and figure.
            # Write the record's own sentence instead, true of a record with no figure at
            # this spot, and keep both hashes so the reader can still act on the mismatch.
            # `crop_for_finding` already proved `c.evidence_image` exists (it declines
            # "no-image" first when it does not), so re-hashing it here is safe.
            actual = er.sha256(c.evidence_image)
            return [_p(f"<font color='#a41414'>No figure: the source image failed its "
                       f"digest check &mdash; it hashes to {er.esc(actual)} but this "
                       f"comparison was recorded as {er.esc(c.evidence_sha256)} when "
                       "composed, so no crop was cut from it.</font>", s, "small")]
        if result.kind == "error":
            return [_p(f"<font color='#a41414'>Figure could not be rendered: "
                       f"{er.esc(result.reason)}</font>", s, "small")]
        return []

    path = result.path
    (iw, ih), box = result.source_size, result.box
    dw, dh, scale, note = (result.display_size[0], result.display_size[1],
                           result.scale, result.note)

    if drawn is not None:
        drawn.append(path)
    caption = (f"<b>Figure {row.number}</b> &mdash; {er.esc(_finding_plain(row))}, on "
               f"{er.esc(occurrence.page_path)} at {er.esc(occurrence.breakpoint)}."
               f"<br/><font size='7.2'>The <b>current</b> capture, cropped to this "
               f"finding, with the regions Applitools reported as differing from the "
               f"baseline drawn onto it. The baseline capture is not shown; what the "
               f"rectangles mark is where Applitools found a difference, and the "
               f"rectangles are Applitools' own. This occurrence spans "
               f"{_n(occurrence.region_count, 'rectangle')}; the crop is the first.</font>")
    # The line NAMES its figure. Left free to flow (see below) it can land at the top of
    # the next page, directly above a different figure's caption, where a reader attributes
    # this crop box and this digest to that figure. The digest is the honesty apparatus;
    # it may travel, but it may not be readable as another figure's.
    provenance = (f"Figure {row.number} — Cropped from the {iw}×{ih} px comparison image "
                  f"at ({box[0]}, {box[1]})–({box[2]}, {box[3]}), shown at "
                  f"{scale * 100:.0f}% of the crop. {note}")
    # The caption and its picture are one unbreakable unit. A caption on one page and its
    # picture on the next is not a caption; the reader cannot tell which figure it names,
    # and the pair is the evidence.
    #
    # The provenance line is NOT part of that pair and is deliberately left free to flow.
    # It names its own crop box, its own source dimensions and its own digest, so it cannot
    # be misread as another figure's the way a caption can; and bound in, it made the unit
    # too tall to follow the figure before it, which is what left six of one run's
    # findings pages 36-41% blank. Unbinding it is the other half of `MAX_FIGURE_H`:
    # neither change alone moves a single page.
    # Measured on the raster, the provenance block's top sat 0.5pt ABOVE the image's
    # bottom edge in all six figures that shared a page with it, so wherever a crop had
    # ink at its base -- and every crop in hand does, the box is never padded past the
    # region union -- the line printed over the last glyph row.
    #
    # The three points that fix it are TAKEN FROM the lead-in above the caption, not added
    # to the block. There is no slack here: a 2pt spacer added on its own pushed a figure
    # over and left one run p6 40% blank, tripping the guard that exists because six
    # findings once landed on pages 36-41% empty. 5+3 above became 2+3 above and 3 below —
    # same height, and the space is now where the collision was.
    #
    # The pair may draw at down to FIGURE_MIN_FIT of its planned size where that lets
    # it follow its finding's text on the same page (see `_FitFigure`); the provenance
    # line is written after the pair is placed, so the percentage it prints is the one
    # drawn.
    image = Image(path, width=dw, height=dh, hAlign="LEFT")
    pair = _FitFigure([Spacer(1, 2), Paragraph(caption, s["small"]), Spacer(1, 3), image],
                      image, min_scale=max(FIGURE_MIN_FIT, MIN_FIGURE_W / dw if dw else 1.0))
    head = (f"Figure {row.number} — Cropped from the {iw}×{ih} px comparison image "
            f"at ({box[0]}, {box[1]})–({box[2]}, {box[3]}), shown at ")
    gap = Spacer(1, 3)
    provenance = _Provenance(lambda: f"{head}{scale * pair.k * 100:.0f}% of the crop. {note}",
                             s["small"])
    # A pair drawn smaller keeps its provenance on its own page, so the fit
    # reserves the gap and the provenance line.
    pair.trailing = [gap, provenance]
    return [pair, gap, provenance]


#: The least a figure may be drawn, as a fraction of its planned size, so that it
#: shares a page with its finding's text rather than going overleaf alone and stranding
#: the foot of the page. Empirical, like every packing constant here. R170 reserves
#: the provenance line on that page too, which costs ~30pt: one run Figure 50 and
#: one run Figure 19 then need 0.68 (they needed 0.84 without it), and 0.65 leaves
#: room. No figure is drawn narrower than MIN_FIGURE_W whatever this says.
FIGURE_MIN_FIT = 0.65

#: A figure is drawn smaller only where going overleaf would strand at least this
#: much of the page -- the bound `test_no_findings_page_is_left_a_third_blank` holds every
#: findings page to. Below it the pair goes overleaf at its planned size, as it always did,
#: so a record that already packs keeps every figure at the size it had.
STRANDED_FRACTION = 1 / 3


class _FitFigure(KeepTogether):
    """A caption and its picture, kept together, drawn smaller (never below `min_scale`)
    when that is what lets the pair fit the space left on this page.

    Without it the pair is a fixed-height block: where a finding's text lands near the
    foot of a page, its figure goes overleaf whole and up to a third of the page is left
    empty. The crop, the file and its digest are
    unchanged; only the drawn size, which the provenance line reports.
    """

    def __init__(self, flowables, image, min_scale):
        super().__init__(flowables)
        self._image, self._min = image, min(1.0, min_scale)
        self._w0, self._h0 = image.drawWidth, image.drawHeight
        self.k = 1.0
        #: The flowables that must share this pair's page whenever it is drawn smaller.
        self.trailing = []

    def _scale(self, k):
        self.k = k
        self._image.drawWidth, self._image.drawHeight = self._w0 * k, self._h0 * k

    def split(self, aW, aH):
        self._scale(1.0)
        self.wrap(aW, aH)
        frame = getattr(self, "_frame", None)
        stranded = aH >= STRANDED_FRACTION * (getattr(frame, "_height", 0) or float("inf"))
        if self._H > aH and self._h0 and stranded:
            # 1pt short of the space left, so rounding never tips the pair overleaf; and
            # R170 the gap and provenance line after it are reserved, so a shrunk
            # figure never leaves its crop box and re-hash statement on the next page.
            tail = sum(f.wrap(aW, aH)[1] + f.getSpaceBefore() + f.getSpaceAfter()
                       for f in self.trailing)
            k = (aH - 1 - tail - (self._H - self._h0)) / self._h0
            if k >= self._min:
                self._scale(k)
                self.wrap(aW, aH)
        return super().split(aW, aH)


class _Provenance(Flowable):
    """A paragraph whose text is written when it is laid out, after the figure before it
    has been placed -- so the scale it prints is the scale that figure was drawn at."""

    def __init__(self, text_of, style):
        super().__init__()
        self._text_of, self._style, self._para = text_of, style, None

    @property
    def text(self):
        return f"<font size='6.8'>{er.esc(self._text_of())}</font>"

    def _p(self):
        self._para = Paragraph(self.text, self._style)
        return self._para

    def wrap(self, aW, aH):
        return self._p().wrap(aW, aH)

    def split(self, aW, aH):
        return self._p().split(aW, aH)

    def getSpaceBefore(self):
        return (self._para or self._p()).getSpaceBefore()

    def getSpaceAfter(self):
        return (self._para or self._p()).getSpaceAfter()

    def draw(self):
        self._para.drawOn(self.canv, 0, 0)


def _finding_plain(row):
    d = row.defect
    if d.defect_class == cm.UNCLASSIFIED:
        return f"{row.regions} regions differ with no description returned"
    if d.defect_class == cm.AVAILABILITY:
        return f"the page was not retrieved — {d.checkpoint_value}"
    before = er._value(d.category, d.baseline_value)
    after = er._value(d.category, d.checkpoint_value)
    words = er.category_words(d.category)
    text = (f"{words} {before} → {after}" if before or after
            else f"{words} changed")
    return f"{text} (in full: {row.distinguisher})" if row.distinguisher else text


def matrix_section(model, s, width, number=5, definitions_no=7):
    """§5.6 — one row per page, one column per breakpoint, one glyph per state.

    The supertable. Nothing else competes with it, and it is the only place in the record
    where every comparison appears at once, so a reader can see the SHAPE of the run —
    which pages failed everywhere, which failed at one width only.
    """
    out = [er.section(f"{number}. Page matrix", s, width)]
    bps = sorted({c.breakpoint for c in model.comparisons})
    cells = {(c.page_path, c.breakpoint): c for c in model.comparisons}
    page_url = {c.page_path: c.url_current for c in model.comparisons}

    data = [[Paragraph("Page", s["colhead"])]
            + [Paragraph(er.esc(b), s["colhead"]) for b in bps]]
    for path in model.pages:
        row = [Paragraph(linked(path, page_url.get(path)), s["cell"])]
        for b in bps:
            c = cells.get((path, b))
            state = c.state if c else None
            if state is None:
                row.append(Paragraph("&ndash; not run", ParagraphStyle(
                    "mc-none", parent=s["cell"], textColor=er.RESULT_COLORS[er.ABORTED])))
                continue
            word = rung(state)
            # The cell is where a reader decides to go and look, so it takes them there:
            # the link is to THIS comparison in Applitools, not to the run.
            cell = er.esc(f"{GLYPH.get(word, '?')} {_matrix_word(state)}")
            if c.evidence_url:
                cell = (f'<link href="{er.esc(c.evidence_url)}" '
                        f'color="{er.LINK_HEX}">{cell}</link>')
            # The captures this cell does not report, by Eyes session status.
            cell += "".join(f'<br/><font size="7" color="{MUTED_HEX}">{er.esc(line)}</font>'
                            for line in other_capture_lines(c))
            row.append(Paragraph(cell, ParagraphStyle(f"mc{word}", parent=s["cell"],
                                                      textColor=state_color(state))))
        data.append(row)
    col = (width - 150) / max(len(bps), 1)
    out.append(er.data_table(data, [150] + [col] * len(bps), separators=True))
    out.append(Spacer(1, 4))
    # Resolved through `section_plan`, never written as a literal. `--abridged` renumbers
    # Definitions from 7 to 6, and the renumber reached every heading -- they are emitted
    # from the plan -- while this sentence kept its 7 and printed it directly above the
    # heading "6. Definitions". That is the failure `section_plan`'s docstring warns about.
    others = (" Under a cell's state, the page's other captures at that breakpoint are "
              "listed by the status Applitools returned for each (other capture, "
              f"§{definitions_no}); they do not change the cell."
              if any(getattr(c, "other_captures", None) for c in model.comparisons) else "")
    out.append(_p(f"Every state in this matrix is defined in §{definitions_no}. A page is "
                  "listed once; a cell is one comparison. An empty cell means the run did "
                  "not visit that page at that breakpoint at all — which is different "
                  "from visiting it and failing." + others, s))
    return out


def _matrix_word(state):
    """The cell word. Long states are cut at the em dash — the rung is what the cell needs
    and the full state is on the comparison row of the exported data."""
    if str(state).startswith(NOT_RETRIEVED):
        return str(state).replace("Not retrieved — ", "Not retrieved: ")
    return {cm.BASELINE_ESTABLISHED: "Baseline set",
            cm.DIFFERS_UNRESOLVED: "Differs (no verdict)",
            cm.DIFFERS_REJECTED: "Differs (rejected)",
            cm.NOT_PAIRED: "Pairing not proven",
            cm.NO_CAPTURE: "Not passed, no capture"}.get(state, state)


#: The comparison states that reach the Incomplete rung, in the order the rule names them.
_INCOMPLETE_CAUSES = (cm.NOT_RUN, cm.REDIRECTED, cm.NOT_PAIRED, cm.NO_CAPTURE)


def verdict_rule(model):
    """§7's verdict rule, naming ONLY the rungs this record printed, in ladder order.

    It printed the whole ladder, so a record with nothing but differing rows named
    `Not compared — baseline established` and `Matched`, which it never printed nor
    defined, and never named the state that had made another record Incomplete. Now each
    rung comes from the rows,
    and Incomplete names the states that reached it here."""
    states = [x for c in model.comparisons for x in _row_states(c)]
    rungs = {rung(x) for x in states} | {compare_verdict(model)}
    parts = []
    for word in LADDER:
        if word not in rungs:
            continue
        causes = sorted({x for x in states if rung(x) == INCOMPLETE and x != INCOMPLETE},
                        key=lambda x: (_INCOMPLETE_CAUSES.index(x)
                                       if x in _INCOMPLETE_CAUSES else len(_INCOMPLETE_CAUSES),
                                       str(x)))
        if word == INCOMPLETE and causes:
            word += f" (in this record, from {', '.join(causes)})"
        parts.append(word)
    return ("The record verdict is the least conclusive state across all comparisons. "
            "The states this record printed, least conclusive first: "
            + "; ".join(parts) + ".")


def definitions_section(model, rows, details, s, width, number=7,
                        vendor_status=None):
    """§5.7 — every word the record uses, defined in the record. The PDF travels alone."""
    out = [er.section(f"{number}. Definitions", s, width)]
    out.append(_p("Every term this record uses, including Applitools' own words where "
                  "this record narrows them. Only terms this record printed, on these pages "
                  "or in the CSV export of the same comparisons, are listed \u2014 "
                  "followed by the words a requirement is commonly "
                  "written in that this record does not use, and, where it reports "
                  "something in their place, what that is. " + er.esc(verdict_rule(model)),
                  s))
    data = [[Paragraph(h, s["colhead"]) for h in ("Term", "Kind", "Meaning")]]
    for term, kind, meaning in terms_used(model, rows, details, vendor_status):
        data.append([Paragraph(f"<b>{er.esc(term)}</b>", s["cell"]),
                     Paragraph(er.esc(kind), s["cell"]),
                     Paragraph(er.esc(meaning), s["cell"])])
    out.append(er.data_table(data, [116, 74, width - 190], separators=True))
    return out


# --- The document -----------------------------------------------------------------------------

def _title(meta):
    """This document's title, which is never the execution record's.

    The bundle carries one title, written for the record `execution_report.py` builds. Two
    different documents over one run must not share a name: a reader with both in a folder
    has only the title to tell them apart.
    """
    title = str(meta.get("title") or "Page comparison report")
    if "Execution Report" in title:
        return title.replace("Execution Report", "Page Comparison Report")
    if "page comparison" in title.lower():
        return title
    return f"{title} — Page Comparison Report"


def prose_styles(s):
    """This document's own measure. "the blurbs look centered."

    Nothing is centered — every style is TA_LEFT. `s["body"]` carries leftIndent=92 and
    rightIndent=90, and a near-symmetric inset under a section rule drawn at FULL width
    reads as a narrow block floating inside a wider one. So the fix is the left edge, not
    the alignment: the indent MOVES to the right rather than disappearing, because the 92pt
    on the left is what buys the ~77-character measure at Times 10.5. Drop it outright and
    the line runs to ~95 characters — no longer centered, and harder to read than before.

    Restyled on a COPY. `er.build_styles` is shared with the sealed execution record, whose
    prose sits on the CONTENT_X alignment line its own layout comment calls the record's
    structural signature; this document is not that document and does not restyle it.
    """
    s = dict(s)
    for key in ("body", "lead"):
        base = s[key]
        s[key] = ParagraphStyle(f"cmp-{key}", parent=base, leftIndent=0,
                                rightIndent=base.leftIndent + base.rightIndent)
    return s


def abridged_note(rows, s, width):
    """What an abridged copy must say about itself, where the reader meets it.

    `register_rows` reasons that the PDF travels alone, so a row it omits is a row the
    sealed record does not carry. That makes an abridged copy a DIFFERENT record, not a
    view of this one — and it is locked and hashed exactly like the complete one, so
    nothing downstream can tell them apart. It says so on page 1, with the count, or the
    omission is silent in the one artefact that exists to make omissions visible.
    """
    # Separated from the fact list above it, which it sat flush against -- it reads as a
    # sixth fact there, where it is a statement about the whole document.
    return [Spacer(1, 9),
            _p(f"<b>This is an abridged copy.</b> The complete record also carries the "
               f"defect register \u2014 all {len(rows)} defects, one line each, with the "
               f"id that identifies each in a later run. Nothing above is changed by its "
               f"absence, but a row this copy omits is a row it does not carry: rebuild "
               f"from the same bundle without <font face='Courier' size='8'>--abridged"
               f"</font> for the complete record. Both are built from the bundle whose "
               f"digest is printed in the provenance below.", s),
            # The findings below still print "Row 50", and the register that would show
            # rows 1..49 is the thing this copy drops. The number is worth keeping -- it is
            # how a reader joins this copy to the complete record and to `defects.csv`'s
            # `figure_ref` -- so the copy says what it is instead of dropping it.
            _p(f"<b>Row</b> and <b>Figure</b> numbers below are positions in that complete "
               f"register, of {len(rows)}, so they are not contiguous here: only the "
               f"defects that earned a detail block appear, each keeping the number it "
               f"carries in the complete record.", s),
            Spacer(1, 4)]


def build_story(model, bundle, s, width, figures_dir, drawn, weeds=True):
    """Every flowable of the record, in reading order, driven by `section_plan`.

    Extracted from `make_pdf` so the ORDER is testable without building a PDF. It was
    inlined with its numbers written as literals ("4. Defect register"), which let a correct
    plan and a wrong page order coexist — the same shape of defect as a green suite over a
    fixed owner password, and invisible from both the source and the test count.
    """
    s = prose_styles(s)
    meta = bundle.get("report") or {}
    result = (bundle.get("run") or bundle).get("result") or {}
    rows = register_rows(model)
    details = detail_rows(rows)
    issued = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    story = [Paragraph(er.esc(_title(meta)), s["title"])]
    if meta.get("subtitle"):
        story.append(Paragraph(er.esc(meta["subtitle"]), s["subtitle"]))
    story.append(Spacer(1, 10))
    story.append(er.fact_list([
        ("Run", er.esc(result.get("name") or "Not reported")),
        ("Run id", er.esc(result.get("id") or "Not reported")),
        ("Date run", er.esc(er.fmt_ts(result.get("started_at")))),
        ("Application", er.esc(result.get("application") or "Not reported")),
        ("Issued", er.esc(issued)),
    ], s, width))
    if not weeds:
        story += abridged_note(rows, s, width)

    register_no = section_number("Defect register", weeds=weeds)
    emit = {
        "Conclusion": lambda n: [er.section(f"{n}. Conclusion", s, width)]
                                + conclusion_section(model, bundle, s, width, rows,
                                                     register_no=register_no),
        "Scope and method": lambda n: scope_section(model, s, width, number=n),
        "Exceptions": lambda n: exceptions_section(model, s, width, number=n),
        "Findings in detail": lambda n: detail_section(model, rows, s, width, figures_dir,
                                                       drawn, number=n),
        "Page matrix": lambda n: matrix_section(
            model, s, width, number=n,
            definitions_no=section_number("Definitions", weeds=weeds)),
        "Defect register": lambda n: register_section(rows, s, width, number=n,
                                                      model=model),
        "Definitions": lambda n: definitions_section(model, rows, details, s, width,
                                                     number=n,
                                                     vendor_status=result.get("status")),
    }
    for number, name in section_plan(weeds=weeds):
        # A heading alone at the foot of a page announces a section and delivers nothing.
        # Asked for, rather than bound with `KeepTogether`, because the flowable after a
        # heading is often a whole table: binding a heading to a tall unit is what left
        # six of one run's findings pages 36-41% blank once already (see
        # `MAX_FIGURE_H`). A conditional break asks only for enough room to be worth
        # starting and leaves the body free to break where it needs to.
        story.append(CondPageBreak(SECTION_OPENING))
        story += emit[name](number)

    story.append(CondPageBreak(1.5 * inch))
    story += er.provenance_flowables(meta, bundle, s, width, inherit=False,
                                     extra=provenance_lines(model, len(drawn)))
    return story


def provenance_lines(model, n_drawn):
    """This record's own provenance. The bundle's `report.provenance` is the EXECUTION
    record's and four of its six paragraphs are false here; see
    tests/test_compare_provenance.py for which, and why each one misleads.

    Since C1c a comparison with no capture is read from its
    checkpoint step's status, and the CSV export prints the step link and the browser
    version -- all three from GET /api/step-executions, so the record says so rather than
    "no per-step outcomes and no browser version"."""
    supplied = []
    if any(c.evidence_image for c in model.comparisons):
        supplied.append("the screens the figures are cropped from")
    supplied.append("each checkpoint step's status and HTTP status")
    csv = "the CSV export's"
    if any(c.evidence_url for c in model.comparisons):
        supplied.append(f"the per-step link in {csv} evidence_url")
        csv = "its"
    if any(c.browser_version for c in model.comparisons):
        supplied.append(f"the browser version in {csv} browser_version column")
    listed = (supplied[0] if len(supplied) == 1
              else ", ".join(supplied[:-1]) + ", and " + supplied[-1])
    return [
        "Run metadata is taken verbatim from the Get Results API response for the run id "
        "shown. This is a page comparison record: it reports one reading per page and "
        "breakpoint rather than an outcome for every step, and every figure in it is "
        "cropped from a comparison image rather than from a before/after context screen.",
        "This record was generated by src/compare_report.py from the run bundle whose "
        "digest is printed below. The register, the exceptions and the matrix are derived "
        "from that bundle alone; nothing in this record was entered by hand.",
        f"Figures are cropped from the comparison images in that bundle. Each source "
        f"image was re-hashed against the digest recorded when it was composed before "
        f"being cropped, and every figure prints its own crop box. {n_drawn} "
        f"figure{'s were' if n_drawn != 1 else ' was'} embedded.",
        f"GET /api/step-executions, which Applitools does not document, supplied {listed}. "
        "It is reconnaissance, not a supported contract, and may change without notice.",
    ]


def make_pdf(model, bundle, path, arms=None, banner=None, weeds=True, record_path=None):
    """Eight sections, in §5's order. Sections 1, 3 and 4 are the report; the rest is
    back matter, and the page order says so. `record_path` is the name the record will
    finally carry when `path` is a staging name; the figures folder is named after it."""
    s = er.build_styles()
    meta = bundle.get("report") or {}
    result = (bundle.get("run") or bundle).get("result") or {}
    margin = 0.7 * inch
    width = letter[0] - 2 * margin
    rows = register_rows(model)
    details = detail_rows(rows)
    figures_dir = os.path.join(os.path.dirname(os.path.abspath(record_path or path)) or ".",
                               os.path.splitext(os.path.basename(record_path or path))[0]
                               + "-figures")
    drawn = []

    title = _title(meta)
    # The bundle's footer was written for the EXECUTION record ("Execution record —
    # generated from Get Results API data") and this is not that document. A record that
    # misnames itself on every page teaches the reader to distrust the words on it, and
    # this one shares a bundle, a generator and a house style with the record it is not.
    footer = "Page comparison record — generated from Applitools Autonomous run data"
    doc = BaseDocTemplate(path, pagesize=letter, leftMargin=margin, rightMargin=margin,
                          topMargin=margin, bottomMargin=0.75 * inch, title=title,
                          author=meta.get("author", "Applitools Autonomous"),
                          subject="Page comparison record",
                          creator="Applitools Autonomous page-comparison-report generator")

    def decorate(canvas, _doc):
        canvas.saveState()
        if banner:
            canvas.setFont("Helvetica-Bold", 7.5)
            canvas.setFillColor(er.RESULT_COLORS[er.NOT_REPORTED])
            canvas.drawString(margin, letter[1] - margin + 16, banner)
        canvas.setStrokeColor(er.RULE_HEAVY)
        canvas.setLineWidth(0.5)
        canvas.line(margin, 0.62 * inch, letter[0] - margin, 0.62 * inch)
        canvas.setFont("Helvetica", 7.3)
        canvas.setFillColor(er.MUTED)
        canvas.drawString(margin, 0.47 * inch, footer)
        canvas.drawRightString(letter[0] - margin, 0.47 * inch,
                               f"Page {canvas.getPageNumber()}")
        canvas.restoreState()

    doc.addPageTemplates([PageTemplate(
        id="main",
        frames=[Frame(margin, 0.75 * inch, width, letter[1] - margin - 0.75 * inch,
                      id="f", leftPadding=0, rightPadding=0, topPadding=0,
                      bottomPadding=0)],
        onPage=decorate)])

    story = build_story(model, bundle, s, width, figures_dir, drawn, weeds=weeds)
    doc.build(story)
    return {"pages": doc.page, "rows": len(rows), "details": len(details),
            "figures": len(drawn), "figure_refs": figure_refs(rows)}


# --- CLI ---------------------------------------------------------------------------------------

#: One parser for the flag both CLIs take — see `compare_export.parse_arms`.
parse_arms = ce.parse_arms


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", help="a run bundle assembled by src/fetch_run.py")
    ap.add_argument("-o", "--output", default="page-comparison-report.pdf", help="the PDF to write (default: page-comparison-report.pdf)")
    ap.add_argument("--arms", default=None, metavar="HOST=ROLE,...",
                    help="declare which host is production and which is migrated. No "
                         "Applitools payload names an estate role, so without this the "
                         "record names only what it observed — baseline and current.")
    ap.add_argument("--csv-dir", default=None, metavar="DIR",
                    help="write the three CSVs of §4 into DIR instead of beside the PDF")
    ap.add_argument("--no-csv", action="store_true",
                    help="do not write the CSVs. They ship with the record by default "
                         "because R2 and R3 both require CSV export in as many words.")
    ap.add_argument("--owner-password", default=None,
                    help=f"PDF owner password. Defaults to ${er.OWNER_PASSWORD_ENV} if "
                         "set, otherwise a random one discarded at the end of the build.")
    ap.add_argument("--abridged", action="store_true",
                    help="omit the defect register \u2014 the complete per-defect "
                         "enumeration. The overview, the findings with their figures, the "
                         "matrix and the definitions are all kept. An abridged copy says "
                         "so on page 1 and prints the count it omitted; it is a different "
                         "record, not a view of the complete one.")
    ap.add_argument("--no-lock", action="store_true",
                    help="write the PDF unencrypted, with no owner password: nothing stops it being edited")
    return ap


def csv_dir_for(args):
    """Where the CSVs go, or None to skip them.

    They ship WITH the record. R2 and R3 both require CSV export in as many words, so a
    flag the operator has to know about is the wrong default: a record built without it
    is indistinguishable afterwards from one the tool could not export, and that is the
    reading a customer takes. `--csv-dir` redirects them, `--no-csv` declines them, and
    doing nothing puts them beside the PDF.
    """
    if args.no_csv:
        return None
    return args.csv_dir if args.csv_dir else os.path.dirname(args.output)


def main():
    args = build_parser().parse_args()
    with open(args.input, "rb") as fh:
        raw = fh.read()
    bundle = json.loads(raw.decode("utf-8"))
    bundle["_source_digest"] = hashlib.sha256(raw).hexdigest()

    model = cm.build(bundle, parse_arms(args.arms))
    owner_password = owner_source = None
    if not args.no_lock:
        owner_password, owner_source = er.resolve_owner_password(args.owner_password)
    built, digest = er.publish(
        lambda path: make_pdf(model, bundle, path, weeds=not args.abridged,
                              banner=(bundle.get("report") or {}).get("banner"),
                              record_path=args.output),
        args.output, owner_password)

    csv_dir = csv_dir_for(args)
    if csv_dir is not None:
        # The same figure references the PDF printed, so a reader triaging the register in
        # Excel can reach the picture that shows the row they picked.
        for p in ce.write_all(model, csv_dir or ".",
                              prefix=os.path.splitext(os.path.basename(args.output))[0],
                              figure_refs=built["figure_refs"]):
            print(f"  csv: {p}")

    print(f"wrote {args.output}  [{built['pages']} pages]"
          + ("  ABRIDGED — register omitted" if args.abridged else ""))
    print(f"  {len(model.comparisons)} comparisons, {built['rows']} defects, "
          f"{built['details']} detail blocks, {built['figures']} figures")
    print(f"  verdict: {compare_verdict(model)}")
    if model.unplaced or model.duplicate_captures:
        print(f"  NOTE: {model.unplaced} steps could not be placed, "
              f"{model.duplicate_captures} observations dropped as duplicates — "
              "both are stated in §3.", file=sys.stderr)
    if args.no_lock:
        print("  locked: no")
    elif owner_source == "random":
        print("  locked: yes (AES-256) — owner password was random for this build and "
              "has been discarded; rebuild from the bundle to reissue")
    else:
        print(f"  locked: yes (AES-256) — owner password from {owner_source}")
    print(f"  sha256: {digest}")


if __name__ == "__main__":
    main()
