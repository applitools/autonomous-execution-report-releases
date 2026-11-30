"""The protocol format: the compact execution record, and `execution_report.py`'s default.

Laid out like the original protocol-format record (one run): a plain header, one tally row,
a Step | Verification | Result table, then compact back matter -- Issues reported by
Applitools, Deviations, Definitions, Record provenance and the integrity digest. There is
no Screen index ('superfluous'): each embedded screen prints its full
SHA-256 and re-hash verdict on its own verification line, and Deviations counts the
screens that are not embedded.
About four pages for a 20-step custom flow, where the full record (`--format full`) runs
to twenty.

Nothing here decides an outcome. Every row status, the tally, the record verdict, the
screen digests and the deviations come from the same model the full record reads
(`execution_report.collect`, `record_verdict`, `record_visits.deviations`); this module
only chooses what to print and how compactly. The three honesty rules hold unchanged: each
row prints the basis that established its result, did-not-run is never counted as a pass,
and every embedded screen carries its re-hash verdict.
"""
import re

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    BaseDocTemplate, CondPageBreak, Frame, Image, KeepTogether, PageTemplate, Paragraph,
    Preformatted, Spacer, Table,
)

import execution_report as er
import flow_view
import step_values
from execution_report import (
    PASS, FAIL, UNRESOLVED, ABORTED, SKIPPED, PASS_OR_SKIPPED, INDETERMINATE, NOT_REPORTED,
    esc,
)

#: The tally's fixed columns, always printed (a zero is a fact too), in reading order.
#: Not reported is fixed too: a reader checking that every row has an outcome needs to see
#: the zero, not infer it from an absent column.
TALLY_FIXED = [PASS, FAIL, UNRESOLVED, SKIPPED, ABORTED, NOT_REPORTED]
#: States the tally prints only when a row holds them.
TALLY_OPTIONAL = [PASS_OR_SKIPPED, INDETERMINATE]

#: A result cell is tinted as well as worded and glyphed, as the 14 Sep record was. The
#: word and glyph carry it in greyscale; the tint only speeds the colour reader's scan.
RESULT_TINT = {
    PASS: colors.HexColor("#e5f2ea"),
    FAIL: colors.HexColor("#f8e0e0"),
    UNRESOLVED: colors.HexColor("#fbeed8"),
    ABORTED: colors.HexColor("#ececec"),
    SKIPPED: colors.HexColor("#ececec"),
    PASS_OR_SKIPPED: colors.HexColor("#e9f0ec"),
    INDETERMINATE: colors.HexColor("#f7efd6"),
    NOT_REPORTED: colors.HexColor("#f7efd6"),
}

#: A context capture beside a step: small, it is a reminder of the screen, not a finding.
THUMB_MAX_H = 2.3 * inch
#: A comparison is the finding: as wide as the column and as tall as a page allows.
DIFF_MAX_H = 7.4 * inch
#: How many of a comparison's difference lines the caption lists before counting the rest.
DIFF_LINES = 4
#: The three ways a comparison with a baseline arm is drawn.
#: 'crop': each pair cut to the finding its caption names, side by side, at half
#: size or more -- what the reader needs to see what to fix. 'shrink': every area of
#: differing regions whole, side by side, scaled to fit. 'stack' (default): the crop's boxes,
#: baseline above checkpoint at the full text width.
DIFF_LAYOUTS = ("crop", "shrink", "stack")
DEFAULT_DIFF_LAYOUT = "stack"

BASIS_WORDS = ("Reported", "Attributed", "Derived", "Observed")
_BASIS_RE = re.compile(r"\b(" + "|".join(BASIS_WORDS) + r"):")

#: Words this format prints that the shared DEFINITIONS table does not define.
PROTOCOL_DEFINITIONS = [
    ("Total", "tally",
     "Rows in the Step detail table: one per UI step, with a reusable flow counted once as "
     "the single row that rolls it up. Every tally cell counts these rows and nothing else."),
    ("Applitools status", "source",
     "The run status Applitools returned for this run, printed unchanged."),
    ("Record verdict", "verdict",
     "This record's own reading of the run, derived from the step results and printed "
     "beside the Applitools status, never instead of it. The least conclusive state wins: "
     "Incomplete, then Failed, then Unresolved, then Baseline established, then Passed."),
    ("Reconciliation", "source",
     "Applitools' own aggregate counts for the run, printed so they can be checked against "
     "this record. They count executed steps and captured screens, not rows of the Step "
     "detail table, so they need not equal the tally."),
]


# ---------------------------------------------------------------- screens

def _cap(sh):
    return str(sh.get("capture") or "").lower()


def _pick(shots):
    """The one screen a row shows: its comparison where it has one, else the screen the
    step left behind (its last `after`), else the last screen it captured."""
    with_file = [sh for sh in shots if sh.get("file")]
    for want in ("diff", "after"):
        hits = [sh for sh in with_file if _cap(sh) == want]
        if hits:
            return hits[0] if want == "diff" else hits[-1]
    return with_file[-1] if with_file else None


def _wanted(row):
    return (str(row.get("step_type") or "").strip().lower() == "checkpoint"
            or row.get("status") in (FAIL, UNRESOLVED))


def mark_protocol_screens(methods, selection):
    """`execution_report.mark_screens`, narrowed for the compact format under `after`.

    Under the default `after`, a screen is embedded ONLY on an image check (checkpoint)
    and on a row that failed or is unresolved -- the rows where the picture is the
    evidence -- and one screen per row: the comparison where the row has one, else the
    screen the step left behind. Every other selection (`all`, `main`, `none`, a step
    list) is exactly `mark_screens`. A screen that is not embedded is never silent:
    Deviations counts it, and its step's number links to it in Applitools.
    """
    sel = er.mark_screens(methods, selection)
    if selection != "after":
        return sel
    rendered = 0
    for m in methods:
        for r in m.get("rows") or []:
            shots = r.get("shots") or []
            for sh in shots:
                sh["render"] = False
            if _wanted(r):
                pick = _pick(shots)
                if pick is not None:
                    pick["render"] = True
                    rendered += 1
    sel["rendered"] = rendered
    sel["label"] = ("after — on image checks and on failed or unresolved steps, the "
                    "screen the step left behind (the comparison, where there is one)")
    return sel


def _screen_verdict(sh):
    """(word, red?) for one screen, the same four outcomes the full record's Screen index
    prints."""
    if er.digest_mismatch(sh):
        return "MISMATCH", True
    if sh.get("alert"):
        return "Mapping error", True
    if sh.get("digest_verdict") in (None, "verified") and sh.get("file"):
        return "Verified", False
    return "Not checked", False


def _compact_screen_line(sh):
    word, bad = _screen_verdict(sh)
    if bad:
        return f'<font size="7.4" color="#a41414"><b>{esc(sh.get("note") or word)}</b></font>'
    digest, _raw = er._screen_digest(sh)
    if _cap(sh) == "diff":
        what = "Comparison image verified" if word == "Verified" else "Comparison image not checked"
        tail = "; digest of the composed export" if word == "Verified" else ""
        return (f'<font size="7" color="#5b5b5b">{what} (SHA-256 {_full_digest(digest)}'
                f'{tail})</font>')
    what = "Screen verified" if word == "Verified" else "Screen not checked"
    return f'<font size="7" color="#5b5b5b">{what} (SHA-256 {_full_digest(digest)})</font>'


def _full_digest(digest):
    """The whole SHA-256, in a fixed-width face so the auditor can read it off the page and
    compare it character by character. This line is where the record carries it."""
    if not digest or digest == "—":
        return "no digest"
    return f'<font name="Courier" size="6.6">{esc(digest)}</font>'


#: Each drawn image sits in a thin grey border with this much padding inside it (the product owner
#: 2026-10-27: the images were crunched against the text and each other).
IMG_PAD = 3  # pt between an image and its border
FRAME_HEX = "#9a9a9a"


