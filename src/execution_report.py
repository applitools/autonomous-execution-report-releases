#!/usr/bin/env python3
"""
Execution Report generator for Applitools Autonomous runs.

Builds a locked, read-only PDF execution record from an Applitools Autonomous
Get Results API response, optionally overlaid with a protocol definition and
per-verify-statement evidence emitted by instrumented test steps.

    python3 execution_report.py run.json -o report.pdf
    python3 execution_report.py bundle.json -o report.pdf      # run + protocol + evidence

Two rules make this defensible to a regulated buyer:

1. A step is reported Pass only where that is *known*. The API returns aggregate
   pass/fail, never per-step. Where an aggregate is unambiguous (passed == total,
   or failed == total) the per-step outcome follows by arithmetic and is marked as
   derived. Where it is ambiguous, rows read "Not reported" — never an inferred pass.
2. Applitools' third state, "unresolved", is not pass and not fail. It is carried
   through as its own state and flagged as requiring human disposition before the
   record can be issued for a release.
"""

import argparse
import datetime as dt
import hashlib
import io
import json
import os
import re
import secrets
import tempfile
import sys

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    BaseDocTemplate, CondPageBreak, Frame, HRFlowable, Image, KeepTogether,
    PageTemplate, Paragraph, Spacer, Table, TableStyle,
)

PASS, FAIL, UNRESOLVED, NOT_REPORTED = "Pass", "Fail", "Unresolved", "Not reported"
ABORTED, SKIPPED, INDETERMINATE = "Aborted", "Skipped", "Indeterminate"
PASS_OR_SKIPPED = "Pass or skipped"

# Applitools' outcomes fall into three classes, and conflating them is what makes a
# record either alarmist or dishonest. "skipped" and "aborted" mean the step did not
# run — a conditional branch not taken, or the run having already stopped. Neither is
# a defect. Only "failed" is.
NOT_RUN_KEYS = ("aborted", "skipped")
FAILING_KEYS = ("failed",)

# The measure. The margin stays 0.7in and `width` stays as it is, so every table's column
# arithmetic is undisturbed. The measure is controlled with paragraph indents instead:
# prose sits in the content column and stops short of the right margin, tables break out
# to the full width. That leaves one vertical alignment line at x = CONTENT_X running the
# length of the document, which is the record's structural signature — and it is drawn by
# alignment, not by a rule. (The one page set-up change is the frame padding; see make_pdf
# for why `width` was 12pt wider than the frame could hold.)
LABEL_W = 80          # the margin label column
GUTTER = 12
CONTENT_X = LABEL_W + GUTTER          # 92 — the document's single alignment line
PROSE_RIGHT = 90      # prose stops short of the right edge: ~77 characters at Times 10.5

# Two rule weights and no more. Heavy means a boundary — the top and bottom of a table,
# the rule that opens a section. Light means row separation inside a long table. There is
# no third weight, no vertical rule anywhere, and no field fill: colour is reserved for
# verdicts (RESULT_COLORS) and for references (LINK).
INK = colors.HexColor("#1a1a1a")
MUTED = colors.HexColor("#5b5b5b")
RULE_HEAVY = colors.HexColor("#1a1a1a")   # table bounds, section rules
RULE_LIGHT = colors.HexColor("#d4d4d4")   # row separation in long tables only
LINK = colors.HexColor("#1c4f82")         # references and deep links
LINK_HEX = f"#{LINK.hexval()[2:]}"        # the same colour, for inline <link> markup

RESULT_COLORS = {
    PASS: colors.HexColor("#146b38"),
    FAIL: colors.HexColor("#a41414"),
    UNRESOLVED: colors.HexColor("#8a4a00"),
    # aborted and skipped mean the step did not run. They are not failures, so they are
    # not coloured like one — see the status table in README.md.
    ABORTED: colors.HexColor("#4a4a4a"),
    SKIPPED: colors.HexColor("#4a4a4a"),
    PASS_OR_SKIPPED: colors.HexColor("#3c6b55"),
    INDETERMINATE: colors.HexColor("#8a6100"),
    NOT_REPORTED: colors.HexColor("#8a6100"),
}

# Verdict and coverage-matrix words take the colour of the result they correspond to. A
# word that means "nothing was compared" (Baseline established, New) is neutral and stays
# in ink: it is not a pass and must not borrow the pass colour.
WORD_COLORS = {
    **RESULT_COLORS,
    "Passed": RESULT_COLORS[PASS], "Failed": RESULT_COLORS[FAIL],
    "Incomplete": RESULT_COLORS[ABORTED],
    "Baseline established": INK, "New": INK,
    "Matched": RESULT_COLORS[PASS], "Accepted": RESULT_COLORS[PASS],
    "Differs": RESULT_COLORS[UNRESOLVED], "Rejected": RESULT_COLORS[FAIL],
    "Not run": RESULT_COLORS[ABORTED],
}

ORDER = [PASS, PASS_OR_SKIPPED, FAIL, UNRESOLVED, ABORTED, SKIPPED,
         INDETERMINATE, NOT_REPORTED]

# A status is stated three ways — word, glyph, colour — so it survives a greyscale print
# and a reader who cannot see colour (WCAG 1.4.1). The record registers no TrueType font,
# so every glyph here has to draw through ReportLab's built-in Helvetica / ZapfDingbats
# path. This set was verified by rendering it to PNG and looking at it, 2026-09-15:
# ✓ ✗ ? + – ● ❍ all draw. The geometric shapes ○ ◐ ■ □ ◇ △ ☆ and their kin draw as
# solid black squares and must never be used. Probe any glyph added later the same way.
STATUS_GLYPH = {
    PASS: "✓", FAIL: "✗", UNRESOLVED: "●", ABORTED: "❍",
    SKIPPED: "❍", PASS_OR_SKIPPED: "●", INDETERMINATE: "?", NOT_REPORTED: "?",
    # run verdicts
    "Passed": "✓", "Baseline established": "+", "Failed": "✗",
    "Incomplete": "❍",
    # coverage-matrix cell words
    "Matched": "✓", "Differs": "●", "Rejected": "✗", "Accepted": "✓",
    "New": "+", "Not run": "❍",
}


def glyphed(word):
    return f"{STATUS_GLYPH.get(word, '–')} {word}"


# The record's own vocabulary, defined in the record. Lifted from docs/CUSTOMER-README.md
# so the two cannot drift; the Definitions section renders only the terms a given record
# actually used.
#: The comparison record's term for the long-text sentinel.
LONG_TEXT_NOT_RETURNED = "long text not returned"

DEFINITIONS = [
    # A checkpoint "passes" when its screen was saved as a new baseline
    # too, which compared nothing; 7 of one run's 36 passes are such checkpoints.
    (PASS, "result", "The step ran and passed. For a checkpoint, Applitools' pass covers a "
                     "screen that matched its baseline and one saved as a new baseline, "
                     "which compared nothing; page 1 says how many of each."),
    # What the data holds -- the Eyes session status Failed -- never a
    # reviewer's act, which no field in the bundle names.
    (FAIL, "result", "The step ran and failed, or Applitools reports its visual comparison "
                     "Failed; no field in the run names a reviewer or says why."),
    (ABORTED, "result", "The step never ran, because the run had already stopped."),
    (SKIPPED, "result", "The step never ran, usually a conditional branch that was not taken. "
                        "On a row that rolls up a reusable flow, at least one step inside "
                        "the flow never ran; the row's note names it. A skipped navigate step "
                        "inside a flow whose other steps all ran is not counted in that row's "
                        "result, and the row says so."),
    # "Unresolved" is both a step result and a run verdict, and the word is the same in
    # each. One row, covering both readings, so the Definitions section cannot print it
    # twice.
    (UNRESOLVED, "result / verdict",
     "A visual checkpoint found a difference that awaits a human verdict — not a pass, "
     "not a failure. As a run verdict: at least one comparison awaits a verdict and none "
     "is reported Failed."),
    (PASS_OR_SKIPPED, "result", "Nothing before the failure failed, but the data does not say "
                                "which of these steps ran."),
    (INDETERMINATE, "result", "The totals do not resolve to a single answer for this step."),
    (NOT_REPORTED, "result", "The outcome could not be established from the data available."),
    ("Reported", "basis", "Applitools' own per-step execution record states this outcome."),
    ("Attributed", "basis", "The run's issues list names this exact step."),
    ("Derived", "basis", "Follows by arithmetic from the totals Applitools reports for the "
                         "run or for the test the row falls in; the row or the table's note "
                         "says how."),
    ("Observed", "basis", "Read from the Applitools UI by a named reviewer on a stated date."),
    # Claim review (one run): page 1's browser versions come from an endpoint Applitools
    # does not document; the record says so and defines what that means for the reader.
    ("Undocumented endpoint", "source",
     "An Applitools address its API documentation does not describe (here, "
     "step-executions, for browser versions); found by reconnaissance, it may change "
     "without notice."),
    # Page 1's fact strip names "Eyes" on every record, and the
    # Coverage note and the Unresolved / Fail deviation rows cite "Eyes session status";
    # both were defined only in the comparison record's table.
    # A New checkpoint compared nothing.
    ("Eyes", "Applitools product name", "Applitools Eyes, the visual comparison engine "
                                        "Autonomous runs underneath. Where a baseline is "
                                        "stored for a checkpoint, it compares the "
                                        "checkpoint's screen with it and reports the "
                                        "rectangles that differ, which this record calls "
                                        "regions; where none is, the screen becomes the "
                                        "baseline (New) and nothing is compared."),
    ("Eyes session status", "source", "The status Eyes returned for one checkpoint's "
                                      "comparison in one environment, as Applitools returned "
                                      "it."),
    ("Passed", "verdict", "Every comparison matched; no execution failure; every step executed "
                          "and reported."),
    ("Baseline established", "verdict", "No baseline existed; captured screens were saved as "
                                        "new baselines and nothing was compared."),
    ("Failed", "verdict", "At least one execution failure, or a comparison Applitools reports "
                          "Failed."),
    ("Incomplete", "verdict", "At least one step aborted, skipped-or-pass, indeterminate or "
                              "not reported; the record cannot claim full execution."),
    ("Matched", "matrix", "Checkpoint matched the baseline in this environment."),
    ("Differs", "matrix", "Differences found; verdict pending."),
    ("Rejected", "matrix", "Differences found and Applitools reports the comparison Failed; "
                          "no field in the run names a reviewer or says why."),
    ("Accepted", "matrix", "Differences found and accepted into the baseline by a reviewer."),
    ("New", "matrix", "No baseline existed; this capture became the baseline."),
    ("Not run", "matrix", "The checkpoint did not execute in this environment."),
    # Page 1 counts these, and "distinct change" overclaimed them.
    # "A -> B and B -> A are two signatures of one change" generalised
    # a pairing the bundle refutes (a pair found both ways on captures compared the same
    # way round is two changes); the definition now states only the counting rule.
    ("change signature", "count", "One change as Applitools described it \u2014 its kind, "
                                  "the value on the baseline and the value on the "
                                  "checkpoint \u2014 counted once however many regions, "
                                  "screens or environments carry it. It is counted in the "
                                  "direction Applitools compared it: where a run compared "
                                  "two sites both ways round, the same change can appear as "
                                  "A \u2192 B on one capture and B \u2192 A on a capture "
                                  "compared the other way round, and each direction is "
                                  "counted."),
    # The comparison record's term, in the same words.
    (LONG_TEXT_NOT_RETURNED, "count", "A difference Applitools classed as long text that "
                                      "differs, returned with neither the baseline text "
                                      "nor the checkpoint text. Nothing says what differs, "
                                      "so it is counted under Findings and is in no "
                                      "finding."),
    # The Screen index counts the rectangles each listed change was found in.
    # N is the change's run-wide total (6 of 83 changes are
    # listed under two screens); the vendor's word is not given this meaning.
    ("region", "unit", "One rectangle Applitools marked as differing on a screen. The Screen "
                       "index's \u201c(N region(s))\u201d is a run-wide count: the regions, on "
                       "every screen the change is listed under, in which Applitools described "
                       "it. A change listed under two screens prints the same N under both, so "
                       "N is not one screen's count; one region can carry several changes, so "
                       "counts are not summed across changes or screens. Where Deviations quotes "
                       "an Applitools issue message (WRN_SESSION_REGION), the word is "
                       "Applitools' own: the run returns no explanation of it, and this record "
                       "does not establish that it means a region as defined here."),
    ("before / after", "capture", "Context captures around a step at the automation browser's "
                                  "viewport. No comparison was performed on them."),
    ("diff", "capture", "The checkpoint screen with Applitools' differing regions drawn on it "
                        "by the generator."),
    # This definition shipped inert -- no capture was labelled `baseline` until the Screen
    # index widening -- and it was FALSE for the file it now names. `fetch_run` writes
    # `highlight(base_png, base_rects)`: the approved image with the regions Applitools
    # reported drawn on by the generator, exactly like its `diff` sibling above. Calling
    # it "the approved reference image" would tell a reader the rectangles were in the
    # baseline they approved.
    # "approved" named an act no field records (saved_by is None on every
    # diff capture of one run, and that run itself auto-saved 7 baselines).
    ("baseline", "capture", "The reference image Applitools had stored for this checkpoint "
                            "and compared it against, with the differing regions "
                            "Applitools reported on it drawn on by the generator. No field "
                            "in the run says who, if anyone, approved it."),
    ("Open", "disposition", "An item the approver must disposition before acceptability can be "
                            "declared; the record does not close it."),
    ("Informational", "disposition", "A fact about the run's inputs or settings that bears on "
                                     "reading the results; no action is needed to issue the "
                                     "record."),
    ("Limitation", "disposition", "Something the record could not establish from the data "
                                  "available to it, and says so."),
    ("Verified", "verification", "The bytes fetched into this record's evidence were "
                                 "re-hashed and matched the digest Applitools recorded for "
                                 "this screen (or, for a composed comparison, the digest "
                                 "recorded when it was composed)."),
    # The record's own word for what "What a person flagged" prints. Deliberately NOT the
    # vendor's array names: `mismatching` is quoted in that section's table and lead-in
    # and defined nowhere, because defining it would make this document's glossary
    # responsible for a word whose meaning only Applitools knows -- and because MISMATCH
    # is already spent here on a broken digest (DIGEST_MISMATCH_MARK).
    ("Note", "annotation", "Text a person typed against a rectangle on a screen in the "
                           "Applitools interface, after the run. Applitools does not "
                           "record who typed it or when. A note is one person's opinion; "
                           "nothing in this record checks it."),
    ("Not checked", "verification", "The screen is in this record's evidence, but no "
                                    "digest was recorded for it, so its bytes could not "
                                    "be checked against anything. Whether they are the "
                                    "bytes Applitools served was not observed."),
]

STATUS_WORDS = {
    "pass": PASS, "passed": PASS, "true": PASS, "ok": PASS,
    "fail": FAIL, "failed": FAIL, "false": FAIL, "error": FAIL,
    "unresolved": UNRESOLVED, "modified": UNRESOLVED,
    "aborted": ABORTED, "skipped": SKIPPED,
}

# step types that are covered by the "nlp" aggregate rather than the checkpoint one
NLP_TYPES = {"openpage", "user_action", "nlp", "api", "javascript"}


# ---------------------------------------------------------------- styles

def build_styles():
    """The type scale. Prose is serif, data is sans, digests are monospaced.

    The reader can tell narrative from evidence without reading a word: Times carries the
    document's voice, Helvetica its apparatus, Courier its digests. All three are ReportLab
    built-ins, so a fresh clone builds offline with no font to register and no dependency
    to add — which matters for a record that has to be reproducible years from now.

    Prose styles carry the content-column indents, so every existing Paragraph(..., body)
    call site lands on the document's alignment line with no edit. Styles used inside table
    cells — cell, colhead, mono, diffline — carry no indent, because a table breaks out to
    the full width.
    """
    ss = getSampleStyleSheet()
    s = {}
    s["title"] = ParagraphStyle("title", parent=ss["Normal"], fontName="Times-Bold",
                                fontSize=21, leading=24, textColor=INK, spaceAfter=3)
    s["subtitle"] = ParagraphStyle("subtitle", parent=ss["Normal"], fontName="Helvetica",
                                   fontSize=8.5, leading=11, textColor=MUTED, spaceAfter=0)
    s["h2"] = ParagraphStyle("h2", parent=ss["Normal"], fontName="Times-Bold",
                             fontSize=13, leading=15.5, textColor=INK,
                             spaceBefore=20, spaceAfter=7)
    s["h3"] = ParagraphStyle("h3", parent=ss["Normal"], fontName="Helvetica-Bold",
                             fontSize=8.8, leading=11, textColor=INK,
                             spaceBefore=10, spaceAfter=3)
    s["body"] = ParagraphStyle("body", parent=ss["Normal"], fontName="Times-Roman",
                               fontSize=10.5, leading=15, textColor=INK, alignment=TA_LEFT,
                               leftIndent=CONTENT_X, rightIndent=PROSE_RIGHT, spaceAfter=7)
    s["lead"] = ParagraphStyle("lead", parent=s["body"], fontSize=11.5, leading=16,
                               spaceAfter=9)
    # Colour is set per call, from RESULT_COLORS.
    s["verdict"] = ParagraphStyle("verdict", parent=ss["Normal"], fontName="Times-Bold",
                                  fontSize=19, leading=22, textColor=INK)
    s["label"] = ParagraphStyle("label", parent=ss["Normal"], fontName="Helvetica",
                                fontSize=8, leading=11, textColor=MUTED)
    s["cell"] = ParagraphStyle("cell", parent=ss["Normal"], fontName="Helvetica",
                               fontSize=8.5, leading=11, textColor=INK, alignment=TA_LEFT)
    s["colhead"] = ParagraphStyle("colhead", parent=ss["Normal"], fontName="Helvetica-Bold",
                                  fontSize=7.8, leading=10, textColor=MUTED,
                                  alignment=TA_LEFT)
    # Figure captions ONLY. Nothing in this document is fine print (principle 5), so the
    # quiet face is reserved for the one thing that genuinely is subordinate: the line
    # that names a picture. Section lead-ins and the run's caveats are prose and carry
    # s["body"]. A figure breaks out to the full width like a table, so its caption takes
    # no content-column indent: caption and figure share the left edge of the text block.
    s["small"] = ParagraphStyle("small", parent=ss["Normal"], fontName="Helvetica",
                                fontSize=7.8, leading=10.5, textColor=MUTED,
                                alignment=TA_LEFT, leftIndent=0, rightIndent=0,
                                spaceAfter=4)
    s["mono"] = ParagraphStyle("mono", parent=ss["Normal"], fontName="Courier",
                               fontSize=7.4, leading=9.4, textColor=MUTED)
    # One difference per line, hanging so a wrapped region description stays one item.
    s["diffline"] = ParagraphStyle("diffline", parent=s["cell"], fontSize=7.4, leading=9.4,
                                   leftIndent=9, firstLineIndent=-6, spaceBefore=1)
    return s


# ---------------------------------------------------------------- helpers

# --- Glyph coverage ---------------------------------------------------------------------
#
# The record registers no TrueType font. Everything draws through ReportLab's built-in
# Type 1 fonts, which encode WinAnsi and nothing past it -- so a Chinese finding did not
# merely draw as tofu, it CORRUPTED THE TEXT LAYER:
#
#     text Read More -> 阅读更多      extracted as      text Read More -> IIII
#
# That is the record asserting a value it was never given, in the one artefact an auditor
# copies from, while the CSV beside it carries the true string. The product owner ruled (2026-09-17):
# fall back to the PDF standard's CID fonts -- which ship no font file and add no licence
# to the repo -- and print a visible escape for anything they do not cover.
#
# The rule is NOT "use a CJK font". It is that no character is drawn by a font that has not
# been PROVEN to draw it. `MSung-Light` is why the distinction matters: it renders zh-Hant
# through a wrong mapping, so 最新消息 extracts as 遷劂靖詣 -- the same silent wrongness
# wearing a plausible face, and far harder to catch than a box. Every row below is proved
# by a round trip through a real PDF in `tests/test_glyph_fallback.py`; a font that fails
# it comes out of the table rather than being trusted on the strength of its name.
#
# The cost the product owner accepted with this: a CID font is resolved by the READER'S viewer, not
# embedded, so a viewer with no CJK pack may substitute its own glyphs. The text layer and
# the digest are unaffected; only the picture of the page can differ between readers.
FALLBACK_FONTS = (
    ("STSong-Light", ((0x3000, 0x303F), (0x4E00, 0x9FFF), (0xFF00, 0xFFEF)), "、漢字！"),
    ("HeiseiMin-W3", ((0x3040, 0x30FF),), "ひらがなカタカナ"),
    ("HYSMyeongJo-Medium", ((0xAC00, 0xD7AF),), "안녕하"),
)

#: Glyphs the record's own prose prints that WinAnsi does not encode. ReportLab substitutes
#: them out of Symbol/ZapfDingbats, which is why they draw; they are listed rather than
#: detected so that adding one is a deliberate act with a round-trip test behind it. The
#: geometric shapes ○ ◐ ■ □ ◇ △ ☆ are NOT here: they draw as solid black squares
#: (verified by raster, 2026-09-15) and must never be used.
VERIFIED_GLYPHS = frozenset("\u2192\u25cf\u2713\u2717\u274d")

#: Of those, the ones ReportLab draws correctly but CANNOT map back: the PDF text layer
#: returns `G` for ●, `H` for ❍ and control bytes for ✓ and ✗, because the substituted
#: Symbol/ZapfDingbats glyphs carry no ToUnicode. Measured 2026-09-17, not assumed.
#:
#: This is the same class of fault as the CJK corruption and is NOT fixed here, on purpose.
#: It is far less damaging -- a status is printed three ways (word, glyph, colour) exactly
#: so that no single channel is load-bearing, and the word sits beside the glyph in every
#: case -- and repairing it means choosing a new glyph palette for both records, which is
#: a customer-visible typographic change and the product owner's call. WinAnsi offers only • · * ° as
#: round-tripping substitutes, none of which reads as a check or a cross; the CID fonts
#: carry ● and ○ correctly but drop ✓ ✗ ❍ entirely, which is worse.
#:
#: It is pinned so it cannot GROW: `tests/test_glyph_fallback.py` fails if any glyph the
#: record prints joins this set without the decision being taken.
GLYPHS_NOT_IN_TEXT_LAYER = frozenset("\u25cf\u2713\u2717\u274d")

_FALLBACK_REGISTERED = []


def register_fallback_fonts():
    """Register the CID fonts, once. Lazy: a record with no CJK in it pays nothing."""
    if _FALLBACK_REGISTERED:
        return _FALLBACK_REGISTERED[0]
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    ok = []
    for name, _blocks, _sample in FALLBACK_FONTS:
        try:
            pdfmetrics.registerFont(UnicodeCIDFont(name))
            ok.append(name)
        except Exception:
            # A font the installed ReportLab cannot provide is not an error: its
            # characters fall through to the escape, which is honest either way.
            pass
    _FALLBACK_REGISTERED.append(frozenset(ok))
    return _FALLBACK_REGISTERED[0]


def _winansi():
    from reportlab.pdfbase import _fontdata
    from reportlab.pdfbase._glyphlist import _glyphname2unicode as g2u
    return frozenset(g2u[n] for n in _fontdata.WinAnsiEncoding
                     if n and n != ".notdef" and n in g2u)


_DRAWABLE = []


def drawing_font(ch):
    """Which font draws `ch`: "" for the document's own, a name for a fallback, None for
    nothing here can draw it -- and then it must be escaped, never printed."""
    if not _DRAWABLE:
        _DRAWABLE.append(_winansi() | {ord(c) for c in VERIFIED_GLYPHS})
    cp = ord(ch)
    if cp in _DRAWABLE[0]:
        return ""
    available = register_fallback_fonts()
    for name, blocks, _sample in FALLBACK_FONTS:
        if name in available and any(lo <= cp <= hi for lo, hi in blocks):
            return name
    return None


def _escaped(ch):
    """A character no font here can draw, printed as itself rather than as a lie.

    `<U+0416>` is drawable, self-describing, and cannot be mistaken for the character it
    stands in for -- which a notdef box extracting as "I" very much can be.
    """
    return f"&lt;U+{ord(ch):04X}&gt;"


def esc(v):
    """A value, as page markup -- in fonts proven able to draw every character of it.

    This is the single choke point where a value becomes markup, which is why the glyph
    fallback lives here rather than at the call sites: a new call site cannot forget it.
    """
    v = str(v)
    plain = v.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if v.isascii():
        return plain
    out, run, font = [], [], ""
    for ch in v:
        f = drawing_font(ch)
        if f != font:
            out.append(_span(font, run))
            run, font = [], f
        run.append(ch)
    out.append(_span(font, run))
    return "".join(out)


