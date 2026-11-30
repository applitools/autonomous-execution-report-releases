"""The HTML results page — the surface a non-technical reader sees.

Two surfaces, one data model. The PDF is the sealed record: locked, hashed, page-numbered,
written for an auditor. This page is the triage surface: it is what someone who has never
opened Applitools reads on the morning their run finishes, to answer one question — is
there anything here I have to act on?

**This module renders and never computes.** Every count, word, verdict and basis label on
the page is taken from `execution_report.collect`, `compare_model.build`,
`record_verdict.record_verdict`, `compare_report.compare_verdict` and
`record_visits.coverage_matrix`. Nothing is recalculated here, because two surfaces that
compute the same number by two routes eventually disagree about it, and they will disagree
in front of a customer.

Three properties are load-bearing and are pinned by `tests/test_html_report.py`:

1. **Self-contained.** Every image is a `data:` URI and there is no external script or
   stylesheet. The page is opened from a `file://` path on someone else's laptop, often
   with no network and never with an Applitools session.
2. **It states what was compared to what.** The execution PDF never says that a two-arm
   migration run is one page on two hosts, so its "2 pages" and "1 page compared" read as
   an arithmetic error. Here the relationship is prose, above everything else.
3. **It defines every word it shows in a badge.** The page travels alone.

It is deliberately NOT a mirror of the PDF. It carries no approvals block, no signature
page and no tamper-evidence claim, because it makes none: it is not locked and not hashed,
and it says so. A record that inherits furniture making claims that are false for it is
the `a-second-document-must-own-its-own-furniture` defect.
"""

import argparse
import base64
import datetime
import hashlib
import html
import json
import mimetypes
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import compare_export as ce
import compare_model as cm
import compare_report as cr
import execution_report as er
import figure_crop as fc
from compare_report import FIGURE_MAX_ASPECT, compare_verdict, figure_source, register_rows
from record_verdict import COMPARISONS_SOURCE, screens_basis, record_verdict
from record_visits import coverage_matrix


# Every word this page can show in a badge, with the sentence a reader who has never used
# Applitools needs. A badge whose word is not a key here is a bug, not a missing entry:
# the page must not show a word it cannot explain. The test enforces the direction that
# matters (used => defined); an unused entry here is harmless.
DEFINITIONS = {
    "Passed": "Every screen this run compared matched the baseline Applitools had "
              "stored for it.",
    # What the data holds, never a reviewer's act no field names.
    "Failed": "At least one step failed, or Applitools reports at least one comparison "
              "Failed. No field in the run names a reviewer or says why.",
    "Unresolved": "Applitools found a difference and is waiting for a person to say "
                  "whether it is acceptable. It is not a pass and not a failure — it is "
                  "the state that needs your decision.",
    "Baseline established": "Nothing was compared. This run saved its screens as the "
                            "reference for future runs, so there was no earlier version "
                            "to check them against. A first run of a new page is always "
                            "this.",
    "Incomplete": "The run did not produce enough information for this page to reach a "
                  "reading. Treat it as unfinished, not as a pass.",
    # No field records anyone approving a baseline (saved_by is None on every
    # diff capture of one run), and a run can save its own new baselines unapproved.
    "New": "This screen had no stored baseline to compare against, so it was saved as "
           "the new reference.",
    "Not run": "No comparison happened here, because the step was skipped or stopped "
               "before it captured anything.",
    "Not reported": "This page cannot state an outcome for this cell. The run's data "
                    "holds no comparison for it, and the totals of the test it belongs "
                    "to do not settle it. It is left blank rather than guessed.",
    "Reported": "Applitools itself stated this outcome. The strongest basis on this page.",
    "Derived": "Applitools did not state this cell directly, but the totals for the test "
               "it belongs to, read with the step's own status and the test's other "
               "cells, leave exactly one possible answer, so the page states it and "
               "labels it as worked out rather than reported.",
    "Attributed": "The outcome was named by the run's issue list rather than by the step "
                  "itself.",
    "Observed": "A named person read this outcome from the Applitools interface.",
    # The word is checked against the render layer before being added: `_slug("Note")` is
    # `note`, so the badge class is `b-note`, which collides with neither the `.note`
    # paragraph class nor any `b-` colour rule (`b-notreported`, `b-notrun`). CLAUDE.md:
    # "a new word in a record is a collision check first".
    "Note": "Text a person typed against a rectangle on a screen in the Applitools "
            "interface, after the run. Applitools does not record who typed it or when. "
            "A note is one person's opinion; nothing on this page checks it.",
    # The What-changed cards print `detection_basis`'s values
    # and the raw defect class, both new reader-visible vocabulary this page did not
    # define. Checked against the render layer before adding: `_slug` on each of these
    # eight words/phrases (`eyes`, `availability`, `missingpage`, `formattingstyle`,
    # `structure`, `content`, `unclassified`, `other`) collides with none of the `b-`
    # colour rules above (`b-unresolved`, `b-differsawaitingverdict`, `b-failed`,
    # `b-passed`, `b-matched`, `b-notreported`, `b-notrun`, `b-incomplete`,
    # `b-notcomparedbaselineestablished`, `b-baselineestablished`, `b-differsrejected`)
    # and none is already a key above. Wording for "Eyes" and the seven defect classes is
    # reused verbatim from `compare_report.py`'s own TERMS entries (the sibling document
    # already defines exactly these words), adapted only where that text says "record"
    # and this page's own vocabulary says "page".
    "Eyes": "Applitools Eyes, the visual comparison engine Autonomous runs underneath. A "
            "run's captures are compared by Eyes against a stored baseline, and the "
            "differing rectangles this page calls regions are Eyes' own output. Where "
            "this page says a difference was detected from “Eyes diff regions”, "
            "that is what reported it.",
    "Availability": "Defect class: the page was not served. The finding is the absence "
                    "of the page, not its appearance.",
    "Missing page": "Defect class: the page was expected by the pair list and no capture "
                    "of it exists.",
    "Unclassified": "Defect class: Applitools returned differing rectangles and no "
                    "description of what differs in them. This is a limit of what the "
                    "run can attribute, not a page-specific defect.",
    "Structure": "Defect class: layout or element structure differs.",
    "Formatting & style": "Defect class: typography or colour differs — font "
                          "family, size or colour.",
    "Content": "Defect class: text content differs.",
    # The "What was checked" cell words record_verdict.session_word
    # prints, defined by the Eyes session status they come from. "Rejected" is this
    # page's word for status Failed; no field in the run names a reviewer.
    "Differs": "In \u201cWhat was checked, page by page\u201d: Applitools reports "
               "differences for this checkpoint in this environment and records no verdict "
               "on them (Eyes session status Unresolved, or a status this page does not "
               "map to another word).",
    "Rejected": "In \u201cWhat was checked, page by page\u201d: Applitools reports the Eyes "
                "session for this checkpoint in this environment Failed. No field in the "
                "run names a reviewer or says why; the word is this page's label for that "
                "status.",
    "Other": "Defect class: a described difference outside the classes above — an "
            "image source, a link target or a similar attribute.",
}

#: Every comparison state this page can print is defined with the
#: comparison record's OWN text, from `compare_report.definition` -- one source, so the
#: two surfaces cannot drift, and a definition the PDF withdraws leaves this page with it.
#: `Not run` and `Incomplete` are not in this list: this page also prints them for the
#: execution record's coverage matrix and verdict, whose meaning is its own. Where the
#: comparison sense is printed as well, `_Terms.comparison_badge` defines it a second
#: time, qualified, rather than letting one word carry the wrong definition.
NON_COMPARISON_MEANINGS = ("Not run", "Incomplete")
for _state in (cm.MATCHED, cm.DIFFERS_UNRESOLVED, cm.DIFFERS_REJECTED,
               cm.BASELINE_ESTABLISHED, cm.NOT_PAIRED, cm.NO_CAPTURE, cm.REDIRECTED,
               cr.NOT_RETRIEVED, "step observation without a capture", "capture",
               cr.EYES_SESSION_STATUSES):
    DEFINITIONS[_state] = cr.definition(_state)
del _state

# The one-line answer to "what do I do now?", per record verdict. A reader who reads only
# the top of this page should still act correctly.
ACTIONS = {
    "Passed": "No action. Nothing this run compared had changed.",
    "Failed": "Act. At least one step failed or Applitools reports a comparison Failed "
              "— see What Applitools flagged.",
    "Unresolved": "Your decision is needed. Applitools found differences and is holding "
                  "them for a human ruling. Nothing below is a defect until someone says "
                  "it is — and nothing is approved until someone says that either.",
    "Baseline established": "No action, and no assurance either. This run had nothing to "
                            "compare against, so it proves only that the pages loaded and "
                            "were captured. Run it again to get a comparison.",
    "Incomplete": "Investigate before relying on this. The run did not report enough to "
                  "reach a conclusion.",
}