def _framed(img, align="LEFT"):
    """`img` in a one-cell table whose border hugs it: a box the width of the column around
    a narrow crop would leave a white field inside the frame."""
    t = Table([[img]], colWidths=[img.drawWidth + 2 * IMG_PAD],
              rowHeights=[img.drawHeight + 2 * IMG_PAD], hAlign=align,
              style=[("BOX", (0, 0), (0, 0), 0.6, colors.HexColor(FRAME_HEX)),
                     ("LEFTPADDING", (0, 0), (0, 0), IMG_PAD),
                     ("RIGHTPADDING", (0, 0), (0, 0), IMG_PAD),
                     ("TOPPADDING", (0, 0), (0, 0), IMG_PAD),
                     ("BOTTOMPADDING", (0, 0), (0, 0), IMG_PAD),
                     ("VALIGN", (0, 0), (0, 0), "TOP")])
    return t


def _image(sh, max_w, max_h):
    """The screen drawn to fit `max_w` x `max_h` including its frame and padding."""
    iw, ih = ImageReader(sh["file"]).getSize()
    dw, dh, scale = er.screen_size(iw, ih, max_w - 2 * IMG_PAD, max_h - 2 * IMG_PAD)
    return Image(sh["file"], width=dw, height=dh), scale, iw, ih


# ---------------------------------------------------------------- rows

def basis_line(row):
    """One short grey line: what established this row's result, and the facts that
    qualify it. Read from the row's own detail; nothing is re-derived."""
    detail = str(row.get("detail") or "")
    m = _BASIS_RE.search(detail)
    bits = [m.group(1) if m else NOT_REPORTED]
    ml = re.search(r"Match level: (\w+)", detail)
    if ml:
        bits.append(f"match level {ml.group(1)}")
    code = row.get("status_code")
    try:
        if code is not None and int(code) >= 400:
            bits.append(f"HTTP {int(code)}")
    except (TypeError, ValueError):
        bits.append(f"code {code}")
    roll = re.search(r"expanded into (.+?) executed step\(s\)", detail)
    if roll:
        bits.append(rollup_words(row, detail, roll.group(1)))
        miss = re.search(r"Steps that did not pass: (.+?)\. This row", detail)
        if miss:
            text = miss.group(1)
            bits.append(text if len(text) <= 90 else text[:89] + "…")
        note = skip_note(detail)
        if note:
            bits.append(note)
    return " · ".join(bits)


def skip_note(detail):
    """The not-counted navigate sentence(s) for a row's detail, or None. Shared by the
    PDF's basis line and the flow page so both word it the same."""
    # record_verdict.ignorable_navigate_skips left this skip out of the row's result.
    notes = [f"step {n} navigate skipped, not counted: every other step in this flow ran"
             for n in re.findall(r"Navigate step (\S+) was skipped and is not counted",
                                 str(detail or ""))]
    return " · ".join(notes) if notes else None


def rollup_words(row, detail, kids):
    """'rolls up positions 2–6: 4 passed, 1 skipped' -- every position the row spans.

    The shared detail counts only the steps INSIDE the flow ('3 passed, 1 skipped'); the
    row's id spans the flow step too, whose own outcome the per-step record states
    separately. Counting four of five positions let the row disagree with Applitools' NLP
    totals on page 1, so the flow step's outcome is added in."""
    counts = {}
    for n, word in re.findall(r"(\d+) (\w+)", kids):
        counts[word] = counts.get(word, 0) + int(n)
    own = re.search(r"records this step as '(\w+)'", detail)
    if own:
        counts[own.group(1)] = counts.get(own.group(1), 0) + 1
    where = f"positions {row.get('id')}" if row.get("id") else "its positions"
    if not own:
        where += " (the flow step's own outcome is not reported)"
    return f"rolls up {where}: " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))


def _flow_name(row):
    m = re.match(r'\s*run\s+"([^"]+)"', str(row.get("text") or ""), re.I)
    return m.group(1) if m else f"row {row.get('id')}"


def _row_causes(row):
    """What one row contributes to the verdict, in the step numbers the reader sees: a
    roll-up row names the step inside it that did not pass, not the whole span."""
    detail = str(row.get("detail") or "")
    inner = re.search(r"Steps that did not pass: (.+?)\. This row", detail)
    if inner:
        return [f"step {n} (in {_flow_name(row)}) {word}"
                for n, word in re.findall(r"step (\S+) (\w+)", inner.group(1))]
    return [f"step {row.get('id')} {str(row.get('status')).lower()}"]


def verdict_driver(model, verdict):
    """The rows that set the record verdict, e.g. 'step 3 (in Login) skipped'. None when
    no row does (an empty run, or totals that conflict with the rows): the verdict word
    then stands with its definition alone, rather than with a cause that was not it."""
    from record_verdict import INCOMPLETE_STATES, page_not_served
    rows = [r for m in model["methods"] for r in m["rows"]]
    if verdict == "Incomplete":
        hit = [r for r in rows if r.get("status") in INCOMPLETE_STATES]
        causes = [c for r in hit for c in _row_causes(r)]
        causes += [f"step {r.get('id')} page not served (HTTP {r.get('status_code')})"
                   for r in rows if r not in hit and page_not_served(r)]
    elif verdict in ("Failed", "Unresolved"):
        want = FAIL if verdict == "Failed" else UNRESOLVED
        ids = [str(r.get("id")) for r in rows if r.get("status") == want]
        if not ids:
            return None
        word = want.lower()
        causes = [(f"step {ids[0]} " if len(ids) == 1 else
                   "steps " + ", ".join(ids[:-1]) + f" and {ids[-1]} ") + word]
    else:
        return None
    if not causes:
        return None
    if len(causes) > 3:
        causes = causes[:3] + [f"{len(causes) - 3} more"]
    return "; ".join(causes)


#: The protocol record's Incomplete: the shared wording names states ('skipped-or-pass',
#: 'indeterminate') this record defines only when a row holds them.
INCOMPLETE_MEANING = ("At least one step was Skipped or Aborted, or the data does not "
                      "establish its outcome; the record cannot claim full execution. Page 1 "
                      "names the step.")


def _result_cell(word, s):
    return er.status_cell(word, s)


# ---------------------------------------------------------------- step values

#:: a passing step's value blocks go to the appendix, not under its row.
IN_PLACE_FOR_PASS = False
APPENDIX_TITLE = "Appendix: step values"
_GREY = '<font size="7" color="#5b5b5b">'


def _inner_entry(entry):
    """An inner step prints its values in the appendix only, so it carries no Ran as."""
    if not entry:
        return None
    entry = dict(entry, ran_as=None)
    return entry if entry["lines"] or entry["blocks"] else None


def _row_values(method, row, by_step):
    """(the row's own entry, [(ui_step, entry)] of the steps inside it that carry values). Nothing when the test's
    rows cannot be matched to executed steps; inner steps only on a row flow_view reads as a reusable flow."""
    by_step = step_values.for_method(method, by_step)
    lo, hi = flow_view._span(row.get("id"))
    if lo is None or not by_step:
        return None, []
    tid = method.get("test_id")
    span = range(lo + 1, hi + 1) if flow_view.is_flow_row(row) else ()
    inner = [(n, _inner_entry(by_step.get((tid, n)))) for n in span]
    # The row prints its own authored text, so its stated Set lines go; an inner step's text is never printed
    # here, so its stated lines stay and reach the appendix.
    return step_values.without_stated(by_step.get((tid, lo))), [(n, e) for n, e in inner if e]


def _in_place(row):
    return row.get("status") != PASS or IN_PLACE_FOR_PASS


def _was_cut(entry):
    return any(step_values.cut_block(b["text"])[1] for b in entry.get("blocks") or [])


class _ContinuedBlock(Preformatted):
    """A value block that, split across a page, heads its next part with `head`: the reader on the
    next page never meets orphan lines of a value without knowing whose value they are."""

    def __init__(self, text, style, head):
        super().__init__(text, style)
        self._head = head

    def split(self, availWidth, availHeight):
        parts = super().split(availWidth, availHeight)
        if len(parts) != 2:
            return parts
        rest = _ContinuedBlock("\n".join(parts[1].lines), parts[1].style, self._head)
        return [parts[0], self._head(), rest]