def _span(font, run):
    if not run:
        return ""
    if font is None:
        return "".join(_escaped(c) for c in run)
    text = "".join(run).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return text if font == "" else f'<font face="{font}">{text}</font>'


HEX64 = "0123456789abcdef"


DIGEST_MISMATCH_MARK = "SCREENSHOT DIGEST MISMATCH"


def verify_screenshot(shot):
    """Applitools stores screens content-addressed: the image path is the SHA-256 of the
    bytes (confirmed against a live image, where shasum -a 256 equalled the filename).

    So the record does not have to assert that an embedded screenshot is the right one.
    It recomputes the digest of the file it embedded and compares it to the hash in the
    stored path, then prints the verdict. A mismatch is reported, never silently dropped.
    """
    path = str(shot.get("path", ""))
    fname = path.rsplit("/", 1)[-1]
    claimed = fname[:-4] if fname.lower().endswith(".png") else fname
    claimed = claimed.lower()
    looks_addressed = len(claimed) == 64 and all(c in HEX64 for c in claimed)

    f = shot.get("file")
    if not f or not os.path.exists(f):
        shot["digest_verdict"] = "not_embedded"
        return None, ("Screenshot not embedded: the image file was not supplied to the "
                      f"generator. Stored path: {path}")
    actual = sha256(f)
    # The notes below print only the first 12 characters and send the reader to the Screen
    # index "in full" -- a cross-reference the index could not honour for a composed diff,
    # whose `digest` is an Applitools path id rather than a hash, leaving the index to
    # search the note and find only the truncated form. The digest this record CHECKED is
    # recorded here so the index prints that value rather than re-deriving one: were the
    # two ever to differ, a freshly recomputed hash would paper over the difference.
    shot["computed_sha256"] = actual
    if str(shot.get("capture") or "").lower() == "diff":
        # A comparison image is composed at fetch time — Applitools serves the checkpoint
        # screen and its diff regions separately and never stores the composite — so
        # there is no Applitools name to check it against. What CAN be checked is that
        # the bytes embedded are the bytes composed: the digest recorded then.
        made = str(shot.get("export_sha256") or "").lower()
        if not made:
            shot["digest_verdict"] = "unchecked"
            return f, (f"Comparison image embedded. SHA-256 {actual}. No digest was recorded "
                       "when it was composed, so it cannot be checked against anything.")
        if actual == made:
            shot["digest_verdict"] = "verified"
            # The claim is made in full; the 64-character digit string is not repeated
            # in the body. Every screen's full digest is carried by the Screen index,
            # which is where a reader checking one goes. A digest in a caption tells the
            # QA reader nothing it can act on and crowds out the caption's own finding.
            return f, (f"Screenshot verified. Its SHA-256 ({actual[:12]}\u2026, in full in "
                       "the Screen index) matches the digest recorded when this comparison "
                       "was composed from Applitools' checkpoint screen and diff regions, so "
                       "the image embedded is the one composed. This is the digest of the "
                       "composed export; Applitools assigned it no name, because it serves "
                       "the screen and the regions separately.")
        shot["digest_verdict"] = "mismatch"
        return f, (f"SCREENSHOT DIGEST MISMATCH. The embedded file hashes to {actual} but "
                   f"this comparison was recorded as {made} when composed. The image below "
                   "is not the one composed from the run's data and must not be relied on.")
    if not looks_addressed:
        shot["digest_verdict"] = "unchecked"
        return f, (f"Screenshot embedded from {os.path.basename(f)}. Its SHA-256 "
                   f"({actual[:12]}\u2026) is in full in the Screen index. The stored path "
                   "is not content-addressed, so the digest could not be checked against it.")
    if actual == claimed:
        shot["digest_verdict"] = "verified"
        return f, (f"Screenshot verified. Its SHA-256 ({actual[:12]}\u2026, in full in the "
                   "Screen index) matches the content-addressed name Applitools stored it "
                   "under, so this image is provably the one captured during the run.")
    shot["digest_verdict"] = "mismatch"
    return f, (f"SCREENSHOT DIGEST MISMATCH. The embedded file hashes to {actual} but "
               f"Applitools stored this screen as {claimed}. The image below is not the "
               "one captured during the run and must not be relied on.")


def digest_mismatch(sh):
    """True when this screen's embedded bytes failed the digest check.

    The verdict is recorded as data by `verify_screenshot`, the one place that knows it.
    It used to be re-derived at four call sites by asking whether the note STARTED with
    "SCREENSHOT DIGEST MISMATCH" -- but `collect` composes every note as `f"{lead} {note}"`
    and every capture class assigns a non-empty lead, so the marker never sat at index 0 and
    all four gates were false for every screen this record has ever embedded. A tampered
    screenshot rendered clean: the record drew the impostor, printed the impostor's own
    SHA-256 in the digest column, and the word MISMATCH appeared nowhere in seventeen pages.
    Honesty rule 3 is the product, so the fact it turns on is carried as a value, not as the
    shape of a sentence a later layer is free to prepend to.

    The note is still consulted for shot records not built through `collect` -- by
    membership, never by position, which is the mistake that cost this its teeth.
    """
    verdict = sh.get("digest_verdict")
    if verdict:
        return verdict == "mismatch"
    return DIGEST_MISMATCH_MARK in str(sh.get("note") or "")


def fmt_ts(iso):
    if not iso:
        return "Not reported"
    try:
        t = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        return t.strftime("%Y-%m-%d %H:%M:%S UTC")
    except ValueError:
        return str(iso)


def fmt_duration(ms):
    if ms in (None, ""):
        return "Not reported"
    total = int(ms) // 1000
    h, rem = divmod(total, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}h {m}m {sec}s" if h else (f"{m}m {sec}s" if m else f"{sec}s")


def describe_environment(envs, versions=None):
    """Get Results reports a browser NAME with no version. A version the fetcher read
    from the undocumented step-executions endpoint (`fetch_run.browser_versions_from`) is
    shown and labelled with that source, once, after the list; a browser with none reads
    "version Not reported" (claim review, one run: the record printed versions and denied
    in Record provenance that any existed)."""
    if not envs:
        return "Not reported"
    versions = versions or {}
    out = []
    read = False
    for e in envs:
        browser = e.get("browser") or "Unknown browser"
        ver = versions.get(e.get("name")) or versions.get(browser)
        read = read or bool(ver)
        label = f"{browser} {ver}" if ver else f"{browser} (version Not reported)"
        bits = [b for b in (e.get("os"), e.get("device"), e.get("viewport"),
                            e.get("orientation")) if b]
        out.append(f"{label} — {', '.join(bits)}" if bits else label)
    text = "; ".join(out)
    if read:
        text += f" ({BROWSER_VERSION_SOURCE})"
    return text


#: Where a printed browser version came from. Get Results carries none.
BROWSER_VERSION_SOURCE = ("version read from an undocumented Applitools endpoint; "
                          "reconnaissance, may change")

#: Fetchers before this fix wrote one sentence that denied any browser version existed.
_OLD_VERSION_SENTENCE = ("Browser version and the product version under test are not "
                         "returned by the API at any level and must be supplied by the test "
                         "itself.")
PRODUCT_VERSION_SENTENCE = ("The product version under test is not returned by the API at "
                            "any level and must be supplied by the test itself.")


def browser_version_provenance(bundle):
    """Record provenance's one sentence on browser version, true for THIS bundle."""
    if bundle.get("browser_versions"):
        return ("Get Results carries no browser version; those on page 1 were read from an "
                "undocumented endpoint (see Definitions).")
    return ("Get Results carries no browser version and none was read for this run, so page "
            "1 prints Not reported.")


def result_environment_label(env, versions=None):
    """One environment from the Get Results response in the shape the Eyes session labels
    use — "Chrome 153.0, Desktop, 1440×900" — so the two sources sort and shorten alike.
    The browser version comes from the test's own capture when it has one; the API
    reports none."""
    versions = versions or {}
    browser = env.get("browser") or "Unknown browser"
    ver = versions.get(env.get("name")) or versions.get(browser)
    parts = [f"{browser} {ver}" if ver else browser, env.get("device"),
             str(env.get("viewport") or "").replace("x", "×") or None]
    return ", ".join(p for p in parts if p)


def _env_key(label):
    """An environment label with the browser version dropped, so that a Get Results
    environment the API gave no version for is recognised as the same environment as the
    Eyes capture that names one."""
    parts = [p.strip() for p in str(label or "").split(",")]
    if parts:
        parts[0] = re.sub(r"\s+\d[\d.]*$", "", parts[0])
    return tuple(parts)


def record_environments(model):
    """Every environment this run was checked in, one entry each: the environments of the
    Eyes comparisons the bundle carries (diff captures and matching captures, the
    first-hand labels) and any Get Results environment none of them names. A column per
    environment, never only the ones that happened to differ."""
    captured = sorted({c["environment"] for c in model.get("eyes_comparisons") or []
                       if c.get("environment")})
    seen = {_env_key(e) for e in captured}
    extra = []
    for e in (model.get("result") or {}).get("environments") or []:
        label = result_environment_label(e, model.get("browser_versions"))
        if _env_key(label) not in seen:
            seen.add(_env_key(label))
            extra.append(label)
    return captured + extra


def derive(totals_block, kind, attributed=0):
    """Turn an aggregate count block into a per-step status, but only where the
    arithmetic is unambiguous. `attributed` is the number of steps of this kind whose
    outcome the issues array has already pinned, which are discounted first.
    Returns (status, note)."""
    if not totals_block or not totals_block.get("total"):
        return NOT_REPORTED, "No aggregate counts were returned for this step type."
    total = totals_block["total"]
    remaining = total - attributed
    if remaining <= 0:
        return NOT_REPORTED, "Aggregate counts are fully accounted for by named issues."
    for key, status in (("passed", PASS), ("failed", FAIL), ("unresolved", UNRESOLVED),
                        ("aborted", ABORTED), ("skipped", SKIPPED)):
        others = sum(v for k, v in totals_block.items()
                     if k not in ("total", key) and isinstance(v, int))
        if totals_block.get(key, 0) - (0 if key != "failed" else attributed) == remaining \
                and others - (attributed if key != "failed" else 0) <= 0:
            return status, (f"Derived: of {total} {kind} steps Applitools reported "
                            f"{totals_block[key]} as {key}"
                            + (f", and the {attributed} other outcome(s) are individually "
                               "identified in the issues list" if attributed else "")
                            + ", so this step's outcome follows unambiguously.")
    counts = ", ".join(f"{k} {v}" for k, v in totals_block.items()
                       if k != "total" and isinstance(v, int) and v)
    return NOT_REPORTED, (f"The API reported aggregate {kind} counts only ({counts}, of "
                          f"{total}) and names no step for them. No per-step outcome can "
                          "be established from the response.")


# ---------------------------------------------------------------- model

def rows_from_evidence(protocol, evidence):
    """Preferred path: the customer's protocol, one row per verify statement, each row's
    outcome taken from an evidence record emitted by an instrumented step."""
    methods = []
    for method in protocol.get("methods", []):
        rows = []
        for v in method.get("verifications", []):
            ev = evidence.get(v.get("id"))
            if ev is None:
                status, detail = NOT_REPORTED, "No evidence record was emitted for this verification."
                ts = None
            else:
                raw = str(ev.get("status", "")).strip().lower()
                status = STATUS_WORDS.get(raw, NOT_REPORTED)
                detail = ev.get("detail") or ""
                ts = ev.get("timestamp")
                if status is NOT_REPORTED and raw:
                    detail = f"{detail} (unrecognized status value: {raw!r})".strip()
            rows.append({"id": v.get("id"), "text": v.get("text", ""),
                         "requirements": v.get("requirements", []),
                         "status": status, "detail": detail, "timestamp": ts,
                         "link": None, "step_type": "checkpoint", "shots": []})
        methods.append({"id": method.get("id"), "title": method.get("title", ""),
                        "requirements": method.get("requirements", []),
                        "rows": rows, "link": None, "warning": None})
    return methods


def index_issues(result):
    """issues[].params.step_index is a 0-based index into the authored steps array.
    Verified against a real run: params.instruction matched steps[step_index] exactly,
    and the 1-based reading did not. Note the contrast with checkpoint NAMES, which are
    1-based ("<test name> - Step 10" sits at array index 9) — an easy off-by-one."""
    by_step = {}
    for iss in result.get("issues") or []:
        p = iss.get("params") or {}
        si = p.get("step_index")
        if si is not None:
            by_step.setdefault(int(si), []).append(iss)
    return by_step


def step_link(test_url, step_exec_id):
    """Deep link to one step inside the Applitools Test Analyzer.

    Not a documented route and not a guessed one: it is the URL the UI itself displays
    when a step is selected, captured from a live session, and `selectedStepId` was then
    confirmed to be the step-execution record's own metadata.id. Returns None rather than
    a half-formed URL if either half is missing — a link that does not resolve is worse
    than no link in a record someone is meant to audit.
    """
    if not test_url or not step_exec_id:
        return None
    sep = "&" if "?" in str(test_url) else "?"
    return f"{test_url}{sep}selectedStepId={step_exec_id}"


def exec_positions(steps, expansion):
    """Map each authored step index to its 0-based position in execution order, and to
    the number of executions it accounts for. A reusable flow ('run "Login"') expands
    into several executed steps at run time; that expansion is what makes step_exec_index
    differ from step_index. Verified on one run: predicted position 23 for authored
    step 19 matched the payload's step_exec_index exactly."""
    pos, size, cursor = {}, {}, 0
    flows = [i for i, s in enumerate(steps)
             if str(s.get("instruction", "")).startswith('run "')]
    # attribute the whole expansion to the reusable flow when there is exactly one
    per_flow = expansion + 1 if len(flows) == 1 else 1
    for i, s in enumerate(steps):
        n = per_flow if (i in flows and len(flows) == 1) else 1
        pos[i], size[i] = cursor, n
        cursor += n
    return pos, size, (len(flows) == 1 or expansion == 0)


def account(kind_totals, steps_of_kind, pos, size, fail_pos, attributed, observed_not_run=0):
    """Work out what the aggregate counts establish about each individual step.

    Returns {authored_index: (status, reason)}.

    The key move is positional. Once a failing step is named by the issues list, the run
    stopped there, so every step after it did not run and every step before it did. If
    the number of executions after the failure exactly accounts for all the remaining
    non-passing outcomes, then every step before the failure passed — individually, not
    just in aggregate. Where it does not account for them, one or more steps that ran
    before the failure did not pass and the response never says which; those are marked
    Indeterminate with the exact counts, rather than being called passes.
    """
    out = {}
    if not kind_totals or not kind_totals.get("total"):
        return {i: (NOT_REPORTED, "No aggregate counts were returned for this step type.")
                for i in steps_of_kind}

    total = kind_totals["total"]
    passed = kind_totals.get("passed", 0)
    non_pass = {k: v for k, v in kind_totals.items()
                if k not in ("total", "passed") and isinstance(v, int) and v}

    # simplest case first: a single outcome accounts for every step of this kind,
    # so each one follows by arithmetic with no positional reasoning needed
    for key, status in (("passed", PASS), ("failed", FAIL), ("unresolved", UNRESOLVED),
                        ("aborted", ABORTED), ("skipped", SKIPPED)):
        if kind_totals.get(key) == total:
            return {i: (status, f"Derived: Applitools reported {total} of {total} steps "
                                f"of this type as {key}, so this step's outcome follows "
                                "unambiguously.")
                    for i in steps_of_kind}

    unattributed = [i for i in steps_of_kind if i not in attributed]
    if fail_pos is None:
        before, after = unattributed, []
    else:
        before = [i for i in unattributed if pos[i] < fail_pos]
        after = [i for i in unattributed if pos[i] > fail_pos]

    execs_after = sum(size[i] for i in after)
    execs_before = sum(size[i] for i in before)
    attributed_here = sum(1 for i in steps_of_kind if i in attributed)

    not_run = sum(kind_totals.get(k, 0) for k in NOT_RUN_KEYS)
    failing = sum(kind_totals.get(k, 0) for k in FAILING_KEYS) - attributed_here

    # steps positioned after the failure did not run; they absorb not-run outcomes first
    for i in after:
        out[i] = (ABORTED, "Derived: this step sits after the failure named above, so the "
                           "run had already stopped and it did not execute.")
    # a reviewer who read the run in the Applitools UI can pin a did-not-run step that
    # the API leaves anonymous; those are discounted here and labelled Observed on the row
    leftover_not_run = not_run - execs_after - observed_not_run

    if failing <= 0 and leftover_not_run <= 0:
        for i in before:
            out[i] = (PASS, f"Derived: the run stopped at the failure named below. Of "
                            f"{total} steps of this type {passed} passed, and every other "
                            "outcome is accounted for by the failure and the steps after "
                            "it, so this step passed.")
        return out

    if failing <= 0:
        # everything unaccounted is a did-not-run outcome, not a defect
        for i in before:
            out[i] = (PASS_OR_SKIPPED,
                      f"Of the {execs_before} executions before the failure, {passed} "
                      f"passed and {leftover_not_run} was recorded as skipped, meaning it "
                      "did not run — typically a conditional branch not taken inside a "
                      "reusable flow. No step before the failure failed. The response does "
                      "not identify which step was skipped, so this row is either a pass "
                      "or a step that did not execute.")
        return out

    for i in before:
        out[i] = (INDETERMINATE,
                  f"Of the {execs_before} executions before the failure, {passed} passed "
                  f"and {failing} failed without being named in the issues list. This "
                  "step's individual outcome is not established.")
    return out


# One box for every screen in the record. Screens used to be sized against a per-row
# budget that halved when a row carried more than one shot, so two captures of identical
# pixel dimensions rendered at 19% on one row and 8% on the next. An auditor comparing
# two rows was comparing two scales, which is a defect in a document whose whole purpose
# is comparison.
SCREEN_MAX_H = 2.6 * inch
MAX_DRAWN_PER_ROW = 2
# How much empty page is worth breaking a step row in half for. Below this,
# a too-tall row moves whole to the next page and the gap is accepted; at or
# above it, the gap is large enough that filling it beats keeping the row
# intact. See StepTable.split.
MIN_SPLIT_HEIGHT = 2.5 * inch

# Findings promotion. A signature reaching two pages is a cross-page finding, except in
# the categories whose content is unique to each page by construction — one page's copy
# is its own — where a two-page coincidence says nothing about the site. Those must also
# be widespread.
#
# Both gates are needed and they are ANDed. Under the fraction alone a promoted
# signature needs f*N pages, so at most c/f signatures can ever be promoted whatever N
# is — that bound is what keeps the findings section flat on a 400-URL batch. Under the
# floor alone the bound is c*N/k, which grows with N. But the fraction alone is inert
# below N=9: a signature already needs 2 pages to be considered and 2 of 6 is 33%. The
# floor is what makes the gate do real work on small runs.
#
# The floor is 3 rather than a round 4 because one run's 404-page nav text change
# touches 3 of 6 pages and is a genuine finding; a floor of 4 would demote it.
UNIQUE_PER_PAGE = {"ContentTextShort", "ImageSource", "LinkTarget"}
WIDESPREAD_FRACTION = 0.25
WIDESPREAD_MIN_PAGES = 3
# UNIQUE_PER_PAGE in words, for the sentence that states the promotion rule.
UNIQUE_PER_PAGE_WORDS = "text, image source or link target"
# A site-wide finding's exemplar gets the page, not a thumbnail: SCREEN_MAX_H renders a
# full-page capture at around 10% of captured size, which shows nothing.
EXEMPLAR_MAX_H = 7 * inch

#: The record's own emphasis on the rectangles its caption names. NOT a second hue:
#: `fetch_run.highlight` already draws every region in one pink, the record is printed
#: and photocopied, and a distinction carried by hue alone dies in greyscale. Near-black
#: against that pink survives both. Drawn OUTSIDE the rectangle (see EMPHASIS_PAD) — four
#: of one run's five findings name a FONT change, so ink over the glyphs would make
#: the figure refute its own caption.
EMPHASIS_EDGE = (17, 17, 17)
EMPHASIS_WIDTH = 2
#: Clear of the 2px pink outline `fetch_run.DIFF_EDGE` already draws, so the two marks
#: read as two marks rather than as one thick smear.
EMPHASIS_PAD = 3

SCREEN_SELECTIONS = {
    "after": "after — the screen each step that ran left behind (the comparison, where there is one)",
    "main": "main — image validations, and every step that failed",
    "all": "all — every screen captured for this run",
    "none": "none — no screens embedded",
}


class ScreenSelectionError(ValueError):
    """--screens was given something that names no selection. It is refused, not guessed."""


def parse_screens(spec):
    """`after` (default), `main`, `all`, `none`, or a list of UI step numbers such as `2,4,6`."""
    raw = "after" if spec is None else str(spec).strip().lower()
    if raw in SCREEN_SELECTIONS:
        return raw
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if parts and all(p.isdigit() for p in parts):
        # Kept as strings: a row's id is the UI step number as text, and comparing it to
        # an int silently matched nothing at all.
        return {str(int(p)) for p in parts}
    raise ScreenSelectionError(
        f"--screens {spec!r} names no selection. Use main, all, none, or a list of UI "
        "step numbers such as 2,4,6.")


def screen_size(iw, ih, max_w, max_h=SCREEN_MAX_H):
    """Fit a capture inside BOTH a width and a height box, the same box every time.

    FullPage captures are often several thousand pixels tall; scaling on width alone
    produces a single row metres long. Nothing here depends on the row the screen sits in,
    which is the point: identical captures render identically wherever they appear.
    """
    scale = min(max_w / iw, max_h / ih, 1.0)
    return iw * scale, ih * scale, scale


def _selected(row, selection):
    if selection == "none":
        return False
    if selection == "all":
        return True
    if selection == "after":
        return row.get("status") not in (ABORTED, SKIPPED)
    if isinstance(selection, set):
        return str(row.get("id")).strip() in selection
    # "main": what a reader opens the record to see. An image validation shows what was
    # compared against the baseline, whatever its outcome; a failure always carries its
    # picture whether or not it was an image check. A step that never ran validated
    # nothing, so it contributes no evidence and no screen.
    status = row.get("status")
    if status == FAIL:
        return True
    if status in (ABORTED, SKIPPED):
        return False
    return str(row.get("step_type") or "").strip().lower() == "checkpoint"


def mark_screens(methods, selection):
    """Mark which screens are drawn, and report the selection so the page can state it.

    A screen that is not drawn is NOT removed: it keeps its file and its verified digest
    and is still listed in the screen index. Two PDFs of one run can now differ in what
    they embed, so a record that did not say which selection produced it would not be
    self-describing.
    """
    total = rendered = 0
    for m in methods:
        for r in m.get("rows") or []:
            keep = _selected(r, selection)
            shots = r.get("shots") or []
            # "If diffs then show diff, otherwise show actual." Under main, a row that
            # carries Applitools' comparison draws that and not the context captures
            # around the step; they stay in the record and in the screen index.
            has_diff = selection in ("main", "after") and any(
                str(sh.get("capture") or "").lower() == "diff" for sh in shots)
            eligible = []
            for sh in shots:
                total += bool(sh.get("file"))
                # A comparison is two screens on disk. The arm is never DRAWN by this
                # selection (the both-arms figure composes it from the same file), but it
                # is carried, listed and hashed, so it must be counted in the same total
                # the Screen index prints and Deviations subtracts from.
                total += bool(baseline_arm_screen(sh))
                is_diff = str(sh.get("capture") or "").lower() == "diff"
                sh["render"] = False
                if selection == "after" and not is_diff \
                        and str(sh.get("capture") or "").lower() != "after":
                    continue
                if bool(sh.get("file")) and keep and (is_diff or not has_diff):
                    # Rank comparisons above the context captures, and keep shot order
                    # within a rank so `before` still precedes `after`.
                    eligible.append((0 if is_diff else 1, len(eligible), sh))
            # More than two boxes plus captions overflows the page frame. The cap is
            # decided HERE, once, so the count the screen index prints is the count
            # actually drawn; the rest stay listed there with their digests.
            #
            # The cap is a BUDGET, not an ordering. It used to be spent in shot order,
            # and a diff-bearing row's order is before, after, diff... -- so both slots
            # went to the context captures and every comparison lost its flag. On a site
            # scan the findings section draws comparison exemplars and nothing else, so
            # `--screens all` embedded ZERO pictures while reporting itself as "every
            # screen captured for this run": 5 image placements under `main` and 0 under
            # `all` on run-1a2b3c4d (measured 2026-09-21). `all` is documented as a
            # SUPERSET of `main`; asking for more must never deliver less.
            #
            # Under `main` only comparisons are eligible when the row carries one, so
            # ranking changes nothing there -- it is what stops `all` inverting the
            # preference `main` states.
            for _, _, sh in sorted(eligible, key=lambda e: (e[0], e[1]))[:MAX_DRAWN_PER_ROW]:
                sh["render"] = True
                rendered += 1
    label = (SCREEN_SELECTIONS[selection] if isinstance(selection, str)
             else "steps " + ", ".join(str(n) for n in sorted(selection)))
    # The header row and the Deviations unembedded item print the short word the user
    # typed (`--screens main`), never the long descriptive label a sentence needs.
    key = (selection if isinstance(selection, str)
           else ",".join(str(n) for n in sorted(selection, key=int)))
    return {"rendered": rendered, "total": total, "label": label, "key": key,
            "selection": selection}