CSS = """
:root{color-scheme:light dark;
 --bg:#fbfaf8;--panel:#fff;--ink:#16181d;--muted:#5b6070;--rule:#e3e1dc;
 --accent:#1f5f5b;--warn:#8a5a00;--warn-bg:#fdf5e4;--bad:#8c2f2a;--good:#1f6b3a;
 --shadow:0 1px 2px rgba(20,20,30,.05),0 6px 20px rgba(20,20,30,.05);}
@media (prefers-color-scheme:dark){:root{
 --bg:#14161a;--panel:#1b1e24;--ink:#eceef2;--muted:#a2a9b8;--rule:#2b3038;
 --accent:#6fd3c6;--warn:#f0c674;--warn-bg:#2a2317;--bad:#f09b95;--good:#8ddaa4;
 --shadow:0 1px 2px rgba(0,0,0,.3),0 6px 20px rgba(0,0,0,.25);}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
 font:16px/1.6 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Inter,Roboto,Helvetica,Arial,sans-serif;
 -webkit-text-size-adjust:100%}
.wrap{max-width:informed;max-width:70rem;margin:0 auto;padding:2.5rem 1.25rem 5rem}
header.top{border-bottom:1px solid var(--rule);padding-bottom:1.25rem;margin-bottom:2rem}
.eyebrow{font-size:.75rem;letter-spacing:.09em;text-transform:uppercase;color:var(--muted);
 font-weight:600;margin:0 0 .4rem}
h1{font-size:clamp(1.5rem,1.1rem + 1.6vw,2.1rem);line-height:1.2;margin:0 0 .5rem;
 letter-spacing:-.01em}
h2{font-size:1.2rem;margin:0 0 .35rem;letter-spacing:-.005em}
h3{font-size:1rem;margin:0 0 .3rem}
p{margin:0 0 .85rem}
.sub{color:var(--muted);font-size:.9rem;margin:0}
section{margin:0 0 2.25rem}
.lede{font-size:1.02rem}
.verdict{display:flex;flex-wrap:wrap;gap:1rem;align-items:flex-start;
 background:var(--panel);border:1px solid var(--rule);border-radius:14px;
 padding:1.25rem 1.35rem;box-shadow:var(--shadow);margin:0 0 1rem}
.verdict .word{font-size:1.5rem;font-weight:680;letter-spacing:-.01em;margin:0 0 .2rem}
.verdict .grow{flex:1 1 20rem;min-width:min(100%,18rem)}
.vs{border-left:1px solid var(--rule);padding-left:1rem;min-width:11rem}
@media(max-width:34rem){.vs{border-left:0;padding-left:0;border-top:1px solid var(--rule);
 padding-top:.75rem;width:100%}}
.k{font-size:.72rem;letter-spacing:.07em;text-transform:uppercase;color:var(--muted);
 font-weight:600;display:block;margin-bottom:.15rem}
.badge{display:inline-block;padding:.12em .55em;border-radius:999px;font-size:.82rem;
 font-weight:600;border:1px solid var(--rule);background:var(--panel);white-space:nowrap}
.b-unresolved,.b-differsawaitingverdict{color:var(--warn);background:var(--warn-bg);
 border-color:color-mix(in srgb,var(--warn) 35%,transparent)}
.b-failed{color:var(--bad);border-color:color-mix(in srgb,var(--bad) 35%,transparent)}
.b-passed,.b-matched{color:var(--good);border-color:color-mix(in srgb,var(--good) 35%,transparent)}
.b-notreported,.b-notrun,.b-incomplete,.b-notcomparedbaselineestablished,
.b-baselineestablished,.b-notcomparedpairingnotproven,.b-notcomparednocapture{color:var(--muted)}
.golinks{display:block;font-size:.85em}
.golinks a{white-space:nowrap}
/* The comparison states, coloured by `status_style`'s rule and not re-decided
   here: a difference awaiting a human is amber because it is neither a pass nor a
   failure, and a difference a person ruled against is red. Without these the two
   read identically, which defeats the page matrix -- its whole job is showing the
   SHAPE of the run at a glance. */
.b-differsawaitingverdict{color:var(--warn);border-color:color-mix(in srgb,var(--warn) 35%,transparent)}
.b-differsrejected{color:var(--bad);border-color:color-mix(in srgb,var(--bad) 35%,transparent)}
.action{background:var(--warn-bg);border:1px solid color-mix(in srgb,var(--warn) 30%,transparent);
 border-radius:12px;padding:.9rem 1.1rem;margin:0 0 1rem}
.action strong{color:var(--warn)}
.card{background:var(--panel);border:1px solid var(--rule);border-radius:14px;
 padding:1.1rem 1.25rem;box-shadow:var(--shadow);margin:0 0 1rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(11rem,1fr));gap:.9rem}
.stat{background:var(--panel);border:1px solid var(--rule);border-radius:12px;padding:.8rem .9rem}
.stat b{display:block;font-size:1.6rem;line-height:1.1;font-weight:680;letter-spacing:-.02em}
.stat span{font-size:.82rem;color:var(--muted)}
.tw{overflow-x:auto;-webkit-overflow-scrolling:touch}
table{border-collapse:collapse;width:100%;font-size:.9rem;background:var(--panel)}
th,td{text-align:left;padding:.5rem .65rem;border-bottom:1px solid var(--rule);
 vertical-align:top}
th{font-size:.74rem;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);
 font-weight:650;white-space:nowrap}
/* The coverage table carries one full URL per row against environment headers as long as
   "Safari 26.0, iPad Pro (11-inch) (4th generation), 844x1194". With nowrap headers those
   two columns claim the width, and under auto layout the only shrinkable column left is
   the URL -- which `word-break:break-all` makes infinitely shrinkable. It collapsed to
   about fifteen characters and broke every address across nine lines. Letting the headers
   wrap and giving the address column a floor fixes the auction, not the symptom. */
.cover th{white-space:normal}
.cover td:first-child,.cover th:first-child{min-width:17rem;width:38%}
.cover td:first-child{word-break:normal;overflow-wrap:anywhere}
/* Same auction as `.cover` above, three columns of addresses instead of one:
   nowrap headers claim the width and `.mono{word-break:break-all}` makes
   every remaining column infinitely shrinkable. Let the headers wrap and
   give the page column a floor. */
#addresses th{white-space:normal}
#addresses td:first-child,#addresses th:first-child{min-width:13rem}
#addresses td:first-child{word-break:normal;overflow-wrap:anywhere}
#addresses th .note{display:block;font-weight:400;font-size:.8em}
tbody tr:last-child td{border-bottom:0}
/* The notes table carries one full URL and one free-text sentence per row. Same width
   auction as `.cover` and `#addresses`: let the headers wrap, floor the two columns that
   carry prose, and keep the flag column narrow so it cannot claim width from them. */
#notes th{white-space:normal}
#notes td:first-child,#notes th:first-child{min-width:13rem}
#notes td:first-child{word-break:normal;overflow-wrap:anywhere}
#notes td.caption,#notes th.term{min-width:14rem}
/* Floors on EVERY column, not just the prose ones. Without them the rectangle column --
   the shortest string in the row -- lost the auction to two long headers and came out
   six lines tall: "529 x 414 px, 786 across and 176 down" stacked one word per line.
   With floors the table overflows and `.tw` scrolls it, which is what `.cover` already
   does and is the only outcome that keeps every cell readable. */
#notes td:nth-child(4),#notes th:nth-child(4){min-width:8.5rem}
#notes td:nth-child(5),#notes th:nth-child(5){min-width:6rem}
#notes td:nth-child(6),#notes th:nth-child(6){min-width:8rem}
#notes td:nth-child(2){white-space:nowrap}
/* A column header that IS a defined term carries the badge itself, so the glossary
   collects it; the uppercasing every other header gets would shout it. */
#notes th.term{text-transform:none;letter-spacing:0}
#notes td .who{display:block;font-size:.8em;color:var(--muted);text-transform:none}
code,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:.85em;
 word-break:break-all}
figure{margin:0 0 .5rem}
.shot{max-height:34rem;overflow:auto;border:1px solid var(--rule);border-radius:10px;
 background:#fff;-webkit-overflow-scrolling:touch}
figure img{display:block;width:auto;max-width:100%;height:auto;cursor:zoom-in}
figcaption{font-size:.84rem;color:var(--muted);margin-top:.45rem}
figcaption .prov{display:block;margin-top:.35rem;font-size:.75rem;color:var(--muted)}
.card .warn{color:#a41414}
figure.finding{margin:.9rem 0}
figure.finding .shot img{max-width:100%;height:auto;border:1px solid var(--rule)}
dl{margin:0}
dt{font-weight:650;margin-top:.8rem}
dd{margin:.15rem 0 0;color:var(--muted)}
.note{font-size:.86rem;color:var(--muted)}
ul.plain{margin:.2rem 0 .85rem;padding-left:1.1rem}
ul.plain li{margin-bottom:.3rem}
.zoom{position:fixed;inset:0;background:rgba(0,0,0,.85);display:none;align-items:center;
 justify-content:center;padding:1.5rem;z-index:50;cursor:zoom-out}
.zoom img{max-width:100%;max-height:100%;border-radius:8px}
.zoom.on{display:flex}
footer{border-top:1px solid var(--rule);padding-top:1.1rem;margin-top:2.5rem;
 font-size:.84rem;color:var(--muted)}
"""

ZOOM_JS = """
document.addEventListener('click',function(e){
  var z=document.getElementById('zoom');
  if(e.target.matches('figure img')){z.firstElementChild.src=e.target.src;z.classList.add('on');}
  else if(e.target===z||e.target.parentNode===z){z.classList.remove('on');}
});
document.addEventListener('keydown',function(e){
  if(e.key==='Escape'){document.getElementById('zoom').classList.remove('on');}
});
"""


# The plain-English name for each defect category Applitools returns, and the sentence
# that tells a non-technical reader what kind of thing changed. Choosing the words is the
# renderer's job; every VALUE and COUNT beside them still comes from the model.
#
# Covers the ten (class, category) pairs present across all four real bundles. An
# unlisted category falls back to its own name — the page must never silently rename
# something it has not been taught, and a category this map has not met is not an error.
CATEGORY_WORDS = {
    "ContentTextShort": ("Text flagged as different",
                         "Applitools reports the visible text here as different. Text that only "
                         "moved or reflowed is reported this way too, so the words themselves "
                         "may be the same."),
    "FontFamily": ("Typeface flagged as different",
                   "Applitools reports that some text is drawn in a different font."),
    "FontSize": ("Text size flagged as different",
                 "Applitools reports that some text is drawn at a different size."),
    "FontColor": ("Text colour flagged as different",
                  "Applitools reports that some text is a different colour."),
    "LayoutBackgroundColor": ("Background colour flagged as different",
                              "Applitools reports that the colour behind part of the page "
                              "is different."),
    "LayoutBorderStyle": ("Border flagged as different",
                          "Applitools reports that a border or divider line is drawn "
                          "differently."),
    "ContentGraphic": ("Image flagged as different",
                       "Applitools reports that a picture, icon or logo is not the "
                       "same one."),
    "HeadingRole": ("Heading structure flagged as different",
                    "Applitools reports that a piece of text has a different role as a heading. This can matter for "
                    "screen readers and for search engines."),
    "Availability": ("The page could not be loaded",
                     "The address did not return a working page, so there was nothing "
                     "to compare."),
    # Applitools returns a description or nothing, never a cause.
    "Unclassified": ("Differences Applitools did not describe",
                     "Applitools saw that these areas differ but returned no "
                     "description of what changed. This is a limit of what this run can "
                     "explain, not a separate fault in the page."),
}

#: The two sides of a comparison, one word each, defined.
SIDE_WORDS = (
    ("baseline", "The image Applitools had stored for a page and compared this run's "
                 "capture against. No field in the run says who approved it, or when it "
                 "was captured."),
    ("checkpoint", "This run's capture of a page, which Applitools compared against the "
                   "baseline. A checkpoint step is the step that takes it."),
)

# Categories whose before/after values are colours, and are worth showing as swatches.
COLOUR_CATEGORIES = {"FontColor", "LayoutBackgroundColor"}


def esc(v):
    return html.escape("" if v is None else str(v), quote=True)


def plural(n, word, many=None):
    """Inflect at render time. The count is always known here, so `page(s)` is a choice
    not to bother — and it reads as machine output in a customer-facing document."""
    return f"{n} {word if n == 1 else (many or word + 's')}"


def _swatch(value):
    """A colour chip beside a hex value. Never colour alone: the value is always printed
    next to it, so the meaning survives greyscale and colour-blindness."""
    v = str(value or "").strip()
    if not (v.startswith("#") and len(v) in (4, 7) and
            all(c in "0123456789abcdefABCDEF" for c in v[1:])):
        return ""
    return (f'<span style="display:inline-block;width:.85em;height:.85em;'
            f'border-radius:3px;border:1px solid var(--rule);background:{esc(v)};'
            f'vertical-align:-.08em;margin-right:.35em"></span>')


def _slug(word):
    return "".join(c for c in str(word).lower() if c.isalnum())


class _Terms:
    """Collects the words actually shown, so the glossary lists those and only those.

    A fixed glossary drifts in both directions: it defines words the page stopped using,
    and misses words a new branch started using. Collecting at render time makes the
    glossary a function of the page rather than a parallel list to maintain.
    """

    def __init__(self):
        self.used = []
        #: (word, kind) -> meaning, for a word printed in the comparison record's sense
        #: that this page's own dictionary does not define with that record's text: a
        #: `Not retrieved — …` form (defined under its rung), or a word whose entry here
        #: means something else (kind names the sense, and the glossary says it).
        self.qualified = {}

    def comparison_badge(self, word, kind="comparison state"):
        """A word from the comparison record -- a comparison state, its verdict, or the
        Applitools run status it prints -- defined with that record's own text."""
        if word is None or str(word).strip() == "":
            return ""
        word = str(word).strip()
        meaning = cr.definition(cr.defined_term(word))
        if meaning is None:
            return self.badge(word)
        if word in cm.COMPARED and cr.EYES_SESSION_STATUSES not in self.used:
            # A differing state's definition quotes Applitools'
            # per-comparison status (Unresolved, Failed, Passed); define those words here.
            self.used.append(cr.EYES_SESSION_STATUSES)
        if DEFINITIONS.get(word) == meaning:
            if word not in self.used:
                self.used.append(word)
        else:
            self.qualified.setdefault(
                (word, kind if word in DEFINITIONS else None), meaning)
        return f'<span class="badge b-{_slug(word)}">{esc(word)}</span>'

    def define(self, word, meaning, kind):
        """Define a word printed in prose, not as a badge. Qualified by `kind`
        where this page already defines the word in another sense."""
        if meaning:
            self.qualified.setdefault((word, kind if word in DEFINITIONS else None), meaning)

    def mention(self, word):
        """A defined word printed in prose rather than as a badge: define it, once."""
        if word in DEFINITIONS and word not in self.used:
            self.used.append(word)

    def badge(self, word):
        if word is None or str(word).strip() == "":
            return ""
        word = str(word).strip()
        if word not in DEFINITIONS:
            # Never invent a definition and never show an undefined word: show the plain
            # text without badge markup, so the page stays honest and the glossary
            # contract holds.
            return esc(word)
        if word not in self.used:
            self.used.append(word)
        return f'<span class="badge b-{_slug(word)}">{esc(word)}</span>'

    def glossary(self):
        if not self.used and not self.qualified:
            return ""
        entries = [(w, "", DEFINITIONS[w]) for w in self.used]
        entries += [(w, kind or "", m) for (w, kind), m in self.qualified.items()]
        # A word printed in two senses is defined twice; the second says which sense.
        rows = "".join(
            f"<dt>{esc(w)}</dt><dd>"
            + (f'<em class="sense">As the {esc(kind)}:</em> ' if kind else "")
            + f"{esc(m)}</dd>"
            for w, kind, m in sorted(entries))
        return ('<section id="definitions"><h2>What these words mean</h2>'
                '<p class="note">Every status word used on this page, defined here. '
                'This page is written to be readable without an Applitools account.</p>'
                f'<div class="card"><dl>{rows}</dl></div></section>')