def _value_block(b, s, text, step=None, width=None):
    """One value block, labelled with its own source: never left to a summary line to attribute. Given the
    `step` head (the appendix), a block split across pages repeats that head with "(continued)", and its label
    keeps with the block's first lines: with less room than that left, the label opens the next
    page, never ending this one above a block that starts bare overleaf."""
    mono = ParagraphStyle("values-mono", parent=s["cell"], fontName="Courier", fontSize=7, leading=8.4)
    label = Paragraph(f'{_GREY}{esc(b["label"])}, {step_values.REPORTED}</font>', s["cell"])
    if step is None:
        return [label, Preformatted(text, mono)]
    head = f'{step} {b["label"]} (continued), {step_values.REPORTED}'
    first = min(2, max(1, len(text.split("\n"))))
    keep = label.wrap(width, 10 ** 6)[1] + label.getSpaceAfter() + mono.spaceBefore + first * mono.leading
    return [CondPageBreak(keep), label,
            _ContinuedBlock(text, mono, lambda: Paragraph(f"{_GREY}{esc(head)}</font>", s["cell"]))]


def _summary_paras(entry, s):
    out = []
    if entry.get("lines"):
        out.append(Paragraph(_GREY + "<br/>".join(esc(ln) for ln in entry["lines"])
                             + f" ({step_values.REPORTED})</font>", s["cell"]))
    if entry.get("ran_as"):
        out.append(Paragraph(f'{_GREY}Ran as: {esc(entry["ran_as"])} ({step_values.REPORTED})</font>',
                             s["cell"]))
    return out


def row_value_flowables(method, row, by_step, s, several=False):
    """What a row prints of its step values, under its Verification text. In a record of `several` tests a
    pointer names the test, as the appendix head does."""
    own, inner = _row_values(method, row, by_step)
    where = f' (in {esc(method.get("id") or method.get("test_id"))})' if several else ""
    out = []
    if own:
        out += _summary_paras(own, s)
        n = f'{own["ui_step"]}{where}'
        if own["blocks"] and _in_place(row):
            for b in own["blocks"]:
                kept, cut = step_values.cut_block(b["text"])
                out += _value_block(b, s, kept)
                if cut:
                    out.append(Paragraph(f'{_GREY}continued in Appendix: step {n} {esc(b["name"])} '
                                         f'({b["bytes"]} bytes, full)</font>', s["cell"]))
        elif own["blocks"]:
            out.append(Paragraph(f"{_GREY}values in Appendix: step {n}</font>", s["cell"]))
    if inner:
        out.append(Paragraph(f'{_GREY}values: steps {", ".join(str(n) for n, _e in inner)}{where} — see Appendix</font>',
                             s["cell"]))
    return out


def _rows_by_key(model, by_step):
    """{(test_id, ui_step): (test order, row, is_inner)} for every step whose values a row prints."""
    out = {}
    for t, m in enumerate(model["methods"]):
        for r in m["rows"]:
            own, inner = _row_values(m, r, by_step)
            if own:
                out[(m.get("test_id"), own["ui_step"])] = (t, r, False)
            for n, _e in inner:
                out[(m.get("test_id"), n)] = (t, r, True)
    return out


def appendix_entries(by_step, rows_by_key, in_place_for_pass):
    """The steps whose values the appendix holds, in test then ui_step order: every inner step with values, a
    passing step's blocks (unless printed in place), and a step whose block was cut in place."""
    out = []
    for key, (t, row, inner) in rows_by_key.items():
        entry = by_step.get(key)
        if inner:
            entry = _inner_entry(entry)
            if entry:
                out.append({"order": (t, key[1]), "test_id": key[0], "entry": entry})
            continue
        entry = step_values.without_stated(entry)
        if not entry or not entry["blocks"]:
            continue
        in_place = row.get("status") != PASS or in_place_for_pass
        if not in_place or _was_cut(entry):
            out.append({"order": (t, key[1]), "test_id": key[0], "entry": entry})
    return sorted(out, key=lambda e: e["order"])


def appendix_section(entries, model, s, width):
    """Appendix: step values -- each step's summary lines and every full block, never cut."""
    if not entries:
        return []
    names = {m.get("test_id"): m.get("id") for m in model["methods"]}
    several = len(model["methods"]) > 1
    out = [CondPageBreak(1.5 * inch), er.section(APPENDIX_TITLE, s, width),
           Paragraph("The full values of the steps whose values are not printed in full under their row, "
                     f"{step_values.REPORTED}. This record re-runs and re-derives nothing.", s["small"])]
    for e in entries:
        entry = e["entry"]
        head = f'Step {entry["ui_step"]}' + (f' (in {names.get(e["test_id"]) or e["test_id"]})' if several else "")
        # Ran as prints under the row only, never repeated here.
        block = [Spacer(1, 4), Paragraph(f"<b>{esc(head)}</b>", s["cell"])] + _summary_paras(dict(entry, ran_as=None), s)
        for b in entry["blocks"]:
            block += _value_block(b, s, step_values.cut_block(b["text"], limit=10 ** 9)[0], step=head, width=width)
        out += block
    return out


def printed_value_entries(model, by_step):
    """Every entry the record prints (under a row or in the appendix), for the Definitions table."""
    out = []
    for m in model["methods"]:
        for r in m["rows"]:
            own, inner = _row_values(m, r, by_step)
            out += ([own] if own else []) + [e for _n, e in inner]
    return out


def step_table(method, s, width, drawn, layout=DEFAULT_DIFF_LAYOUT, values=None, several=False):
    """The step table as flowables. A comparison is drawn at the full text width BELOW
    its row, figure and caption kept together, and the table resumes after it: drawn
    inside the Verification cell it had to be either too small to read or a row taller
    than a page, which split the figure from its caption."""
    cols = ["Step", "Verification", "Result"]
    widths = [0.5 * inch, width - 1.6 * inch, 1.1 * inch]
    max_w = widths[1] - 16  # the cell's 8 pt side paddings (er.data_table_style)
    head = [Paragraph(esc(c), s["colhead"]) for c in cols]
    out, data, extra = [], [head], []

    def flush():
        nonlocal data, extra
        if len(data) > 1:
            out.append(er.data_table(data, widths, separators=True, extra=extra,
                                     cls=er.StepTable, splitInRow=1))
        data, extra = [head], []

    for r in method["rows"]:
        verif = [Paragraph(esc(r["text"]) + f'<br/><font size="7" color="#5b5b5b">'
                           f'{esc(basis_line(r))}</font>', s["cell"])]
        if values:
            verif += row_value_flowables(method, r, values, s, several)
        figures = []
        for sh in r.get("shots") or []:
            word, bad = _screen_verdict(sh)
            if sh.get("render") and sh.get("file"):
                is_diff = _cap(sh) == "diff"
                pair = None
                if is_diff:
                    try:
                        pair = pair_figures(sh, r["id"], width, s, drawn, layout)
                    except Exception:     # fall back to the single composed image
                        pair = None
                if pair:
                    verif.append(Paragraph(
                        f'<font size="7" color="#5b5b5b">Applitools comparison drawn below '
                        f'this row, baseline {"above" if layout == "stack" else "beside"} checkpoint'
                        f'{(" (" + esc(sh["environment"]) + ")") if sh.get("environment") else ""}.'
                        '</font>', s["cell"]))
                    figures += pair
                    continue
                try:
                    img, scale, iw, ih = _image(sh, width if is_diff else max_w,
                                                DIFF_MAX_H if is_diff else THUMB_MAX_H)
                    img = _framed(img, "CENTER" if is_diff else "LEFT")
                    drawn.append(sh.get("digest") or id(sh))
                except Exception as exc:      # a bad image must not kill the record
                    verif.append(Paragraph(f'<font size="7" color="#a41414">Screenshot could '
                                           f'not be rendered: {esc(exc)}</font>', s["cell"]))
                    continue
                if is_diff:
                    verif.append(Paragraph(
                        f'<font size="7" color="#5b5b5b">Applitools comparison drawn below '
                        f'this row{(" (" + esc(sh["environment"]) + ")") if sh.get("environment") else ""}.'
                        '</font>', s["cell"]))
                    figures.append(KeepTogether([
                        Spacer(1, 4), img, Spacer(1, 3),
                        Paragraph(f"Step {esc(r['id'])}: " + _diff_caption(sh, scale, iw, ih),
                                  s["cell"]),
                        Paragraph(_compact_screen_line(sh), s["cell"]), Spacer(1, 6)]))
                else:
                    if str(r.get("step_type") or "").strip().lower() == "checkpoint":
                        # A checkpoint with no comparison image shows the screen the step
                        # left behind; it must not read as the image Applitools compared.
                        verif.append(Paragraph(
                            f'<font size="7" color="#5b5b5b">Context capture ({esc(_cap(sh) or "screen")}'
                            '), not the image Applitools compared: this record holds no '
                            'comparison image for this checkpoint.</font>', s["cell"]))
                    verif += [Spacer(1, 3), img,
                              Paragraph(_compact_screen_line(sh), s["cell"])]
            elif bad:
                # A screen that failed verification is named on its row even when it is
                # not embedded: there is no other place in this record that would say so.
                verif.append(Paragraph(_compact_screen_line(sh), s["cell"]))
        ident = esc(r["id"] or "-")
        if r.get("link"):
            ident = f'<link href="{esc(r["link"])}" color="{er.LINK_HEX}">{ident}</link>'
        # A row holding a picture keeps its text, picture and verification line on one
        # page: split, the step's words land on one page and its screen on the next.
        if any(isinstance(f, Table) for f in verif):
            verif = [Table([[verif]], colWidths=[max_w],
                           style=[("LEFTPADDING", (0, 0), (0, 0), 0),
                                  ("RIGHTPADDING", (0, 0), (0, 0), 0),
                                  ("TOPPADDING", (0, 0), (0, 0), 0),
                                  ("BOTTOMPADDING", (0, 0), (0, 0), 0)])]
        data.append([Paragraph(ident, s["cell"]), verif if len(verif) > 1 else verif[0],
                     _result_cell(r["status"], s)])
        tint = RESULT_TINT.get(r["status"])
        if tint is not None:
            n = len(data) - 1
            extra.append(("BACKGROUND", (2, n), (2, n), tint))
        if figures and layout == "stack":
            # The row's words travel with its first picture: flushed with the table above,
            # a row that ends a page leaves its picture to open the next one, wordless.
            n = len(data) - 1
            row, alone = data.pop(), len(data) == 1
            row_extra = [e for e in extra if e[1][1] == n]
            extra = [e for e in extra if e[1][1] != n]
            flush()
            # A row continuing the table above carries no second column head mid-page;
            # its opening rule is the closing rule of the table it continues.
            at = 1 if alone else 0
            mini = er.data_table(
                [head, row] if alone else [row], widths, head=alone, separators=True,
                extra=[(e[0], (e[1][0], at), (e[2][0], at)) + tuple(e[3:]) for e in row_extra]
                + ([] if alone else [("LINEABOVE", (0, 0), (-1, 0), 0, colors.white)]),
                cls=er.StepTable, splitInRow=1)
            # Unwrapped: a KeepTogether inside another wraps to 0xffffff and forces a page.
            first = figures[0]
            out.append(KeepTogether([mini] + (list(first._content)
                                              if isinstance(first, KeepTogether) else [first])))
            out += figures[1:]
        elif figures:
            flush()
            out += figures
    flush()
    return out