def steps_from_reported(records):
    """Authored-equivalent steps for a test that authored none of its own.

    URL-list and visual-QA tests are generated by Applitools at run time: the Get Results
    payload carries `steps: []` for them, and the only record of what actually ran is the
    per-step execution record. That record is the strongest source the honesty rules
    recognise — "Reported" — so where a test authored nothing it must be allowed to
    CONSTITUTE the rows, not merely decorate rows drawn from an empty array. Before this,
    such a run rendered a correct header, a truthful note and no evidence whatsoever.

    Nothing here is inferred. One row per executed step, in the order the endpoint
    returned them, carrying only the type and the instruction that record stated. A step
    the record gives no text for keeps the generic label the authored path uses; no
    description is invented to fill the column.
    """
    return [{"type": r.get("type") or "",
             "instruction": r.get("instruction"),
             "from_execution_record": True}
            for r in sorted(records, key=lambda r: int(r["ui_step"]))]


def rows_from_run(result, evidence, observations=(), screenshots=(), step_statuses=()):
    """Fallback path: no protocol supplied, so report what the API alone establishes
    about each step of each test, optionally resolved by observations read from the UI."""
    methods = []
    tests = result.get("tests", [])

    # issues[] is a property of the RUN, not of a test, and carries no test id — only a
    # step_index. In a multi-test run that index names a step in every test at once.
    # Verified on the live Locales run: four issues all sat at step_index 2 and
    # differed only by url, and indexing them by step alone marked a test that passed all
    # five of its own steps as failed. So they are attributable only when the run holds one
    # test. Nothing is lost where step-executions is available: it reports each test's own
    # failure, stamped with the test it belongs to. What is lost is the issue's reason
    # text, which is better than a reason attached to the wrong test.
    run_issues = index_issues(result)
    issues_by_step = run_issues if len(tests) == 1 else {}
    orphan_issues = 0 if len(tests) == 1 else sum(len(v) for v in run_issues.values())

    # A per-step status or a screen belongs to exactly one test. ui_step restarts at 1 for
    # every test in a run, so the step number alone names no subject — and this loop runs
    # once per test over the same flat lists. Without this filter a run's second test was
    # rendered with the first test's statuses and screens, which reached the status column
    # as "Reported: Applitools records this step as ..." about a test Applitools recorded
    # nothing of the sort for.
    def mine(rec, test):
        stated = rec.get("test_id")
        if stated:
            return str(stated) == str(test.get("id"))
        # No attribution stated. With one test in the run there is no other subject it
        # could belong to, so it is attributable — which is every bundle written before
        # test_id existed. With more than one, it is not, and this record refuses to guess.
        return len(tests) == 1

    for test in tests:
        steps = test.get("steps", [])
        totals = test.get("totals") or result.get("totals") or {}

        # A test that authored no steps still executed. Fall back to its own per-step
        # execution record so the run is reported from the evidence that does exist,
        # rather than from the empty array the API returned. Only records attributable to
        # THIS test are eligible: ui_step restarts at 1 in every test, so an unfiltered
        # list would hand one test another's steps.
        from_record = False
        if not steps:
            owned = [r for r in step_statuses
                     if r.get("ui_step") is not None and mine(r, test)]
            if owned:
                steps = steps_from_reported(owned)
                from_record = True

        nlp_idx = [i for i, s in enumerate(steps) if s.get("type") != "checkpoint"]
        cp_idx = [i for i, s in enumerate(steps) if s.get("type") == "checkpoint"]
        expansion = (totals.get("nlp") or {}).get("total", len(nlp_idx)) - len(nlp_idx)
        pos, size, resolvable = exec_positions(steps, expansion)
        fail_pos = min((pos[i] for i in issues_by_step if i in pos), default=None)

        # observations are keyed by the Applitools UI step number, which is the execution
        # position + 1 — the number shown on screen and in "The test failed at step N"
        obs_rows = {}
        obs_not_run = {"nlp": 0, "cp": 0}
        for o in observations:
            ui = o.get("ui_step")
            if ui is None:
                continue
            for i in range(len(steps)):
                lo, hi = pos[i] + 1, pos[i] + size[i]
                if lo <= int(ui) <= hi:
                    obs_rows.setdefault(i, []).append(o)
                    if str(o.get("status", "")).lower() in NOT_RUN_KEYS:
                        obs_not_run["cp" if steps[i].get("type") == "checkpoint"
                                    else "nlp"] += 1
                    break

        # Per-step outcomes reported directly by the step-executions endpoint, keyed by
        # UI step number. This is the status Applitools itself holds for each executed
        # step; it removes the arithmetic that "Derived" rows depend on. A row spanning a
        # reusable flow takes the status of the flow step itself (the first position in
        # its range); the expanded child steps are reported underneath it.
        unattributed = 0
        reported = {}
        for r in step_statuses:
            if r.get("ui_step") is None:
                continue
            if not mine(r, test):
                unattributed += not r.get("test_id")
                continue
            reported[int(r["ui_step"])] = r

        # When rows cannot be matched to executed steps, nothing keyed by executed step
        # (the per-step record, observations, screens, step links, page status codes) may
        # join to a row by position: executed step N is then not authored row N, and such
        # a join once put Pass on every row and derived Passed over a failed step.
        unmatched = bool(expansion) and not resolvable
        from record_verdict import page_not_served

        shot_rows = {}
        loose_shots = 0
        for sh in screenshots:
            ui = sh.get("ui_step")
            if ui is None:
                continue
            if not mine(sh, test):
                unattributed += not sh.get("test_id")
                continue
            if unmatched:
                loose_shots += 1
                continue
            for i in range(len(steps)):
                if pos[i] + 1 <= int(ui) <= pos[i] + size[i]:
                    shot_rows.setdefault(i, []).append(sh)
                    break

        derived = {}
        derived.update(account(totals.get("nlp"), nlp_idx, pos, size, fail_pos,
                               issues_by_step, obs_not_run["nlp"]))
        derived.update(account(totals.get("checkpoints"), cp_idx, pos, size, fail_pos,
                               issues_by_step, obs_not_run["cp"]))

        uniform = None
        expanded = None
        unserved = []
        if unmatched:
            n_exec = len(steps) + expansion
            # Every record of this test counts, including one past the executed total
            # (totals that undercount): a failed step there is still a failed step.
            mine_exec = dict(reported)
            raw_of = lambda r: str(r.get("status") or "").strip().lower()
            missing = sum(1 for u in range(1, n_exec + 1) if u not in mine_exec)
            unserved = [u for u in sorted(mine_exec) if page_not_served(mine_exec[u])]
            named = any(i in issues_by_step for i in range(len(steps)))
            # Every row passed whichever executed steps it covers ONLY when every executed
            # step has a record, every record reads passed, every page was served, and no
            # issue names a row (an issue would contradict the records).
            if (n_exec and not missing and not unserved and not named
                    and all(raw_of(r) == "passed" for r in mine_exec.values())):
                uniform = (STATUS_WORDS.get("passed", PASS), "passed", len(mine_exec))
            odd = [u for u in sorted(mine_exec) if raw_of(mine_exec[u]) != "passed"]
            expanded = (f"This test authored {len(nlp_idx)} action steps but Applitools "
                        f"executed {len(nlp_idx) + expansion}, and more than one reusable "
                        "flow could account for the difference, so execution order cannot "
                        "be reconstructed. Only outcomes named in the issues list are "
                        "attributable to a row.")
            if uniform:
                expanded += (" Every one of its executed steps has a record in Applitools' "
                             f"per-step execution record, and all {len(mine_exec)} records read "
                             "'passed', so every row reads Pass, whichever executed steps it "
                             "covers.")
            else:
                if odd:
                    expanded += (" Applitools' per-step execution record reports "
                                 + "; ".join(f"executed step {u} "
                                             + (raw_of(mine_exec[u]) or "with no status")
                                             for u in odd) + ".")
                if unserved:
                    expanded += " Its record shows " + "; ".join(
                        f"executed step {u} was not served (HTTP {mine_exec[u].get('status_code')})"
                        for u in unserved) + "."
                if missing:
                    expanded += (f" {missing} executed step{'s have' if missing != 1 else ' has'} "
                                 "no per-step record.")
                if (named and not (odd or unserved or missing) and len(mine_exec) >= n_exec):
                    expanded += (f" Every one of its {len(mine_exec)} executed steps is recorded "
                                 "as 'passed' in Applitools' per-step execution record, but the "
                                 "issues list names a row that did not pass, so the two disagree "
                                 "and no other row reads Pass on the record alone.")
                n_listed = len(odd) + len(unserved) + missing
                if n_listed:
                    expanded += (" Which row each belongs to cannot be determined."
                                 if n_listed > 1 else
                                 " Which row it belongs to cannot be determined.")
            if loose_shots:
                expanded += (f" {loose_shots} screen{'s' if loose_shots != 1 else ''} captured "
                             f"by this test {'are' if loose_shots != 1 else 'is'} not shown under "
                             "any row, because the step that captured "
                             f"{'each' if loose_shots != 1 else 'it'} cannot be matched to one.")
        elif expansion:
            expanded = (f"A reusable flow in this test expanded {len(nlp_idx)} authored "
                        f"action steps into {len(nlp_idx) + expansion} executed steps. "
                        "Execution positions below account for that expansion.")

        rows = []
        for i, step in enumerate(steps):
            stype = step.get("type", "")
            text = step.get("instruction") or step.get("name") or f"({stype} step)"
            extra = []
            if stype == "checkpoint":
                if step.get("match_level"):
                    extra.append(f"Match level: {step['match_level']}")
                if step.get("capture_type"):
                    extra.append(f"Capture: {step['capture_type']}")
                if step.get("dynamic_ignore_patterns"):
                    extra.append("Dynamic patterns: " + ", ".join(step["dynamic_ignore_patterns"]))

            if i in issues_by_step:
                # the issues list names this exact step — the strongest evidence available
                bits = []
                status = FAIL
                for iss in issues_by_step[i]:
                    p = iss.get("params") or {}
                    raw = str(p.get("nlpStatus") or "").strip().lower()
                    status = STATUS_WORDS.get(raw, FAIL)
                    msg = str(iss.get("message", "")).strip()
                    err = str(p.get("error", "")).strip()
                    # message and params.error are often the same string
                    tail = msg if err.rstrip(".").lower() == msg.rstrip(".").lower() else f"{msg} {err}"
                    bits.append(f'{iss.get("code", "issue")}: {tail}'.strip())
                note = ("Attributed: the issues list names this step as step_index "
                        f"{i} (0-based) and its instruction matches this row exactly. " + " ".join(bits))
            elif i in derived:
                status, note = derived[i]
            else:
                status, note = NOT_REPORTED, f"Unrecognized step type {stype!r}."

            if expanded and not resolvable and i not in issues_by_step:
                status = NOT_REPORTED
                note = ("Not attributable — see the note above this table. The issues "
                        "list does not name this step.")

            # A directly reported per-step outcome supersedes anything derived by
            # arithmetic. Where the issues list also names the step, the two are compared
            # rather than one silently overwriting the other.
            lo_ui, hi_ui = pos[i] + 1, pos[i] + size[i]
            rep = None if unmatched else reported.get(lo_ui)
            if uniform and i not in issues_by_step:
                status = uniform[0]
                note = ("Reported: every executed step of this test has a per-step "
                        f"execution record, and all {uniform[2]} records read 'passed', so "
                        "this row reads Pass whichever executed steps it covers. "
                        + " ".join(extra)).strip()
            if rep:
                raw = str(rep.get("status") or "").strip().lower()
                seen = STATUS_WORDS.get(raw, NOT_REPORTED)
                kids = [reported[u] for u in range(lo_ui + 1, hi_ui + 1) if u in reported]
                kid_note = ""
                if kids:
                    tally = {}
                    for k in kids:
                        tally[str(k.get("status"))] = tally.get(str(k.get("status")), 0) + 1
                    odd = [k for k in kids if str(k.get("status")) != "passed"]
                    kid_note = (" This step expanded into "
                                + ", ".join(f"{v} {k}" for k, v in sorted(tally.items()))
                                + " executed step(s)."
                                + ("" if not odd else " Steps that did not pass: "
                                   + "; ".join(f"step {k['ui_step']} {k.get('status')}"
                                               + (f" — {k.get('instruction')}" if k.get("instruction") else "")
                                               for k in odd) + "."))
                if i in issues_by_step and seen != status:
                    note = (f"CONFLICTING EVIDENCE. The issues list attributes this step as "
                            f"{status}, but the per-step record reports it as {raw!r}. "
                            "Both are shown because neither can be preferred silently. "
                            + note)
                else:
                    if i in issues_by_step:
                        note = note + (f" The per-step record independently reports this "
                                       f"step as {raw!r}, which agrees.")
                    else:
                        status = seen
                        # A rolled-up row reads the least conclusive state of the flow
                        # step and every step inside it: a skipped step is not a pass.
                        # A skipped navigate is left out when the rest of the flow ran
                        #; kid_note above still prints it.
                        from record_verdict import (least_conclusive, ignorable_navigate_skips,
                                                    IGNORED_NAVIGATE_NOTE)
                        # Every position inside the flow must report a result of its own.
                        ignored = (ignorable_navigate_skips(kids)
                                   if len(kids) == hi_ui - lo_ui else set())
                        rolled = least_conclusive(
                            [seen] + [STATUS_WORDS.get(str(k.get("status") or "").strip().lower(),
                                                       NOT_REPORTED) for k in kids
                                      if k.get("ui_step") not in ignored])
                        roll_note = ""
                        if rolled != seen:
                            status = rolled
                            roll_note = (f" This row reads {rolled}, the least conclusive "
                                         "result among the steps it rolls up.")
                        # After "This row reads", which protocol_report's cause regex ends on.
                        roll_note += "".join(f" Navigate step {u} was skipped and "
                                             f"{IGNORED_NAVIGATE_NOTE}." for u in sorted(ignored))
                        note = (f"Reported: Applitools records this step as {raw!r} in its "
                                f"per-step execution record (UI step {lo_ui})." + kid_note
                                + roll_note + " " + " ".join(extra)).strip()

            for o in ([] if unmatched else obs_rows.get(i, [])):
                raw = str(o.get("status", "")).strip().lower()
                seen = STATUS_WORDS.get(raw, NOT_REPORTED)
                where = (f"Applitools UI step {o['ui_step']}"
                         + (" inside this reusable flow" if size[i] > 1 else ""))
                if size[i] > 1 and seen in (SKIPPED, ABORTED):
                    note = (f"Observed: {where} did not run ({raw}). "
                            f"{o.get('detail', '')} The remaining executions of this flow "
                            "passed.").strip()
                else:
                    status = seen
                    note = f"Observed: {where} recorded as {raw}. {o.get('detail','')}".strip()

            ev = evidence.get(str(i)) or evidence.get(str(i + 1))
            if ev:
                raw = str(ev.get("status", "")).strip().lower()
                status = STATUS_WORDS.get(raw, status)
                note = ev.get("detail") or note

            lo, hi = pos[i] + 1, pos[i] + size[i]
            ui = str(lo) if lo == hi else f"{lo}–{hi}"
            # A row spanning a reusable flow links to the first step of its range.
            first = {} if unmatched else (reported.get(lo) or {})
            row_link = step_link(test.get("testResultsUrl"), first.get("step_exec_id"))
            detail = " ".join(extra + [note]).strip()
            shots = []
            for sh in shot_rows.get(i, []):
                f, note = verify_screenshot(sh)
                env = sh.get("environment")
                capture = str(sh.get("capture") or "").strip().lower()
                declared = sh.get("step_type")
                alert = False

                # Fail closed on a mis-mapped screen. A digest proves an image came from
                # this run; it proves nothing about WHICH step produced it. That mapping
                # is supplied by the caller, and a wrong ui_step previously rendered an
                # action step's context capture as a checkpoint's validated screen — the
                # one error class this record must never make silently.
                # The two payloads use different vocabularies for the same thing: the
                # authored steps[] says "user_action" where the per-step execution record
                # says "nlp". Comparing them literally cries wolf on every action step. The
                # distinction that actually decides evidence class is checkpoint vs not,
                # because only a checkpoint compares against a baseline.
                is_cp = lambda t: str(t or "").strip().lower() == "checkpoint"
                if declared and is_cp(declared) != is_cp(stype):
                    alert = True
                    lead = (f"SCREEN MAPPING ERROR. This image is recorded against a "
                            f"{declared!r} step, but step {ui} of this run is a {stype!r} "
                            "step. One of them compares against a baseline and the other "
                            "does not, so this image must not be read as evidence for this "
                            "row.")
                elif capture in ("before", "after"):
                    # Before/after views are captured around a step at the automation
                    # browser's own viewport. Nothing was compared against a baseline, so
                    # they are context even when the step they bracket is a checkpoint.
                    lead = (f"Context capture ({capture}) from this step"
                            + (f" on {env}" if env else "")
                            + ". No baseline comparison was performed on this image, so it "
                              "is not evidence of a verification.")
                elif capture == "diff":
                    if stype != "checkpoint":
                        alert = True
                        lead = ("SCREEN MAPPING ERROR. This image is recorded as a baseline "
                                "comparison, but this row is not a checkpoint, so no "
                                "comparison can have taken place here.")
                    else:
                        n_reg = sh.get("diff_regions")
                        lead = ("Applitools comparison for this checkpoint"
                                + (f" on {env}" if env else "") + ": the checkpoint screen "
                                "with the regions Applitools reports as differing from the "
                                "baseline highlighted"
                                + (f" ({n_reg} region{'s' if n_reg != 1 else ''})" if n_reg is not None else "")
                                + ". The regions are Applitools' own comparison result; the "
                                "highlighting was drawn onto the screen by the generator.")
                        res = str(sh.get("resolution") or "").lower()
                        if res == "accepted":
                            who = sh.get("saved_by")
                            lead += (" Applitools records this session as Passed: the "
                                     "differences were reviewed and accepted into the baseline"
                                     + (f" by {who}" if who else "") + ".")
                        elif res == "unresolved":
                            lead += (" Applitools records this session as Unresolved: the "
                                     "differences await a human verdict.")
                        elif res:
                            lead += f" Applitools records this session as {sh.get('eyes_status')}."
                elif capture == "validated":
                    if stype != "checkpoint":
                        alert = True
                        lead = ("SCREEN MAPPING ERROR. This image is recorded as a validated "
                                "screen, but this row is not a checkpoint, so no baseline "
                                "comparison can have taken place here.")
                    else:
                        lead = ("Validated screen compared against the baseline by this "
                                "checkpoint" + (f" on {env}." if env else "."))
                else:
                    # No capture class stated. The generator will not guess one from the
                    # step type: that inference is what produced a mislabelled record.
                    lead = ("Screen recorded against this step. The bundle does not state "
                            "whether this image was compared against a baseline, so it is "
                            "not established as evidence of a verification.")
                shots.append({"file": f, "note": f"{lead} {note}", "alert": alert,
                              "capture": capture or None,
                              "step_type": stype,
                              "diff_regions": sh.get("diff_regions"),
                              "resolution": sh.get("resolution"), "saved_by": sh.get("saved_by"),
                              "eyes_status": sh.get("eyes_status"),
                              "environment": env,
                              **{k: sh[k] for k in ("regions", "classified_regions",
                                                    "unclassified_regions",
                                                    "checkpoint_size") if k in sh},
                              # The baseline arm travels by PREFIX, never by name. Naming
                              # the keys is precisely what lost it: `801ebbb` stamped
                              # eleven `baseline_*` keys in the fetcher, this projection
                              # was never widened, and ten of them evaporated here in
                              # silence -- an allowlist drops an unknown producer key
                              # without crashing, so the model simply never heard of the
                              # baseline and the record told readers to re-fetch captures
                              # that were already on disk. A prefix cannot drift from its
                              # producer; a hand-maintained list already did, for six days.
                              **{k: v for k, v in sh.items()
                                 if k.startswith("baseline_")},
                              "computed_sha256": sh.get("computed_sha256"),
                              "digest_verdict": sh.get("digest_verdict"),
                              "digest": (sh.get("path") or "").rsplit("/", 1)[-1][:-4]})
            if stype == "checkpoint":
                from record_verdict import checkpoint_outcome
                status, roll_note = checkpoint_outcome(status, shots)
                if roll_note:
                    detail = f"{detail} {roll_note}".strip()

            rows.append({"id": ui, "text": text, "requirements": [],
                         "status": status, "detail": detail, "timestamp": None,
                         "link": row_link, "step_type": stype, "shots": shots,
                         # First-hand retrieval evidence from the step-executions record.
                         # `attribute_rollups` needs it to tell a page that failed to load
                         # from one whose checkpoint is merely undecided; without it the
                         # guard is dormant and the rule launders real failures. Absent on
                         # bundles predating the field, which `not_served` reads as UNKNOWN.
                         "status_code": first.get("status_code")})

        note = expanded
        if from_record:
            note = " ".join(filter(None, [
                f"This test authored no steps of its own — Applitools generated them at "
                f"run time, and the Get Results payload returns an empty step list for it. "
                f"The {len(steps)} rows below are the steps the run actually executed, as "
                "this test's own per-step execution record reports them, in the order that "
                "record returned them.", expanded]))
        refusals = []
        if unattributed:
            refusals.append(
                f"{unattributed} per-step record(s) supplied with this run name no test. "
                f"This run contains {len(tests)} tests and step numbering restarts in each "
                "one, so those records cannot be attributed to a test and were not used "
                "here.")
        if orphan_issues:
            refusals.append(
                f"The run reports {orphan_issues} issue(s), but the API records an issue "
                f"against the run and a step number, never against a test. With {len(tests)} "
                "tests in this run, no issue can be attributed to one of them, so none was "
                "used here. Where a step is marked failed below, that comes from this "
                "test's own per-step execution record.")
        if refusals:
            refusals.append("The rows below report only what this test's own evidence "
                            "establishes.")
            note = " ".join(([note] if note else []) + refusals)

        from record_verdict import attribute_rollups
        attribute_rollups(rows)

        # SG: the test's OWN comparison counters travel with its rows. A run that mixes a
        # test which settled every comparison with one that settled none is ambiguous only
        # at run level; each test's counters still leave exactly one answer for that test's
        # cells. Read at run level, one site scan withheld 18 cells its own data settles.
        methods.append({"id": test.get("name") or test.get("id"),
                        "title": f'{test.get("type", "")} — status {test.get("status", "")}'.strip(" —"),
                        "requirements": [], "rows": rows, "results": test.get("results"),
                        "test_id": test.get("id"),
                        # False when the record says execution order cannot be reconstructed: a row's
                        # id is then not its executed step, and no step value may join to it.
                        "rows_match_steps": not (expansion and not resolvable),
                        # pages an unmatched test's records say were never served, counted
                        # here because no row may carry another step's status code
                        "not_served_unattributed": len(unserved),
                        "link": test.get("testResultsUrl"), "warning": note})
    return methods


def collect(bundle):
    result = (bundle.get("run") or bundle).get("result") or {}
    protocol = bundle.get("protocol") or {}
    evidence = {str(e.get("verify_id")): e for e in (bundle.get("evidence") or [])
                if e.get("verify_id") is not None}

    if protocol.get("methods"):
        methods = rows_from_evidence(protocol, evidence)
        mode = "protocol"
    else:
        methods = rows_from_run(result, evidence, bundle.get("observations") or [],
                                bundle.get("screenshots") or [],
                                bundle.get("step_statuses") or [])
        mode = "run"

    tally = {k: 0 for k in ORDER}
    for m in methods:
        for r in m["rows"]:
            tally[r["status"]] += 1

    # Steps whose own step-executions record says the page was never retrieved. Computed
    # ONCE, here, so every surface reads the same number: the PDF and the HTML share this
    # model, and a count derived independently at each call site is how two surfaces drift.
    from record_verdict import page_not_served
    n_unattributed = sum(m.get("not_served_unattributed", 0) for m in methods)
    n_not_served = (sum(1 for m in methods for r in m["rows"] if page_not_served(r))
                    + n_unattributed)

    # Every Eyes comparison the bundle carries: the diff captures (a comparison that found
    # a difference) and `matching_captures` (a comparison Eyes reported as matching its
    # baseline). One run holds 2 + 7 of them while `results.steps_existing` is
    # absent; reading only the diff captures made that run look like one environment
    # that compared nothing.
    eyes_comparisons = (
        [sh for sh in bundle.get("screenshots") or []
         if isinstance(sh, dict) and sh.get("capture") == "diff"]
        + [mc for mc in bundle.get("matching_captures") or []
           if isinstance(mc, dict) and (mc.get("matching") or mc.get("eyes_status"))])

    return {"result": result, "protocol": protocol, "methods": methods,
            "tally": tally, "mode": mode, "shape": run_shape(methods, result),
            "not_served": n_not_served,
            # the part of not_served counted in EXECUTED steps of tests whose rows cannot
            # be matched to them; never divided by a row count
            "not_served_unattributed": n_unattributed,
            "eyes_comparisons": eyes_comparisons,
            "browser_versions": bundle.get("browser_versions") or {},
            "issues": result.get("issues") or [],
            "api_counts": result.get("results") or {},
            "api_totals": result.get("totals") or {}}