# The widest a screen is displayed at. Every screen is inlined, so the run's total pixel
# count becomes the page's weight: the 6-template migration run at full resolution is a
# 24MB page, which opens slowly and scrolls badly in front of a customer. Reducing to this
# width and re-encoding takes the same run under the budget with no visible loss at the
# size the page actually draws them.
# Budget by TOTAL PIXELS, not width. These are full-page captures: 834-1440 wide but up
# to 9500 tall, 2-8 megapixels each. A width cap barely fires on them and leaves a 19MB
# page. The browser already draws them scaled to the content column, so the pixels above
# this budget are never seen — they only cost load time.
# Cap WIDTH, not total pixels. These are full-page captures — 834-1440 wide and up to
# 9500 tall — and a total-pixel budget pays for their height by destroying their width:
# it reduced one 360-wide capture to 180px, which the page then upscaled 5.5x into an
# unreadable 36,000px-tall smear. Width is the dimension a reader reads; height is just
# how much page there was. Height gets its own generous ceiling so a pathological capture
# cannot produce a 30MB file.
MAX_SHOT_WIDTH = 1000
# Only a backstop against a pathological capture, deliberately far above any real one.
# Set anywhere near a realistic page height it becomes the binding constraint and eats
# the width again: a 360x13300 mobile capture came out 189px wide under a 7000 cap.
MAX_SHOT_HEIGHT = 20000
JPEG_QUALITY = 72

#: Feed only `display_size`/`scale` (m1, review — decided nothing on
#: this page's render path applies them, see `_card_figure_html`'s docstring): the file
#: itself is written at the SOURCE's own size in `_card_figure`, so these do NOT cap how
#: large a crop may be DRAWN or how large the written file is. What they exist for is
#: still the pathological tall-narrow crop of a mobile capture — it shapes `display_size`
#: even though nothing downstream reads it today. The PDF's MIN_FIGURE_W /
#: MAX_FIGURE_H_TALL are NOT inherited — they are page packing constants measured on the
#: raster, and a browser has a scrollbar.
CARD_CROP_MAX_W = 900
CARD_CROP_MAX_H = 1200