# ---------------------------------------------------------------- baseline | checkpoint

#: How many areas of one comparison are drawn as baseline | checkpoint pairs. The full
#: record's per-row draw cap: a screen with 52 undescribed regions must not make 52 figures.
MAX_AREAS_PER_ROW = er.MAX_DRAWN_PER_ROW
#: The gutter between the two arms, and the tallest one pair may stand.
PAIR_GAP = 0.3 * inch  # holds both frames' padding plus the space between the two frames
PAIR_MAX_H = 4.2 * inch
#: The tallest one arm may stand in 'stack'. Each arm is its own page unit, and at
#: 2.6 in a pair stood ~6 in and left half-empty pages; at 1.75 in a pair is under half a
#: page, and CROP_MIN_H (240 px) still stands at CROP_MIN_SCALE or more (126 pt = 52%).
STACK_MAX_H = 1.75 * inch
#: The smallest scale a 'crop' figure is drawn at. At a quarter size (step 22 area 1 of
#: one run, 53 regions at 26%) neither the pink box nor the glyph inside it can be read.
CROP_MIN_SCALE = 0.5


def _pair_col(width):
    return (width - PAIR_GAP) / 2.0


def _width(width):
    return width or (letter[0] - 1.4 * inch)


def _plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def diff_areas(sh, width=None, layout="shrink"):
    """Every area of this comparison that holds differing regions, top to bottom.

    Regions are grouped by where they sit on the screen: a region joins the area above it
    when it starts within two crop paddings of that area's foot and the area would still
    fit one pair's height. Each area is cropped with `er.crop_box` about the union of its
    own regions, and `inside` is every region a reader can see in that box
    (`er.rectangles_inside`), which is what the caption counts. One crop over the union
    of every area would recreate the sliver this replaces.
    """
    iw, ih = ImageReader(sh["file"]).getSize()
    width = _width(width)
    if layout == "stack":
        aspect = STACK_MAX_H / width
    else:
        aspect = PAIR_MAX_H / _pair_col(width)
    span = max(er.CROP_MIN_H, iw * aspect)
    rects = sorted((r for r in sh.get("regions") or [] if er._extent(r)),
                   key=lambda r: (int(r["top"]), int(r["left"])))
    groups = []
    for r in rects:
        top, bottom = int(r["top"]), int(r["top"]) + int(r["height"])
        if groups:
            g = groups[-1]
            if (top <= g["bottom"] + 2 * er.CROP_PAD
                    and max(bottom, g["bottom"]) - g["top"] + 2 * er.CROP_PAD <= span):
                g["own"].append(r)
                g["bottom"] = max(bottom, g["bottom"])
                continue
        groups.append({"top": top, "bottom": bottom, "own": [r]})
    areas = []
    for g in groups:
        union = er.union_region(g["own"])
        box = er.crop_box(union, (iw, ih), max_aspect=aspect)
        if box:
            # `crop_box` pads by half the region's LARGER side, so a strip of regions the
            # full width of the screen is padded ~450 px above and below and drawn as
            # mostly empty page at a quarter size. Its own aspect floor keeps the regions
            # plus CROP_PAD and never less than CROP_MIN_H: ask for exactly that.
            tight = er.CROP_MIN_H / float(box[2] - box[0])
            box = er.crop_box(union, (iw, ih), max_aspect=min(aspect, tight)) or box
        if box:
            areas.append({"box": box, "own": g["own"],
                          "inside": er.rectangles_inside(box, sh.get("regions") or [])})
    return areas


def _rank(areas):
    """At most MAX_AREAS_PER_ROW, those holding a described region first, then the most
    regions; printed top to bottom."""
    ranked = sorted(areas, key=lambda a: (-sum(1 for r in a["own"] if r.get("descriptions")),
                                          -len(a["own"]), a["box"][1]))
    keep = {id(a) for a in ranked[:MAX_AREAS_PER_ROW]}
    return [a for a in areas if id(a) in keep]


def _fit(lo, hi, want, limit):
    """Grow [lo, hi) about its centre to `want`, then slide (never shrink) it inside
    [0, limit)."""
    if hi - lo < want:
        c = (lo + hi) / 2.0
        lo, hi = c - want / 2.0, c + want / 2.0
    if lo < 0:
        lo, hi = 0, hi - lo
    if hi > limit:
        lo, hi = lo - (hi - limit), limit
    return max(0, int(lo)), min(limit, int(round(hi)))