# Step types that only a site scan has. A scan is a degenerate flow — openpage a URL,
# run an Eyes check, repeat — and its step narrative says nothing its URL did not.
SCAN_STEP_TYPES = {"openpage", "checkpoint"}


TEST_TYPE_SHAPE = {"url_list_test": "site-scan", "custom_flow_test": "custom-flow"}


def shapes_of_tests(bundle):
    """Each test's shape as Applitools reported its type in run.result.tests, None for a type not in the table."""
    run = bundle.get("run") if isinstance(bundle, dict) else None
    result = run.get("result") if isinstance(run, dict) else None
    tests = (result.get("tests") if isinstance(result, dict) else None) or []
    return [TEST_TYPE_SHAPE.get(str(t.get("type") or "").lower()) if isinstance(t, dict) else None
            for t in tests]


def is_custom_flow(bundle):
    """True only when every test of the run is a custom_flow_test. "custom flows only should have
    Execution record and not the others" -- report.py builds only the execution record for one, the menu opens it on
    Enter, and the index lists only it. No tests, a mixed run, an unknown type or no bundle is not one, and keeps
    every file. `tui.opens_review_page` is the mirror rule for URL-list runs."""
    shapes = shapes_of_tests(bundle)
    return bool(shapes) and all(s == "custom-flow" for s in shapes)


def run_shape(methods, result=None):
    """Which document this run needs: "site-scan" or "custom-flow".

    Applitools reports the answer: tests[].type is url_list_test or custom_flow_test.
    This record ranks Reported above Derived on every row, so the reported type wins.
    A run whose tests are of different types is a custom flow — the longer document —
    because a scan's brevity can only be justified for a run that is entirely a scan.

    A type that is absent or unrecognised (a bundle fetched before this field was read,
    or a type Applitools adds later) is a test we cannot classify, so it cannot be part
    of a run we call entirely a scan: beside a recognised type it reads as a custom flow.

    Only when NO test carries a recognised type does the step-type inference stand in: a
    run made only of openpage and checkpoint steps is a scan; anything else, or anything
    unknown, is a flow, because unknown means we cannot prove the narrative is redundant.
    """
    kinds = [TEST_TYPE_SHAPE.get(str(t.get("type") or "").lower())
             for t in ((result or {}).get("tests") or [])]
    known = {k for k in kinds if k is not None}
    if known:
        # Any unclassifiable test alongside a recognised one, or two recognised kinds in
        # one run, takes the longer document — the scan's brevity needs the whole run.
        # Several tests of one recognised kind are still that kind.
        if len(known) > 1 or any(k is None for k in kinds):
            return "custom-flow"
        return known.pop()
    for m in methods or []:
        for r in m.get("rows") or []:
            if str(r.get("step_type") or "").strip().lower() not in SCAN_STEP_TYPES:
                return "custom-flow"
    return "site-scan"


# ---------------------------------------------------------------- differences

# Applitools' diff categories, in words. Anything not listed is split on its capitals so
# a category this table has never seen still reads as words rather than being dropped.
CATEGORY_WORDS = {
    "ContentTextLong": "long text content", "ContentTextShort": "text",
    "FontSize": "font size", "FontFamily": "font family", "FontColor": "font colour",
    "FontWeight": "font weight", "FontStyle": "font style", "HeadingRole": "heading role",
    "LayoutBorderStyle": "border style", "LayoutBorderColor": "border colour",
    "LayoutBackgroundColor": "background colour", "LayoutPosition": "position",
    "LayoutSize": "size", "LayoutMargin": "margin", "LayoutPadding": "padding",
    "ImageSource": "image source", "LinkTarget": "link target",
}
VALUE_MAX = 60      # characters of a before/after value shown inline


def category_words(category):
    if category in CATEGORY_WORDS:
        return CATEGORY_WORDS[category]
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(category or "")).lower() or "change"


def _short(v):
    v = " ".join(str(v if v is not None else "").split())
    return v if len(v) <= VALUE_MAX else v[:VALUE_MAX - 1].rstrip() + "\u2026"


_DOTNET_COLOR = re.compile(r"Color \[A=(\d+), R=(\d+), G=(\d+), B=(\d+)\]")
_CSS_COLOR = re.compile(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*"
                        r"(?:,\s*([0-9.]+)\s*)?\)")


def _hex(r, g, b, alpha, opaque):
    """A colour as the hex a stylesheet would use. Fully transparent is "transparent";
    a partial alpha is stated, since hex alone would hide it."""
    if alpha == 0:
        return "transparent"
    return f"#{r:02x}{g:02x}{b:02x}" + (f" (alpha {alpha})" if alpha != opaque else "")


def _colour(v):
    """Applitools reports colours two ways - a .NET Color struct from the rendered DOM
    and a CSS colour function from the stylesheet. Both read as hex here, so the same
    colour is the same words wherever it came from. Anything else is left alone."""
    v = v.strip()
    m = _DOTNET_COLOR.fullmatch(v)
    if m:
        a, r, g, b = (int(x) for x in m.groups())
        return _hex(r, g, b, a, 255)
    m = _CSS_COLOR.fullmatch(v)
    if m:
        r, g, b = (int(x) for x in m.groups()[:3])
        a = m.group(4)
        a = float(a) if a is not None else 1.0
        return _hex(r, g, b, int(a) if a in (0.0, 1.0) else a, 1)
    return v


def _value(category, v):
    # A font-family value is a fallback stack; the first entry is the font the page
    # asked for and the rest is what a browser would substitute. Only the first is the
    # change worth recording.
    v = str(v if v is not None else "")
    if category == "FontFamily" and "," in v:
        v = v.split(",", 1)[0]
    if category == "FontFamily":
        v = v.strip().strip('"\'')
    return _short(_colour(v))


def is_long_text_not_returned(d):
    """The comparison model's sentinel rule, one rule for both records.
    `ContentTextLong` with neither side returned is the API declining the text; it is a
    coverage limit with a count, never a finding (compare_model._empty_long_text)."""
    import compare_model as cm            # compare_model imports this module at load
    return cm._empty_long_text(d.get("category"), cm.normalise(d.get("baseline")),
                               cm.normalise(d.get("checkpoint")))


def describe_change(d):
    """One DOM-level change as Applitools reported it: category, before, after.

    Long text content arrives with empty values on both sides (Applitools does not
    return the text itself), so it is stated as a change rather than as "" -> ""."""
    cat = d.get("category")
    words = category_words(cat)
    before, after = _value(cat, d.get("baseline")), _value(cat, d.get("checkpoint"))
    if is_long_text_not_returned(d):
        # Not "changed" -- nothing establishes what, or that the
        # words differ at all; the comparison record's rule, in the same words.
        return f"{words}: {LONG_TEXT_NOT_RETURNED}"
    if not before and not after:
        return f"{words} changed"
    return f"{words} {before} \u2192 {after}"


def _size(sz):
    sz = sz or {}
    return f"{sz.get('width')}\u00d7{sz.get('height')}" if sz.get("width") and sz.get("height") else None


def screen_index_lead_in(shape, drawn_n):
    """The Screen index's closing sentence, chosen by what the build DREW.

    It used to be chosen by record SHAPE, and a site scan always got "Screens are not
    reproduced in this record". That was true only for as long as a site scan drew
    nothing, which was itself a defect: `--screens all` spent its per-row cap on the
    context captures and starved the comparisons, so nothing survived to be drawn. Fixing
    the cap made a site scan draw four screens on one run and turned this sentence
    false on the same page -- found on the raster, invisible from the source and from a
    green suite. A sentence that describes what the record rendered must be derived from
    what it rendered.

    A site scan has no step table for this sentence to point at; it draws its screens in
    the findings section. The custom-flow wording names one, so it must not leak across
    shapes -- the same bug class the deleted per-URL index's absent-section tests pinned.
    """
    where = "in the step table above" if shape == "custom-flow" else "above"
    listed = f"Screens not reproduced {where} are still listed here, every one with its digest."
    # `None` is UNKNOWN, not zero: a caller that never recorded what it drew (unit models
    # predating the `drawn` count) leaves this undecidable. Only a measured zero may say
    # nothing was reproduced -- asserting it on an unknown is the same class of overclaim
    # as the sentence this function exists to fix, one branch along.
    if drawn_n is None:
        return listed
    if not drawn_n:
        return ("Screens are not reproduced in this record; every one is listed "
                "here with its digest.")
    return listed


BASELINE_ARM_STATES = ("baseline_available", "baseline_unavailable",
                      "baseline_not_fetched")


def baseline_arm_state(sh):
    """Which of FIVE states this comparison's baseline arm is in, and why.

    A diff figure shows both arms. When it can show only one, the reader is owed the
    reason -- a lone panel with no explanation is indistinguishable from the defect the
    both-arms change exists to fix, and it carries more authority because the reader
    believes they have seen the before state.

    The three states are not two. A shot written before the fetcher reached for the
    baseline arm has neither pixels nor a reason, and a two-state reader falls to the
    implicit else and draws that unexplained panel.

    Re-measured 2026-09-21 after the shot projection was widened: of the 66 diff shots
    in the 7 bundles on this machine that carry any, 48 are in that state and 18 are
    `baseline_available` with their PNG verified present on disk. The earlier reading
    here -- "all 66" -- was taken THROUGH the projection bug it was describing, which
    stripped every `baseline_*` key but `baseline_size` between the bundle and the
    model. A number sampled downstream of a defect measures the defect, not the world.

    `not_fetched` is read from the POSITIVE marker `baseline_fetch_attempted` being
    absent, never from `baseline_path` being missing. Absence of a key is not a fact:
    inferring the state from a pair of absences would silently reclassify any later
    fetcher bug as "this bundle is simply older", disguising a failure as an explained
    state. Only something the fetcher actively wrote may claim that it tried -- so a
    marked shot with neither pixels nor reason surfaces as an UNEXPLAINED
    unavailability, which is what it is.

    `baseline_available` is a claim about BYTES, not about a string being non-empty.
    This branch used to return it on the TRUTHINESS of a path -- no existence check, no
    digest, no re-hash. That was inert while the function had no production caller; the
    Screen index widening makes a widened row the first one, and that row prints a
    Verification cell, so the unchecked branch would have printed "Verified" beside bytes
    nothing verified. Two further shapes hide behind a non-empty path, and neither may
    read available: the file may be named and gone, and it may be named and present with
    nothing recorded to check it against.

    A file that IS here but hashes to something else is the FOURTH state. It is neither
    available nor unavailable: it WAS retrieved, so "could not be retrieved" is false and
    would send the reader to re-fetch a file they already have, when what they owe it is
    an investigation. It speaks `verify_screenshot`'s words, which the record already
    defines, so the fourth state adds no vocabulary to DEFINITIONS.

    Returns `(state, reason)`. `reason` is None only for `baseline_available`, where
    nothing is missing and nothing is owed.
    """
    if sh.get("baseline_path") or sh.get("baseline_file"):
        f = sh.get("baseline_file") or sh.get("baseline_path")
        if not os.path.exists(f):
            return ("baseline_unavailable",
                    "The baseline capture is named in this bundle but the file is not "
                    f"beside the record: {f}. There is nothing to show beside the "
                    "checkpoint, and nothing to re-hash. Re-fetch the run to record it.")
        made = str(sh.get("baseline_export_sha256") or "").strip().lower()
        actual = sha256(f)
        # Recorded, never re-derived on the way out: the index prints the digest this
        # function CHECKED, so that were the two ever to differ a fresh hash could not
        # paper over the difference. Same contract as `computed_sha256` above.
        sh["baseline_computed_sha256"] = actual
        if not made:
            return ("baseline_unchecked",
                    "The baseline capture is in this bundle, but no digest was recorded "
                    "when it was exported, so its bytes cannot be checked against "
                    f"anything. Its SHA-256 is {actual}. Whether these are the bytes "
                    "Applitools served was not observed by this record.")
        if actual != made:
            return ("baseline_mismatch",
                    f"BASELINE DIGEST MISMATCH. The baseline file hashes to {actual} but "
                    f"this comparison recorded {made} when it was exported. The baseline "
                    "arm is not the one this comparison was composed from and must not "
                    "be relied on.")
        return "baseline_available", None
    if not sh.get("baseline_fetch_attempted"):
        return ("baseline_not_fetched",
                "The baseline capture was not retrieved when this run was fetched, so "
                "there is nothing to show beside the checkpoint. This is a property of "
                "the bundle this record was built from, not a finding about the page. "
                "Re-fetch the run to record it.")
    reason = (sh.get("baseline_unavailable") or "").strip()
    if not reason:
        return ("baseline_unavailable",
                "The baseline capture was reached for but is not in this bundle, and no "
                "reason was recorded. Treat the absence as unexplained.")
    return "baseline_unavailable", f"The baseline capture could not be retrieved: {reason.rstrip('.')}."


# The three states in which the record actually HOLDS the arm's bytes. A screen the
# record holds is a screen the Screen index must list, whatever its digest turned out to
# say; the other two states name no file, so listing them would invent evidence.
BASELINE_ARM_HELD = ("baseline_available", "baseline_unchecked", "baseline_mismatch")


def baseline_arm_screen(sh):
    """The baseline arm's file when this record carries those bytes, else None.

    One comparison is TWO screens on disk -- `fetch_run` composes and hashes both arms --
    but the Screen index counted only the checkpoint side, so its own promise ("every
    screen captured for this run that the record carries") was false for 18 of the 81
    screens one run holds. This is the single predicate `mark_screens` and the index
    both ask, so the total they print and the remainder Deviations computes cannot drift
    apart into two numbers for one population.
    """
    if str(sh.get("capture") or "").lower() != "diff":
        return None
    if baseline_arm_state(sh)[0] not in BASELINE_ARM_HELD:
        return None
    return sh.get("baseline_file") or sh.get("baseline_path")


def difference_lines(sh):
    """What Applitools found on this page, for the step row: the capture extent if the
    two captures differ in size, then every region it could classify, then a count of
    the regions it could not. Nothing Applitools reported is left out; a bundle made
    before regions were recorded says so rather than reading as "no differences"."""
    if "regions" not in sh:
        return ["The regions Applitools reported for this comparison were not recorded "
                "in the bundle this record was built from, which predates region detail. "
                "Re-fetch the run to record them."]
    lines = []
    b, c = _size(sh.get("baseline_size")), _size(sh.get("checkpoint_size"))
    if b and c and b != c:
        lines.append(f"Baseline is {b} px, checkpoint {c} px: the two captures do not "
                     "cover the same extent of the page.")
    unclassified = 0
    for r in sh.get("regions") or []:
        if not r.get("descriptions"):
            unclassified += 1
            continue
        what = "; ".join(describe_change(d) for d in r["descriptions"])
        lines.append(f"At ({r['left']}, {r['top']}), {r['width']}\u00d7{r['height']} px: {what}.")
    if unclassified:
        lines.append(f"{unclassified} further region{'s differ' if unclassified != 1 else ' differs'} "
                     "without a DOM-level classification from Applitools.")
    return lines


def resolution_words(sh):
    res = str(sh.get("resolution") or "").lower()
    if res == "accepted":
        who = sh.get("saved_by")
        return "Accepted into the baseline" + (f" by {who}" if who else "")
    if res == "unresolved":
        return "Awaiting a human verdict"
    return str(sh.get("eyes_status") or "Not stated")


def _category_counts(shots):
    counts = {}
    for sh in shots:
        for r in sh.get("regions") or []:
            for d in r.get("descriptions") or []:
                w = category_words(d.get("category"))
                counts[w] = counts.get(w, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))


def _comparisons(methods):
    for m in methods:
        for r in m.get("rows") or []:
            for sh in r.get("shots") or []:
                if str(sh.get("capture") or "").lower() == "diff":
                    yield r, sh


def _host(url):
    """The lower-case host of a URL, or None where the value names none."""
    m = re.match(r"https?://([^/?#:]+)", str(url or ""), re.I)
    return m.group(1).lower() if m else None


def _step_key(ident):
    m = re.match(r"\d+", str(ident or ""))
    return int(m.group()) if m else 0


def common_host(methods):
    """The scheme and host every compared page shares, or None if they do not share one.

    A run of pages from one site repeats the same host on every row, three times per
    step once each environment has a row of its own. Stating it once and printing paths
    is the same information in a fraction of the width."""
    hosts, seen = set(), False
    for r, _ in _comparisons(methods):
        m = re.match(r"(https?://[^/]+)(/.*)?$", str(r.get("text") or ""))
        if not m:
            return None
        seen = True
        hosts.add(m.group(1))
    return hosts.pop() if seen and len(hosts) == 1 else None


def difference_rollup(methods):
    shots = [sh for _, sh in _comparisons(methods)]
    return {"comparisons": len(shots),
            "classified": sum(sh.get("classified_regions") or 0 for sh in shots),
            "unclassified": sum(sh.get("unclassified_regions") or 0 for sh in shots),
            "by_category": _category_counts(shots)}


BANDS = (
    # "every compared page" carried the same false scope the Findings lead-in did: the
    # band holds changes on every page that DIFFERED, and a run can compare pages that
    # differ nowhere (one run compares twelve and six of them match).
    ("site-wide", "Site-wide",
     # The band's grain is the bare step number, which restarts in every
     # test -- on one run F1 sits on 8 of the 12 differing screens and on every
     # differing step NUMBER. The gloss says the grain it holds at.
     "at every step number with differences (a step number counts once, however many "
     "tests ran it): one change to make, not one per page"),
    ("shared", "Shared by several pages",
     "the pages that share it likely share a component or stylesheet"),
)


def pages_note(steps, all_steps):
    """Which pages a change is on, in whichever way is shorter. A change on every page
    needs no note; one on most pages is described by the page it is missing from, which
    is the clue; one on few pages is described by the pages it is on."""
    if len(steps) == len(all_steps):
        return ""
    missing = [st for st in all_steps if st not in steps]
    if len(missing) < len(steps):
        return f"not step{'s' if len(missing) > 1 else ''} {', '.join(missing)}"
    return f"step{'s' if len(steps) > 1 else ''} {', '.join(steps)}".replace("steps ", "step ")


def short_environments(all_envs):
    """Short names for a run's environments, for a table column that cannot carry
    "Chrome 153.0, Desktop, 1440×900" on one line.

    environment_label composes "browser, device, viewport". Browser and device name the
    environment on their own in almost every run, and the browser's patch version is not
    something a reader chooses between; the viewport is added back only where it is what
    tells two environments apart. A label this cannot parse is left as it is."""
    parsed = {}
    for env in all_envs:
        parts = [p.strip() for p in str(env).split(",")]
        browser = re.sub(r"\s+\d[\d.]*$", "", parts[0]) if parts else ""
        device = parts[1] if len(parts) > 2 else ""
        parsed[env] = (" ".join(p for p in (browser, device) if p), parts[-1] if len(parts) > 2 else "")
    counts = {}
    for short, _ in parsed.values():
        counts[short] = counts.get(short, 0) + 1
    out = {}
    for env, (short, viewport) in parsed.items():
        if not short:
            out[env] = env
        elif counts[short] > 1 and viewport:
            out[env] = f"{short} {viewport}"
        else:
            out[env] = short
    return out


def environments_note(envs, n_envs, short=None):
    """Which environments a change is in, when it is not in all of them."""
    if len(envs) >= n_envs:
        return ""
    short = short or {}
    return "only in " + ", ".join(short.get(e, e) for e in envs)


def difference_signatures(methods):
    """The same change wherever it occurs across the run, ranked so the reader knows
    where to start: pages affected first, then environments, then occurrences.

    A change's signature is its wording from describe_change, so two regions read as
    the same change exactly when the step rows print them the same way. Regions with
    no DOM-level classification have no signature and are counted elsewhere."""
    steps, envs, comparisons = set(), set(), 0
    # `steps` is the bare step id, which restarts at 1 in every test, so it
    # collapses two tests' step 4 into one "page". It stays the grain of the bands and the
    # promotion rule (moving it would move the figure set); the Findings lead-in counts
    # SCREENS instead -- one per test, step and environment carrying a diff capture --
    # which is the grain `results.steps_existing` denominates.
    screens = set()
    hosts_seen = set()
    long_text = {"n": 0, "steps": set()}
    groups = {}
    for mi, r, sh in ((mi, r, sh) for mi, m in enumerate(methods)
                      for r, sh in _comparisons([m])):
        comparisons += 1
        steps.add(r["id"])
        env = sh.get("environment") or ""
        envs.add(env)
        screens.add((mi, r["id"], env))
        # (baseline host, checkpoint host) of this capture: the step visited the
        # checkpoint's URL, and the shot names the baseline Eyes compared it with.
        oriented = (_host(sh.get("baseline_url")), _host(r.get("text")))
        hosts_seen.add(oriented)
        # How often each signature occurs in THIS comparison, so the exemplar can be the
        # page that shows the change most rather than the first page that carries it.
        here = {}
        for reg in sh.get("regions") or []:
            for d in reg.get("descriptions") or []:
                if is_long_text_not_returned(d):
                    # counted, never a signature -- as one it collapsed every
                    # page's unknown text into one key and sorted to Findings rank 2.
                    long_text["n"] += 1
                    long_text["steps"].add(r["id"])
                    continue
                change = describe_change(d)
                g = groups.setdefault(change, {"steps": set(), "envs": set(), "n": 0,
                                               "category": d.get("category") or "",
                                               "candidates": []})
                g["steps"].add(r["id"])
                g["envs"].add(env)
                g["n"] += 1
                here[change] = here.get(change, 0) + 1
        for change, occurrences in here.items():
            # Every comparison carrying this signature is a candidate exemplar, not just
            # the richest. Which screens are DRAWN is decided separately by --screens, and
            # the richest comparison can be one the selection excluded; a finding must not
            # lose its picture when a drawable sibling carries the same change.
            groups[change]["candidates"].append({"row": r, "shot": sh, "n": occurrences})

    all_steps = sorted(steps, key=_step_key)
    n_pages, n_envs = len(all_steps), len(envs)
    short_envs = short_environments(sorted(envs))
    items = []
    for change, g in groups.items():
        item_steps, item_envs = sorted(g["steps"], key=_step_key), sorted(g["envs"])
        site_wide = n_pages > 1 and len(item_steps) == n_pages
        items.append({
            "change": change,
            "category": g["category"],
            # Ranked richest first, ties to the earlier comparison — sorted stably on the
            # negated count, so the exemplar a bundle yields is the same on every build.
            "exemplars": sorted(g["candidates"], key=lambda c: -c["n"]),
            "exemplar": (sorted(g["candidates"], key=lambda c: -c["n"]) or [None])[0],
            "steps": item_steps,
            "environments": item_envs,
            "occurrences": g["n"],
            "site_wide": site_wide,
            "band": ("site-wide" if site_wide
                     else "page-specific" if len(item_steps) == 1 else "shared"),
            "pages_note": pages_note(item_steps, all_steps),
            "environments_note": environments_note(item_envs, n_envs, short_envs)})
    items.sort(key=lambda i: (-len(i["steps"]), -len(i["environments"]), -i["occurrences"],
                              i["change"]))
    for rank, item in enumerate(items, 1):
        item["rank"] = rank
    # No `extent_mismatch`: the bare-inequality predicate is retracted (see the note in
    # `findings_section`). Leaving the number in the signature is how it travelled once --
    # the comparison record dropped the claim, this one kept the number, and the number
    # grew a paragraph back.
    # A signature is counted in the direction Applitools
    # compared it. Round 1 also printed a deduplicated "counted once per pair" figure, and
    # its pairing rule merged 5 pairs on one run whose two directions were both found on
    # captures compared the same way round -- two changes, counted as one (vicky measured
    # 73 oriented changes against the 67 printed). The ruling removes that figure rather
    # than computing another: the record states the direction rule and whether it applies.
    # `both_ways` is a run-level fact: some capture compared host X against Y and another
    # compared Y against X. A self-comparison (X against X) is neither way round.
    both_ways = any(b and k and b != k and (k, b) in hosts_seen for b, k in hosts_seen)
    return {"pages": n_pages, "environments": n_envs, "comparisons": comparisons,
            "screens": len(screens), "both_ways": both_ways, "items": items,
            "long_text_not_returned": long_text["n"],
            "long_text_steps": len(long_text["steps"])}