def _data_uri(path, max_width=MAX_SHOT_WIDTH, max_height=MAX_SHOT_HEIGHT):
    """Inline an image, reduced if it is wider than the page ever draws it.

    Returns `(uri, scale_percent)` where `scale_percent` is None when the image is shown
    at captured size. A caller that gets a percentage MUST disclose it: the digest beside
    the figure proves the original file, and a reduced copy shown without a word makes
    that digest refer to something the reader is not looking at (honesty rule 3).

    A missing or unreadable screen returns `(None, None)` — one bad file must not cost
    the whole page.
    """
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        return None, None
    mime = mimetypes.guess_type(path)[0] or "image/png"
    try:
        from PIL import Image
        import io
        im = Image.open(io.BytesIO(raw))
        factor = min(1.0, max_width / im.width)
        if im.height * factor > max_height:
            factor = min(factor, max_height / im.height)
        if factor < 1.0:
            pct = round(factor * 100)
            im = im.convert("RGB")
            im = im.resize((max(1, round(im.width * factor)),
                            max(1, round(im.height * factor))), Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
            return ("data:image/jpeg;base64," +
                    base64.b64encode(buf.getvalue()).decode("ascii"), pct)
    except Exception:
        # Pillow absent, or an image it cannot read: fall back to the bytes on disk. The
        # page is heavier and still correct, which is the right way round.
        pass
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii"), None


def _diff_shots(model):
    """Every comparison screen the run produced, with the environment it came from."""
    out = []
    for meth in model.get("methods") or []:
        for row in meth.get("rows") or []:
            for sh in row.get("shots") or []:
                if sh.get("capture") == "diff" and sh.get("file"):
                    # A shot carries no step identity of its own -- `test_id`/`ui_step`
                    # are on the raw bundle screenshot and do not survive `collect`.
                    # The owning row's link does, and it is the only thing here that
                    # names WHICH step this image belongs to. Copied, not mutated, so a
                    # second caller never sees a key the model did not produce.
                    sh = dict(sh)
                    sh["step_link"] = row.get("link") or ""
                    # The URL the step visited -- the checkpoint's side.
                    sh["checkpoint_page"] = row.get("text") or ""
                    out.append(sh)
    return out


def _hosts(comparisons):
    """The baseline host and the checkpoint host, as the run recorded them."""
    def host(url):
        if not url:
            return None
        rest = str(url).split("//", 1)[-1]
        return rest.split("/", 1)[0] or None
    base = [host(c.url_baseline) for c in comparisons]
    curr = [host(c.url_current) for c in comparisons]
    base = sorted({h for h in base if h})
    curr = sorted({h for h in curr if h})
    return base, curr


def _addresses(comparisons):
    """The two addresses of every page compared, one row per page.

    This printed `comparisons[0]` and nothing else: a single Baseline row and a single New
    version row standing in for all twelve comparisons of a six-template run. Five pages
    were represented by a sixth page\'s addresses, with nothing saying so.

    One row per page rather than per comparison is safe only because the addresses do not
    vary across the breakpoints that share a page -- each of the six has exactly one
    distinct `(url_baseline, url_current, http_status_current)` tuple.
    `test_collapsing_twelve_comparisons_to_six_rows_hides_no_variation` pins that, so a
    future run that breaks it fails rather than quietly concealing the difference.

    Both arms get their own status column, and the "stored reference" qualifier on the
    baseline header is CONDITIONAL. The first draft printed it as a constant, which is
    true of one run -- `http_status_baseline` is None on 12/12 there and no baseline
    date, id or branch exists anywhere in its payload -- and false of one run, which
    fetched both arms live and answers 200/200. `_what_ran`\'s prose already distinguishes
    those two runs, and a table header contradicting the paragraph above it is worse than
    either sentence alone. The mixed case (some baselines fetched, some not) is reachable
    in production and gets neither blanket claim: the rows simply carry what each page has.
    """
    if not comparisons:
        return ""
    by_page = {}
    for c in comparisons:
        # First comparison wins; the tuple is invariant per page, so this picks a
        # representative rather than resolving a conflict.
        by_page.setdefault(c.page_path, c)

    def status(v):
        return esc(v) if v is not None else "&mdash;"

    rows = "".join(
        "<tr><td class='mono'>{p}</td><td class='mono'>{b}</td><td>{bs}</td>"
        "<td class='mono'>{n}</td><td>{ns}</td></tr>".format(
            p=esc(page_path) if page_path else "&mdash;",
            b=_link(c.url_baseline), bs=status(c.http_status_baseline),
            n=_link(c.url_current), ns=status(c.http_status_current))
        for page_path, c in sorted(by_page.items(), key=lambda kv: str(kv[0])))

    # Only when NOT ONE comparison fetched the baseline arm. A run that fetched some is
    # told by its rows, not by a header that would be false for half of them.
    none_fetched = all(c.http_status_baseline is None for c in comparisons)
    qualifier = ("<span class='note'>(stored reference, not fetched this run)</span>"
                 if none_fetched else "")
    return ("<div class='tw'><table id=\"addresses\"><thead><tr><th>Page</th>"
            # The status is this run's own load of the baseline address, not a
            # property of the stored baseline image Applitools compared against.
            "<th>Baseline address " + qualifier + "</th><th>HTTP status when this run "
            "loaded the baseline address</th>"
            # One word per side, defined in the glossary.
            "<th>Checkpoint address</th><th>Checkpoint HTTP status</th>"
            "</tr></thead><tbody>" + rows + "</tbody></table></div>")


def _link(url):
    """An address as a clickable link, or an em dash when the run recorded none.

    `rel="noreferrer"` because the record travels to people outside the team that ran it,
    and a customer opening a link from a sealed record should not hand the destination a
    referrer naming where they opened it from.
    """
    if not url:
        return "&mdash;"
    return ('<a href="{u}" target="_blank" rel="noopener noreferrer">{u}</a>'
            .format(u=esc(url)))


#: Plain words for why a capture is not the one a comparison reports.
_OTHER_CAPTURE_WORDS = {
    cm.REVERSED: "compared the other way round (the two sites swapped)",
    cm.SELF_COMPARISON: "compared a site against itself",
    cm.INVERTED: "compared production against the migrated site",
}


def _run_count(cmodel, comparisons, n_pages, envs):
    """How many times the run checked these pages, and what became of each capture.

    Read from the comparison model's own accounting (`capture_split`), never from the
    number of comparisons, which is this record's selection and not what the run did."""
    split = cr.capture_split(getattr(cmodel, "capture_accounting", None) or {})
    cap, wo = split["captures"], split["without"]
    checks = cap["total"] + wo["total"]
    e = len(envs) or 1
    # "These page were checked" on a one-page run.
    out = ("{these} {k} times in all, in {e} browser and screen-size "
           "combination{es}; each check is one checkpoint step at one size.").format(
               these=("This page was checked" if n_pages == 1 else
                      f"These {n_pages} pages were checked"), k=checks, e=e,
               es="" if e == 1 else "s")
    out += " This page reports {n} comparison{s}, one per page and size.".format(
        n=len(comparisons), s="" if len(comparisons) == 1 else "s")
    others = []
    if cap["duplicates"]:
        others.append(f"{cap['duplicates']} repeat{'s' if cap['duplicates'] == 1 else ''} "
                      "a reported comparison")
    for reason, n in sorted(cap["not_compared"].items(), key=lambda kv: (-kv[1], kv[0])):
        words = _OTHER_CAPTURE_WORDS.get(reason)
        if words is None:
            words = dict(cr.NOT_COMPARED_REASONS).get(reason) or reason
        others.append(f"{n} {words}")
    if others:
        out += (" Of the other captures, " + _and_list(others) + "; each is listed under "
                "its page in \u201cWhat differs, page by page\u201d.")
    if wo["total"]:
        out += (f" {wo['total']} of the {checks} checks carry no capture in the run's "
                "data.")
    return out


def _what_ran(model, cmodel, terms, basis):
    """The section the execution PDF is missing: what was compared to what, in prose."""
    result = model["result"]
    # One baseline-only run has 18 of them, all
    # in state "Not compared — baseline established". `compared` is the model's own count
    # of comparisons that actually happened, and it is the only safe thing to branch on.
    # Branching on len(comparisons) made this page tell a baseline-only run that it had
    # been checked against a previously approved version.
    compared = basis["compared"]
    comparisons = cmodel.comparisons if compared else []
    base_hosts, curr_hosts = _hosts(comparisons)
    envs = sorted({c.breakpoint for c in comparisons if c.breakpoint})
    n_pages = len(cmodel.pages)
    bits = []
    if comparisons and base_hosts and curr_hosts and base_hosts != curr_hosts:
        # This said "the version on <b> is the baseline ... <c> is the
        # new one" and "each page was checked once", of a run whose 4 tests checked each
        # path 4 times, 3 of its 12 captures with the sites the other way round and 1
        # comparing www.example.com with itself. The roles are now said of the
        # comparisons this page REPORTS, and the run's own count is given beside them.
        # "checked the same pages on two different sites" said this run
        # went to both, and on a run that fetched only one the next sentence said it did
        # not. The opening now branches on what the run visited.
        visited_both = all(c.http_status_baseline is not None for c in comparisons)
        opening = ("This run checked <strong>the same {np}</strong> on two different "
                   "sites. " if visited_both else
                   "This run compared <strong>{np}</strong> across two sites. ")
        bits.append((opening +
            "In the comparison{cs} this page reports, the version on <code>{b}</code> is the "
            # "treats as correct" -- no field names who approved it.
            "<strong>baseline</strong> \u2014 the reference Applitools had stored and "
            "compares against \u2014 and the version on <code>{c}</code> is the "
            "<strong>checkpoint</strong> checked against it.").format(
                np="page" if n_pages == 1 else f"{n_pages} pages",
                cs="" if len(comparisons) == 1 else "s",
                b=esc(", ".join(base_hosts)), c=esc(", ".join(curr_hosts))))
        # `base_hosts != curr_hosts` says the two sides name DIFFERENT HOSTS. It does not
        # say both were visited. A comparison can run against a stored Eyes reference
        # captured in an earlier, unrecorded run; `http_status_baseline` is then None
        # because the baseline side was never fetched. Branching this sentence on the host
        # difference told such a run's reader that Applitools went and looked at both sites
        # today, which is how a months-old baseline gets read as fresh.
        #
        # And where the baseline host WAS loaded, that load is a sibling
        # step's, not the image Eyes compared against -- "Because both sites were visited in
        # one run, Applitools compared them directly" read a stored baseline as today's.
        unfetched = [c for c in comparisons if c.http_status_baseline is None]
        if not unfetched:
            codes = sorted({str(c.http_status_baseline) for c in comparisons})
            bits.append(
                "This run also loaded <code>{b}</code> in its own steps (HTTP {h}), but "
                "that load is not the image Applitools compared against: each comparison "
                "is against the image Applitools had stored as that test's baseline, and "
                "the run does not report when that image was captured.".format(
                    b=esc(", ".join(base_hosts)), h=esc(", ".join(codes))))
        else:
            bits.append(
                "Only <code>{c}</code> was visited in this run. The baseline was not "
                "fetched again: {which} used a <strong>stored reference</strong> of "
                "<code>{b}</code> captured in an earlier run, so the baseline may be older "
                "than what that site serves today.".format(
                    c=esc(", ".join(curr_hosts)), b=esc(", ".join(base_hosts)),
                    which=("every comparison" if len(unfetched) == len(comparisons)
                           else "{u} of the {n} comparisons".format(
                               u=len(unfetched), n=len(comparisons)))))
        bits.append(_run_count(cmodel, comparisons, n_pages, envs))
    elif comparisons:
        bits.append(
            "This run checked {n} page{s} against {a} stored baseline, in {e} "
            "browser and screen-size combination{es}.".format(
                n=n_pages, s="" if n_pages == 1 else "s",
                a="its", e=len(envs) or 1, es="" if len(envs) == 1 else "s"))
    elif compared is None:
        # The execution record's wording for the same fact (`screens_basis` None).
        bits.append(
            "Applitools does not report whether any screen in this run was compared "
            "against a stored baseline, and the bundle carries no comparison, so this page "
            "cannot say whether anything was checked.")
    elif compared:
        # Compared, but none of the comparisons is one this page reports (run
        # one run: 9 Eyes comparisons, `steps_existing` absent).
        bits.append(
            "This run compared {n} screen{s} against {a} stored baseline{bs}.".format(
                n=compared, s="" if compared == 1 else "s",
                a="its", bs="" if compared == 1 else "s"))
    else:
        bits.append(
            "<strong>Nothing was compared in this run.</strong> Every screen it captured "
            "was saved as a new reference point, because there was no stored baseline "
            "to check it against. A first run of a new page always looks like "
            "this. Run the same test again and the next run will be a real comparison.")
    if envs:
        bits.append("Environments checked: " + ", ".join(f"<code>{esc(e)}</code>"
                                                         for e in envs) + ".")
    body = "".join(f"<p>{b}</p>" for b in bits)
    urls = _addresses(comparisons)
    return (f'<section id="what-ran"><h2>What this run actually did</h2>'
            f'<div class="card">{body}{urls}</div></section>')


def _and_list(items):
    """"a", "a and b", "a, b and c" -- the page is read aloud by people, not parsed."""
    items = list(items)
    if len(items) <= 1:
        return esc(items[0]) if items else ""
    return esc(", ".join(items[:-1])) + " and " + esc(items[-1])


def _rect_key(occurrence):
    """The rectangle an occurrence was evidenced by, as a hashable identity."""
    r = occurrence.example_region
    if not isinstance(r, dict):
        return None
    return (occurrence.comparison_id,
            tuple(sorted((k, v) for k, v in r.items()
                         if k in ("left", "top", "width", "height", "x", "y"))))


def _colocated(cmodel):
    """defect_id -> (the occurrence whose rectangle was chosen, the other findings on it).

    The product owner ruled (2026-09-17) that a card names the other findings its rectangle carries:
    `region_count` is per-defect and one rectangle is evidence for several differences, so
    a reader shown an area needs to know what else is inside it.

    Two things constrain how that ruling is implemented, both measured on one run:

    The co-located set VARIES between occurrences on 19 of the 31 multi-occurrence
    defects, so the claim is only true of one page at one breakpoint. It is returned with
    the occurrence it holds for, and the card prints that scope. Stated as a defect-level
    fact it would be wrong more often than right.

    It reads `cmodel.occurrences`, never `comparison.regions`. The raw regions carry 5670
    descriptions of which 2083 are `ContentTextLong` with BOTH values empty --
    `compare_model._empty_long_text` suppresses every one, which is why none reaches
    `model.defects`. Reading regions here would re-import all 2083 as findings the model
    had already ruled unprintable.

    The occurrence is chosen by `figure_source`, the same ranking the PDF uses to pick
    what a figure crops to, so the sentence and the picture describe the same rectangle --
    CLAUDE.md: caption and figure must be sourced from the same scope.
    """
    by_comparison = {c.comparison_id: c for c in cmodel.comparisons}
    on_rect = {}
    for o in cmodel.occurrences:
        key = _rect_key(o)
        if key:
            on_rect.setdefault(key, []).append(o)

    out = {}
    for row in register_rows(cmodel):
        chosen = figure_source(row, by_comparison)
        key = _rect_key(chosen) if chosen else None
        if not key:
            continue
        others = sorted({x.category for x in on_rect.get(key, ())
                         if x.defect_key != chosen.defect_key})
        if others:
            out[row.defect.defect_id] = (chosen, others)
    return out


ANNOTATIONS_KEY = "vendor_annotations"


def _pin_key(name):
    """Pin numbers are strings ("1", "2"). Sort them as numbers where they are numbers,
    so 10 follows 9 rather than 1."""
    t = str(name or "").strip()
    return (0, int(t), "") if t.isdigit() else (1, 0, t)


def _note_rows(block):
    """The live notes, in the only order the data supports.

    Screen first, pin second (the product owner/vicky). "Screen" is the run's own sequence -- the test
    it belongs to, then the step number within that test -- NOT the address sorted
    alphabetically, which would print the pages in an order the run never had. `ui_step`
    restarts at 1 for every test, so the test must be part of the key or two screens
    collapse onto one position.

    Never by group, by recency or by anything else: a note carries no severity and no
    rank, and any order that looks like one fabricates it.

    `withdrawn` rows are dropped. `annotations_from` already keeps them in their own list,
    and the flag is belt and braces for a row handed over on its own.
    """
    rows = [r for r in (block.get("rows") or []) if not r.get("withdrawn")]
    return sorted(rows, key=lambda r: (str(r.get("test_name") or r.get("test_id") or ""),
                                       r.get("ui_step") or 0,
                                       str(r.get("page") or ""),
                                       _pin_key(r.get("name")),
                                       str(r.get("annotation_id") or "")))


def _note_screens(rows):
    """Distinct screens the notes sit on. A screen is one step of one test showing one
    address; the step number alone restarts per test and would merge two of them."""
    return {(r.get("test_id"), r.get("ui_step"), r.get("page")) for r in rows}


def _status_word(value):
    """The vendor's step outcome as one of this page's own defined words. `None` is Not
    reported, which is a real answer here and is never guessed at."""
    t = str(value or "").replace("_", " ").strip()
    return t.capitalize() if t else "Not reported"



def _screen_anchor(step_exec_id):
    """The id a diff figure carries, and the id a note pointing at it links to.

    Keyed on the STEP-EXECUTIONS id, which is the only identifier both ends can reach and
    the only one that is unique. Keying on the test NAME would collide: one run has two
    tests both called "Migration URLs - 6 templates", which is the case
    docs/API-NOTES.md warns about and `model["methods"][].id` is exactly.

    ONE producer for both ends. The figure id and the note's href are written in two
    functions a few hundred lines apart, and deriving them separately is how an in-page
    link dies silently -- nothing fails, the browser just scrolls nowhere.
    """
    step_exec_id = str(step_exec_id or "").strip()
    return f"screen-{step_exec_id}" if step_exec_id else ""


def _step_id_from_link(link):
    """The step-executions id out of a step's Applitools URL, or "".

    `execution_report` builds that URL from the step id and keeps no other copy of it on
    the row, so reading it back is the only way to tell which step a figure belongs to.
    Verified byte-identical to `_applitools_step_url` on the live run, which is what makes
    the two ends agree.
    """
    m = re.search(r"selectedStepId=([0-9a-fA-F-]+)", str(link or ""))
    return m.group(1) if m else ""


def _step_index(bundle):
    """(test_id, ui_step) -> the step-executions id, which is what `selectedStepId` wants.

    Keyed on the TEST as well as the step number, because step numbers restart in every
    test of a plan run -- `applitools-issues-not-per-test` is the same collision one layer
    down, where indexing by bare step number marked passing tests failed.
    """
    out = {}
    for row in (bundle.get("step_statuses") or []):
        step_id = row.get("step_exec_id")
        if step_id:
            out[(str(row.get("test_id") or ""), str(row.get("ui_step")))] = str(step_id)
    return out


def _test_urls(result):
    """test id -> that test's own results URL, straight from the Get Results payload."""
    return {str(t.get("id")): t.get("testResultsUrl")
            for t in (result.get("tests") or []) if t.get("testResultsUrl")}


def _applitools_step_url(row, test_urls, step_index):
    """The Applitools page for the step this note is about, or "" -- never a near miss.

    `applitools-ui-deep-links`: a per-step link is `<testResultsUrl>&selectedStepId=<id>`,
    and a step whose id was not returned gets NO link rather than an approximate one.
    Falling back to the test's flow page, or to the run, hands the reader a page that is
    not the one the note is about, while the link text promises that it is.
    """
    base = test_urls.get(str(row.get("test_id") or ""))
    step_id = step_index.get((str(row.get("test_id") or ""), str(row.get("ui_step"))))
    if not base or not step_id:
        return ""
    return f"{base}{'&' if '?' in base else '?'}selectedStepId={step_id}"


def _note_screen_href(row, shots, step_index):
    """`#anchor` for this note's diff image on this page, or "" when there is not one.

    Not every annotated step produced a diff figure -- `_screens` renders only shots that
    carry diff regions and whose image could be written. An anchor to a figure that was
    never rendered scrolls nowhere, which reads as a broken page rather than as an absent
    image, so the link is omitted instead.
    """
    step_id = step_index.get((str(row.get("test_id") or ""),
                              str(row.get("ui_step"))))
    if not step_id:
        return ""
    for sh in (shots or []):
        if _step_id_from_link(sh.get("step_link")) == step_id:
            return "#" + _screen_anchor(step_id)
    return ""



def _note_links(row, test_urls, step_index, shots):
    """The note's two ways to the thing it is about. Each omitted when it cannot be made.

    A missing link is a fact about what could be established; a link that goes somewhere
    else is a false statement in a document whose whole claim is that it does not make
    them.
    """
    out = []
    url = _applitools_step_url(row, test_urls, step_index)
    if url:
        out.append(f'<a href="{esc(url)}" target="_blank" rel="noopener">'
                   "Open this step in Applitools</a>")
    href = _note_screen_href(row, shots, step_index)
    if href:
        out.append(f'<a href="{esc(href)}">Diff image below</a>')
    if not out:
        return ""
    # One block per link, no joiner. MEASURED on the raster: with the links in their own
    # narrow column they wrap, and a ` · ` between them was left stranded at the end
    # of the first line, reading as a typo rather than as a separator.
    return "".join(f"<span class='golinks'>{a}</span>" for a in out)


def _define_at_risk_words(model, terms):
    """The at-risk sentence prints step results ("did not record as Pass --
    3 Fail, 9 Unresolved"); define each with the execution record's own text."""
    a = er.at_risk_steps(model)
    if not a["n"] or not hasattr(terms, "define"):
        return
    # The execution record's Pass ends "page 1 says how many of each";
    # this page has no page 1, so the pointer is dropped here, never the definition.
    results = {t: re.sub(r"; page 1 says how many of each\.$", ".", m)
               for t, k, m in er.DEFINITIONS if k.startswith("result")}
    for word in ["Pass"] + [k for k, _ in a["parts"]]:
        terms.define(word, results.get(word), "step result, in \u201cWhat a person "
                                              "flagged\u201d")


def _notes(bundle, model, terms):
    """What a person flagged: the captioned rectangles someone drew in the Applitools
    console, in their own table, ABOVE the findings.

    Placement is the product owner's (2026-09-22): "place it early as it has the most critical
    information", then "Separate table, just above it". It is also what keeps the findings
    lede honest without editing it -- "Each item below is one difference Applitools found
    between the baseline and the new version" is universally quantified over what follows
    it, and a note is not one of those. Above the section, the sentence stays true; inside
    it, the sentence becomes false about its own first rows.

    Three zeroes, keyed on the DICT and never on `len(rows)`, because they are three
    different claims and only the dict can tell them apart:

      key absent          the bundle predates the projection -- UNKNOWN, not none
      rows empty, n>0     the run WAS compared and nobody wrote anything
      resolutions 0       there was nowhere for a note to live at all

    Each renders as ONE SENTENCE, never as an empty table. Nine of ten runs in the corpus
    carry no note, and an empty table at the top of an exception report is a reassuring
    blank box pushing the real findings down the page.

    The vendor's group name is quoted and never translated. `mismatching` is printed only
    in a cell, under a header naming it as Applitools' word: MISMATCH is already this
    product's integrity word for "the embedded file's hash does not equal the recorded
    one", and the customer holds this page and the sealed PDF in one folder.

    `is_disabled` has NO column here. Nothing on disk says what
    Applitools means by it for a note, so this page was printing a flag it could not
    interpret beside a footnote saying so -- two columns of the reader's attention for a
    fact that changes nothing they do. It is still printed in the sealed PDF, which is
    the document that must preserve what the vendor recorded. Disabled notes themselves
    are still PRINTED, not filtered -- three of the four notes in the corpus carry
    `true`, including both on the run the product owner built to demo the feature, so filtering them
    empties the table and prints a silent zero over a screen somebody flagged.

    The rectangle has no column either, for the same reason: `Where on the screen` gave
    the reader four numbers, while the row's own `Diff image below` link gives them the
    picture. The numbers survive in the sealed PDF. What the vacated slot now holds is
    the two links, which were sharing the Screen cell with the page URL and the
    test/step line -- three jobs in the widest cell in the table.

    `last_updated_by` gets no column. It sits on the RESOLUTION and is populated where no
    annotation exists at all, so it evidences who edited the step, not who wrote the
    sentence. Per-note authorship is Not reported and the lead-in says so.
    """
    def wrap(body, count=0):
        return ('<section id="notes" data-note-count="{n}">'
                '<h2>What a person flagged</h2>{b}</section>').format(n=count, b=body)

    block = bundle.get(ANNOTATIONS_KEY)
    # The fetch time, never the generation time. One bundle is re-rendered any number of
    # times after it was read, so dating a person's sentence to the moment a page was
    # built overstates how fresh it is -- by months, silently, in the direction that
    # makes the record read as more current than it is.
    fetched = str(((bundle.get("report") or {}).get("fetched_at") or "")).strip()
    # A bundle carrying no fetch time is an old bundle, and is the SAME unknown state as
    # one carrying no annotations key: this page cannot say when -- or whether -- anyone
    # looked. It is not given an empty timestamp and it never falls back to "now".
    if not isinstance(block, dict) or not fetched:
        return wrap(
            '<p class="note">This record was built from data fetched before notes were '
            'captured, so this page cannot say whether any exist. Re-fetch the run to '
            'see them.</p>')

    rows = _note_rows(block)
    examined = block.get("resolutions_examined") or 0
    _define_at_risk_words(model, terms)
    # D-16: the sealed PDF's one sentence about its own perishability, from the PDF's
    # constant -- ONE producer. Printed in every state that actually read Applitools,
    # the two empty ones included ("nobody has written anything here" is as perishable
    # as a note), and never in the unknown state above, which read nothing. It speaks
    # of notes, so Note is defined even where no notes table prints the badge.
    mutability = esc(er.NOTE_MUTABILITY)
    if hasattr(terms, "mention"):
        terms.mention("Note")
    if not rows:
        if not examined:
            # "nothing to read into its absence" is true only where nothing is at
            # risk; over a run carrying at-risk steps it is the strongest all-clear of
            # the three states.
            return wrap(
                '<p class="note">Applitools recorded no note-holding entry for any screen '
                'in this run, so there is nowhere in this run for a note to live. '
                '{m} {u}</p>'.format(m=esc(er._at_risk_sentence(model)), u=mutability))
        # The sentence is the PDF's, from `er._at_risk_sentence` -- ONE producer, because
        # two code paths for one derived claim is exactly how this record came to print
        # 6 here and 12 there for the same run, with the sealed one understating.
        return wrap(
            '<p class="note">No one has left a note on any screen in this run. Applitools '
            'held a place for notes on {n}; all are empty. This is not a statement that '
            'nothing is wrong — it means nobody has written anything here. {m} {u}</p>'
            .format(n=plural(examined, "screen"), m=esc(er._at_risk_sentence(model)),
                    u=mutability))

    lead = (
        '<p class="lede">Someone drew these rectangles and typed these captions in the '
        'Applitools interface. They are <strong>not comparison results</strong>, they are '
        'not ranked, and this record does not check them. They are not part of the '
        'findings below in <a href="#changes">What Applitools flagged</a>. Applitools files each '
        'under a group name, quoted below; we read <code>mismatching</code> as <em>a '
        'problem someone flagged</em> and <code>remarks</code> as <em>a note someone '
        'left</em> — <strong>that reading is ours, not Applitools&rsquo;.</strong> '
        'Applitools does not record who wrote each note or when. {n} on {s}, read from '
        'Applitools at {f}. {u} {m}</p>'
        .format(n=plural(len(rows), "note"),
                s=plural(len(_note_screens(rows)), "screen"), f=esc(fetched),
                u=mutability, m=esc(er._at_risk_sentence(model, rows))))

    # Everything the two links need, built once outside the loop.
    test_urls = _test_urls(model["result"])
    step_index = _step_index(bundle)
    shots = _diff_shots(model)

    body = []
    for i, r in enumerate(rows, 1):
        # A note's id is its own namespace. It is never a `data-defect` and never moves
        # `data-defect-count`: that attribute is read by tests and by anything parsing
        # this page, and a note is not a difference Applitools found.
        step = r.get("ui_step")
        who = "{t}{s}".format(
            t=esc(r.get("test_name") or "test not named"),
            s=f" &middot; step {esc(step)}" if step is not None else "")
        body.append(
            "<tr data-note=\"N-{i:04d}\" data-annotation-id=\"{a}\">"
            "<td>{p}<span class='who'>{w}</span></td>"
            "<td><code>{g}</code></td>"
            "<td class='caption'>{c}</td>"
            "<td>{go}</td><td>{s}</td></tr>".format(
                i=i, a=esc(r.get("annotation_id")),
                p=_link(r.get("page")), w=who,
                g=esc(r.get("group") or "not stated"),
                c=esc(r.get("caption")),
                # An em dash, never an empty cell: a hole in a five-column table reads
                # as a rendering fault, and this is a fact about what could be
                # established -- the step id or the figure was not there to link to.
                go=_note_links(r, test_urls, step_index, shots) or "&mdash;",
                s=terms.badge(_status_word(r.get("step_status")))))

    table = (
        '<div class="tw"><table id="notes-table"><thead><tr>'
        '<th>Screen</th>'
        '<th>Group <span class="note">(Applitools&rsquo; own word)</span></th>'
        '<th class="term">' + terms.badge("Note") + '</th>'
        '<th>Where to look</th>'
        '<th>This screen&rsquo;s comparison status</th>'
        '</tr></thead><tbody>' + "".join(body) + '</tbody></table></div>')

    # No flag footnote: the paragraph explained the `isDisabled` column, and a footnote
    # about a column the reader cannot see is an orphan.
    foot = ""

    withdrawn = block.get("withdrawn") or []
    if withdrawn:
        foot += ('<p class="note">{n} {v} withdrawn by their author after being written '
                 'and {v2} not shown above, because a retracted sentence is not a '
                 'finding.</p>').format(n=plural(len(withdrawn), "note"),
                                        v="was" if len(withdrawn) == 1 else "were",
                                        v2="is" if len(withdrawn) == 1 else "are")

    return wrap(lead + table + foot, len(rows))


def _card_figure_html(row, occurrence, result, uri, digest_verdict=None):
    """The caption, scoped to exactly what the crop shows, and the provenance under it.

    The caption may name only this occurrence's page and breakpoint. The defect's
    aggregate reach is on the card's own note line; repeating it here would caption one
    rectangle with a claim about many, which is the pairing CLAUDE.md names as a defect.

    The digest is written here from `source_digest` rather than printed from
    `verify_screenshot`'s note, which is worded for the PDF and sends the reader to a
    "Screen index" this page does not have. The page travels alone.

    `display_size`/`scale` are deliberately NOT applied on this path (controller
    addendum, fold-in 5). Unlike the PDF, where `compare_report.py` hands the same
    `display_size` to `Image(path, width=dw, height=dh)` -- a fixed point size reportlab
    actually draws at, which is what makes that document's "shown at N% of the crop"
    true -- this page's `<img>` carries no `width`/`height`, and its CSS
    (`figure.finding .shot img{max-width:100%;height:auto}`) lets the browser draw the
    crop at whatever size its own layout gives it. Printing a claimed display percentage
    here would state a size the page does not enforce, which honesty rule 3 forbids. The
    percentage below instead states how much of the SOURCE image's width the crop
    covers -- a fact fixed at crop time from `box` and `source_size`, true regardless of
    how large the browser ultimately draws the picture.

    `digest_verdict` is the STRUCTURED verdict
    `execution_report.verify_screenshot` computed for this comparison image --
    "verified", "unchecked", or None when the caller does not know. `crop_for_finding`
    accepts any truthy `verified_file` that is not a `mismatch`, so an "unchecked" image
    (composed before its own digest was recorded) reaches here exactly like a verified
    one; without this, the caption printed the identical "re-computed ... carries no
    digest of its own" sentence for both, which is the least-conclusive-state rule
    (honesty rule 3) failing at the one place a customer looks first. The distinction is
    read from the typed verdict `_card_figure` recomputed, never sniffed from
    `result.note`'s prose, which is worded for the PDF and free to change independently.
    """
    box, (iw, ih) = result.box, result.source_size
    digest = result.source_digest
    crop_w = box[2] - box[0]
    pct_of_source = (crop_w / iw * 100) if iw else 0
    prov = ("Cropped from the {iw}×{ih} px comparison image at "
            "({l}, {t})–({r}, {b}), {pct:.0f}% of that image's width. This tool "
            "does not resize the crop for display; how large it draws on your screen is "
            "your browser's layout, not a size this record sets."
            ).format(iw=iw, ih=ih, l=box[0], t=box[1], r=box[2], b=box[3], pct=pct_of_source)
    if digest_verdict == "unchecked":
        if digest:
            prov += (" This comparison image's SHA-256 is <code>{d}</code>, re-computed "
                     "from the bytes on disk when this page was built &mdash; but no "
                     "digest was recorded when it was composed, so this one could not be "
                     "checked against anything the run itself attests to. The crop is "
                     "derived from that image and carries no digest of its own."
                     ).format(d=esc(digest))
        else:
            prov += (" No digest could be established for the image it was cut from when "
                     "this page was built, and none was recorded when it was composed "
                     "either, so neither is stated.")
    elif digest:
        prov += (" The image it was cut from has SHA-256 <code>{d}</code>, re-computed "
                 "from the bytes on disk when this page was built. The crop is derived "
                 "from that image and carries no digest of its own.").format(
                     d=esc(digest))
    else:
        # Defensive, and currently unreachable on any real bundle (Minor m2, review):
        # `verify_screenshot` sets `source_digest` unconditionally once the source file
        # exists, before the verified/unchecked/mismatch branch is even chosen, and a
        # mismatch or a missing file declines before `_card_figure_html` is ever called.
        # Kept rather than deleted so a future change to that guarantee fails safe.
        prov += (" No digest could be established for the image it was cut from when "
                 "this page was built, so none is stated.")
    return (
        "<figure class=\"finding\"><div class=\"shot\">"
        "<img src=\"{u}\" alt=\"The area Applitools reported as differing on {p} at {b}\" "
        "loading=\"lazy\">"
        "</div><figcaption>The comparison image for <span class='mono'>{p}</span> at {b} (the "
        "checkpoint, with the areas that differ shaded), cropped to this difference. The outlined areas are the regions Applitools "
        "reported as differing from the baseline; the outlines were drawn by this tool. "
        "The baseline capture is not shown &mdash; what the rectangles mark is where "
        "Applitools found a difference, not which version is right. This occurrence "
        "spans {n}; the crop is the first."
        "<span class='prov'>{v}</span></figcaption></figure>").format(
            u=uri, p=esc(occurrence.page_path), b=esc(occurrence.breakpoint),
            n=plural(occurrence.region_count, "rectangle"), v=prov)


def _card_figure(row, by_comparison, asset_dir, asset_href, crop_dir):
    """The cropped, marked checkpoint capture for one finding — or the reason there
    is none, or nothing at all.

    Returns an HTML fragment. Three outcomes, deliberately distinct:

    * a `<figure>`, when the finding has a rectangle that can be cropped;
    * a sentence, when the SOURCE failed its re-hash — the reader is owed the reason an
      image they expected is absent, and a broken <img> would read as a missing
      screenshot rather than as a failed verification;
    * nothing, for every other decline. A dead frame corroborates nothing, and the
      regions-reported-but-no-rectangle case is the CARD's sentence to print, not this
      function's: it makes a claim about the register, which this function cannot see.
    """
    occurrence = figure_source(row, by_comparison)
    if not occurrence:
        return ""
    c = by_comparison.get(occurrence.comparison_id)
    if not c:
        return ""

    result = fc.crop_for_finding(
        image=c.evidence_image, digest=c.evidence_sha256,
        region=occurrence.example_region, directory=crop_dir,
        stem=f"{row.defect.defect_id}-{c.comparison_id}",
        max_w=CARD_CROP_MAX_W, max_h=CARD_CROP_MAX_H,
        # The SAME aspect the execution record crops at, so the two documents illustrate
        # this finding with the same picture. The height caps above are this page's own.
        max_aspect=FIGURE_MAX_ASPECT)

    if isinstance(result, fc.FigureDeclined):
        if result.kind == "unverified":
            return ("<p class='note warn'>No image is shown for this finding: "
                    f"{esc(result.reason)}</p>")
        return ""

    # Written at the CROP's own native resolution, not shrunk to CARD_CROP_MAX_W/H here.
    # `crop_for_finding` already used those as `max_w`/`max_h` to compute `display_size`
    # — how large the browser should DRAW this. decided that is never applied on
    # this path: the `<img>` this page emits carries no `width`/`height`, so
    # `display_size`/`scale` reach nothing here and CSS alone governs the drawn size —
    # see `_card_figure_html`'s docstring for why (honesty rule 3; the PDF's identical
    # `Image(path, width=dw, height=dh)` is a fixed point size, this page's CSS is not).
    # The cap passed here is the SOURCE image's own size, which a sub-region crop can
    # never exceed, so it never fires.
    sw, sh = result.source_size
    if asset_dir:
        name, _pct = _write_asset(result.path, asset_dir, max_width=sw, max_height=sh)
        uri = f"{asset_href}/{name}" if name else None
    else:
        uri, _pct = _data_uri(result.path, max_width=sw, max_height=sh)
    if not uri:
        return ""
    # Recompute the SAME structured verdict `crop_for_finding`
    # already computed internally for this comparison image -- same shot shape, same
    # call -- because it does not surface `digest_verdict`, only the prose it produced
    # (`result.note`). This tells `_card_figure_html` whether the digest was actually
    # CHECKED ("verified") or merely re-hashable but uncheckable ("unchecked"), without
    # sniffing prose that is worded for the PDF and free to change independently.
    shot = {"capture": "diff", "path": c.evidence_image, "file": c.evidence_image,
            "export_sha256": c.evidence_sha256}
    er.verify_screenshot(shot)
    return _card_figure_html(row, occurrence, result, uri, shot.get("digest_verdict"))


def _changes(cmodel, model, terms, asset_dir=None, asset_href=None):
    """What changed, with the screens. One card per defect, plain language first."""
    if not cmodel.defects:
        return ('<section id="changes"><h2>What Applitools flagged</h2><div class="card">'
                '<p>No differences were recorded. Note that this is not the same as '
                '"everything is correct": see <a href="#what-ran">What this run actually '
                'did</a> for whether anything was compared at all.</p></div></section>')
    by_defect = {}
    for o in cmodel.occurrences:
        by_defect.setdefault(o.defect_key, []).append(o)
    colocated = _colocated(cmodel)
    by_comparison = {c.comparison_id: c for c in cmodel.comparisons}

    # The register is CALLED, never re-derived: its numbering and its ordering are the
    # filed record's, and a second computation of either eventually disagrees with it in
    # front of a customer. What is taken from it is the NUMBER; what is not taken is the
    # ORDER, which stays reach order below.
    rows_by_defect = {r.defect.defect_id: r for r in register_rows(cmodel)}

    # Crop intermediates are SCRATCH, never the customer's own asset folder. `write_crop`
    # emits a PNG; `_write_asset` (or `_data_uri`) then derives a JPEG or data URI from it,
    # and only the derived file is ever linked from the page. Reviewer
    # Important 2, overriding the brief's original "written where the page's other assets
    # are written" rationale: that reasoning covers the derived JPEG (which DOES land in
    # asset_dir, via `_write_asset` below) but not this intermediate, and measured on a
    # real render it left 79 unreferenced PNGs behind 91 referenced JPEGs in the
    # customer's folder -- files nothing on the page points at, that a naive count of that
    # folder then reports to the customer as screens. So the crop directory is its own
    # scratch directory unconditionally, in both the asset_dir and the data-URI branch.
    crop_dir = tempfile.mkdtemp(prefix="card-crops-")

    # Ordered by reach: the change seen on every page before the change seen on one.
    # Ties break on category then defect_key so a rebuild of the same run reorders nothing.
    # `Unclassified` reaches every page in a six-template run, so pure reach ordering
    # makes it card #1 -- a card with no Was/Now that states a limit of the run rather
    # than a change. It is pinned last, and the lede states that exception, because an
    # ordering rule the page announces and then silently breaks is false on its own page.
    ordered = sorted(cmodel.defects,
                     key=lambda d: (d.category == "Unclassified", -d.pages_affected,
                                    str(d.category), str(d.defect_key)))

    cards = []
    for d in ordered:
        heading, meaning = CATEGORY_WORDS.get(
            d.category, (str(d.category or d.defect_class), ""))
        is_colour = d.category in COLOUR_CATEGORIES
        before, after = d.baseline_value, d.checkpoint_value
        change = ""
        # An Unclassified finding has no before/after to show: the model fills the slot
        # with a placeholder ("(nothing)" -> "cause not attributable") that reads as data
        # when printed in a Was/Now table. The sentence above already says what it is.
        if (before or after) and d.category != "Unclassified":
            change = (
                "<div class='tw'><table><tbody>"
                "<tr><th style='width:7rem'>Was</th><td>{sb}<code>{b}</code></td></tr>"
                "<tr><th>Now</th><td>{sa}<code>{a}</code></td></tr>"
                "</tbody></table></div>").format(
                    b=esc(before if before not in (None, "") else "(nothing)"),
                    a=esc(after if after not in (None, "") else "(nothing)"),
                    sb=_swatch(before) if is_colour else "",
                    sa=_swatch(after) if is_colour else "")
        # Where it was seen. Pages come from the defect's own denominator; the
        # environments come from its occurrences. No region arithmetic anywhere: a
        # rectangle can be evidence for more than one finding, so region counts are exact
        # within a finding and must never be summed across them.
        bps = sorted({o.breakpoint for o in by_defect.get(d.defect_key, [])
                      if o.breakpoint})
        # A change and its exact reverse both appearing is not a contradiction and not a
        # bug in the run — it means the two versions swapped the value in both directions
        # in different places. Left unsaid it is the first thing a reader challenges, so
        # the page says it. This is an observation about two rows the model already
        # produced, not a new finding: nothing is merged, recounted or hidden.
        inverse = next((o for o in cmodel.defects
                        if o.defect_id != d.defect_id and o.category == d.category
                        and o.baseline_value == after and o.checkpoint_value == before
                        and before and after), None)
        if inverse:
            meaning += (" The reverse change is also listed: somewhere else in this "
                        f"run this same value moved from {after} back to {before}. Both "
                        "directions were found, in different places.")
        where = "Seen on {p}".format(
            p=(f"{d.pages_affected} of {plural(d.pages_in_scope, 'page')} checked"
               if d.pages_in_scope else plural(d.pages_affected, "page")))
        if bps:
            where += ", in " + ", ".join(esc(b) for b in bps)
        # "what occurred to cause the failure (defect),
        # on a page-by-page basis". "Seen on 6 of 6 pages checked" tells a reader something
        # is wrong six times and gives them nowhere to go; the pages are already on the
        # occurrences, so the count alone is a projection this card was throwing away.
        # Aggregate and page-by-page are BOTH required, so the count stays and the pages
        # are named under it.
        seen_on = sorted({o.page_path for o in by_defect.get(d.defect_key, [])
                          if o.page_path})
        pages_list = ("<ul class='pages'>" + "".join(
            f"<li class='mono'>{esc(pp)}</li>" for pp in seen_on) + "</ul>"
            if seen_on else "")
        # The other findings inside the same rectangle, scoped to the one page and
        # breakpoint the claim holds on. The general rule -- that one area can carry
        # several differences -- is stated ONCE in the lede below; repeating it on each
        # of the 36 cards that qualify would bury the fact in its own explanation.
        shared = ""
        chosen_and_others = colocated.get(d.defect_id)
        if chosen_and_others:
            chosen, others = chosen_and_others
            names = [CATEGORY_WORDS.get(o, (str(o), ""))[0].lower() for o in others]
            shared = (
                "<p class='note'>On <span class='mono'>{p}</span> at {b}, the same area "
                "also shows {n}.</p>").format(
                    p=esc(chosen.page_path), b=esc(chosen.breakpoint),
                    n=_and_list(names))
        row = rows_by_defect.get(d.defect_id)
        # Labelled, always. The cards are ordered by reach and the register by class then
        # reach, so card 1 can be Row 17 -- the two orders genuinely disagree. Printed
        # bare, that number reads as this card's own rank and makes the page contradict
        # the ordering its own lede announces.
        cross = ""
        if row is not None:
            basis = ce.detection_basis(d, row.example) if row.example else None
            # `Eyes` and the defect class are vocabulary this card did not print before
            # this task; both are routed through the page's existing badge/glossary
            # machinery (`_Terms`, `DEFINITIONS`, the "What these words mean" section)
            # rather than a second, ad hoc definitions list, so the page's own
            # used-in-a-badge-must-be-defined test covers them going forward.
            basis_html = (re.sub(r"\bEyes\b", lambda m: terms.badge("Eyes"), esc(basis))
                         if basis else "")
            cross = (
                "<p class='note xref'>Filed as <strong>Row {n}</strong> in the defect "
                "register of the comparison record, id <code>{i}</code>, class {k}.{b}"
                "</p>").format(
                    n=row.number, i=esc(d.defect_id), k=terms.badge(d.defect_class),
                    b=f" <b>Detected from</b> {basis_html}." if basis else "")
        figure = _card_figure(row, by_comparison, asset_dir, asset_href,
                             crop_dir) if row is not None else ""
        # Not silence. The register credits this row with regions and the record defines a
        # region as one rectangle Applitools marked as differing, so the page has already
        # told the reader those rectangles exist. Every occurrence of such a defect carries
        # `example_region is None`: the count and the geometry come from different fields.
        # This is the CARD's sentence because it is a claim about the register.
        if not figure and row is not None and row.regions \
                and figure_source(row, by_comparison) is None:
            # The comparison record's own reason, never one for all.
            figure = ("<p class='note'>{w} The finding is the description above.</p>"
                      .format(w=esc(cr.undrawn_reason(row, by_comparison, "difference",
                                                      "show"))))
        cards.append(
            "<div class='card' data-defect='{i}'><h3>{h}</h3>{m}{c}"
            "<p class='note'>{w}.</p>{sh}{x}{f}{pl}</div>".format(
                i=esc(d.defect_id), h=esc(heading),
                m=f"<p>{esc(meaning)}</p>" if meaning else "",
                c=change, w=where, sh=shared, x=cross, f=figure, pl=pages_list))
    return ('<section id="changes"><h2>What Applitools flagged</h2>'
            '<p class="lede">Each item below is one difference Applitools found between '
            'the baseline and the checkpoint. None of them is a defect until someone '
            'decides it is. They are ordered by how many pages each difference was seen '
            'on, the widest-reaching first. That is reach, <strong>not importance</strong>'
            ': a difference on a single page can matter more than one on all of them, '
            'and only someone who knows the site can say which. Where the run could not '
            'explain what it saw, that is stated on the last card rather than the '
            'first. Where a card says the same area also shows something else, one '
            'marked rectangle was evidence for more than one difference \u2014 and that '
            'holds for the page and screen size that card names, not for the difference '
            'everywhere it was found. Each card also names the row it was filed under '
            'in the comparison record&rsquo;s defect register. That is a '
            '<strong>cross-reference</strong>, not this card&rsquo;s position: the '
            'register is ordered by defect class first, so the first card here is '
            'rarely row one there.</p>' + "".join(cards) + '</section>')


def _write_asset(path, asset_dir, max_width=MAX_SHOT_WIDTH,
                 max_height=MAX_SHOT_HEIGHT):
    """Write a reduced copy of a screen into `asset_dir`; return `(filename, percent)`.

    Referencing a file beats inlining it: base64 costs a third more bytes than the image
    it carries, and it puts every screen in the HTML whether the reader scrolls to it or
    not. A referenced image is fetched lazily by the browser and cached. The cost is that
    the page is a page plus a folder, not one file -- so the folder is written beside the
    HTML and named after it, and both travel together.
    """
    try:
        from PIL import Image
        im = Image.open(path)
    except Exception:
        return None, None
    pct = None
    # Only ever shrink. An image already narrower than the cap is left alone: upscaling
    # invents detail that was never captured, and the digest is of the original.
    # Width first, always. Height only ever shrinks further, never instead.
    factor = min(1.0, max_width / im.width)
    if im.height * factor > max_height:
        factor = min(factor, max_height / im.height)
    if factor < 1.0:
        pct = round(factor * 100)
        im = im.resize((max(1, round(im.width * factor)),
                        max(1, round(im.height * factor))), Image.LANCZOS)
    # Keyed on a digest of the FULL path, never on a truncated basename alone. Every
    # real stem on this machine is 27 characters (`diff-2-00000251612815626876`) and its
    # baseline sibling is 36, so a 24-character key mapped BOTH ARMS of one comparison
    # onto one filename and the second write silently overwrote the first. The page then
    # drew the same picture in both panels of a both-arms figure, which a reader can only
    # read as "nothing changed" -- the most expensive wrong answer this page can give.
    # The readable stem is kept as a prefix so the folder stays greppable by eye.
    # Content-addressed: the tag digests the BYTES, never the path. A path digest is
    # stable across a re-fetch that replaces the pixels at the same filename, so a cache
    # keyed on that name would keep serving the previous build's picture under a caption
    # whose SHA-256 was re-computed from the new bytes -- the same failure as the
    # collision, by a second route, carried by the record's strongest verification word.
    stem = os.path.splitext(os.path.basename(path))[0]
    try:
        with open(path, "rb") as fh:
            tag = hashlib.sha256(fh.read()).hexdigest()[:8]
    except OSError:
        return None, None
    name = f"{stem[:24]}-{tag}.jpg"
    os.makedirs(asset_dir, exist_ok=True)
    try:
        im.convert("RGB").save(os.path.join(asset_dir, name), format="JPEG",
                               quality=JPEG_QUALITY, optimize=True, progressive=True)
    except Exception:
        return None, None
    return name, pct


def _screen_who(sh, env):
    """Which site each side of this screen came from, with no role word.

    "The new version as captured in ..." sat under all 12 screens of one run, and 4 of
    them are checkpoints captured on www.example.com -- the site the same page calls
    the baseline. The checkpoint's host is the step's own URL; the baseline's is the one
    Eyes names for the shot. Either unknown, and the caption says only what is known."""
    ck, bl = er._host(sh.get("checkpoint_page")), er._host(sh.get("baseline_url"))
    where = f" in <strong>{esc(env)}</strong>"
    if ck and bl:
        return (f"The checkpoint captured on <strong>{esc(ck)}</strong>{where}, compared "
                f"against the baseline Applitools had stored from <strong>{esc(bl)}"
                "</strong>.")
    if ck:
        return f"The checkpoint captured on <strong>{esc(ck)}</strong>{where}."
    return f"The checkpoint as captured{where}."


def _screens(model, asset_dir=None, asset_href=None):
    """The comparison screens, full frame, with differences highlighted.

    Deliberately NOT cropped. The PDF crops each figure to the rectangle its caption
    names; in a browser the reader can click to enlarge, so a crop buys nothing and costs
    the guarantee that caption and image describe the same thing. Every caption here
    describes the whole frame, which is what is shown.
    """
    shots = [sh for sh in _diff_shots(model)]
    if not shots:
        return ""
    figs = []
    for sh in shots:
        if asset_dir:
            name, pct = _write_asset(sh["file"], asset_dir)
            uri = f"{asset_href}/{name}" if name else None
        else:
            uri, pct = _data_uri(sh["file"])
        if not uri:
            continue
        env = sh.get("environment") or "environment not stated"
        # A composed diff image has no content-addressed name -- Applitools serves the
        # checkpoint screen and its diff regions separately and never stores the composite
        # -- so `digest` on a diff shot is an Eyes internal path id (`diff-2-0000...`), not
        # a hash. `_screen_digest` is the guard the PDF already uses for exactly this: it
        # yields the 64-hex value `collect` re-computed from the bytes on disk, or an em
        # dash when none can be established, and hands the path id back to be printed as
        # an id rather than passed off as a hash. Reading `digest` raw made all twelve
        # figures of the 6-template run state a SHA-256 that was not one.
        digest, eyes_id = er._screen_digest(sh) if sh.get("digest") else (None, None)
        shown = ("" if pct is None else
                 f" Shown at {pct}% of captured size so this page stays quick to open.")
        if digest and digest != "—":
            dg = (f" Its SHA-256 is <code>{esc(digest)}</code>, re-computed from the image "
                  "on disk when this page was built"
                  + (" — of the full-size screen, not of the reduced copy displayed "
                     "here." if pct is not None else "."))
        elif sh.get("digest"):
            dg = (" No digest could be established for this screen when the page was "
                  "built, so none is stated.")
        else:
            dg = ""
        # The path id is not dropped, it is named for what it is. It is how this
        # comparison is addressed inside Applitools, which is what a reader chasing the
        # original needs; it certifies nothing about the bytes.
        if eyes_id:
            dg += (f" Applitools' own identifier for this comparison is "
                   f"<code>{esc(eyes_id)}</code> — a path id, not a hash.")
        dg = shown + dg
        anchor = _screen_anchor(_step_id_from_link(sh.get("step_link")))
        figs.append(
            "<figure{an}><div class=\"shot\"><img src=\"{u}\" "
            "alt=\"Comparison screen for {e}\" loading=\"lazy\"></div>"
            "<figcaption>{who} Applitools "
            "marked the areas that differ from the baseline; the outlines around "
            "them were drawn by this tool. Click to enlarge.{d}</figcaption></figure>".format(
                u=uri, e=esc(env), d=dg, who=_screen_who(sh, env),
                an=(f' id="{anchor}"' if anchor else "")))
    if not figs:
        return ""
    return ('<section id="screens"><h2>The screens</h2>'
            '<p class="lede">These are the captures the comparison was made from. '
            'Applitools made the comparison and returned the regions that differ; it '
            'serves the screen and those regions separately and never stores them as '
            'one image, so the outlines you see were drawn onto the screen by this '
            'tool. They mark where the two versions differ — they do not say the '
            'difference is wrong.</p>' + "".join(figs) + '</section>')


def _coverage(model, cmodel, terms):
    """The page-by-environment matrix, with the basis note the model produced."""
    diff_envs = sorted({sh["environment"] for sh in _diff_shots(model)
                        if sh.get("environment")})
    result = model["result"]
    envs = diff_envs or [er.result_environment_label(e, None)
                         for e in (result.get("environments") or [])]
    if not envs:
        return ""
    matrix = coverage_matrix(model, envs)
    note = matrix["basis_note"]
    # (the note uses the basis words; the glossary defines them.
    for w in ("Reported", "Derived"):
        if re.search(rf"\b{w}\b", note):
            terms.mention(w)
    head = "".join(f"<th>{esc(c)}</th>" for c in matrix["columns"])
    body = []
    for row in matrix["rows"]:
        # (a Derived cell carries its basis on the cell itself.
        cells = "".join("<td>{b}{t}</td>".format(
            b=terms.badge(row["cells"][c][0]),
            t=(" " + terms.badge("Derived")) if row["cells"][c][1] == "Derived" else "")
            for c in matrix["columns"])
        body.append(f"<tr><td class='mono'>{esc(row['url'] or row['label'])}</td>{cells}</tr>")
    return ('<section id="coverage"><h2>What was checked, page by page</h2>'
            '<div class="tw"><table class="cover"><thead><tr><th>Page</th>' + head +
            "</tr></thead><tbody>" + "".join(body) + "</tbody></table></div>"
            f'<p class="note">{esc(note)}</p></section>')



def _page_matrix(cmodel, terms):
    """One row per page, one column per breakpoint, one comparison per cell.

    The only place on this page where every comparison appears at once, so a reader can
    see the SHAPE of the run -- which pages differ at every width and which differ at one
    width only. It is the sealed comparison record's Page matrix, on the surface people
    actually work in.

    It sits beside `_coverage`, which is a page-by-page table built from the EXECUTION
    model and answers a different question: whether a page was VISITED at all. Two tables
    that look alike and answer differently is worse than one, so each says which question
    it answers rather than trusting the reader to tell them apart.

    Cells carry the FULL comparison state, not the PDF's abbreviation. The PDF shortens
    `Not compared — baseline established` to "Baseline set" because a cell there is 150pt
    wide; this table scrolls. And the page's contract is that every word it shows is
    defined -- an abbreviation invented here would be a word the glossary never heard of.
    """
    comparisons = list(getattr(cmodel, "comparisons", None) or [])
    if not comparisons:
        return ""
    bps = sorted({c.breakpoint for c in comparisons})
    cells = {(c.page_path, c.breakpoint): c for c in comparisons}
    pages = list(getattr(cmodel, "pages", None) or
                 sorted({c.page_path for c in comparisons}))

    head = "".join(f"<th>{esc(b)}</th>" for b in bps)
    body = []
    for path in pages:
        row = []
        for b in bps:
            c = cells.get((path, b))
            if c is None:
                # NOT a blank. A blank reads as "visited and fine"; this page was never
                # visited at this width, which is a different fact.
                row.append('<td class="muted">&ndash; not run</td>')
                continue
            cell = terms.comparison_badge(c.state)
            url = getattr(c, "evidence_url", "") or ""
            # The cell is where a reader decides to go and look, so it takes them to THIS
            # comparison in Applitools, never to the run.
            if url:
                cell = f'<a href="{esc(url)}" target="_blank" rel="noopener">{cell}</a>'
            # The captures this cell does not report, by Eyes session status.
            lines = cr.other_capture_lines(c)
            if lines:
                terms.define(cr.OTHER_CAPTURE, cr.definition(cr.OTHER_CAPTURE),
                             "comparison record")
                terms.mention(cr.EYES_SESSION_STATUSES)
                cell += "".join(f'<div class="note oc">{esc(x)}</div>' for x in lines)
            row.append(f"<td>{cell}</td>")
        body.append(f"<tr><td class='mono'>{esc(path)}</td>{''.join(row)}</tr>")

    others = (" Under a cell&rsquo;s word, the page&rsquo;s other captures at that width are "
              "listed by the status Applitools returned for each; they do not change the "
              "cell." if any(getattr(c, "other_captures", None) for c in comparisons) else "")
    return ('<section id="pagematrix"><h2>What differs, page by page</h2>'
            '<div class="tw"><table class="cover"><thead><tr><th>Page</th>' + head +
            "</tr></thead><tbody>" + "".join(body) + "</tbody></table></div>"
            '<p class="note">A page is listed once; a cell is one comparison, and its '
            "word is that comparison&rsquo;s state. An empty cell means the run did not "
            "visit that page at that width at all &mdash; which is different from "
            "visiting it and finding nothing wrong." + others + " This table is about what the "
            "comparison found; &ldquo;What was checked, page by page&rdquo; below is "
            "about which pages the run reached.</p></section>")


def render(bundle, pdf_paths=None, generated_at=None,
           asset_dir=None, asset_href=None):
    """The whole page, as one self-contained HTML string."""
    model = er.collect(bundle)
    cmodel = cm.build(bundle)
    result = model["result"]
    tally = model["tally"]
    terms = _Terms()

    # The execution record's basis: a count Applitools did not return is Derived from the
    # bundle's Eyes comparisons (and labelled so) or None, printed Not reported -- never a
    # 0 that tells a run with Unresolved comparisons that nothing was compared.
    basis = screens_basis(model)
    verdict = record_verdict(result, tally, model.get("not_served", 0))
    vendor = str(result.get("status", "Not reported")).title()
    cverdict = compare_verdict(cmodel) if cmodel.comparisons else None
    action = ACTIONS.get(verdict, "Review the detail below before relying on this run.")

    # Every number here is the model's, and each says which thing it counts. "Screens
    # compared" and "screens saved as new" are different facts and a run can have only
    # one of them; collapsing them into "comparisons" is how a baseline-only run comes to
    # look like a clean pass.
    def counted(n, noun):
        return (n, plural(n, noun)) if n is not None else (er.NOT_REPORTED, "_ " + noun + "s")
    n_cmp, l_cmp = counted(basis["compared"], "screen")
    n_new, l_new = counted(basis["new"], "screen")
    if basis.get("compared_source") == COMPARISONS_SOURCE:
        l_cmp += " compared (derived: Applitools did not report this count)"
    else:
        l_cmp += " compared"
    stats = [
        (len(cmodel.pages), plural(len(cmodel.pages), "page") + " in scope"),
        (n_cmp, l_cmp),
        (n_new, l_new + " saved as new"),
        # The register is built over the reported comparisons only.
        (len(cmodel.defects), plural(len(cmodel.defects), "difference")
         + " in the {n} reported comparison{s}".format(
             n=len(cmodel.comparisons), s="" if len(cmodel.comparisons) == 1 else "s")),
    ]
    stat_html = "".join(
        "<div class='stat'><b>{n}</b><span>{l}</span></div>".format(
            n=n, l=esc(l.split(" ", 1)[1]))
        for n, l in stats)

    # The reader's Eyes to-do list beside the record's own count, on page 1.
    awaiting = cr.captures_awaiting_sentence(
        cmodel, "\u201cWhat differs, page by page\u201d")
    awaiting_html = ""
    if awaiting:
        for word in (cr.CAPTURES_AWAITING, cr.COMPARISONS_AWAITING):
            terms.define(word, cr.definition(word), "comparison record")
        terms.mention(cr.EYES_SESSION_STATUSES)
        awaiting_html = f'<p class="note" id="awaiting">{esc(awaiting)}</p>'

    when = generated_at or datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    pdfs = ""
    if pdf_paths:
        items = "".join(f"<li><code>{esc(os.path.basename(p))}</code></li>"
                        for p in pdf_paths)
        pdfs = ("<p>The formal, locked records for this run are filed alongside this "
                f"page:</p><ul class='plain'>{items}</ul>")

    verdict_block = (
        '<div class="verdict">'
        f'<div class="grow"><span class="k">This record&rsquo;s reading</span>'
        f'<p class="word">{terms.badge(verdict)}</p>'
        f'<p class="sub">{esc(DEFINITIONS.get(verdict, ""))}</p></div>'
        f'<div class="vs"><span class="k">Applitools&rsquo; own status</span>'
        f'<p>{terms.comparison_badge(vendor, kind="Applitools run status")}</p>'
        + (f'<span class="k">Comparison reading</span>'
           f'<p>{terms.comparison_badge(cverdict, kind="comparison reading")}</p>'
           if cverdict else "")
        + '</div></div>')

    parts = [
        _what_ran(model, cmodel, terms, basis),
        # ABOVE the findings, and outside them. "place it early as it
        # has the most critical information" / "Separate table, just above it".
        _notes(bundle, model, terms),
        _changes(cmodel, model, terms, asset_dir, asset_href),
        _page_matrix(cmodel, terms),
        _screens(model, asset_dir, asset_href),
        _coverage(model, cmodel, terms),
    ]

    # The page names the two sides "baseline" and "checkpoint"
    # throughout; each is defined wherever the page prints it.
    shown = re.sub(r"<[^>]+>", " ", "".join(parts))
    for word, meaning in SIDE_WORDS:
        if re.search(rf"\b{word}\b", shown, re.I):
            terms.define(word, meaning, "side of a comparison")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>{esc(result.get('name') or 'Test results')} — results</title>
<style>{CSS}</style>
</head>
<body data-verdict="{esc(verdict)}" data-headline="{esc(verdict)}"
      data-defect-count="{len(cmodel.defects)}"
      data-compared-count="{'' if basis['compared'] is None else basis['compared']}"
      data-comparison-count="{len(cmodel.comparisons)}">
<div class="wrap">
<header class="top">
  <p class="eyebrow">Visual test results</p>
  <h1>{esc(result.get('name') or 'Test run')}</h1>
  <p class="sub">{esc(result.get('application') or '')} &middot; run
     <code>{esc(result.get('id') or '')}</code> &middot; read this page top to bottom;
     it is ordered by what needs your attention.</p>
</header>

{verdict_block}
<div class="action"><strong>What to do:</strong> {esc(action)}</div>
<div class="grid">{stat_html}</div>
{awaiting_html}
<p></p>

{''.join(parts)}

{terms.glossary()}

<footer>
  <p><strong>How to read this page.</strong> It reports what the run recorded and labels
  how each statement was established. Where something could not be established it says so
  rather than guessing — a blank is a real answer here.</p>
  {pdfs}
  <p>This page is a reading aid. It is not locked and carries no tamper-evidence; the
  filed PDF records are the formal artefacts. The screens live in the folder beside this
  file &mdash; keep the two together when you move or send it. Generated {esc(when)} from run
  <code>{esc(result.get('id') or '')}</code>.</p>
</footer>
</div>
<div class="zoom" id="zoom"><img alt="Enlarged screen"></div>
<script>{ZOOM_JS}</script>
</body>
</html>
"""


def build_parser():
    ap = argparse.ArgumentParser(
        prog="html_report.py",
        description="The HTML results page for one run: self-contained, not locked and not hashed. Its screens go "
                    "in a <page>-screens/ folder beside it; move the two together.")
    ap.add_argument("bundle", help="a run bundle assembled by src/fetch_run.py")
    ap.add_argument("-o", "--output", default=None,
                    help="the page to write (default: the bundle's name with .html)")
    return ap


def main(argv=None):
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    bundle_path, out = args.bundle, args.output
    with open(bundle_path) as fh:
        bundle = json.load(fh)
    out = out or os.path.splitext(bundle_path)[0] + ".html"
    # Screens go in a folder named after the page and sitting beside it. Keep them
    # together when moving the report; the page says so in its own footer.
    stem = os.path.splitext(os.path.basename(out))[0]
    href = stem + "-screens"
    page = render(bundle, asset_dir=os.path.join(os.path.dirname(out) or ".", href),
                  asset_href=href)
    with open(out, "w") as fh:
        fh.write(page)
    kb = os.path.getsize(out) / 1000
    asset_dir = os.path.join(os.path.dirname(out) or ".", href)
    names = os.listdir(asset_dir) if os.path.isdir(asset_dir) else []
    # Started writing card crops into this same folder, so a raw file count is no
    # longer a count of screens -- it counts screens AND crops, and calling the total
    # "screen(s)" is a count taken at the wrong grain (controller addendum,
    # fold-in 6). A crop's filename is stemmed from `{defect_id}-{comparison_id}`
    # (`_card_figure`), always `D-<hex>-C-<hex>...`; a screen's is stemmed from its own
    # screenshot file and never starts that way.
    crops = len([n for n in names if re.match(r"^D-[0-9a-f]+-C-", n)])
    screens = len(names) - crops
    print(f"wrote {out} ({kb:.0f} KB) + {href}/ "
          f"({plural(screens, 'screen')} + {plural(crops, 'crop')})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