def crop_areas(sh, width=None, layout="crop"):
    """The 'crop' layout: one box per cluster of the regions Applitools DESCRIBED (every
    region when none is described), each box small enough to stand at CROP_MIN_SCALE or
    more in one half column. A described region is never cut to fit: a single region
    wider than the box keeps its whole extent and is simply drawn smaller.

    'stack' plans its boxes the same way against one full-width arm STACK_MAX_H tall, so
    it is as legible as 'crop' (step 22 of one run stood at 49% when stack cut whole
    areas).

    `inside` is every region a reader can see in the box -- described or not -- because
    that is what the caption may count (`er.rectangles_inside`).
    """
    iw, ih = ImageReader(sh["file"]).getSize()
    if layout == "stack":
        max_w = (_width(width) - 2 * IMG_PAD) / CROP_MIN_SCALE
        max_h = STACK_MAX_H / CROP_MIN_SCALE
    else:
        max_w = _pair_col(_width(width)) / CROP_MIN_SCALE
        max_h = PAIR_MAX_H / CROP_MIN_SCALE
    pad = er.CROP_PAD
    regions = [r for r in sh.get("regions") or [] if er._extent(r)]
    focus = [r for r in regions if r.get("descriptions")] or regions
    clusters = []
    for r in sorted(focus, key=lambda r: (int(r["top"]), int(r["left"]))):
        e = er._extent(r)
        for c in clusters:
            u = (min(c["ext"][0], e[0]), min(c["ext"][1], e[1]),
                 max(c["ext"][2], e[2]), max(c["ext"][3], e[3]))
            if u[2] - u[0] + 2 * pad <= max_w and u[3] - u[1] + 2 * pad <= max_h:
                c["ext"], c["own"] = u, c["own"] + [r]
                break
        else:
            clusters.append({"ext": e, "own": [r]})
    out = []
    for c in clusters:
        l, t, r, b = c["ext"]
        want_w = min(max(r - l + 2 * pad, er.CROP_MIN_W), max(max_w, r - l))
        want_h = min(max(b - t + 2 * pad, er.CROP_MIN_H), max(max_h, b - t))
        if layout == "stack":
            # One arm spans the text width: widen the box to the arm's own aspect so the
            # strip shows its surroundings instead of a narrow crop beside white page.
            want_w = max(want_w, want_h * (_width(width) - 2 * IMG_PAD) / STACK_MAX_H)
        x0, x1 = _fit(l, r, want_w, iw)
        y0, y1 = _fit(t, b, want_h, ih)
        if x1 > x0 and y1 > y0:
            box = (x0, y0, x1, y1)
            out.append({"box": box, "own": c["own"],
                        "inside": er.rectangles_inside(box, sh.get("regions") or [])})
    return _rank(out)


def drawn_areas(sh, width=None, layout="shrink"):
    """The boxes a row draws in `layout`, top to bottom."""
    if layout in ("crop", "stack"):
        return crop_areas(sh, width, layout)
    return _rank(diff_areas(sh, width, layout))


def _baseline_line(sh):
    """The baseline arm's verdict and its full digest on one line, as the checkpoint's."""
    state, _reason = er.baseline_arm_state(sh)
    digest = str(sh.get("baseline_computed_sha256") or "")
    if state == "baseline_available":
        return (f'<font size="7" color="#5b5b5b">Baseline image verified (SHA-256 '
                f'{_full_digest(digest)})</font>')
    return (f'<font size="7" color="#5b5b5b">Baseline image not checked: no digest was '
            f'recorded when it was exported (SHA-256 {_full_digest(digest)})</font>')


def _arms(sh, box, width, layout, label):
    """The two arms of one box as a table: side by side, or baseline above checkpoint."""
    from reportlab.platypus import Table as _T
    bw, bh = ImageReader(sh["baseline_file"]).getSize()
    bbox = (box[0], box[1], min(box[2], bw), min(box[3], bh))
    cw, ch = box[2] - box[0], box[3] - box[1]
    if layout == "stack":
        dw, dh, scale = er.screen_size(cw, ch, width - 2 * IMG_PAD, STACK_MAX_H)
    else:
        dw, dh, scale = er.screen_size(cw, ch, _pair_col(width), PAIR_MAX_H)
    base_img = _framed(Image(er.crop_to_buffer(sh["baseline_file"], bbox),
                             width=(bbox[2] - bbox[0]) * scale,
                             height=(bbox[3] - bbox[1]) * scale))
    chk_img = _framed(Image(er.crop_to_buffer(sh["file"], box), width=dw, height=dh))
    env = sh.get("environment")
    tag = f" — {esc(env)}" if env else ""
    b_lab = Paragraph(f"<b>Baseline</b>{tag}", label)
    c_lab = Paragraph(f"<b>Checkpoint</b>{tag}", label)
    if layout == "stack":
        # Two units, each arm with its own label: kept as one ~6 in pair, a pair that
        # started low on a page jumped to the next and left half the page empty.
        return ([b_lab, Spacer(1, 1), base_img], [c_lab, Spacer(1, 1), chk_img]), scale
    else:
        rows = [[b_lab, c_lab], [base_img, chk_img]]
        # The first column carries the gutter, so the two frames stand apart and the
        # right frame ends on the right margin.
        frame = _pair_col(width) + 2 * IMG_PAD
        cols = [width - frame, frame]
    # Each image carries its own frame (`_framed`), hugging it; the grid only places them.
    grid = _T(rows, colWidths=cols, hAlign="LEFT",
              style=[("VALIGN", (0, 0), (-1, -1), "TOP"),
                     ("LEFTPADDING", (0, 0), (-1, -1), 0),
                     ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                     ("TOPPADDING", (0, 0), (-1, -1), 1),
                     ("BOTTOMPADDING", (0, 0), (-1, -1), 1)])
    return grid, scale


def _rest_words(sh, shown_ids, every, layout):
    """Every region not inside a drawn box, counted in words -- by area of the screen in
    'crop', so the reader knows where the undrawn ones are."""
    rest = [r for r in sh.get("regions") or [] if id(r) not in shown_ids]
    if not rest:
        return None
    rest_ids = {id(r) for r in rest}
    if layout not in ("crop", "stack"):
        m = sum(1 for a in every if any(id(r) in rest_ids for r in a["own"]))
        return (f'{len(rest)} further differing region{"s" if len(rest) != 1 else ""} in '
                f'{m} other area{"s" if m != 1 else ""} of this screen are not drawn; open '
                'the step in Applitools for them.')
    described = sum(1 for r in rest if r.get("descriptions"))
    where = []
    for i, a in enumerate(every, 1):
        k = sum(1 for r in a["own"] if id(r) in rest_ids)
        if k:
            u = er.union_region(a["own"])
            where.append(f"{k} in area {i} (y {u['top']}–{u['top'] + u['height']} px)")
    return (f'{len(rest)} further differing region{"s" if len(rest) != 1 else ""} on this '
            f'screen {"are" if len(rest) != 1 else "is"} outside the crops drawn ('
            + (f"{described} of them described by Applitools" if described
               else "none described by Applitools")
            + "): " + ", ".join(where) + ". Open the step in Applitools for them.")