def step_number_sentence(methods):
    """Whether a bare step number names one page on this run.

    Findings count step numbers, which restart at 1 in every test. Where each step number
    visited one path in every test -- allowing the two spellings a migration gives one
    page, "/x.html" and "/x" -- a step number IS a page and the record says so; where one
    step number visited two paths, it says that instead. Checkpoint rows only; a run with
    one test, or with a checkpoint whose URL is not URL-shaped, gets no sentence."""
    tests = [m for m in methods or [] if any(
        str(r.get("step_type") or "").lower() == "checkpoint" for r in m.get("rows") or [])]
    if len(tests) < 2:
        return ""
    paths = {}
    for m in tests:
        for r in m.get("rows") or []:
            if str(r.get("step_type") or "").lower() != "checkpoint":
                continue
            hit = re.match(r"https?://[^/?#]+([^?#]*)", str(r.get("text") or ""), re.I)
            if not hit:
                return ""
            bare = re.sub(r"\.html?$", "", hit.group(1), flags=re.I).rstrip("/") or "/"
            paths.setdefault(str(r.get("id")), set()).add(bare)
    if all(len(v) == 1 for v in paths.values()):
        return ("On this run each step number is the same page in every test that ran it, "
                "so a step number stands for one page.")
    return ("On this run a step number can be a different page in different tests, so "
            "the step numbers below are not a count of pages.")


def is_promoted(item, n_pages):
    """Whether a signature belongs in the run-wide findings rather than on its own URL."""
    n = len(item["steps"])
    if item["category"] in UNIQUE_PER_PAGE:
        return n >= WIDESPREAD_MIN_PAGES and n >= WIDESPREAD_FRACTION * n_pages
    return n >= 2


def findings_model(methods):
    """Split every signature into the run-wide findings and the per-URL demotions.

    Demoted is not dropped. Every change Applitools reported appears in the record
    exactly once — in the findings section or on the row of the URL it was found on —
    and a reader looking at one URL sees everything found on it.

    `findings_by_step`/`demoted_by_step` key by the bare step id, which restarts at 1 in
    every method (the `applitools-issues-not-per-test` class of bug): a site scan with two
    tests numbers both "1".."N", so keying by that alone attributes one test's findings to
    the OTHER test's identically-numbered row — one site scan's second test has no Eyes
    session at all and still inherited the first test's F1...F24. `findings_by_shot` keys
    by the actual diff shot object (`id(sh)`) each finding's exemplar candidates touched,
    which is unique across the whole run regardless of step-id collisions; a caller that
    wants a row's own findings matches its own shots against this map instead of matching
    step ids against `findings_by_step`.
    """
    sig = difference_signatures(methods)
    promoted, demoted = [], []
    for item in sig["items"]:            # already ranked by pages, environments, occurrences
        (promoted if is_promoted(item, sig["pages"]) else demoted).append(item)
    for n, item in enumerate(promoted, 1):
        item["fid"] = f"F{n}"
    demoted_by_step, findings_by_step, findings_by_shot, demoted_by_shot = {}, {}, {}, {}
    for item in demoted:
        for st in item["steps"]:
            demoted_by_step.setdefault(st, []).append(item)
        # Finding 4 (latent, same class as B5a): the Screen index still
        # attached a demoted change to a row by bare step id, which restarts at 1 in
        # every method — unreachable in either real bundle today (neither has two
        # methods that both carry diff shots), but the identical defect B5a was raised
        # to fix, in the sibling code path. `demoted_by_shot` keys by the actual diff
        # shot object each item's exemplar candidates touched, same technique as
        # `findings_by_shot` below.
        for c in item.get("exemplars") or []:
            demoted_by_shot.setdefault(id(c["shot"]), []).append(item)
    for item in promoted:
        for st in item["steps"]:
            findings_by_step.setdefault(st, []).append(item["fid"])
        for c in item.get("exemplars") or []:
            findings_by_shot.setdefault(id(c["shot"]), []).append(item["fid"])
    return dict(sig, promoted=promoted, demoted=demoted,
                demoted_by_step=demoted_by_step, findings_by_step=findings_by_step,
                findings_by_shot=findings_by_shot, demoted_by_shot=demoted_by_shot)


# ---------------------------------------------------------------- flowables

def data_table_style(*, head=True, separators=False, extra=()):
    """The one TableStyle this document draws, in the scientific convention.

    A heavy rule opens the table, a light rule closes the header, a heavy rule closes the
    table, and nothing else is drawn. Vertical rules and banded rows are what make a page
    of data read as a spreadsheet; their job here is done by alignment and padding. The
    first and last columns are flush with the text block so the table reads as part of the
    page rather than as an object dropped onto it.

    `head` may be a count, for a table whose header occupies more than one row (a spanned
    band caption above its column heads). `separators=True` adds a hairline under every
    interior row, for tables long enough that the eye needs help tracking across. `extra`
    takes additional commands — a SPAN, a per-row colour — that a caller genuinely needs;
    they are appended last, so a caller can override.

    It is a module-level factory rather than a literal inside `data_table` so the contract
    can be asserted directly: ReportLab 5.0.1 gives no way back to a built Table's style,
    but `TableStyle.getCommands` is public.
    """
    n_head = int(head)
    cmds = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("LEFTPADDING", (0, 0), (0, -1), 0),
        ("RIGHTPADDING", (-1, 0), (-1, -1), 0),
        ("LINEABOVE", (0, 0), (-1, 0), 0.9, RULE_HEAVY),
        ("LINEBELOW", (0, -1), (-1, -1), 0.9, RULE_HEAVY),
    ]
    if n_head:
        cmds.append(("LINEBELOW", (0, n_head - 1), (-1, n_head - 1), 0.4, RULE_HEAVY))
    if separators:
        cmds.append(("LINEBELOW", (0, n_head), (-1, -2), 0.25, RULE_LIGHT))
    cmds.extend(extra)
    return TableStyle(cmds)


def data_table(data, col_widths, *, head=True, separators=False, align="LEFT",
               extra=(), cls=Table, **kw):
    """A table in the scientific convention: horizontal rules only.

    `cls` lets a caller supply a Table subclass — the step table splits its own rows — and
    `**kw` reaches that subclass's constructor. Everything else about the table's look is
    `data_table_style`, and nothing outside this module-level pair styles a table.
    """
    t = cls(data, colWidths=col_widths, hAlign=align, repeatRows=int(head), **kw)
    t.setStyle(data_table_style(head=head, separators=separators, extra=extra))
    return t


def fact_list(pairs, s, width):
    """Run facts as a margin-labelled list, not a grid.

    A label and its value are not a table: there is no second row to compare against and
    nothing to scan down. Ruling them turns nine plain facts into a wall of boxes. The
    label sits in the margin column, the value on the document's alignment line, and the
    rules are left out entirely.
    """
    data = [[Paragraph(esc(k), s["label"]), Paragraph(v, s["cell"])] for k, v in pairs]
    t = Table(data, colWidths=[LABEL_W, width - LABEL_W], hAlign="LEFT")
    t.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("LEFTPADDING", (1, 0), (1, -1), GUTTER),
    ]))
    return t


def section(title, s, width, level=2):
    """A heading and the rule that opens its section, as one unbreakable unit.

    The heading styles carry their own spaceBefore for the rare call site that does not go
    through here; the clone drops it, because the rule already owns the space above.
    """
    key = "h2" if level == 2 else "h3"
    head = ParagraphStyle(f"{key}-sec", parent=s[key], spaceBefore=0)
    bar = HRFlowable(width=width, thickness=0.9 if level == 2 else 0.4,
                     color=RULE_HEAVY, spaceBefore=20 if level == 2 else 10,
                     spaceAfter=5, hAlign="LEFT")
    return KeepTogether([bar, Paragraph(esc(title), head)])


def status_cell(word, s, style="cell"):
    """Status as glyph plus word in the status colour — never a tinted field.

    A fill says "this cell is special"; a glyph and a word say which status it is, and keep
    saying it in greyscale and to a reader who cannot see colour at all.
    """
    return Paragraph(esc(glyphed(word)), ParagraphStyle(
        f"st{word}", parent=s[style], textColor=WORD_COLORS.get(word, INK)))


def verdict_block(word, sentence, s, width):
    """The record's verdict, stated once, at the top, in four channels at once.

    Position, size, the glyph and the colour all carry it, so the block survives greyscale
    printing and colour-blind reading with nothing lost. This is the only element in the
    document allowed to be loud: a record exists to state a verdict, and a reader who takes
    nothing else from the page must take this.
    """
    vs = ParagraphStyle("v", parent=s["verdict"],
                        textColor=WORD_COLORS.get(word, INK), leftIndent=CONTENT_X)
    out = [HRFlowable(width=width, thickness=2, color=RULE_HEAVY,
                      spaceBefore=6, spaceAfter=9, hAlign="LEFT"),
           Paragraph(esc(glyphed(word)), vs)]
    if sentence:
        out.append(Paragraph(esc(sentence), s["lead"]))
    out.append(HRFlowable(width=width, thickness=0.5, color=RULE_HEAVY,
                          spaceBefore=9, spaceAfter=4, hAlign="LEFT"))
    return KeepTogether(out)


def widths_for(show_req, width):
    return ([0.55 * inch, width - 3.05 * inch, 1.3 * inch, 1.2 * inch] if show_req
            else [0.55 * inch, width - 1.75 * inch, 1.2 * inch])


class StepTable(Table):
    """The custom-flow step table: rows stay whole across page breaks unless a row is
    taller than a page, and only then does it continue on the next page between two of
    its flowables.

    Only a custom flow renders step rows. A site scan's evidence is its Coverage matrix
    and Screen index, whose rows are text and digests and cannot approach a page — see
    run_shape.

    A row may be taller than a page. MAX_DRAWN_PER_ROW bounds the screens a row draws,
    but every screen a step carries still adds caption text, drawn or not, and a
    checkpoint with three Applitools sessions produced a 665 pt row in a 676 pt frame
    (one run, 2026-09-15). ReportLab aborts the build on such a row unless
    splitInRow is set — but with it set, Table.split falls through to an in-row split
    whenever a row merely straddles a page boundary, which would leave a step's number
    and status on one page and its screens on the next for rows that fit a page whole.

    So: split between rows wherever that works. If no whole row fits, the choice is
    between breaking the row open here and carrying it whole to the next page, leaving
    the rest of this one blank — and that choice turns on how much page is being left
    blank. At the top of a page, moving on gains nothing at all. Below the top, it costs
    whatever room is left: one run (2026-09-15) gave up 366 pt on page 10, 438 pt
    on page 19 and 510 pt on page 23 to keep three rows intact. So split inside a row
    at the top of a page, or wherever at least MIN_SPLIT_HEIGHT of page would otherwise
    go to waste; below that the gap is small enough to accept, and the row stays whole.
    Nothing is dropped to make a row fit."""

    def split(self, availWidth, availHeight):
        self._calc(availWidth, availHeight)
        parts = self._splitRows(availHeight, doInRowSplit=False)
        if parts:
            return parts
        at_top = getattr(getattr(self, "_frame", None), "_atTop", True)
        if at_top or availHeight >= MIN_SPLIT_HEIGHT:
            return self._splitRows(availHeight, doInRowSplit=True)
        return []


def method_table(method, s, width, show_req, drawn_set=None):
    """`drawn_set`, when given, is a set this function adds to whenever it actually
    embeds a screenshot image — named distinctly from the local `drawn` counter below
    (how many of a row's own screens have been drawn, for the MAX_INLINE cap), which
    tracks a different thing at a different scope."""
    cols = ["Step", "Verification", "Requirement", "Result"] if show_req else \
           ["Step", "Verification", "Result"]
    data = [[Paragraph(esc(c), s["colhead"]) for c in cols]]
    for r in method["rows"]:
        text = esc(r["text"])
        if r["detail"]:
            text += f'<br/><font size="7.2" color="#5b5b5b">{esc(r["detail"])}</font>'
        if r["timestamp"]:
            text += f'<br/><font size="7.2" color="#5b5b5b">Recorded {esc(fmt_ts(r["timestamp"]))}</font>'
        verif = [Paragraph(text, s["cell"])]
        # A row can collect many screens — a reusable flow's range gathers a before and
        # after for every step inside it. Rendering them all overflows the page frame, so
        # only the first few are drawn. The rest are NOT dropped: every screen is still
        # listed with its verified digest below, because omitting evidence silently is
        # exactly what this record must not do.
        all_shots = r.get("shots") or []
        # How many a row may draw before it would overflow the page frame. The screens
        # that ARE drawn are chosen by --screens, not by their position in the row.
        MAX_INLINE = 4
        drawn = 0
        max_w = (widths_for(show_req, width)[1]) - 0.2 * inch
        sizes = {}
        for sh in all_shots:
            if sh.get("file") and sh.get("render", True):
                try:
                    sizes[sh["file"]] = ImageReader(sh["file"]).getSize()
                except Exception:
                    pass          # reported below, where the image is drawn
        overflow = [i for i, sh in enumerate(all_shots)
                    if i >= MAX_INLINE and str(sh.get("capture") or "").lower() != "diff"
                    and not (sh.get("alert") or digest_mismatch(sh))]
        overflow_at = overflow[0] if overflow else None
        for n_sh, sh in enumerate(all_shots):
            render = sh.get("render", True)
            if sh.get("file") and render:
                try:
                    iw, ih = sizes.get(sh["file"]) or ImageReader(sh["file"]).getSize()
                    dw, dh, scale = screen_size(iw, ih, max_w)
                    drawn += 1
                    # Every screen sits in the same frame — full column width by the fixed
                    # height, centred — so a phone capture and a desktop capture of one
                    # step occupy identical space on the page whatever their aspect.
                    frame = Table([[Image(sh["file"], width=dw, height=dh)]],
                                  colWidths=[max_w], rowHeights=[SCREEN_MAX_H])
                    # A screenshot of a white page on white paper has no visible edge, so
                    # the frame is bracketed rather than boxed: two hairlines mark the
                    # figure's extent, and no vertical rule is drawn anywhere.
                    frame.setStyle(TableStyle([
                        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                        ("LINEABOVE", (0, 0), (-1, 0), 0.4, RULE_LIGHT),
                        ("LINEBELOW", (0, -1), (-1, -1), 0.4, RULE_LIGHT),
                        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                        ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
                    verif += [Spacer(1, 4), frame]
                    if drawn_set is not None:
                        drawn_set.append(sh.get("digest") or id(sh))  # one entry per draw
                    if scale < 1.0:
                        verif.append(Paragraph(
                            f'<font size="6.8" color="#5b5b5b">Shown at {scale * 100:.0f}% '
                            f'of captured size ({iw} x {ih} px). The full-resolution image '
                            'is the one the digest below refers to.</font>', s["cell"]))
                except Exception as exc:          # a bad image must not kill the record
                    verif.append(Paragraph(f'<font size="7.2" color="#a41414">Screenshot '
                                           f'could not be rendered: {esc(exc)}</font>',
                                           s["cell"]))
            bad = sh.get("alert") or digest_mismatch(sh)
            is_diff = str(sh.get("capture") or "").lower() == "diff"
            if n_sh >= MAX_INLINE and not bad and not is_diff:
                # Beyond this point the row would overflow the page frame. The screens are
                # not dropped: each one is listed with its digest and verdict in the Screen
                # index at the end of the record. Comparisons are exempt: they are the
                # verification evidence, and each one carries its list of differences.
                if n_sh == overflow_at:
                    verif += [Spacer(1, 2), Paragraph(
                        f'<font size="6.8" color="#5b5b5b">{len(overflow)} '
                        'further screen(s) were captured at this step. Each is listed with '
                        'its digest and verification verdict in the Screen index at the end '
                        'of this record.</font>', s["cell"])]
                continue
            if not render and not bad:
                # Not drawn, for space. The verdict is still stated and the digest still
                # printed — abbreviated, never omitted. Anything that failed verification
                # keeps its full wording regardless, so a problem is never abbreviated away.
                #
                # "digest verified" used to be printed unconditionally here, for every
                # undrawn screen. `bad` keeps a FAILED one out — but a screen whose digest
                # could not be checked at all is neither bad nor verified, and this line
                # called it verified. Honesty rule 1 labels what established a pass rather
                # than assuming one, and the wording mirrors `verify_screenshot`'s own
                # "the digest could not be checked against it" rather than coining a term.
                checked = sh.get("digest_verdict") in (None, "verified")
                verif += [Spacer(1, 2), Paragraph(
                    f'<font size="6.8" color="#5b5b5b">Screen {n_sh + 1} of '
                    f'{len(all_shots)} ({esc(sh.get("capture") or "capture")}), not '
                    f'reproduced for space; digest '
                    f'{"verified" if checked else "not checked"}: '
                    f'{esc(sh.get("digest") or "")[:16]}…</font>', s["cell"])]
            else:
                verif += [Spacer(1, 3), Paragraph(
                    (f'<font size="7.6" color="#a41414"><b>{esc(sh["note"])}</b></font>' if bad
                     else f'<font size="7.2" color="#5b5b5b">{esc(sh["note"])}</font>'),
                    s["cell"])]
            if is_diff and not bad:
                # What Applitools found on this page, whether or not the comparison itself
                # is drawn: the list is text, and it is the finding.
                env = sh.get("environment")
                verif.append(Paragraph(
                    '<font size="7.2"><b>Differences Applitools found on this page'
                    + (f" ({esc(env)})" if env else "") + ':</b></font>', s["cell"]))
                for line in difference_lines(sh):
                    verif.append(Paragraph(f'<font size="7.0">&bull; {esc(line)}</font>', s["diffline"]))
        # The step number is the link when a per-step deep link was established. Nothing
        # about the cell changes when it was not: no placeholder, no dead anchor.
        ident = esc(r["id"] or "-")
        if r.get("link"):
            ident = f'<link href="{esc(r["link"])}" color="{LINK_HEX}">{ident}</link>'
        row = [Paragraph(ident, s["cell"]),
               verif if len(verif) > 1 else verif[0]]
        if show_req:
            row.append(Paragraph("<br/>".join(esc(x) for x in r["requirements"]) or "-", s["cell"]))
        # The result was a tinted cell with the word in it. The tint is gone; the glyph
        # and the status colour carry it instead, and the word still says it outright.
        row.append(status_cell(r["status"], s))
        data.append(row)
    return data_table(data, widths_for(show_req, width), separators=True,
                      cls=StepTable, splitInRow=1)


# ---------------------------------------------------------------- document

# --- The crop ---------------------------------------------------------------------------------
#
# Moved here from `compare_report`, which now imports these from this module. They were
# measured for the comparison record and both records crop the same kind of picture; two
# copies of an empirical constant drift, and only one of the copies stays measured.

#: A 5x5 rectangle cropped to itself is a picture of five pixels. The minimum box is what
#: tells the reader WHERE on the page the finding is; below it a figure corroborates
#: nothing, which is the same test `exemplar_flowables` applies to a dead frame.
CROP_MIN_W = 420
CROP_MIN_H = 240
#: Context around the rectangle, proportional so a large region keeps its surroundings.
CROP_PAD = 70


def crop_box(region, size, pad=CROP_PAD, max_aspect=None, margin_frac=0.5):
    """The pixel box to cut from a diff image, or None if the region carries no geometry.

    Clamped to the image on every side. PIL does not raise on a box that leaves the image —
    it returns transparent pixels — so an unclamped box produces a figure of nothing, and
    a figure of nothing in a record is worse than no figure at all.

    An `Availability` occurrence carries no rectangle: no rectangle says "the page was not
    served". It gets no crop rather than an invented one.
    """
    if not isinstance(region, dict):
        return None
    try:
        left, top = int(region["left"]), int(region["top"])
        width, height = int(region["width"]), int(region["height"])
    except (KeyError, TypeError, ValueError):
        return None

    iw, ih = int(size[0]), int(size[1])
    margin = max(pad, int(margin_frac * max(width, height)))
    l, t = left - margin, top - margin
    r, b = left + width + margin, top + height + margin

    # Grow to the minimum box about the rectangle's centre, THEN clamp. Clamping first
    # would let a region near an edge keep a box smaller than the minimum.
    cx, cy = (l + r) / 2.0, (t + b) / 2.0
    if r - l < CROP_MIN_W:
        l, r = cx - CROP_MIN_W / 2.0, cx + CROP_MIN_W / 2.0
    if b - t < CROP_MIN_H:
        t, b = cy - CROP_MIN_H / 2.0, cy + CROP_MIN_H / 2.0

    # A crop far taller than the figure box is scaled down to fit it, and past about
    # half size neither the highlight rectangle nor the colour or glyph the caption
    # names can be made out -- one such figure was placed 1.2 inches wide, a whole hero
    # slide at thumbnail size, and changed no decision. The height is what binds, so the
    # answer is to crop tighter about the finding rather than shrink the picture.
    #
    # The floor is the rectangle's own extent plus its padding: the finding the caption
    # names is never cropped out to satisfy a shape. Where the rectangle itself is taller
    # than the box allows, the crop keeps it and the figure is simply scaled -- there is
    # nothing better to do, and cutting the evidence would be worse than a small picture.
    if max_aspect and (b - t) > (r - l) * max_aspect:
        floor = height + 2 * pad
        want = max((r - l) * max_aspect, floor)
        if want < b - t:
            cy = top + height / 2.0
            t, b = cy - want / 2.0, cy + want / 2.0

    l, t = max(0, int(l)), max(0, int(t))
    r, b = min(iw, int(round(r))), min(ih, int(round(b)))
    # A box wider than the image clamps to the image; it never grows past it.
    if r <= l or b <= t:
        return None
    return (l, t, r, b)


def caption_rectangles(item, shot):
    """The rectangles on this screen that report the change this finding's caption names.

    The selector is the record's OWN `describe_change` — the same function
    `difference_signatures` uses to DEFINE a finding — so a figure is cropped to its
    caption by construction rather than by a tuned similarity constant. Depth-1: a
    rectangle is selected because it reports this change, never because it neighbours or
    overlaps one that does.
    """
    out = []
    for r in shot.get("regions") or []:
        if any(describe_change(d) == item["change"] for d in (r.get("descriptions") or [])):
            out.append(r)
    return out


def _extent(r):
    try:
        left, top = int(r["left"]), int(r["top"])
        return left, top, left + int(r["width"]), top + int(r["height"])
    except (KeyError, TypeError, ValueError):
        return None


def union_region(rects):
    """One region covering every rectangle given, or None if none carries geometry.

    A finding is not one rectangle. On one run the top finding reports the same
    change in 17 places on one screen, and cropping to any single one of them would show
    the reader a sixteenth of what the caption claims.
    """
    boxes = [e for e in (_extent(r) for r in rects) if e]
    if not boxes:
        return None
    l, t = min(b[0] for b in boxes), min(b[1] for b in boxes)
    r, b = max(x[2] for x in boxes), max(x[3] for x in boxes)
    return {"left": l, "top": t, "width": r - l, "height": b - t}


def rectangles_inside(box, regions):
    """Which rectangles a reader can actually see inside `box`.

    What the caption may count. The selector's membership is NOT that number: the padding
    that makes a crop legible pulls in rectangles the selector excluded — measured on all
    five figures one run draws, by 1, 11, 15, 7 and 12 — so a count taken from the
    selector describes a picture the reader is not looking at.
    """
    out = []
    for r in regions:
        e = _extent(r)
        if e and e[0] < box[2] and e[2] > box[0] and e[1] < box[3] and e[3] > box[1]:
            out.append(r)
    return out


def foreign_clause(described, unclassified):
    """What else lies inside a crop, in two counts the record refuses to add together.

    Half of every foreign set is a rectangle whose `descriptions` array is EMPTY:
    Applitools marked the pixels and did not say what changed. Measured through the
    build’s own draw path, 1757 of the 3513 foreign rectangles across the ten figures
    the ten bundles draw are this shape, and on one run's F3 all 15 of them are —
    so the old single clause told that figure’s reader 15 other changes were reported
    on a screen where none was. Counting an unclassified rectangle as a change attributes
    a finding to the vendor that the vendor declined to make.

    The words are deliberately PLAIN. This clause first borrowed `difference_lines`’
    "without a DOM-level classification from Applitools" on the reasoning that it added
    no vocabulary — which was FALSE for the record: measured on a rendered site-scan
    PDF, "DOM-level classification" occurred five times and all five were this caption,
    while `difference_lines`’ own sentence occurred none. The PDF travels alone, so a
    term of art with no Definitions row and no anchor in the document is one the reader
    cannot look up. "marked but did not describe" needs no row.

    Each count carries its head NOUN. Elided, the one-clause form — the form F3 prints,
    the case this whole change exists for — reads first as "fifteen Applitools", the
    last "regions" having gone by 24 words earlier.

    And the verb: `rectangles_inside` is an OVERLAP test, so a rectangle clipped at the
    crop edge is counted whole. The crop cannot clip its OWN rectangles — the box is
    their union plus padding, and `clipped_own` measures 0 on all ten drawn figures —
    so "holds" stays sound for the finding’s own count and is unsound only here, where
    F3 clips 5 of its 18, F4 3 of 12, F5 2 of 17 and F2 1 of 18.
    """
    if not described and not unclassified:
        return " No other region Applitools marked falls inside the crop."
    def noun(n):
        return "region" if n == 1 else "regions"
    parts = []
    if described:
        parts.append(f"{described} {noun(described)} reporting "
                     + ("another change" if described == 1 else "other changes"))
    if unclassified:
        parts.append(f"{unclassified} {noun(unclassified)} Applitools marked but did "
                     "not describe")
    return (" Also in the crop, whole or clipped at its edge: "
            + " and ".join(parts) + ".")


def crop_to_buffer(source, box, emphasise=()):
    """Cut `box` out of `source`, in memory, marking `emphasise` rectangles.

    The crop is DERIVED, and this module has no asset directory to write it to: every
    file it names is one of Applitools' stored screens, whose digest the Screen index
    vouches for, and a generated picture written among them is exactly the collision that
    apparatus exists to make impossible. A buffer has no name to collide with.

    `emphasise` carries the rectangles the caption names, in the SOURCE's coordinates.
    Cropping scoped the picture to the finding; without this the MARKING inside it stayed
    unscoped, because `fetch_run.highlight` draws every one of the step's regions in one
    identical pink at fetch time, before any finding exists. Measured on one run, the
    padding that makes a crop legible pulls foreign rectangles into all five drawn crops:
    F3 printed 18 of them under a caption naming 3.

    Additive, not subtractive. `highlight` keeps only the composited bytes, so drawing
    just the finding's own rectangles would need the clean checkpoint pixels back — a
    refetch of every bundle, and one run's URLs are all 404. Emphasis over the
    existing composite needs no network and works on what is already on disk.
    """
    from PIL import Image as PILImage, ImageDraw
    buf = io.BytesIO()
    with PILImage.open(source) as im:
        out = im.convert("RGB").crop(box)
        rects = [e for e in (_extent(r) for r in emphasise) if e]
        if rects:
            # Drawn on its own layer, then CLIPPED out of every one of these rectangles
            # before it is composited. A ring drawn around one word crosses the word
            # beside it -- measured on one run, four of the five figures put ink inside
            # their own rectangles that way (F1 266px, F4 137, F5 72, F3 56) -- and these
            # findings name FONT changes, so ink on the glyphs refutes the caption. The
            # clip also means a run of adjacent words is ringed once, as a phrase, rather
            # than boxed word by word.
            layer = PILImage.new("L", out.size, 0)
            d = ImageDraw.Draw(layer)
            for e in rects:
                d.rectangle([e[0] - box[0] - EMPHASIS_PAD, e[1] - box[1] - EMPHASIS_PAD,
                             e[2] - box[0] + EMPHASIS_PAD, e[3] - box[1] + EMPHASIS_PAD],
                            outline=255, width=EMPHASIS_WIDTH)
            for e in rects:
                d.rectangle([e[0] - box[0], e[1] - box[1],
                             e[2] - box[0] - 1, e[3] - box[1] - 1], fill=0)
            out.paste(PILImage.new("RGB", out.size, EMPHASIS_EDGE), (0, 0), layer)
        out.save(buf, format="PNG")
    buf.seek(0)
    return buf


def chosen_exemplar(item):
    """The richest comparison of this change that can actually be drawn.

    The exemplar is ranked by how many regions report the change; whether a screen is
    embedded at all is decided independently by --screens and the per-row draw cap. Those
    two can disagree, and on one run they did: the top-ranked site-wide finding's
    richest comparison was a third environment beyond the draw cap, so it silently lost
    its picture while a drawable sibling carrying the same change went unused.
    """
    for c in item.get("exemplars") or ([item["exemplar"]] if item.get("exemplar") else []):
        if c and c["shot"].get("file") and c["shot"].get("render", True):
            return c
    return None


def exemplar_flowables(item, s, width, drawn=None):
    """One picture for one finding, at a size a reader can actually read.

    Deliberately NOT inside the findings table. An image in a table cell is what made
    step rows taller than a page and required a table that splits its own rows; keeping
    exemplars beside the table means that cannot recur.

    A finding with no embeddable screen gets no picture and no placeholder. The finding
    is the wording; the picture is corroboration, and a dead frame corroborates nothing.

    Cropped to the rectangles the caption names. Drawing the step's whole-page diff
    composite made the picture a property of the STEP while the caption was a property of
    the FINDING, so findings sharing a step shared a picture: on one run the record drew
    F1 and F2 byte-identical under different sentences, two pages saying one thing twice,
    and 24 promoted findings resolved to 11 composites with one serving seven of them.
    A picture of "everything differs" tells the reader nothing.

    A finding whose rectangles genuinely span the page still gets the page — `crop_box`
    clamps to the image and `union_region` is the union of the finding's OWN rectangles,
    so the fallback is reached by measurement, not by failure. On one run both findings
    span ~86% of a 2907px capture and are correctly left uncropped.

    `drawn`, when given, records the identity of the shot actually embedded, so a
    caller can count what this build put ink on rather than what --screens merely
    selected.
    """
    ex = chosen_exemplar(item)
    if not ex:
        return []
    sh, r = ex["shot"], ex["row"]
    # The caption cannot be finished before the picture is: what it may say about scope is
    # a property of the box actually cut, not of the set the selector matched.
    base = (f'<b>{esc(item["fid"])}</b> &mdash; {esc(item["change"])}'
            f'<br/><font size="7.2" color="#5b5b5b">Shown on step {esc(r.get("id") or "-")}'
            + (f', {esc(sh.get("environment"))}' if sh.get("environment") else "")
            + ". Applitools\u2019 comparison of the baseline against the checkpoint.")
    scope, picture, provenance, failure = "", None, "", ""
    try:
        iw, ih = ImageReader(sh["file"]).getSize()
        own = caption_rectangles(item, sh)
        box = crop_box(union_region(own), (iw, ih),
                       max_aspect=EXEMPLAR_MAX_H / float(width - 0.2 * inch))
        source, cw, ch = sh["file"], iw, ih
        if box:
            # In memory: see `crop_to_buffer`. A derived picture written beside the
            # Screen index's files is the one collision the digests cannot survive.
            source = crop_to_buffer(sh["file"], box, emphasise=own)
            cw, ch = box[2] - box[0], box[3] - box[1]
            # Counted from the box PRINTED, never from the selector: `rectangles_inside`
            # says why. Foreign rectangles get words rather than being left for the
            # reader to attribute to this caption -- distinguishing them visually means
            # recompositing the picture, which is not this change.
            own_inside = rectangles_inside(box, own)
            shown = len(own_inside)
            # By IDENTITY, not by subtracting counts: `caption_rectangles` appends the
            # very dicts `sh["regions"]` holds, so the foreign set can be recovered
            # exactly. A count minus a count loses WHICH rectangles they were, which is
            # why the classification split could not be made before.
            seen = {id(r) for r in own_inside}
            foreign = [r for r in rectangles_inside(box, sh.get("regions") or [])
                       if id(r) not in seen]
            described = sum(1 for r in foreign if r.get("descriptions"))
            unclassified = len(foreign) - described
            # `shown` falls below `own` exactly when one of this finding's rectangles
            # carries no geometry: the box is the union of the ones that do, plus
            # padding, so it cannot exclude a positioned rectangle it was built from.
            # A ratio that can never be less than one is not a count, it is furniture --
            # so the full case says "all", and the ratio is printed only when it means
            # something.
            held = (f"all {shown}" if shown == len(own) else f"{shown} of the {len(own)}")
            # "on this screen" is load-bearing, not padding. The findings table counts
            # this finding's regions SITE-WIDE (F1: 168 across 12 pages); this caption
            # counts the ones on the one screen it cropped. Unscoped, "all 17"
            # sits two pages from "168" and reads as a record that cannot add up.
            scope = (f" Cropped to this finding: the crop holds {held} differing "
                     f"regions that report this change on this screen."
                     + foreign_clause(described, unclassified))
        dw, dh, scale = screen_size(cw, ch, width - 0.2 * inch, max_h=EXEMPLAR_MAX_H)
        picture = Image(source, width=dw, height=dh, hAlign="LEFT")
        if box:
            # The crop is DERIVED, so the record says what was cut from what. Without it
            # the seal's "anyone holding the same source data computes the same value"
            # would cover a picture no reader could reproduce.
            # Added ink is a claim, and it must be disclosed in the same breath as the
            # crop or the provenance sentence is incomplete: a reader who took the black
            # outlines for Applitools' own would be reading the record's emphasis as the
            # vendor's finding. The pink is the vendor's region set; the black says which
            # of those regions THIS sentence is about.
            provenance = (f'<font size="6.8" color="#5b5b5b">Cropped from the {iw}\u00d7{ih} px '
                          f'comparison image at ({box[0]}, {box[1]})\u2013({box[2]}, {box[3]}), '
                          f'shown at {scale * 100:.0f}% of the crop. The regions this finding '
                          'reports are outlined in black by this record; the pink regions and '
                          'their shading are Applitools\u2019. The digest in the Screen '
                          'index refers to the full-resolution image.</font>')
        elif scale < 1.0:
            provenance = (f'<font size="6.8" color="#5b5b5b">Shown at {scale * 100:.0f}% of '
                          f'captured size ({iw} x {ih} px). The full-resolution image is the '
                          'one the digest in the Screen index refers to.</font>')
        if drawn is not None:
            # One entry per DRAW, not per distinct picture: two findings can share one
            # exemplar shot (a shot excluded elsewhere by --screens can be every
            # candidate's best drawable fallback), and each draw becomes its own image
            # object in the built PDF — reportlab does not fold repeated placements of
            # the same file into one XObject reference across separate flowables, and
            # pymupdf's own `get_images` per page counts placements, not distinct
            # bytes. A set here undercounted a real PDF's own image total by exactly
            # this collision on one run (F1 and F2 sharing one exemplar).
            drawn.append(sh.get("digest") or id(sh))
    except Exception as exc:          # a bad image must not kill the record
        failure = (f'<font size="7.2" color="#a41414">Screenshot could not be '
                   f'rendered: {esc(exc)}</font>')
    # Caption, picture and the scale note all sit on the left edge of the text block.
    # A figure is evidence, so like a table it breaks out of the content column to the
    # full width; a caption that floated in at x=92 while its picture started at x=0 read
    # as a label dropped onto the image rather than as the image's own caption. The
    # caption face carries no indent and the Image is left-aligned, so the three share
    # one edge by construction — hAlign is the property, not a measured coordinate.
    out = [Spacer(1, 6), Paragraph(base + scope + "</font>", s["small"])]
    if picture is not None:
        out += [Spacer(1, 3), picture]
    if provenance:
        out.append(Paragraph(provenance, s["small"]))
    if failure:
        out.append(Paragraph(failure, s["small"]))
    return [KeepTogether(out)]


# ---------------------------------------------------------------- what a person flagged

ANNOTATIONS_KEY = "vendor_annotations"

# The one sentence in this record that is about the record's own perishability rather
# than about the run. Every other claim the document makes is fixed the moment the bundle
# is fetched; a note is not. One run's note was edited 2026-09-22T15:16Z, a day after
# the 2026-09-21 run, with records of that run already filed -- so two honestly generated
# records of ONE run can disagree here. An auditor reconciling them without this sentence
# finds an unexplained discrepancy beside "what to fix" and cannot tell it from tampering.
NOTE_MUTABILITY = ("Notes can be added, changed or removed at any time after a run. A "
                   "later record of this run may differ here; that is a difference in "
                   "the notes, not in the run.")

# Printed, never read. Three of the four notes in the corpus carry `true` and the fourth
# carries `false`, and the split happens to fall on the group boundary -- which is 4
# notes, 2 runs, 1 author, and is not a rule. Naming what it would mean is the one thing
# this column must not do.
NOTE_FLAG_FOOTNOTE = (
    "Applitools does not document what this flag means for a note. Every flagged-problem "
    "note in the runs we have read carries <font face=\"{mono}\">true</font> and every "
    "left-note carries <font face=\"{mono}\">false</font> (4 notes, 2 runs, 1 author) — "
    "too few to state a rule. Treated as a fact about the record, not about the problem.")


def _pin_key(name):
    """Pin numbers are console strings ("1", "2", "10"). Sort them as the console shows
    them, and never crash on a pin that is not a number at all."""
    t = str(name or "")
    return (0, int(t), "") if t.isdigit() else (1, 0, t)


def at_risk_steps(model):
    """Every step this record holds that Applitools did NOT record as Pass, broken out by
    the state and carrying the population it is of.

    ONE producer, called by both records. The PDF used to recount `status == FAIL` over
    the model rows while the HTML read `tally["Fail"]` and added an Unresolved clause, so
    one run got two different risk counts and the SEALED record was the one understating
    (one run: 6 against 12). Two code paths for one derived claim is the defect; a
    shared producer is the fix.

    Broken out, never fused. `record_verdict` lets the least conclusive state win as a
    VERDICT; that ordering does not survive being collapsed into a single number, and
    one run's 8 Aborted steps -- the state that outranks Failed -- were named by
    neither record while both named its 4 Fails.

    `not_served` is deliberately absent. Measured on one run: its 12 `not_served` rows
    ARE the 6 Fail + 6 Unresolved rows, so adding it double-counts the same steps and
    inflates 12 of 24 to 24 of 24. It explains WHY a step is at risk; it is not a
    population beside them.
    """
    tally = (model or {}).get("tally") or {}
    counts = {k: v for k, v in tally.items() if isinstance(v, int) and not isinstance(v, bool)}
    total = sum(counts.values())
    parts = [(k, v) for k, v in counts.items() if k != PASS and v > 0]
    return {"n": sum(v for _, v in parts), "total": total, "parts": parts}


def _noted_at_risk(rows):
    """How many at-risk STEPS carry a note, derived from the rows themselves.

    `step_status` is the vendor's own per-step word, first-hand on the row -- the join a
    2026-09-23c proofread caught this sentence DENYING while the notes table printed it
    two inches below ("This screen's comparison status: unresolved"). A record must not
    decline a fact it has already published.

    Returns None where the join cannot be established for EVERY note, so the decline is
    conditioned on the rows instead of printed unconditionally. Counted at step grain
    (`ui_step`), never at page grain: `notes_model["screens"]` is `len({page})`, and one
    page pairs two steps in these runs.
    """
    rows = list(rows or [])
    if any(not str(r.get("step_status") or "").strip() for r in rows):
        return None
    return len({r.get("ui_step") for r in rows
                if str(r.get("step_status")).strip().lower() != "passed"})


def _at_risk_sentence(model, rows=()):
    """The counterweight, in every state. Returns "" only when it has nothing to say.

    A `0` is never the grammatical subject of a clause about what went wrong -- that is
    the general form of `a-warning-that-never-fires-reads-as-all-clear`, and printing
    "0 screens are recorded as Failed and carry no note" IS the all-clear the surrounding
    sentence exists to prevent.

    When nothing is at risk the record still says something true, and WHICH true thing
    depends on whether anything was compared. That fact comes from `steps_existing`, read
    off the vendor result -- never from `resolutions_examined`, which counts note
    CONTAINERS and is satisfied by a baseline-only step that compared nothing.
    """
    from record_verdict import comparison_basis
    a = at_risk_steps(model)
    if a["n"]:
        breakout = ", ".join("%d %s" % (v, k) for k, v in a["parts"])
        s = ("This record holds %d of %d step(s) that Applitools did not record as "
             "Pass — %s." % (a["n"], a["total"], breakout))
        noted = _noted_at_risk(rows)
        if noted is None:
            return s + (" This record cannot establish, for every note above, which step "
                        "it sits on.")
        if not noted:
            return s + " No one has written a note on any of them."
        if noted >= a["n"]:
            return s + " Each of them carries a note."
        return s + (" %d of them carr%s a note; the other %d do not."
                    % (noted, "ies" if noted == 1 else "y", a["n"] - noted))
    from record_verdict import screens_basis
    compared = screens_basis(model or {})["compared"]
    if compared is None:
        return ("Applitools does not report whether any step in this run was compared "
                "against a stored baseline, and the bundle carries no comparison, so the "
                "absence of notes is not evidence about the run.")
    if not compared:
        return ("No step in this run was compared against a stored baseline, so no "
                "difference could have been flagged here. The absence of notes is not "
                "evidence about the run.")
    return "Every step in this run is recorded as Pass, and no one has left a note."


def notes_model(bundle, model=None):
    """The notes a person typed in the Applitools console, and WHICH KIND OF NOTHING.

    Keyed on the DICT `fetch_run` writes, never on `len(rows)`, because three different
    states all produce zero rows and they are three different claims:

        unknown      the key is absent -- this bundle predates the projection, so the
                     record cannot say whether a note exists. Not "none".
        none-left    the key is present, Applitools held `examined` places for a note,
                     and every one of them is empty. Somebody could have written and
                     did not. This is NOT a statement that nothing is wrong.
        no-place     the key is present and `examined` is 0 -- nothing in this run was
                     ever compared, so there was nowhere for a note to live. Nothing to
                     read into its absence at all.

    Collapsing those into "0 bug regions" is the scar
    `a-warning-that-never-fires-reads-as-all-clear`: on one run that zero would sit
    directly above three FAILED steps that nobody happened to annotate.

    Withdrawn rows never appear. `fetch_run` keeps them in their own list AND flags them
    on the row, and both are honoured here -- a retracted sentence must not be printable
    as a live finding by any path.

    `report.fetched_at` is REQUIRED, never invented and never substituted. A bundle that
    carries notes but records no fetch time cannot support the sentence makes
    load-bearing, so it reads `unknown` exactly like a bundle with no notes key at all --
    both are bundles fetched before this was captured, and the remedy for both is the
    same re-fetch. Falling back to the generation time in the footer would answer a
    different question (when this PDF was made, not when Applitools was read) and would
    assert a freshness the record does not have: one bundle can be re-rendered any number
    of times, each time moving that stamp while the notes stay as old as the fetch.
    """
    ann = (bundle or {}).get(ANNOTATIONS_KEY)
    fetched = ((bundle or {}).get("report") or {}).get("fetched_at")
    if not isinstance(ann, dict) or not fetched:
        return {"state": "unknown", "rows": [], "examined": 0, "screens": 0,
                "fetched_at": None, "at_risk": {"n": 0, "total": 0, "parts": []}}

    rows = sorted((r for r in (ann.get("rows") or [])
                   if isinstance(r, dict) and not r.get("withdrawn")),
                  key=lambda r: (str(r.get("page") or ""), _pin_key(r.get("name"))))
    examined = ann.get("resolutions_examined") or 0
    # Counted at the grain the sentence names: steps this record holds that are not
    # Pass, from the tally BOTH records already print, so the two cannot diverge. It is
    # deliberately NOT summed with, or denominated against, anything in Findings --
    # notes are not comparisons and the two scopes never meet.
    at_risk = at_risk_steps(model)
    state = "present" if rows else ("none-left" if examined else "no-place")
    return {"state": state, "rows": rows, "examined": examined,
            "screens": len({str(r.get("page") or r.get("ui_step")) for r in rows}),
            "fetched_at": fetched, "at_risk": at_risk}


def notes_terms(bundle, model=None):
    """The DEFINITIONS terms the notes table will actually print. Empty unless a note is
    rendered -- an empty state defines nothing, because it prints no note."""
    return {"Note"} if notes_model(bundle, model)["state"] == "present" else set()


def _note_where(rect):
    """The rectangle, in the checkpoint image's own pixels. Geometry, no reading."""
    r = rect or {}
    top, left = r.get("top"), r.get("left")
    w, h = r.get("width"), r.get("height")
    if None in (top, left, w, h):
        return NOT_REPORTED
    return f"{w} × {h} px at left {left}, top {top}"


def notes_section(bundle, model, s, width):
    """What a person flagged — a SEPARATE table, immediately above Findings.

    The heading names the ACT, not the meaning. "Bug and info regions" would assert what
    the rectangle MEANS, and nothing in this record knows that: a person drew a box and
    typed a sentence, and that is the whole of what is established. `mismatching` and
    `remarks` are Applitools' own array names; the reading of them is ours and the
    lead-in says so in the same breath as the words themselves.

    This is above Findings because the product owner placed it there — "place it early as it has the
    most critical information" — and BESIDE Findings, never inside it. A note is not a
    comparison result: it is unranked, unchecked, and shares no denominator with anything
    below it. `findings_section`'s scope string is computed from its own model and this
    function touches neither it nor the model it reads.

    Nine of ten runs in `out/` have no notes, so the empty states are the common case and
    each is one paragraph — never an empty table, and never a page of its own.
    """
    n = notes_model(bundle, model)

    if n["state"] != "present":
        # MEASURED, not guessed. Nine of the ten runs in `out/` have no notes, so this is
        # the common case, and a heading rule plus a heading plus a body paragraph is
        # ~60pt — which on one run pushed finding F1's figure off its page and cost the
        # record a whole page (17 -> 18) to say that there was nothing to say. An empty
        # state is one line: a run-in label instead of section furniture, at the size the
        # record uses for a footnote. It keeps Findings' own 2.5in threshold so that when
        # Findings breaks to a new page this line goes with it rather than being stranded
        # at the foot of the one before.
        if n["state"] == "unknown":
            # Nothing was read, so nothing may be said about WHEN it was read. The remedy
            # sentence carries the perishability instead.
            body = ("This record was built from data fetched before notes were "
                    "captured, so this record cannot say whether any exist. Re-fetch "
                    "the run to see them.")
            return [CondPageBreak(2.5 * inch),
                    Paragraph(f"<b>What a person flagged</b> — {esc(body)}", s["body"])]
        risk = _at_risk_sentence(model)
        if n["state"] == "none-left":
            body = ("No one has left a note on any screen in this run. Applitools held a "
                    f"place for notes on {n['examined']} screen(s); all are empty. This "
                    "is not a statement that nothing is wrong — it means nobody has "
                    f"written anything here. {risk}")
        else:
            # "nothing to read into its absence" is only true when nothing is at risk.
            # Over a run carrying at-risk steps it is the strongest all-clear of the
            # three states, and it was the one branch nobody reviewed.
            body = ("Applitools recorded no note-holding entry for any screen in this "
                    "run, so there is nowhere in this run for a note to live. "
                    f"{risk}")
        return [CondPageBreak(2.5 * inch),
                Paragraph(f"<b>What a person flagged</b> — {esc(body)} "
                          f"{esc(NOTE_MUTABILITY)}", s["body"])]

    out = [CondPageBreak(1.2 * inch), section("What a person flagged", s, width)]
    out.append(Paragraph(esc(
        "Someone drew these rectangles and typed these captions in the Applitools "
        "interface. They are not comparison results, they are not ranked, and this "
        "record does not check them. They are not part of the Findings below. "
        "Applitools files each under a group name, quoted below; we read "
        "`mismatching` as a problem someone flagged and `remarks` as a note someone "
        "left — that reading is ours, not Applitools'. Applitools does not record who "
        "wrote each note or when. "
        f"{len(n['rows'])} note(s) on {n['screens']} screen(s). "
        # `present` is an empty state too, for every at-risk step nobody annotated. A
        # POPULATED table is more persuasive that a run was triaged than an empty one:
        # one run.NEW` prints 2 notes on 1 screen over 3 Failed and 3 Unresolved
        # steps, and used to say nothing at all about the six.
        f"{_at_risk_sentence(model, n['rows'])}"), s["body"]))

    out.append(Spacer(1, 4))
    out.append(Paragraph(esc(f"Read from Applitools at {n['fetched_at']}. "
                             + NOTE_MUTABILITY), s["body"]))
    out.append(Spacer(1, 4))
    head = ("Screen", "Group (Applitools' own word)", "Note", "Where on the screen",
            "Applitools' isDisabled flag", "This screen's comparison status")
    rows = [[Paragraph(esc(c), s["colhead"]) for c in head]]
    for i, r in enumerate(n["rows"], 1):
        where = f"{esc(r.get('test_name') or '')} · step {esc(r.get('ui_step'))} · " \
                f"pin {esc(r.get('name'))} · N-{i:04d}"
        screen = (f"{esc(r.get('page') or NOT_REPORTED)}"
                  f"<br/><font size='7.2' color='#5b5b5b'>{where}</font>")
        flag = r.get("is_disabled")
        rows.append([
            Paragraph(screen, s["cell"]),
            Paragraph(esc(r.get("group") or NOT_REPORTED), s["cell"]),
            Paragraph(esc(r.get("caption") or NOT_REPORTED), s["cell"]),
            Paragraph(esc(_note_where(r.get("rect"))), s["cell"]),
            # true / false and nothing else. A None is the third thing and says so.
            Paragraph(esc("true" if flag is True else
                          "false" if flag is False else NOT_REPORTED), s["mono"]),
            Paragraph(esc(r.get("step_status") or NOT_REPORTED), s["cell"])])
    # MEASURED on the raster, not guessed: at 0.75in the last two heads broke mid-word
    # ("Applitool s' isDisab led flag"). The widest unbreakable token in each is
    # `comparison` (0.61in) and `Applitools'` (0.56in) at the 7.8pt bold head face, so
    # both columns are set to 0.85in and the 0.2in comes back out of the three middle
    # columns, whose own heads break cleanly at a space.
    cw = [width - 5.3 * inch, 1.05 * inch, 1.5 * inch, 1.05 * inch, 0.85 * inch,
          0.85 * inch]
    out.append(data_table(rows, cw))
    out.append(Paragraph(
        NOTE_FLAG_FOOTNOTE.format(mono=s["mono"].fontName), s["body"]))
    return out


def findings_section(model, s, width, drawn=None):
    """What to fix: the changes that reach beyond a single page, ranked by reach.

    Nothing leads it. The capture-extent caveat used to, on a bare size inequality that
    retracted; see the note at the top of the body below for why a caveat that
    fires on healthy runs is a claim the record cannot make.

    Changes confined to one page are not here — they are against that page's screen in
    the Screen index. That is what keeps this section's length tracking the number of
    distinct problems rather than the number of URLs scanned.

    `drawn`, when given, is a set this function adds to whenever it actually embeds
    a picture (one exemplar per site-wide finding) — the record of what this build put
    ink on, as opposed to what --screens merely marked selectable.
    """
    f = model.get("findings") or findings_model(model["methods"])
    if not f["comparisons"]:
        return []
    out = [CondPageBreak(2.5 * inch), section("Findings", s, width)]
    pages, envs = f["pages"], f["environments"]
    # `pages` counts pages where differences were FOUND -- `_comparisons` yields only
    # diff captures -- and the record used to call them the pages "compared", which the
    # fact strip denominates at 12 on the same run. The product owner ruled 2026-09-21s that the
    # number stays and the record names what it is a number OF.
    #
    # Unknown is not zero, and a denominator that does not exceed its numerator states
    # nothing: a caller that supplies no total, a run where every compared page differed,
    # and a total below the count it denominates all get the bare count instead of an
    # invented, empty or impossible ratio. `pages_compared` is threaded from the one
    # place the record already derives it rather than re-derived here.
    #
    # That pairing did NOT denominate alike on a run with several tests.
    # `pages` is the bare step id, which restarts at 1 in every test, so one run's 12
    # differing screens collapsed to 6 "pages", printed over 24 checkpoint visits of which
    # only 17 were compared: 25%, where the run measured 12 of 17. The lead-in now counts
    # SCREENS -- one per test, step and environment carrying a diff capture -- against
    # `results.steps_existing`, the screens Applitools compared, and says how many were
    # saved as new instead. Both are threaded from `comparison_basis` in `make_pdf`.
    screens = f.get("screens", pages)
    compared = f.get("screens_compared")
    new, total = f.get("screens_new"), f.get("screens_total")
    if isinstance(compared, int) and compared > screens:
        scope = f"{screens} of the {compared} screens it compared"
        if isinstance(new, int) and new and isinstance(total, int) and total >= new:
            scope += (f" ({new} of the {total} screens were saved as new baselines and "
                      "not compared)")
    else:
        scope = f"{screens} screen{'' if screens == 1 else 's'}"
    # "the changes found on more than one page" was not the rule --
    # a text change on two step numbers is demoted while other changes on two are listed
    # -- and the Pages column counted bare step numbers under a lead-in counting screens.
    # The lead-in now states the promotion rule at the grain it runs at, says whether a
    # step number is one page on this run, and splits both lists by why.
    bands = {}
    for i in f["promoted"]:
        bands[i["band"]] = bands.get(i["band"], 0) + 1
    split = ", ".join(f"{bands[slug]} {slug}" for slug, _, _ in BANDS if bands.get(slug))
    out.append(Paragraph(
        f"Applitools found differences on {scope}, in {envs} environment(s), and "
        "described some, not all, differing regions as a change in the page. This section "
        "carries the changes this record promotes, most-reaching first, so the first row "
        "is where to start: every change found at more than one step number, except a "
        f"change of {UNIQUE_PER_PAGE_WORDS}, which usually differs from page to page and is "
        f"promoted only at {WIDESPREAD_MIN_PAGES} or more step numbers and at least a "
        "quarter of those with differences"
        + (f" ({split})" if split else "") + ". "
        + step_number_sentence(model["methods"])
        + " The Step numbers column counts the step numbers carrying the change; the "
        "Regions column counts the regions reporting it.", s["body"]))
    lt = f.get("long_text_not_returned") or 0
    if lt:
        # Printed once, where the reader meets the findings.
        out.append(Spacer(1, 4))
        out.append(Paragraph(
            f"Applitools classed {lt} {'difference' if lt == 1 else 'differences'}, at "
            f"{f.get('long_text_steps')} of {pages} step numbers, as long text that "
            "differs, but returned neither text (long text not returned), so this record "
            "cannot say what differs there. They are counted here and in no finding.",
            s["body"]))
    if f["demoted"]:
        one = sum(1 for i in f["demoted"] if len(i["steps"]) == 1)
        multi = len(f["demoted"]) - one
        why = []
        if one:
            why.append(f"{one} found at one step number only")
        if multi:
            why.append(f"{multi} found at more than one step number but not promoted, "
                       f"because {'it is a change' if multi == 1 else 'each is a change'} "
                       f"of {UNIQUE_PER_PAGE_WORDS} on too few of them")
        out.append(Spacer(1, 4))
        out.append(Paragraph(
            f"{len(f['demoted'])} further {'change is' if len(f['demoted']) == 1 else 'changes are'} "
            f"listed against the screen {'it was' if len(f['demoted']) == 1 else 'each was'} "
            f"found on, in the Screen index: {', and '.join(why)}. They are not omitted.",
            s["body"]))
    # RETRACTED 2026-09-18 (the product owner), following the page-comparison retraction of
    # 2026-09-16, which this file never received. The findings section used to open with
    # "First, the capture extent ... Resolve the capture settings, re-run, then judge the
    # changes below", gated on a bare `baseline_size != checkpoint_size`. That predicate is
    # ANTI-correlated with the defect it is named after: it fired on 16 of 18, 12 of 12,
    # 12 of 12 and 3 of 3 comparisons on the four runs with anything to compare, including
    # the healthy ones, where the height delta is ordinary content reflow. So the record
    # opened its findings by telling the reader those findings might be artefacts.
    #
    # A caveat is a claim, and this one was never established. The sizes themselves are
    # observations and stay: they are printed per screen, which is the same remedy
    # `compare_export` took -- show the three sizes, let the reader compare them, derive
    # nothing. The note is left here rather than removed silently because the claim was
    # quoted elsewhere, and a silent deletion leaves no trace of why the caveat vanished.
    out.append(Spacer(1, 4))
    head = ("Finding", "Change", "Step numbers", "Environments", "Regions")
    cw = [0.55 * inch, width - 3.8 * inch, 1.1 * inch, 1.55 * inch, 0.6 * inch]
    for slug, title, gloss in BANDS:
        in_band = [i for i in f["promoted"] if i["band"] == slug]
        if not in_band:
            continue
        # The band heading is a repeated row, not a one-off: a band that runs past the
        # foot of a page says what it is again at the top of the next.
        rows = [[Paragraph(f"<b>{title}</b> \u2014 {gloss}", s["cell"])] + [""] * (len(head) - 1),
                [Paragraph(esc(c), s["colhead"]) for c in head]]
        for i in in_band:
            note = (f"<br/><font color='#5b5b5b'>{esc(i['pages_note'])}</font>"
                    if i["pages_note"] else "")
            env_note = (f"<br/><font color='#5b5b5b'>{esc(i['environments_note'])}</font>"
                        if i["environments_note"] else "")
            rows.append([Paragraph(f"<b>{i['fid']}</b>", s["cell"]),
                         Paragraph(esc(i["change"]), s["cell"]),
                         Paragraph(f"{len(i['steps'])} of {pages}{note}", s["cell"]),
                         Paragraph(f"{len(i['environments'])} of {envs}{env_note}", s["cell"]),
                         Paragraph(str(i["occurrences"]), s["cell"])])
        # Two header rows: the band caption, then the column heads. The band was a tinted
        # row; it is now a spanned caption, which says the same thing in words the reader
        # can still read in greyscale.
        t = data_table(rows, cw, head=2, extra=[("SPAN", (0, 0), (-1, 0))])
        out.append(CondPageBreak(0.6 * inch))
        out.append(t)
        out.append(Spacer(1, 6))
        if slug == "site-wide":
            # One picture per site-wide finding, and only here. This is where one image
            # explains 400 pages; in the shared band the wording is the finding.
            illustrated = [fl for i in in_band
                          for fl in exemplar_flowables(i, s, width, drawn=drawn)]
            if illustrated:
                out.append(CondPageBreak(2 * inch))
                # Flatten rather than nest: `section(...)` and `illustrated[0]` (the first
                # exemplar's own KeepTogether) are EACH already a KeepTogether, and wrapping
                # one KeepTogether inside another's content list corrupts the height
                # reportlab computes for the outer one (see conclusion_section's B1 fix) —
                # here it showed up as a page the whole illustration was pushed off of,
                # leaving the page it would have shared with the heading empty.
                out.append(KeepTogether(list(section("Site-wide findings, illustrated",
                                                     s, width, level=3)._content) +
                                        list(illustrated[0]._content)))
                out.extend(illustrated[1:])
                out.append(Spacer(1, 6))
    return out


_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _screen_digest(sh):
    """The digest cell's value, and the raw id to keep visible if it is not one.

    A screenshot's `digest` is the content-addressed SHA-256 Applitools stored it under.
    A composed diff image has no such name — Applitools serves the checkpoint screen and
    its diff regions separately and never stores the composite — so `digest` there is an
    internal path id (`diff-4-0000...`), not a hash. `verify_screenshot` (`collect`) still
    re-hashes the composed export and records what it computed on the shot as
    `computed_sha256`; the note prints only a 12-character prefix of it and points here
    for the rest, so this column is where that promise is kept. The column this function feeds is the record's evidentiary weight (honesty
    rule 3: a digest proves origin), so it prints a checkable 64-hex value or an em dash,
    never a path id passed off as one; the path id is not dropped, it moves to the
    capture cell as small grey text.
    """
    raw = str(sh.get("digest") or "")
    if _SHA256_RE.fullmatch(raw):
        return raw, None
    note = str(sh.get("note") or "")
    # Re-review-1 Minor: a MISMATCH note names two hashes — the impostor's (what the
    # embedded bytes actually hash to) first, then the one they were supposed to match —
    # and the first 64-hex run in the note is the WRONG one to print here: honesty rule 3
    # is "a digest proves origin", and the impostor's hash proves nothing (the
    # Verification cell already carries MISMATCH in red). An em dash, not the first match.
    if digest_mismatch(sh):
        return "—", (raw or None)
    checked = str(sh.get("computed_sha256") or "").lower()
    if _SHA256_RE.fullmatch(checked):
        return checked, (raw or None)
    m = _SHA256_RE.search(note)
    return (m.group(0) if m else "—"), (raw or None)


def _method_host(m):
    """The scheme and host every CHECKPOINT row of one method shares, or None.

    Unlike `common_host` (which reads only rows carrying a diff shot, so it returns None
    for a method with no Eyes session of its own at all — exactly one site scan's second test,
    the case B6's sub-header exists for), this reads every checkpoint row's own URL
    regardless of whether Applitools compared it.
    """
    hosts, seen = set(), False
    for r in m.get("rows") or []:
        if str(r.get("step_type") or "").strip().lower() != "checkpoint":
            continue
        match = re.match(r"(https?://[^/]+)(/.*)?$", str(r.get("text") or ""))
        if not match:
            continue
        seen = True
        hosts.add(match.group(1))
    return hosts.pop() if seen and len(hosts) == 1 else None


def _n_words(n, one):
    return f"{n} {one}{'' if n == 1 else 's'}"


def screen_index_section(model, s, width):
    """Every screen embedded in or referenced by this record, with its verification
    verdict. Runs for BOTH shapes: a custom flow's step table draws only the
    first few screens of a step, and a site scan draws no step-by-step narrative at all
    -- the Coverage matrix places its pages, not its screens -- so this table is what
    guarantees no screen is silently omitted, whichever shape the record is.

    Interim home for page-specific changes: a
    demoted change -- one found on too few pages to be a run-wide finding -- belongs on
    the Step record it was found on, but the Step record does not carry it yet. Until
    then this section carries it instead, in full, as a full-width row directly beneath
    the diff shot it was found on and environment it was found in (SF: the old inline
    bullets in the Capture cell crammed 2-3 words per line once the Environment column
    existed), lifted from the deleted per-URL index. A change restricted to some
    environments (its `environments_note` is non-empty) attaches only to the diff shots
    whose environment it names -- printing it once, not once per environment the row
    happens to carry. A change with no such restriction (found in every environment the
    run has) attaches to the row's FIRST diff shot only, so it is never triplicated
    either. The evidentiary floor -- every change Applitools reported appears somewhere
    in the record, exactly as many times as it was actually found -- must hold today,
    not on the day lands.

    A site scan can run more than one method (measured: two hostnames under one test
    name), and a method's own step ids restart at 1, so the table used to resume
    "1 before / 1 after / 2 before..." with no way to tell which test a digest belonged
    to. A sub-header row at each method boundary names the method, or the host it
    visited when methods share a name -- but only when more than one method actually
    contributes rows, so the ordinary one-test record gains no clutter.
    """
    f = model.get("findings") or findings_model(model["methods"])
    all_envs = sorted({sh.get("environment") for m in model["methods"] for r in m["rows"]
                       for sh in (r.get("shots") or []) if sh.get("environment")})
    short = short_environments(all_envs)
    methods_with_shots = [m for m in model["methods"]
                          if any((r.get("shots") or []) for r in m.get("rows") or [])]
    multi_method = len(methods_with_shots) > 1

    index_rows = []             # each: dict with group/step/link/cap/path_id/env/digest/verdict/demoted
    # This must count every ROW that contributes a screen
    # (openpage included), not only checkpoint rows -- the Screen index's own screens come
    # from both (one baseline-only run: 12 openpage/checkpoint rows produce 20 screens; a "6 checkpoint
    # steps" population was false the moment openpage rows were counted as screens but not
    # as steps). Counting the SAME population the screens are drawn from makes the
    # sentence below a plain counting fact, true by construction.
    n_rows_with_shots = 0
    for m in model["methods"]:
        group_label = (_method_host(m) or m.get("id") or m.get("title") or "Test") \
            if multi_method and m in methods_with_shots else None
        group_pending = group_label is not None
        for r in m["rows"]:
            row_shots = r.get("shots") or []
            if not row_shots:
                continue
            n_rows_with_shots += 1
            diff_idx = [i for i, sh in enumerate(row_shots)
                       if str(sh.get("capture") or "").lower() == "diff"]
            per_shot_items = {}
            # Finding 4 (latent, same class as B5a): gather this row's OWN
            # demoted items by matching its OWN diff shots against `demoted_by_shot`, not
            # by looking up the bare step id in `demoted_by_step` — a step id restarts at
            # 1 in every method, so the old lookup could attribute another method's
            # identically-numbered row's demoted change to this one. Not reachable in
            # either real bundle today (neither has two methods that both carry diff
            # shots), but it is the identical defect B5a fixed, in the sibling path.
            row_items, seen_item_ids = [], set()
            for i in diff_idx:
                for item in f["demoted_by_shot"].get(id(row_shots[i])) or []:
                    if id(item) not in seen_item_ids:
                        seen_item_ids.add(id(item))
                        row_items.append(item)
            for item in row_items:
                if item.get("environments_note"):
                    wanted = set(item.get("environments") or [])
                    # `difference_signatures` normalises a missing environment to "" so
                    # that two environment-less shots' changes still group together
                    # (execution_report.py's `env = sh.get("environment") or ""`), but the
                    # shot itself still holds `None` (fetch_run.py writes `env or None`).
                    # Comparing the raw `None` against a `wanted` set built from the
                    # normalised "" matched nothing, so a change found only on an
                    # environment-less shot silently vanished from the record. Re-review-1
                    # NEW Important.
                    targets = [i for i in diff_idx
                              if (row_shots[i].get("environment") or "") in wanted]
                else:
                    targets = diff_idx[:1]
                for i in targets:
                    per_shot_items.setdefault(i, []).append(item)
            for i, sh in enumerate(row_shots):
                verdict = ("MISMATCH" if digest_mismatch(sh)
                           else "Mapping error" if sh.get("alert")
                           else "Verified" if "Screenshot verified" in sh["note"]
                           else "Not embedded" if not sh.get("file") else "See note")
                dig, path_id = _screen_digest(sh)
                # SF(iii): "-" is an undefined glyph; a shot with no Eyes environment
                # reads the defined word instead.
                env_label = short.get(sh.get("environment")) or "Not reported"
                index_rows.append({
                    "group": group_label if group_pending else None,
                    "step": r.get("id"), "link": r.get("link"),
                    "cap": sh.get("capture") or "-", "path_id": path_id,
                    "env": env_label, "digest": dig, "verdict": verdict,
                    "demoted": per_shot_items.get(i) or []})
                group_pending = False
                # The widening (m). A comparison's baseline arm is a
                # screen this record fetched, composed, hashed and keeps; it belongs in
                # the table that guarantees no screen is silently omitted. It follows its
                # checkpoint immediately, so the reader reads one comparison's two arms
                # together rather than meeting the baselines in a block of their own.
                #
                # The verdict comes from `baseline_arm_state`, never from a note: the arm
                # has no `note`, and the string-prefix derivation above would have fallen
                # through to "See note" and pointed at nothing. This row is that
                # function's first production caller, which is why its unchecked
                # `baseline_available` had to be closed before this line could exist.
                arm_f = baseline_arm_screen(sh)
                if arm_f:
                    arm_state, _arm_reason = baseline_arm_state(sh)
                    arm_verdict = {"baseline_available": "Verified",
                                   "baseline_mismatch": "MISMATCH",
                                   "baseline_unchecked": "Not checked"}[arm_state]
                    recorded = str(sh.get("baseline_export_sha256") or "").lower()
                    # Honesty rule 3 is "a digest proves origin", so a mismatched arm
                    # prints an em dash, not the impostor's hash and not the digest it
                    # failed to match -- the same rule `_screen_digest` keeps for a
                    # mismatched checkpoint. The Verification cell already carries the
                    # word; the digest column must not appear to certify anything.
                    arm_dig = (recorded if arm_state == "baseline_available"
                               and _SHA256_RE.fullmatch(recorded) else "—")
                    index_rows.append({
                        "group": None,
                        "step": r.get("id"), "link": r.get("link"),
                        "cap": "baseline", "path_id": os.path.basename(arm_f),
                        "env": env_label, "digest": arm_dig, "verdict": arm_verdict,
                        "demoted": []})
    if not index_rows:
        return []
    sel = model.get("screen_selection") or {}
    # `sel["rendered"]` is what --screens marked selectable, not what this build
    # actually drew (a site scan draws no step table at all, so every "rendered" shot of
    # one went undrawn). `drawn` is the count `make_pdf` recorded from what it actually
    # embedded; fall back to `rendered` only for a caller that never set it (existing unit
    # models built before B2).
    drawn_n = sel.get("drawn", sel.get("rendered")) if sel else None
    chosen = (f" This build embedded {drawn_n} of them, selected by "
              f"--screens {sel['label']}; the rest are recorded here and not drawn."
              if sel else "")
    lead_in = screen_index_lead_in(model.get("shape"), drawn_n)
    n_screens = len(index_rows)
    # SF: the Screen index's own total is a different population from the Applitools
    # screen totals the Conclusion reconciles (checkpoint screens only) — this counts
    # every context and comparison capture — so one sentence bridges the two rather than
    # leaving the reader to notice a third, unexplained number. Important 2:
    # the population named here (n_rows_with_shots) must be the SAME population the
    # screens are drawn from, or the sentence states a distribution its own numbers
    # contradict (a wrong reconciliation is worse than none) — "checkpoint step" undercounted
    # by excluding openpage rows, which also produce screens.
    step_word = "step" + ("" if n_rows_with_shots == 1 else "s")
    # The enumeration names what the captures ARE, so it moves with the population. The
    # widening added the baseline arm to the count; a sentence still reading "before,
    # after and (where compared) diff" would describe a smaller set than the number
    # immediately before it, and the record would contradict itself inside one sentence.
    totals_sentence = (f" {n_screens} screens across {n_rows_with_shots} {step_word}: "
                       "before, after and (where compared) the baseline and diff "
                       "captures of the comparison.")
    # The stored baselines are not screens this run captured -- by the
    # record's own definition they are the reference Applitools had stored -- so where the
    # index carries any, the total is split by who produced the image.
    n_base = sum(1 for r in index_rows if r.get("cap") == "baseline")
    carries = (f"Every screen the record carries: {n_screens} in total, "
               f"{n_screens - n_base} captured by this run and "
               f"{_n_words(n_base, 'stored baseline')} it was compared against."
               if n_base else
               f"Every screen captured for this run that the record carries: {n_screens} "
               "in total.")
    lead_paragraph = Paragraph(
        f"{carries}{chosen} The digest column is the SHA-256 Applitools stored the image "
        "under, or, for a composed comparison image, the digest recorded when it was "
        "composed. 'Verified' means the bytes fetched into this record's evidence were "
        "re-hashed and matched that digest, whether or not this build draws the picture. "
        "The Environment column is the Eyes environment of a compared capture; a capture "
        "with none reads Not reported. "
        f"{lead_in}{totals_sentence}",
        s["body"])
    # SF(ii): flattened into ONE KeepTogether over the raw flowables, not `section(...)`
    # (itself already a KeepTogether) nested inside a further one — nesting corrupts
    # reportlab's height arithmetic for the outer container (see B1), which is exactly
    # how the heading and lead-in split across a baseline-only record's p3->p4 page break: the heading
    # alone "fit" by the sentinel height reportlab computed for the wrongly-nested block,
    # stranding the lead-in as an orphan line on the next page.
    out = [CondPageBreak(1.5 * inch),
           KeepTogether(list(section("Screen index", s, width)._content) + [lead_paragraph]),
           Spacer(1, 4)]
    rows = [[Paragraph(esc(c), s["colhead"])
             for c in ("Step", "Capture", "Environment", "SHA-256 of screen", "Verification")]]
    span_cmds = []
    blank = [""] * 4
    for row in index_rows:
        if row["group"]:
            span_cmds.append(("SPAN", (0, len(rows)), (-1, len(rows))))
            rows.append([Paragraph(f"<b>{esc(row['group'])}</b>", s["colhead"])] + blank)
        ident = esc(row["step"])
        if row["link"]:
            ident = f'<link href="{esc(row["link"])}" color="{LINK_HEX}">{ident}</link>'
        cap_html = esc(row["cap"])
        if row["path_id"]:
            cap_html += f'<br/><font size="6.8" color="#5b5b5b">{esc(row["path_id"])}</font>'
        rows.append([Paragraph(ident, s["cell"]),
                     Paragraph(cap_html, s["cell"]),
                     Paragraph(esc(row["env"]), s["cell"]),
                     Paragraph(esc(row["digest"]), s["mono"]),
                     Paragraph((f'<font color="#a41414"><b>{esc(row["verdict"])}</b></font>'
                                if row["verdict"] in ("MISMATCH", "Mapping error")
                                else esc(row["verdict"])), s["cell"])])
        # SF(i): a step's demoted changes are now ONE full-width row directly beneath the
        # diff row they belong to, not nested inside its cramped Capture cell.
        if row["demoted"]:
            bullets = []
            for item in row["demoted"]:
                note = f', {item["environments_note"]}' if item.get("environments_note") else ""
                bullets.append(Paragraph(
                    f'&bull; {esc(item["change"])} '
                    f'<font color="#5b5b5b">({item["occurrences"]} region(s){esc(note)})</font>',
                    s["diffline"]))
            span_cmds.append(("SPAN", (0, len(rows)), (-1, len(rows))))
            # Always a list, even for a single bullet: a bare Paragraph here would render
            # identically but reads as an ordinary data cell to anything (tests included)
            # that distinguishes a bullet row by `isinstance(cell, list)`.
            rows.append([bullets] + blank)
    # Rebalanced (SF(i)): the Capture and Environment columns no longer have to hold
    # cramped bullets, so the freed width goes to the digest column.
    out.append(data_table(
        rows, [0.5 * inch, 0.85 * inch, 1.0 * inch, width - 3.85 * inch, 1.5 * inch],
        separators=True, extra=span_cmds))
    return out


def provenance_flowables(meta, bundle, s, width, extra=(), inherit=True):
    """The appendix, set to be read.

    Its whole purpose is to be checked, so it is in the reading face in the content
    column, not the caption face. The bullet is gone with the fine print — the paragraph
    break is the structure. Returned as flowables rather than appended in place so a test
    can assert the face these paragraphs actually carry, not merely the size of a style
    the section might not be using.

    `extra` is the record's own reproducibility lines — the generator
    invocation and a pointer to the bundle's digest — printed after the meta-supplied
    provenance and BEFORE the Record integrity block below, so a sentence in `extra`
    that points at the digest correctly says it is printed below, not above.
    """
    out = [CondPageBreak(1.5 * inch), section("Record provenance", s, width)]
    # `inherit=False` for any document that is not the execution record. The bundle's
    # provenance list is written by the fetcher and describes THIS record's furniture --
    # a per-step outcome ladder, per-step deep links into the Test Analyzer, before/after
    # context screens. A second document that prints it unchanged inherits claims that
    # are false for it, including one that tells the auditor its only evidence is
    # "context, not evidence of a verification". Such a document states its own
    # provenance through `extra`.
    for line in (meta.get("provenance") or []) if inherit else ():
        # (bundles fetched before G3-C1 carry the fetcher's old
        # sentence; a Derived outcome now rests on the run's OR a test's own totals.
        line = line.replace("arithmetic on the run totals)",
                            "arithmetic on the run or test totals)")
        # Claim review (one run): the fetcher's old sentence denied any browser version
        # existed while page 1 printed some; it is replaced in place by one true for THIS
        # bundle. A bundle fetched after the fix carries the product sentence alone.
        if line.strip() in (_OLD_VERSION_SENTENCE, PRODUCT_VERSION_SENTENCE):
            line = f"{PRODUCT_VERSION_SENTENCE} {browser_version_provenance(bundle)}"
        out.append(Paragraph(esc(line), s["body"]))
    for line in extra:
        out.append(Paragraph(esc(line), s["body"]))

    src = bundle.get("_source_digest")
    if src:
        digest = ParagraphStyle("srcdigest", parent=s["mono"], leftIndent=CONTENT_X,
                                spaceBefore=2, spaceAfter=7)
        out.append(KeepTogether([
            Spacer(1, 6),
            Paragraph("<b>Record integrity</b> &mdash; SHA-256 of the source run and evidence "
                      "data this report was generated from:", s["body"]),
            Paragraph(esc(src), digest),
            # The two digests are NOT symmetric, and saying they are tells the reader to
            # run a check that fails on an untampered file. docs/CUSTOMER-README.md
            # retracts the earlier wording in writing; a record that reprints it hands
            # the customer back the claim they were already told was wrong.
            Paragraph("The SHA-256 of this PDF is published as a separate checksum file at "
                      "time of issue. The two digests do different jobs and are not "
                      "interchangeable. The source-data digest above is <b>reproducible</b>: "
                      "anyone holding the same source data computes the same value, today or "
                      "in five years, and it is the one that proves this record was built "
                      "from unaltered inputs. The PDF digest <b>seals the file as issued</b> "
                      "&mdash; it detects alteration of this exact file. It is not "
                      "reproducible: rebuilding from identical source data yields a different "
                      "PDF digest every time, because the PDF format records a creation "
                      "timestamp and the encryption draws a fresh key on each run. A PDF "
                      "digest that does not match after a rebuild means the record was "
                      "rebuilt, not that it was tampered with.", s["body"]),
        ]))
    return out


def generator_version(root=None):
    """Which build of the generator produced this record, from git rather than a
    hand-maintained constant, so it cannot drift from what actually ran."""
    import subprocess
    root = root or os.path.dirname(os.path.abspath(__file__))
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True,
                             text=True, cwd=root,
                             timeout=5).stdout.strip()
        # The pathspec is relative to `cwd`, which is already the source directory --
        # "src" here asked about src/src/ and so never matched, leaving every record
        # built from edited source stamped as if it were clean.
        # The demo page is read by no record builder, so its edits are not
        # uncommitted record source (the go-live probe's receipt key excludes it too).
        dirty = subprocess.run(["git", "status", "--porcelain", "--", ".",
                                ":(exclude)demo_page.html", ":(exclude)demo_page.py",
                                ":(exclude)demo_serve.py"], capture_output=True,
                               text=True, cwd=root,
                               timeout=5).stdout.strip()
        return f"execution_report.py @ {sha}{' (uncommitted changes)' if dirty else ''}" if sha \
            else "execution_report.py (unversioned checkout)"
    except Exception:
        return "execution_report.py (unversioned checkout)"


def make_pdf(model, bundle, path, banner=None):
    # Local imports: record_visits and record_sections import FROM this module, so a
    # module-level import here would be circular. is scoped to the section
    # order below; --detail, the Step record and Plates sections are Tasks 8/10/11 and
    # are deliberately not built yet (controller addendum §0).
    from record_visits import page_visits, coverage_matrix, deviations
    from record_sections import (conclusion_section, coverage_section, deviations_section,
                                 definitions_section, approvals_section, terms_used)
    from record_verdict import record_verdict, comparison_basis

    s = build_styles()
    meta = bundle.get("report") or {}
    result, protocol = model["result"], model["protocol"]
    margin = 0.7 * inch
    width = letter[0] - 2 * margin
    show_req = model["mode"] == "protocol"
    tally = model["tally"]
    # Computed here, before the header, so the record's own reading of the run sits in
    # the header block beside the vendor's status word rather than only appearing
    # for the first time in the Conclusion.
    verdict = record_verdict(result, tally, model.get("not_served", 0))

    doc = BaseDocTemplate(path, pagesize=letter,
                          leftMargin=margin, rightMargin=margin,
                          topMargin=margin, bottomMargin=0.75 * inch,
                          title=meta.get("title", "Execution Report"),
                          author=meta.get("author", "Applitools Autonomous"),
                          subject="Test execution record",
                          creator="Applitools Autonomous execution-report generator")

    def decorate(canvas, _doc):
        canvas.saveState()
        if banner:
            canvas.setFont("Helvetica-Bold", 7.5)
            canvas.setFillColor(RESULT_COLORS[NOT_REPORTED])
            canvas.drawString(margin, letter[1] - margin + 16, banner)
        canvas.setStrokeColor(RULE_HEAVY)
        canvas.setLineWidth(0.5)
        canvas.line(margin, 0.62 * inch, letter[0] - margin, 0.62 * inch)
        canvas.setFont("Helvetica", 7.3)
        canvas.setFillColor(MUTED)
        canvas.drawString(margin, 0.47 * inch, meta.get("footer", ""))
        canvas.drawRightString(letter[0] - margin, 0.47 * inch, f"Page {canvas.getPageNumber()}")
        canvas.restoreState()

    doc.addPageTemplates([PageTemplate(
        id="main",
        # No frame padding. ReportLab pads a Frame by 6pt on every side by default, so
        # `width` — which every table's column arithmetic is written against — was 12pt
        # wider than the frame could hold: every table was drawn 6pt right of the margin
        # and ran 6pt past it, while a section rule of the same nominal width stopped 6pt
        # short. The rules and the tables have to agree, so the frame is exactly the
        # rectangle it declares. No column width changes.
        frames=[Frame(margin, 0.75 * inch, width, letter[1] - margin - 0.75 * inch, id="f",
                      leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)],
        onPage=decorate)])

    story = [Paragraph(esc(meta.get("title", "Execution Report")), s["title"])]
    if meta.get("subtitle"):
        story.append(Paragraph(esc(meta["subtitle"]), s["subtitle"]))
    story.append(Spacer(1, 10))

    # One clock for the whole record: the header's "Issued" stamp and the Approvals
    # "Prepared by" date must read the same instant, not two independently-sampled ones.
    issued = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    sel = model.get("screen_selection") or {}
    selection_key = sel.get("key") or sel.get("label") or "main"

    plan_url = result.get("planResultsUrl")
    vendor_status = str(result.get("status", "Not reported")).title()
    header = [
        ("Title", esc(meta.get("title", "Not reported"))),
        ("Date run", esc(fmt_ts(result.get("started_at")))),
        ("Product version tested", esc(protocol.get("product_version") or
                                       "Not reported — supplied by the test, not by Applitools")),
        ("Browser tested", esc(describe_environment(result.get("environments"),
                                                    bundle.get("browser_versions")))),
        ("Application", esc(result.get("application") or "Not reported")),
        ("Run name", esc(result.get("name") or "Not reported")),
        ("Run duration", esc(fmt_duration(result.get("duration")))),
        ("Record verdict", esc(verdict)),
        ("Applitools status", esc(vendor_status)),
        ("Record id", esc(result.get("id") or "Not reported")),
        ("Issued", esc(issued)),
        ("Generator", esc(generator_version())),
        ("Screens", esc(f"--screens {selection_key}")),
        ("Initiated by", "Not recorded in the source bundle"),
    ]
    if protocol.get("id") or protocol.get("title"):
        header.insert(4, ("Protocol", esc(f'{protocol.get("id","")} — {protocol.get("title","")}'.strip(" —"))))
    if plan_url:
        header.append(("Evidence", f'<link href="{esc(plan_url)}" color="{LINK_HEX}">'
                                   f'Open this run in Applitools</link>'))
    story.append(fact_list(header, s, width))

    model["findings"] = findings_model(model["methods"])
    model["shape"] = model.get("shape") or run_shape(model["methods"], result)

    visits = page_visits(model["methods"]) if model["shape"] == "site-scan" else []
    n_pages = (len(visits) if visits else
               sum(1 for m in model["methods"] for r in m["rows"]
                   if str(r.get("step_type") or "").lower() == "checkpoint"))

    # The Findings lead-in used to be handed `n_pages` here, on the
    # claim that checkpoint visits and `difference_signatures`' bare step ids "denominate
    # alike". They do not on a run with several tests (step ids restart at 1 in each), so
    # it is handed the screens Applitools compared instead -- the grain it now counts.
    from record_verdict import screens_basis
    _basis = screens_basis(model)
    model["findings"].update(screens_compared=_basis["compared"],
                             screens_new=_basis["new"], screens_total=_basis["total"])

    # Every Eyes comparison's own environment is the first-hand fact, and a Get Results
    # environment none of them names still gets its column (a baseline-only run).
    model.setdefault("browser_versions", bundle.get("browser_versions") or {})
    envs = record_environments(model)

    matrix = coverage_matrix(model, envs)

    # `screen_selection["rendered"]` (mark_screens) counts what --screens SELECTED as
    # drawable, not what this build actually put ink on — removed the site-scan
    # step table, so a site scan's "rendered" shots were never drawn anywhere at all, and
    # the Screen index and Deviations both miscounted the record's own contents against
    # it. What actually draws a screen is `findings_section` (one exemplar per site-wide
    # finding, either shape) and, for a custom flow only, `method_table`'s per-row images
    # — so both are built here, ahead of Deviations and the Screen index, into a shared
    # list with one entry per actual draw. `drawn_placements` is NOT deduplicated: two
    # findings can share one exemplar shot, and each draw becomes its own image object in
    # the built PDF, so a test asserting `sum(len(p.get_images) for p in doc)` needs the
    # placement count. But the SENTENCES this record prints ("embedded N of them", "M …
    # not embedded") are about SCREENS, and one site scan's F1/F2 sharing one exemplar made a
    # placement-based "embedded 5" overstate the true "embedded 4 distinct screens" by one
    # — so `screen_selection["drawn"]` is the DISTINCT count,
    # `screen_selection["placements"]` the raw one, and the two are asserted against
    # separately rather than by one number trying to satisfy both readers.
    drawn_placements = []
    findings_flowables = findings_section(model, s, width, drawn=drawn_placements)
    step_record_flowables = []
    if model["shape"] == "custom-flow":
        for m in model["methods"]:
            head_txt = f'{esc(m["id"])}'
            if m["title"]:
                head_txt += f' — {esc(m["title"])}'
            if m["requirements"]:
                head_txt += (f'<br/><font size="7.8" color="#5b5b5b">Requirements tested: '
                             f'{esc(", ".join(m["requirements"]))}</font>')
            if m["link"]:
                head_txt += (f'<br/><font size="7.8"><link href="{esc(m["link"])}" '
                             f'color="{LINK_HEX}">Open this test in Applitools</link></font>')
            step_record_flowables.append(CondPageBreak(1.5 * inch))
            step_record_flowables.append(Paragraph(head_txt, s["h3"]))
            if m.get("warning"):
                step_record_flowables.append(Paragraph("<b>Note.</b> " + esc(m["warning"]), s["body"]))
                step_record_flowables.append(Spacer(1, 3))
            step_record_flowables.append(Spacer(1, 3))
            step_record_flowables.append(method_table(m, s, width, show_req, drawn_set=drawn_placements))
            step_record_flowables.append(Spacer(1, 10))
    sel = model.get("screen_selection")
    if sel is not None:
        sel["placements"] = len(drawn_placements)
        sel["drawn"] = len(set(drawn_placements))
        # Important 3 corollary: a placement can repeat a screen, but the
        # SCREEN count this feeds must never exceed the total screens `mark_screens`
        # found files for — if it ever would, that is a bug in this counting, not a
        # fact to clamp away silently (record_visits.deviations' "not embedded" row
        # would otherwise disappear entirely on a positive remainder).
        assert sel["drawn"] <= sel.get("total", sel["drawn"]), (
            f"screen_selection['drawn'] ({sel['drawn']}) exceeds "
            f"screen_selection['total'] ({sel.get('total')}) — a screen was counted as "
            "drawn without being counted as a file mark_screens found")

    caps = {"timestamps": any(r.get("timestamp") for m in model["methods"] for r in m["rows"]),
            # The API is not silent here — step-executions reports started_at/duration and
            # plan-executions[].resource.started_by_user reports the initiator
            # (docs/DATA-REFERENCE.md fact 5) — but this run bundle does not carry either
            # field today because fetch_run.py does not collect them. Once it does, this
            # reads True and the Limitation row disappears on its own.
            "initiator": False}
    devs = deviations(model, model.get("screen_selection"), caps)
    open_items = sum(1 for d in devs if d.get("kind") == "open")

    # The two reconciliation sentences the deleted "Summary of step results" block used
    # to print, carried into the Conclusion (controller addendum §1).
    reconciliation_notes = []
    at = model["api_totals"]
    if at:
        bits = []
        if at.get("steps"):
            bits.append(f'{at["steps"]} steps')
        if at.get("nlp"):
            bits.append(f'NLP {at["nlp"].get("passed", 0)} passed of {at["nlp"].get("total", 0)}')
        if at.get("checkpoints"):
            cp = at["checkpoints"]
            detail = ", ".join(f"{k} {v}" for k, v in cp.items() if k != "total")
            bits.append(f'checkpoints {cp.get("total", 0)} ({detail})')
        reconciliation_notes.append("Applitools reported for this run: " + "; ".join(bits) + ".")
    if model["api_counts"]:
        reconciliation_notes.append("Screen-level counts reported by Applitools: " +
                     ", ".join(f"{k}: {v}" for k, v in model["api_counts"].items() if v) +
                     ". These count captured screens (one checkpoint across each environment), "
                     "not protocol steps, so they will not equal the step counts above. Both are "
                     "shown so the two records can be reconciled independently.")

    story += conclusion_section(model, n_pages, envs, s, width, open_items=open_items,
                                notes=reconciliation_notes)
    story += coverage_section(model, envs, s, width, matrix=matrix)
    # A separate section, immediately above Findings and never inside it: the product owner placed it
    # here ("place it early as it has the most critical information"), and a note is not a
    # comparison result, so it shares no ranking and no denominator with what follows.
    story += notes_section(bundle, model, s, width)
    story += findings_flowables
    story += deviations_section(devs, s, width)

    # A custom flow's step sequence IS its evidence: what the test did, in order. A site
    # scan has no such narrative — openpage a URL, run an Eyes check, repeat — and
    # rendering one for 400 URLs is the thousand pages this redesign exists to remove;
    # its evidence is the Coverage matrix above instead.
    if model["shape"] == "custom-flow":
        story.append(section("Step record" if model["mode"] == "run"
                             else "Verification detail by test method", s, width))
        story += step_record_flowables

    # Screen index: runs for BOTH shapes — the guarantee that a screen the
    # step record did not draw, or that no step record drew at all, is still listed
    # with its digest.
    story += screen_index_section(model, s, width)

    # `notes_terms` adds "Note" only when a note was actually printed -- Definitions
    # renders the terms this record used, never the terms it might have used.
    story += definitions_section(terms_used(model, matrix=matrix, verdict=verdict, devs=devs,
                                            vendor_status=vendor_status)
                                 | notes_terms(bundle, model),
                                 s, width)

    # --- provenance
    story.extend(provenance_flowables(meta, bundle, s, width, extra=[
        f"Generated by {generator_version()} with: python3 src/execution_report.py "
        f"<bundle> -o <output> --screens {selection_key}",
        "Retain this record with the source bundle whose SHA-256 is printed below; the "
        "bundle is the reproducible input, and this PDF's own hash is a seal on the "
        "issued file.",
    ]))

    story += approvals_section(model, generator_version(), s, width, open_items=open_items,
                               issued=issued)

    doc.build(story)
    return path


# ---------------------------------------------------------------- locking

OWNER_PASSWORD_ENV = "APPLITOOLS_PDF_OWNER_PASSWORD"


def resolve_owner_password(cli_value):
    """Decide the owner password for this build, and say where it came from.

    The owner password is the entirety of the tamper-evidence claim: `lock` leaves the
    user password empty so any reader can open the record, and the only thing preventing
    a reader from re-enabling modification is knowing the owner password. A owner
    password shared across builds is therefore not a weak secret — it is no lock at all,
    and `make verify` cannot tell the difference, because pikepdf reports the permissions
    as denied either way.

    So there is no default. Precedence: an explicit --owner-password, else
    APPLITOOLS_PDF_OWNER_PASSWORD, else a fresh random one for this build that is never
    stored or printed. In the random case nobody can re-enable modification, including
    us; the recovery path is rebuilding from the bundle, which is the source of truth.

    An empty value from either source is treated as absent. An empty owner password does
    not mean "no protection wanted", it means any reader can reset the permissions — the
    opposite of what someone typing it would intend.

    Returns (password, source). The source is safe to print; the password never is.
    """
    if cli_value:
        return cli_value, "command line"
    from_env = os.environ.get(OWNER_PASSWORD_ENV)
    if from_env:
        return from_env, OWNER_PASSWORD_ENV
    return secrets.token_urlsafe(32), "random"


def lock(path, owner_password, dest=None):
    """AES-256, no user password so anyone can open it, but modification,
    annotation, form fill and assembly are denied.

    The locked file is written beside `dest` (default: `path`, locked in place) and renamed
    onto it, so `dest` is never a plain or half-written file, and a `dest` that is a
    symlink is replaced rather than written through."""
    import pikepdf
    dest = dest or path
    part = _fresh_beside(dest, ".part")
    try:
        with pikepdf.open(path) as pdf:
            pdf.save(part, encryption=pikepdf.Encryption(
                user="", owner=owner_password, R=6,
                allow=pikepdf.Permissions(
                    accessibility=True, extract=True,
                    print_lowres=True, print_highres=True,
                    modify_annotation=False, modify_assembly=False,
                    modify_form=False, modify_other=False)))
        os.replace(part, dest)
    finally:
        if os.path.lexists(part):
            os.remove(part)
    if os.path.abspath(path) != os.path.abspath(dest):
        os.remove(path)
    return dest


def _fresh_beside(path, suffix):
    """A new, empty file in `path`'s folder that nothing else can already hold (mkstemp
    creates it exclusively, never following a link), so a rename onto `path` stays atomic."""
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".",
                               suffix=suffix, dir=os.path.dirname(os.path.abspath(path)))
    os.close(fd)
    return tmp


def publish(render, output, owner_password=None):
    """Write a record so that `output` only ever holds a finished one: render to a staging
    name, then lock it onto `output` (or, unlocked, rename it there) in one step. An
    interrupted build leaves the previous record, or nothing, under the name -- never a
    plain PDF under a locked record's name. Writes the .sha256 sidecar the same way.
    Returns (render's result, the record's sha256)."""
    staging = _fresh_beside(output, ".open.pdf")
    try:
        result = render(staging)
        if owner_password is None:
            os.replace(staging, output)
        else:
            lock(staging, owner_password, dest=output)
    finally:
        if os.path.lexists(staging):
            os.remove(staging)
    digest = sha256(output)
    part = _fresh_beside(output, ".sha256.part")
    try:
        with open(part, "w") as fh:
            fh.write(f"{digest}  {os.path.basename(output)}\n")
        os.replace(part, output + ".sha256")
    finally:
        if os.path.lexists(part):
            os.remove(part)
    return result, digest


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- cli

def build_parser():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", help="Get Results API response, or a bundle adding protocol+evidence")
    ap.add_argument("-o", "--output", default="execution-report.pdf", help="the PDF to write (default: execution-report.pdf)")
    ap.add_argument("--owner-password", default=None,
                    help=f"PDF owner password. Defaults to ${OWNER_PASSWORD_ENV} if set, "
                         "otherwise a random one discarded at the end of the build. Passing "
                         "it here puts it in your shell history; the environment variable "
                         "is the better route if you need a known password.")
    ap.add_argument("--no-lock", action="store_true",
                    help="write the PDF unencrypted, with no owner password: nothing stops it being edited")
    ap.add_argument("--screens", default="after", metavar="WHICH",
                    help="which screens to embed: 'after' (default — the screen each step "
                         "that ran left behind), 'main' (image validations and "
                         "every failed step), 'all', 'none', or a list of UI step numbers "
                         "such as 2,4,6. Screens that are not embedded are still accounted for: "
                         "counted in Deviations (protocol) or listed in the screen index "
                         "(--format full), and the selection used is printed in the record.")
    ap.add_argument("--format", default="protocol", choices=("protocol", "full"),
                    help="'protocol' (default): the compact record -- header, one tally row, "
                         "the step table and compact back matter, six to seven pages for a "
                         "20-step flow. 'full': the complete record with Conclusion, "
                         "Coverage, Findings and Approvals.")
    ap.add_argument("--diff-layout", default="stack", choices=("crop", "shrink", "stack"),
                    help="how the protocol format draws a comparison that carries a "
                         "baseline: 'crop' -- baseline beside checkpoint, each "
                         "pair cut to the regions Applitools described, at half size or "
                         "more, the rest counted in words; 'shrink' -- every area of "
                         "differing regions whole, side by side, scaled to fit; 'stack' (default) -- "
                         "the described regions cut as in crop, baseline above checkpoint at full width.")
    return ap


def main():
    args = build_parser().parse_args()

    with open(args.input, "rb") as fh:
        raw = fh.read()
    bundle = json.loads(raw.decode("utf-8"))
    bundle["_source_digest"] = hashlib.sha256(raw).hexdigest()

    model = collect(bundle)
    if args.format == "protocol":
        import protocol_report
        mark = protocol_report.mark_protocol_screens
    else:
        mark = mark_screens
    try:
        model["screen_selection"] = mark(model["methods"], parse_screens(args.screens))
    except ScreenSelectionError as exc:
        sys.exit(str(exc))
    owner_password = owner_source = None
    if not args.no_lock:
        owner_password, owner_source = resolve_owner_password(args.owner_password)
    if args.format == "protocol":
        render = lambda path: protocol_report.make_protocol_pdf(  # noqa: E731
            model, bundle, path, locked=not args.no_lock, diff_layout=args.diff_layout)
    else:
        render = lambda path: make_pdf(  # noqa: E731
            model, bundle, path, banner=(bundle.get("report") or {}).get("banner"))
    _, digest = publish(render, args.output, owner_password)

    t = model["tally"]
    print(f"wrote {args.output}  [mode: {model['mode']}, format: {args.format}]")
    print("  " + ", ".join(f"{t[k]} {k.lower()}" for k in ORDER if t[k]))
    if args.no_lock:
        print("  locked: no")
    elif owner_source == "random":
        print("  locked: yes (AES-256, modification denied) — owner password was random "
              "for this build and has been discarded; rebuild from the bundle to reissue")
    else:
        print(f"  locked: yes (AES-256, modification denied) — owner password from "
              f"{owner_source}")
    print(f"  sha256: {digest}")
    if t[UNRESOLVED] or t[NOT_REPORTED]:
        print(f"  NOTE: {t[UNRESOLVED]} unresolved, {t[NOT_REPORTED]} not reported — "
              "record not issuable for a release until dispositioned.", file=sys.stderr)


if __name__ == "__main__":
    main()