def pair_figures(sh, row_id, width, s, drawn, layout=DEFAULT_DIFF_LAYOUT):
    """Baseline and checkpoint, one pair per drawn box, each pair captioned from its own
    box: LEFT | RIGHT in 'crop' and 'shrink', ABOVE / BELOW in 'stack'. None when this
    comparison has no baseline arm to draw beside it -- the caller then draws the single
    composed image as before. A baseline whose bytes do not match their recorded digest
    is not drawn: the full record's words say it must not be relied on, so it is not
    placed beside the checkpoint as if it could be."""
    state, _ = er.baseline_arm_state(sh)
    if state not in ("baseline_available", "baseline_unchecked"):
        return None
    width = _width(width)
    areas = drawn_areas(sh, width, layout)
    if not areas:
        return None
    iw, ih = ImageReader(sh["file"]).getSize()
    env = sh.get("environment")
    every = diff_areas(sh, width, "shrink" if layout == "crop" else layout)
    n_all = len(sh.get("regions") or [])
    where = ("the baseline (above) and the checkpoint (below)" if layout == "stack"
             else "the baseline (left) and the checkpoint (right)")
    how = ("Each crop is cut around the regions Applitools described (every region when "
           "none is), from " if layout in ("crop", "stack") else "Each area is cut from ")
    head = (f"Step {esc(row_id)}: Applitools comparison" + (f" on {esc(env)}" if env else "")
            + f": {_plural(n_all, 'differing region')} in {_plural(len(every), 'area')} of "
            f"the screen. {how}{where} at the same pixel box; the pink regions are "
            "Applitools’, drawn on each arm when the run was fetched. The counts are of the "
            "regions marked on the checkpoint.")
    extent = [line for line in er.difference_lines(
        {"regions": [], "baseline_size": sh.get("baseline_size"),
         "checkpoint_size": sh.get("checkpoint_size")})]
    lead = [Spacer(1, 4), Paragraph(f'<font size="7.2"><b>{head}</b></font>'
                                   + "".join(f'<br/><font size="7">{esc(x)}</font>'
                                             for x in extent), s["cell"])]
    label = ParagraphStyle("arm", parent=s["cell"], fontSize=7.2, leading=8.6)
    noun = "Crop" if layout in ("crop", "stack") else "Area"
    pairs = []
    for i, area in enumerate(areas, 1):
        box = area["box"]
        grid, scale = _arms(sh, box, width, layout, label)
        if layout == "stack":
            base_unit, chk_unit = grid
        drawn += [sh.get("baseline_export_sha256") or id(sh), sh.get("digest") or id(sh)]
        inside = area["inside"]
        n = len(inside)
        described = sum(1 for r in inside if r.get("descriptions"))
        # 'for this checkpoint': the same change can be cropped on two steps, described by
        # Applitools on one and not the other; each caption speaks for its own comparison.
        cap = (f"{noun} {i} of {len(areas)}: {_plural(n, 'differing region')} in "
               f"this crop" + (f", {described} of them described by Applitools for this "
                               "checkpoint" if described
                               else "; Applitools gave no description for this checkpoint")
               + f"; cut at ({box[0]}, {box[1]})–({box[2]}, {box[3]}) of the "
               f"{iw}×{ih} px checkpoint, shown at {scale * 100:.0f}%.")
        lines = [x for x in er.difference_lines({"regions": inside}) if x.startswith("At (")]
        body = f'<font size="7.2">{esc(cap)}</font>'
        for line in lines[:DIFF_LINES]:
            body += f'<br/><font size="7">&bull; {esc(line)}</font>'
        if len(lines) > DIFF_LINES:
            more = len(lines) - DIFF_LINES
            body += (f'<br/><font size="7" color="#5b5b5b">{_plural(more, "further described region")} '
                     'in this crop; open the step in Applitools for them.</font>')
        if layout == "stack":
            # The checkpoint arm may open the next page; its caption stays with it.
            pairs.append([Spacer(1, 3)] + base_unit)
            pairs.append(chk_unit + [Spacer(1, 2), Paragraph(body, s["cell"])])
        else:
            pairs.append([Spacer(1, 3), grid, Spacer(1, 2), Paragraph(body, s["cell"])])
    tail = []
    words = _rest_words(sh, {id(r) for a in areas for r in a["inside"]}, every, layout)
    if words:
        tail.append(Paragraph(f'<font size="7" color="#5b5b5b">{esc(words)}</font>',
                              s["cell"]))
    tail += [Paragraph(_baseline_line(sh), s["cell"]),
             Paragraph(_compact_screen_line(sh), s["cell"]), Spacer(1, 6)]
    # The row's heading travels with its first pair and the verification lines with its
    # last, so neither is stranded on a page without the picture it speaks for.
    pairs[0] = lead + pairs[0]
    pairs[-1] = pairs[-1] + tail
    # Definitions define 'baseline' only when one was drawn.
    sh["baseline_drawn"] = True
    return [KeepTogether(p) for p in pairs]


def _diff_caption(sh, scale, iw, ih):
    """Sourced from the same capture the figure draws: its environment, its Eyes session
    status as the note states it, and the differences Applitools listed for it."""
    env = sh.get("environment")
    lines = er.difference_lines(sh)
    n_regions = len(sh.get("regions") or [])
    head = ("Applitools comparison" + (f" on {env}" if env else "")
            + (f": {n_regions} differing region{'s' if n_regions != 1 else ''} highlighted"
               if n_regions else ""))
    if scale < 1.0:
        head += f"; shown at {scale * 100:.0f}% of {iw} × {ih} px"
    out = f'<font size="7.2"><b>{esc(head)}.</b></font>'
    for line in lines[:DIFF_LINES]:
        out += f'<br/><font size="7">&bull; {esc(line)}</font>'
    if len(lines) > DIFF_LINES:
        more = len(lines) - DIFF_LINES
        out += (f'<br/><font size="7" color="#5b5b5b">{_plural(more, "further difference line")}; '
                'open the step in Applitools for all of them.</font>')
    return out


# ---------------------------------------------------------------- page 1

def _generator():
    """The commit that built the record, without the working-tree note."""
    return re.sub(r"\s*\(uncommitted changes\)", "", er.generator_version())


def _browsers(result, bundle):
    text = er.describe_environment(result.get("environments"), bundle.get("browser_versions"))
    suffix = f" ({er.BROWSER_VERSION_SOURCE})"
    note = ""
    if text.endswith(suffix):
        text, note = text[: -len(suffix)], suffix.strip()
    out = "<br/>".join(esc(t) for t in text.split("; "))
    if note:
        out += f'<br/><font size="7.4" color="#5b5b5b">{esc(note)}</font>'
    return out


def tally_columns(tally):
    return TALLY_FIXED + [k for k in TALLY_OPTIONAL if tally.get(k)]


def tally_table(tally, s, width):
    cols = tally_columns(tally)
    total = sum(tally.values())
    head = [Paragraph(esc(k), s["colhead"]) for k in cols] + [Paragraph("Total", s["colhead"])]
    vals = [Paragraph(f"<b>{tally.get(k, 0)}</b>", ParagraphStyle(
        f"t{k}", parent=s["cell"], textColor=er.RESULT_COLORS.get(k, er.INK)
        if tally.get(k) else er.MUTED)) for k in cols]
    vals.append(Paragraph(f"<b>{total}</b>", s["cell"]))
    extra = [("BACKGROUND", (i, 1), (i, 1), RESULT_TINT[k])
             for i, k in enumerate(cols) if tally.get(k)]
    n = len(cols) + 1
    return er.data_table([head, vals], [width / n] * n, extra=extra)


def reconciliation_line(model):
    bits = []
    at = model.get("api_totals") or {}
    if at.get("steps"):
        steps = f'{at["steps"]} executed steps'
        nlp_n = (at.get("nlp") or {}).get("total")
        cp_n = (at.get("checkpoints") or {}).get("total")
        if nlp_n is not None and cp_n is not None and nlp_n + cp_n == at["steps"]:
            # Only when Applitools' own figures add up: the record never asserts a sum
            # its source does not carry.
            steps += f" ({nlp_n} NLP steps + {cp_n} checkpoints)"
        bits.append(steps)
    if at.get("nlp"):
        n = at["nlp"]
        extra = f', {n["skipped"]} skipped' if n.get("skipped") else ""
        bits.append(f'NLP steps {n.get("passed", 0)} passed of {n.get("total", 0)}{extra}')
    if at.get("checkpoints"):
        cp = at["checkpoints"]
        detail = ", ".join(f"{k} {v}" for k, v in cp.items() if k != "total")
        bits.append(f'checkpoints {cp.get("total", 0)} ({detail})')
    counts = {k: v for k, v in (model.get("api_counts") or {}).items() if v}
    if counts:
        total = counts.pop("total", None)
        detail = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in counts.items())
        bits.append(f"screens {total if total is not None else 'Not reported'}"
                    + (f" ({detail})" if detail else ""))
    if not bits:
        return None
    return ("Reconciliation — Applitools reports for this run: " + "; ".join(bits)
            + ". These count executed steps and captured screens, not rows of the table "
              "below.")


def _rows(n, plural_verb=None, singular_verb=None):
    """'1 row is' / '2 rows are' -- a count and its noun (and verb) agree."""
    verb = singular_verb if n == 1 else plural_verb
    return f"{n} {'row' if n == 1 else 'rows'}" + (f" {verb}" if verb else "")


def exception_lines(tally):
    out = []
    if tally.get(FAIL):
        out.append(f"<b>{_rows(tally[FAIL])} failed.</b> See the Step detail for the "
                   "step and its screen.")
    if tally.get(UNRESOLVED):
        out.append(f"<b>{_rows(tally[UNRESOLVED], 'are', 'is')} Unresolved:</b> Applitools "
                   "found a visual difference that awaits a human verdict — neither a pass "
                   "nor a failure. Accept or reject each in Applitools and rebuild this record.")
    not_run = tally.get(SKIPPED, 0) + tally.get(ABORTED, 0)
    if not_run:
        out.append(f"<b>{_rows(not_run)} did not fully run</b> (Skipped or Aborted). A step "
                   "that did not run verified nothing; it is not a failure and not a pass.")
    for k in (PASS_OR_SKIPPED, INDETERMINATE, NOT_REPORTED):
        if tally.get(k):
            out.append(f"<b>{_rows(tally[k])} read {k}:</b> the data available does not "
                       "establish their outcome (see Definitions).")
    return out


# ---------------------------------------------------------------- back matter

def printed_screen_words(model):
    """(captures, verdict words) of the screens this record prints a line for -- an embedded
    screen, a drawn baseline, and a screen that failed verification -- so Definitions
    defines exactly the words the record uses."""
    captures, words = set(), set()
    for m in model["methods"]:
        for r in m["rows"]:
            for sh in r.get("shots") or []:
                word, bad = _screen_verdict(sh)
                if (sh.get("render") and sh.get("file")) or bad:
                    captures.add(_cap(sh) or "-")
                    words.add(word)
                if sh.get("baseline_drawn"):
                    captures.add("baseline")
                    arm_state, _ = er.baseline_arm_state(sh)
                    words.add({"baseline_available": "Verified",
                               "baseline_mismatch": "MISMATCH",
                               "baseline_unchecked": "Not checked"}[arm_state])
    return captures, words


def issues_section(model, s, width):
    issues = model.get("issues") or []
    out = [CondPageBreak(1.2 * inch), er.section("Issues reported by Applitools", s, width)]
    if not issues:
        out.append(Paragraph("Applitools reported no issues for this run.", s["body"]))
        return out
    rows = [[Paragraph(esc(c), s["colhead"]) for c in ("Code", "Message", "URL")]]
    for i in issues:
        rows.append([Paragraph(esc(i.get("code", "")), s["cell"]),
                     Paragraph(esc(i.get("message", "")), s["cell"]),
                     Paragraph(esc((i.get("params") or {}).get("url", "")), s["mono"])])
    out.append(er.data_table(rows, [1.5 * inch, width - 4.2 * inch, 2.7 * inch],
                             separators=True))
    return out


def _step_list(ids):
    return (f"step {ids[0]}" if len(ids) == 1
            else "steps " + ", ".join(ids[:-1]) + f" and {ids[-1]}")


def _issue_steps(model, bundle):
    """For each issue, in order, the steps whose comparison it names: the issue carries
    `session_execution_ids`, and each stored screen its `session_exec_id` and `ui_step`.
    An issue whose session matches no stored screen names no step -- never a guess."""
    by_session = {}
    for sh in (bundle or {}).get("screenshots") or []:
        if sh.get("session_exec_id") and sh.get("ui_step") is not None:
            by_session.setdefault(sh["session_exec_id"], [])
            if str(sh["ui_step"]) not in by_session[sh["session_exec_id"]]:
                by_session[sh["session_exec_id"]].append(str(sh["ui_step"]))
    row_ids = {str(r.get("id")) for m in model["methods"] for r in m["rows"]}
    out = []
    for i in model.get("issues") or []:
        p = i.get("params") if isinstance(i.get("params"), dict) else {}
        ids = []
        for sid in p.get("session_execution_ids") or []:
            ids += [x for x in by_session.get(sid, []) if x in row_ids and x not in ids]
        out.append(ids)
    return out


def deviations_rows(model, bundle=None):
    from record_visits import deviations
    caps = {"timestamps": any(r.get("timestamp") for m in model["methods"] for r in m["rows"]),
            "initiator": False}
    issue_steps = _issue_steps(model, bundle)
    order, count, steps = [], {}, {}
    for i, d in enumerate(deviations(model, model.get("screen_selection"), caps)):
        key = (d.get("item"), d.get("disposition"))
        if key not in count:
            order.append(d)
        count[key] = count.get(key, 0) + 1
        # `deviations` emits one row per issue first, in model["issues"] order.
        if i < len(issue_steps):
            steps.setdefault(key, []).extend(issue_steps[i])
        elif str(d.get("item")).endswith("Unresolved, awaiting a human verdict"):
            steps.setdefault(key, []).extend(
                str(r.get("id")) for m in model["methods"] for r in m["rows"]
                if r.get("status") == UNRESOLVED)
    out = []
    sel = model.get("screen_selection") or {}
    for d in order:
        key = (d.get("item"), d.get("disposition"))
        n = count[key]
        if n > 1:
            # One row per fact: identical rows (two issues Applitools raised in the same
            # words, on different sessions) print once with their count, never silently
            # merged into one.
            d = dict(d, item=f"{d['item']} ({n} times)")
        ids = list(dict.fromkeys(steps.get(key) or []))
        if ids:
            d = dict(d, item=f"{d['item']} — {_step_list(ids)}"
                     + (" (joined by each issue's Eyes session)"
                        if d.get("source") == "Get Results issues[]" else ""))
        if "listed in the Screen index but not embedded" in str(d.get("item")):
            # The shared wording points at the full record's Screen index, which this
            # format does not carry; and the cap it states is the full
            # record's, where this format's rule is its own.
            d = dict(d, item=str(d["item"]).replace("listed in the Screen index but not "
                                                    "embedded", "captured but not embedded"))
            rule = ("; this format embeds one screen on each image check and on each "
                    "failed or unresolved step" if sel.get("selection") == "after" else "")
            d = dict(d, disposition="Informational — these screens are not in this record "
                                    "and are not re-hashed by this record; each step's "
                                    "number links to its screens in Applitools" + rule)
        out.append(d)
    return out


def printed_definitions():
    """Every (term, kind, meaning) the PDF's Definitions table can print, with the two
    meanings this record rewrites already rewritten. Shared with the flow page."""
    out = []
    for term, kind, meaning in list(er.DEFINITIONS) + PROTOCOL_DEFINITIONS:
        if term == PASS:
            meaning = meaning.replace("page 1 says how many of each",
                                      "page 1's Reconciliation line carries Applitools' own "
                                      "checkpoint counts")
        if term == "Incomplete":
            meaning = INCOMPLETE_MEANING
        out.append((term, kind, meaning))
    return out + list(step_values.DEFINITIONS)


def definitions(terms, s, width):
    rows = [[Paragraph(esc(h), s["colhead"]) for h in ("Term", "Kind", "Meaning")]]
    for term, kind, meaning in printed_definitions():
        if term in terms:
            rows.append([Paragraph(f"<b>{esc(term)}</b>", s["cell"]),
                         Paragraph(esc(kind), s["cell"]),
                         Paragraph(esc(meaning), s["cell"])])
    return [CondPageBreak(2.4 * inch), er.section("Definitions", s, width),
            Paragraph("Every word this record uses with a meaning of its own.", s["small"]),
            er.data_table(rows, [1.5 * inch, 0.8 * inch, width - 2.3 * inch],
                          separators=True)]


def provenance_lines(model, bundle, locked, selection_key, diff_layout=DEFAULT_DIFF_LAYOUT):
    meta = bundle.get("report") or {}
    result = model["result"]
    lines = [f"Run metadata is taken verbatim from the Get Results API response for run "
             f"{result.get('id') or 'Not reported'}"
             + (f", fetched {meta['fetched_at']}" if meta.get("fetched_at") else "") + ".",
             "Each row's grey basis line says what established its result: Reported "
             "(Applitools' per-step execution record states it), Attributed (the run's issues "
             "list names the step), Derived (arithmetic on the totals Applitools reports for "
             "the run or the test), Observed (read from the Applitools UI by a named "
             "reviewer). A result none of these establishes reads Not reported."]
    if any("step-executions" in str(p) for p in meta.get("provenance") or []):
        lines.append("Per-step outcomes, screens and browser versions came from "
                     "GET /api/step-executions, an endpoint Applitools does not document; it "
                     "was found by reconnaissance of the Applitools UI and may change.")
    lines.append(f"{er.PRODUCT_VERSION_SENTENCE} {er.browser_version_provenance(bundle)}")
    lines.append("Screens are content-addressed: Applitools stores each under the SHA-256 of "
                 "its bytes, and this record re-hashed every screen it embeds against that "
                 "name and prints the full digest on the screen's own verification line. A "
                 "digest proves where the bytes came from, not who approved them.")
    lines.append("This PDF is locked with AES-256: anyone can open, read and print it; "
                 "modification, annotation, form filling and assembly are denied."
                 if locked else
                 "This copy was built unlocked (--no-lock); it carries no modification lock.")
    lines.append(f"Generated by {_generator()} with: python3 src/execution_report.py <bundle> "
                 f"-o <output> --format protocol --screens {selection_key} "
                 f"--diff-layout {diff_layout}")
    return lines


# ---------------------------------------------------------------- document

def make_protocol_pdf(model, bundle, path, locked=True, diff_layout=DEFAULT_DIFF_LAYOUT):
    from record_verdict import record_verdict

    s = er.build_styles()
    meta = bundle.get("report") or {}
    result = model["result"]
    tally = model["tally"]
    verdict = record_verdict(result, tally, model.get("not_served", 0))
    vendor_status = str(result.get("status", "Not reported")).title()
    driver = verdict_driver(model, verdict)
    # Step values and Ran as print only on a custom-flow record; by_step is empty for any other.
    values = step_values.by_step(bundle) if er.is_custom_flow(bundle) else {}
    sel = model.get("screen_selection") or {}
    selection_key = sel.get("key") or "after"
    margin = 0.7 * inch
    width = letter[0] - 2 * margin

    doc = BaseDocTemplate(path, pagesize=letter, leftMargin=margin, rightMargin=margin,
                          topMargin=margin, bottomMargin=0.75 * inch,
                          title=meta.get("title", "Execution Report"),
                          author=meta.get("author", "Applitools Autonomous"),
                          subject="Test execution record",
                          creator="Applitools Autonomous execution-report generator")

    def decorate(canvas, _doc):
        canvas.saveState()
        canvas.setStrokeColor(er.RULE_HEAVY)
        canvas.setLineWidth(0.5)
        canvas.line(margin, 0.62 * inch, letter[0] - margin, 0.62 * inch)
        canvas.setFont("Helvetica", 7.3)
        canvas.setFillColor(er.MUTED)
        canvas.drawString(margin, 0.47 * inch, meta.get("footer", ""))
        canvas.drawRightString(letter[0] - margin, 0.47 * inch,
                               f"Page {canvas.getPageNumber()}")
        canvas.restoreState()

    doc.addPageTemplates([PageTemplate(
        id="main",
        frames=[Frame(margin, 0.75 * inch, width, letter[1] - margin - 0.75 * inch, id="f",
                      leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)],
        onPage=decorate)])

    story = [Paragraph(esc(meta.get("title", "Execution Report")), s["title"])]
    if meta.get("subtitle"):
        story.append(Paragraph(esc(meta["subtitle"]), s["subtitle"]))
    story.append(Spacer(1, 6))

    verdict_hex = er.WORD_COLORS.get(verdict, er.INK).hexval()[2:]
    header = [
        ("Title", esc(meta.get("title", "Not reported"))),
        ("Date run", esc(er.fmt_ts(result.get("started_at")))),
        ("Product version tested", esc(model["protocol"].get("product_version")
                                       or "Not reported")),
        ("Browser tested", _browsers(result, bundle)),
        ("Application", esc(result.get("application") or "Not reported")),
        ("Run name", esc(result.get("name") or "Not reported")),
        ("Run duration", esc(er.fmt_duration(result.get("duration")))),
        ("Applitools status", esc(vendor_status)),
        ("Record verdict", f'<font color="#{verdict_hex}"><b>{esc(verdict)}</b></font>'
                           + (f' — {esc(driver)}' if driver else "")
                           + '<font size="7.4" color="#5b5b5b"> — derived by this record from '
                           'the step results; see Definitions</font>'),
        ("Run id", esc(result.get("id") or "Not reported")),
    ]
    if result.get("planResultsUrl"):
        header.append(("Evidence", f'<link href="{esc(result["planResultsUrl"])}" '
                                   f'color="{er.LINK_HEX}">Open this run in Applitools</link>'))
    header.append(("Generator", esc(f"{_generator()} · --format protocol "
                                    f"--screens {selection_key}")))
    story.append(er.fact_list(header, s, width))

    story.append(er.section("Summary of step results", s, width))
    story.append(tally_table(tally, s, width))
    story.append(Paragraph(
        "Each count is one row of the Step detail table below; a reusable flow is one row "
        "and reads the least conclusive result among the steps inside it.", s["small"]))
    for line in exception_lines(tally):
        story.append(Paragraph(line, s["small"]))
    rec = reconciliation_line(model)
    if rec:
        story.append(Spacer(1, 2))
        story.append(Paragraph(esc(rec), s["small"]))

    drawn = []
    story.append(er.section("Step detail", s, width))
    story.append(Paragraph(
        "Each step number links to that step in Applitools; links need a signed-in reader "
        "with access to the account.", s["small"]))
    for m in model["methods"]:
        head_txt = esc(m["id"])
        if m.get("title"):
            head_txt += f' — {esc(m["title"])}'
        if m.get("link"):
            head_txt += (f'<br/><font size="7.6"><link href="{esc(m["link"])}" '
                         f'color="{er.LINK_HEX}">Open this test in Applitools</link></font>')
        story.append(CondPageBreak(1.2 * inch))
        story.append(Paragraph(head_txt, s["h3"]))
        if m.get("warning"):
            story.append(Paragraph("<b>Note.</b> " + esc(m["warning"]), s["small"]))
        story.append(Spacer(1, 3))
        story += step_table(m, s, width, drawn, diff_layout, values, len(model["methods"]) > 1)
    if sel:
        sel["placements"] = len(drawn)
        sel["drawn"] = len(set(drawn))

    captures, verdict_words = printed_screen_words(model)
    story += issues_section(model, s, width)

    devs = deviations_rows(model, bundle)
    story.append(CondPageBreak(2.2 * inch))
    story.append(er.section("Deviations, exceptions and limitations", s, width))
    if devs:
        rows = [[Paragraph(esc(h), s["colhead"]) for h in ("Item", "Source", "Disposition")]]
        for d in devs:
            disp = esc(d["disposition"])
            if d.get("kind") == "open":
                disp = f"<b>{disp}</b>"
            rows.append([Paragraph(esc(d["item"]), s["cell"]),
                         Paragraph(esc(d["source"]), s["cell"]),
                         Paragraph(disp, s["cell"])])
        story.append(er.data_table(rows, [width - 4.4 * inch, 1.6 * inch, 2.8 * inch],
                                   separators=True))
    else:
        story.append(Paragraph("No deviations, exceptions or limitations were recorded.",
                               s["body"]))

    story += appendix_section(appendix_entries(values, _rows_by_key(model, values), IN_PLACE_FOR_PASS),
                              model, s, width)

    terms = set(tally_columns(tally)) | {"Total", "Applitools status", "Record verdict",
                                         verdict, NOT_REPORTED}
    if rec:
        terms.add("Reconciliation")
    for m in model["methods"]:
        for r in m["rows"]:
            terms.add(r["status"])
            hit = _BASIS_RE.search(str(r.get("detail") or ""))
            if hit:
                terms.add(hit.group(1))
    terms |= verdict_words
    if captures & {"before", "after"}:
        terms.add("before / after")
    terms |= captures & {"diff", "baseline"}
    if bundle.get("browser_versions"):
        terms.add("Undocumented endpoint")
    for d in devs:
        word = {"open": "Open", "informational": "Informational",
                "limitation": "Limitation"}.get(d.get("kind"))
        if word:
            terms.add(word)
    terms |= step_values.terms(printed_value_entries(model, values))
    story += definitions(terms, s, width)

    story.append(CondPageBreak(1.5 * inch))
    story.append(er.section("Record provenance", s, width))
    for line in provenance_lines(model, bundle, locked, selection_key, diff_layout):
        story.append(Paragraph(esc(line), s["small"]))
        story.append(Spacer(1, 2))
    src = bundle.get("_source_digest")
    if src:
        # The integrity paragraph never stands alone on a page: it rides with the last provenance line.
        tail = [story.pop(), story.pop()][::-1] if story and isinstance(story[-1], Spacer) else []
        story.append(KeepTogether(tail + [Spacer(1, 4), Paragraph(
            "<b>Record integrity</b> — SHA-256 of the source run and evidence data this "
            f'record was built from: <font name="Courier" size="7.4">{esc(src)}</font>. '
            "It is reproducible: anyone holding the same source data computes the same value. "
            "The SHA-256 of this PDF is published in a separate .sha256 file at issue; it "
            "seals this file as issued and is NOT reproducible (every rebuild yields a new "
            "one), so a PDF digest that differs after a rebuild means the record was rebuilt, "
            "not that it was altered.", s["small"])]))

    doc.build(story)
    return path
