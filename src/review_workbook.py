"""The Excel review workbook (spec the design notes).

`build(page_dir, view) -> bytes` writes a generic working template for a customer's reviewers
(XLSX-TEMPLATE) from a built review's pages.csv / issues.csv (the run's facts) and the view the
page shows (XLSX-FOLLOWS-VIEW: only the layers selected, only the pages and issues listed, each
page's state word as the page shows it). Four sheets: the customer's own weekly-review layout (XLSX-THEIR-LAYOUT,
the customer's review sheet, named after the run) with our evidence band after Scan date, then Issues, Definitions,
About.

Ownership: the page owns what is shown (rows, order, each page's state word, each issue's
shown status); this module owns everything else and refuses (ViewError, in words) a path or id the
run's data does not hold, a state word Definitions does not define, or a malformed view.

Honesty: no cell holding run data has a fill (their head bands, their empty peach
reviewer cells and their legend keep their colours; the reviewer words take colour only from conditional formatting,
chosen by a person); "Validated" and "Gaps Found" appear only in the reviewer dropdown and the two legends
(XLSX-OUR-WORDS); a check that did not run reads its words, never 0; every word a run-data cell holds is defined
on Definitions.
"""
import csv
import datetime
import io
import json
import math
import os
import re
import urllib.parse

import openpyxl
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.cell.cell import MergedCell
from openpyxl.styles.colors import Color
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

import a11y_reading as ar
import api
import demo_page as dp

MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class ViewError(ValueError):
    """The view names something the run's data does not hold, or is not a view; str is the reason in words."""


# ---- words ---------------------------------------------------------------------------------------------------------

# The page's state words (demo_page.STATE_WORDS is the CSVs' share of them; the page's STATEWORD adds the two a mark or
# a bug gives). Definitions: the review page's own glossary <dt>s (src/demo_page.html), shortened to their first claim;
# the page holds them in HTML, so this module is their Python home until PYTHON-OWNS-CLAIMS moves them.
REVIEWED = "Accepted"
STATE_DEFS = {
    dp.STATE_WORDS["differs"]: ("At least one difference between the two sites on this page that nobody has marked not "
                                "a problem: an area Applitools flagged, or a difference this tool found in the two "
                                "pages' text or links. It stays Unresolved until every issue on the page is marked. It "
                                "is this tool's result, not Applitools' status of the same name, which is printed "
                                "after \"Applitools:\"."),
    dp.STATE_WORDS["matched"]: ("Applitools passed every comparison of the page in this run's data, at its match level, "
                                "no area of it is flagged, and this tool found no difference of its own on it; nobody "
                                "reviewed it. It is Applitools' own word for such a page, and this tool's result."),
    "Passed (text not compared)": ("Passed, but the two pages' text was not compared here: nothing in this workbook "
                                   "says whether its text differs."),
    REVIEWED: ("Every difference found on the page was marked not a problem by a reviewer in this review. Applitools "
               "did not pass the page. It is this review's mark, not Applitools' acceptance: it changes no baseline "
               "and nothing in Applitools."),
    "Bug outside flagged areas": ("Someone logged a bug in Applitools on this page, and none of the areas Applitools "
                                  "flagged touches it. The bug is still open, so the page is not read as passed."),
    dp.STATE_WORDS["notchecked"]: ("The page was not compared, or one site answered it with an HTTP error (a 4xx or 5xx "
                                   "status, such as 404 not found), so it counts as neither passed nor failed."),
    dp.STATE_WORDS["unpassed"]: ("Applitools compared the page but did not pass it, and no comparison of it in this "
                                 "run's data has an area Applitools flagged. It is neither passed nor a difference."),
}
for _k in ("checked", "compared", "probed", "settled"):
    STATE_DEFS[f"{REVIEWED}; links not {_k}"] = (
        f"Every difference found on the page was marked not a problem by a reviewer, but its links are not {_k}: a "
        f"mark settles a difference, never a link that was not {_k}.")
SETTLED = {dp.STATE_WORDS["matched"], REVIEWED}   # Needs a look reads No only for these
# UNRESOLVED-WORD (10-12): a review page built before the rename still posts its old word for Unresolved;
# the workbook reads it as Unresolved and prints only the new word
LEGACY_STATES = {"Differences": dp.STATE_WORDS["differs"]}
# PASSED-ACCEPTED (10-16): one built before that rename posts Matched (and its qualified forms) and Matched after
# review; the workbook reads them as Passed and Accepted


def legacy_state(state):
    """The result word a review page built before a rename posted, in today's words."""
    if state in LEGACY_STATES:
        return LEGACY_STATES[state]
    if isinstance(state, str):
        if state.startswith("Matched after review"):
            return REVIEWED + state[len("Matched after review"):]
        if state.startswith("Matched"):
            return "Passed" + state[len("Matched"):]
    return state

# Applitools' own status words (demo_page._STATUS_WORDS' set, plus what pages.csv prints when it has none)
STATUS_DEFS = {
    "Passed": ("Applitools' status for the page: it passed every comparison of the page. Printed after "
               "\"Applitools:\"; this tool's result Passed takes the word from it and adds that nothing this tool "
               "checked on the page differs."),
    "Unresolved": ("Applitools' status for the page: it found differences no one has accepted or rejected in "
                   "Applitools. Printed after \"Applitools:\"; it is not this tool's result Unresolved, which says "
                   "a difference on the page is not yet marked not a problem in the review."),
    "Failed": "Applitools' status for the page: a comparison was rejected in Applitools, or the run failed on it.",
    "Aborted": "Applitools' status for the page: its test did not finish.",
    "not reported": "The run's data holds no Applitools status for the page.",
}

COUNT_DEFS = {
    "not checked": "This check did not run on the page, so it has no count; it is not a zero.",
    "not compared": ("This check ran on one side only, or was left out of this review (for example Text differences "
                     "off), so the two pages were not compared on it; it is not a zero."),
    "couldn't check": ("The page could not be checked (an HTTP error, or it was not compared), so it holds no issue "
                       "of ours; it is not a zero."),
    "not measured": ar.DEFINITIONS["not measured"],
}

# Layout: written here first; the review page's glossary <dt>Layout</dt> reuses it verbatim
LAYOUT_DEF = ("A difference this tool found in the position or size of a page's blocks (the header, the footer, and one "
              "block per H1-H3 heading), Derived from the captured page structure (DOM) of the baseline and the "
              "checkpoint, not from the screenshots. A block is a Layout issue when no matching block was found on the "
              "other side (unless the page structure is partial), or when its own change (its left edge, width or "
              "height, or the part of its move not carried from the block directly above) is beyond the Layout drift "
              "threshold (shown in About).")
# The words a Layout row and cell use, defined where the workbook travels alone
PARTIAL = "page structure is partial"
LAYOUT_WORDS = {
    "Derived": ("Worked out by this tool from what the run captured, not stated by Applitools: a Layout issue is "
                "Derived from the captured page structure (DOM) of the baseline and the checkpoint."),
    PARTIAL: ("The page structure of one side was captured incomplete, or the two sides differ in pixel scale, or in "
              "width by more than 2px. On such a page a block with no matching block on the other side is not a "
              "Layout issue, and no block is said to be in the Same place; the count is printed with this limit "
              "beside it."),
    # The page's glossary sentence, word for word, true wherever it is read
    "Layout drift threshold": ("The number of pixels a block's own change must exceed to be a Layout issue: a whole "
                               f"number, 3 or more, 20 unless set. It is set in the review ({api.SETTINGS_AT} "
                               "› Layout drift threshold, kept for the two sites compared), applies when the review is "
                               "built and is printed in About; it never changes a row's words."),
}

OTHER_DEFS = {
    "Layout": LAYOUT_DEF,
    **LAYOUT_WORDS,
    "Area": ("On the Marks sheet: what a mark covers. Whole page: the issue marked not a problem on the whole page. "
             "Otherwise one area (box) of the issue on that page, marked on its own: its kind and number, the side "
             "(Baseline or Checkpoint), the screen size, and its box id."),
    "Needs a look": ("Yes when the page's result is anything but Passed or Accepted (Couldn't check "
                     "included), so it can be filtered on; No otherwise. This tool decides nothing for the reviewer."),
    "no capture": "Applitools holds no screenshot of the page at this screen size in this run.",
    "Open": "A link to that screen size's step in Applitools (you need an Applitools login).",
    "not recorded": "The review's data does not record this.",
    "every listed page": "On Issues: the issue is on every page this workbook lists (its Pages cell counts them).",
    "Page": ("On the first sheet: a name made from the page's path (its last part in words). It names the page; the "
             "Original and Migrated URLs beside it are the page."),
    "Scan date": "The day this run started (UTC).",
    "PSI ↗": ("A link that opens Google PageSpeed Insights on that URL, which runs a new analysis when opened. This "
              "tool puts no score under Performance Scores."),
    "Applitools check (this run)": ("The columns this tool fills from this run: what Applitools and this tool found on "
                                    "each page. Result says whether the two pages differ; it is not a review verdict."),
}

# The Accessibility cell (pages.csv's, as written): its defined parts, matched in order. Words from a11y_reading.
_A11Y_HTTP = dict(dp.A11Y_STATE_TERMS)["Couldn't check (HTTP error)"]
_A11Y_STATE = dict(dp.A11Y_STATE_TERMS)
A11Y_PARTS = [
    # the Accessibility tab's not-counted states (a11y_reading.NOT_COUNTED), as pages.csv has written them since e2b1916d
    (r"^Not checked yet\b", _A11Y_STATE["Not checked yet"]),
    (r"^Not counted\b", _A11Y_STATE["Not counted"]),
    (r"^Could not be measured\b", _A11Y_STATE["Could not be measured"]),
    (r"^\d+ failing checkpoint checks?\b", ("Lighthouse's automated accessibility checks ran on the migrated page "
                                            "(the checkpoint) and this many failed. Automated checks find some "
                                            "accessibility problems, not all.")),
    (r"^no automated checkpoint failures found", ("No automated checkpoint check failed in this measurement. This does "
                                                   "not establish full accessibility or complete manual review.")),
    (r"^\d+ new failures? on migrated", ar.DEFINITIONS["new failure on migrated"]),
    (r"^no new failures", ar.WORDS_CARD["no new failures"]),
    (r"whether new cannot be said", ar.WORDS_CARD["whether new cannot be said"]),
    (r"HTTP error", _A11Y_HTTP),
    (r"not measured", ar.DEFINITIONS["not measured"]),
    (r"^not compared", ar.DEFINITIONS["not compared"]),
    (r"\bfixed\b", "fixed: " + ar.DEFINITIONS["fixed"]),
    (r"\bfails? on both\b", "fails on both: " + ar.DEFINITIONS["fails on both"]),
]

# The reviewer's four words, in their dropdown's order and case, with their legend's colours (fill, type)
REVIEW_WORDS = [("Validated", "C6EFCE", "006100"), ("Gaps Found", "FFC7CE", "9C0006"), ("In Review", "DDEBF7", "1F4E78"),
                ("Not Started", "F2F2F2", "808080")]
REVIEWER_COLS = ["Content", "Images & Assets", "Layout & Presentation", "Responsive Behavior",
                 "Links, CTAs & Functionality", "Performance Score", "Accessibility"]

# Show layers -> (count column head, pages.csv's column for that check, the checks whose issues it shows)
LAYERS = [("visual", "Visual issues", "Visual", {"Visual", "Fonts", "Headings"}),
          ("text", "Text issues", "Text", {"Text", "Separator", "Hidden"}),
          ("links", "Link issues", "Links", {"Links"}),
          ("a11y", "Accessibility issues", "Accessibility", {"Accessibility"}),
          # Layout drift: its count column after the other four, fed by pages.csv's Layout column
          ("layout", "Layout issues", "Layout", {"Layout"})]
LAYER_WORD = {"visual": "Visual", "text": "Text", "links": "Links", "a11y": "Accessibility", "layout": "Layout"}
# the fifth layer an issue may be sent under: Applitools bugs and comments, always on (no button), drawing the areas a bug or
# comment touches whatever Visual reads; its issues are listed on Issues and counted in no layer's column
NOTES_WORD = "Applitools bugs and comments"
STATUSES = ("Open", "Not a problem")
# A link issue the live check settled is sent under its own word -- "Resolved", or
# "Superseded by <the id of the issue that took its place>" -- exactly as issues.csv's `state` column reads it, capitalised
SETTLED_STATUS = re.compile(r"Resolved|Superseded by [A-Z]-[0-9a-f]+")
# the four answers and the state issues.csv carries for each issue (demo_page.LINK_STATE_COLS), as the Issues sheet heads them
LINK_STATE_HEADS = (("state", "State"), ("seen_answer", "Seen answer"), ("seen_checked", "Seen checked"),
                    ("now_answer", "Now answer"), ("now_checked", "Now checked"))


# what those words mean, on the Definitions sheet whenever the Issues sheet carries them (the workbook travels alone)
LINK_STATE_DEFS = {
    "Resolved": ("On Issues: a link issue this review showed from the live link check, which the check, run again by the "
                 "computer that built the review (not by Applitools), no longer finds: on every page the issue is on, "
                 "the migrated link now answers with a 2xx code and the check finds no other issue on it. It answers at "
                 "the address it links to (a trailing slash, the scheme or the host's letter case aside); or after a "
                 "redirect on the same site that only adds or drops a file extension or an index page, while the "
                 "default link rule File extensions ignored is on (and, for an index page, index pages ignored); or, "
                 "for a link both pages make to one address on another site, after a redirect that site gives both to "
                 "one final address there. Any other redirect is an issue of its own, so the issue reads Superseded. "
                 "It is no open issue and not marked Not a problem. The page body is not read: a page that answers "
                 "but shows an error reads answered."),
    "Superseded by <id>": ("On Issues: a link issue this review showed from the live link check whose link now fails "
                           "another way on every page it is on; the issue with that id took its place and carries its "
                           "own state and marks."),
    "State": ("On Issues: resolved, superseded by <id>, or open -- open meaning the live link check has not settled the "
              "issue, whatever its mark; Status says whether it is marked Not a problem."),
    "Seen answer": ("On Issues: for an issue from the live link check, its words as this review last showed it as an "
                    "issue: for a Resolved or Superseded one, or an open one the check no longer finds, the Seen its card "
                    "prints; for one the check still finds, its words now. It reads none for an issue from another check."),
    "Seen checked": ("On Issues: when the migrated link was checked for the Seen answer (for an issue the check still "
                     "finds, the same time as the Now checked); none when not recorded."),
    "Now answer": ("On Issues: for an issue from the live link check, the migrated link's answer in the check the review "
                   "was built from; none for an issue from another check."),
    "Now checked": "On Issues: when the migrated link was asked for the Now answer; none when not recorded.",
}


# final review #5: a view that disagrees with the run's data is most often a tab loaded before the page was rebuilt; the
# refusal names that cause and its remedy, as Finalize's "Reload first" does
STALE_TAB = ("If this tab was loaded before the page was rebuilt (a Verify or Check links again since), reload it, then "
             "export again.")


def settled_status(state):
    """The workbook's Status word for issues.csv's `state` cell, or None for an open issue (or a file written before it)."""
    if state == "resolved":
        return "Resolved"
    if isinstance(state, str) and state.startswith("superseded"):
        return "S" + state[1:]
    return None


def a11y_definition(cell):
    """The definition of one pages.csv Accessibility cell, from its parts; None when no part is known."""
    parts = [d for pat, d in A11Y_PARTS if re.search(pat, cell)]
    return " ".join(dict.fromkeys(parts)) or None


# ---- reading -------------------------------------------------------------------------------------------------------

def _csv(page_dir, name):
    with open(os.path.join(page_dir, name), newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def _build_stamp(page_dir):
    """The tool version: the page template commit the review was built from, when its index.html records it."""
    try:
        with open(os.path.join(page_dir, "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        a, z = "/*__DATA__*/", "/*__END__*/"
        b = (json.loads(html[html.index(a) + len(a):html.index(z)]) or {}).get("build") or {}
        return b.get("versionTitle") or b.get("commit") or "not recorded"
    except (OSError, ValueError, AttributeError):
        return "not recorded"


def _layout_threshold(page_dir):
    """About's Layout drift threshold: "blocks beyond Npx", N the threshold the review's page data was built with."""
    try:
        with open(os.path.join(page_dir, "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        a, z = "/*__DATA__*/", "/*__END__*/"
        t = ((json.loads(html[html.index(a) + len(a):html.index(z)]) or {}).get("layout") or {}).get("threshold")
    except (OSError, ValueError, AttributeError):
        return "not recorded"
    return f"blocks beyond {t}px" if isinstance(t, int) and not isinstance(t, bool) else "not recorded"


def _check(view, pages, issues):
    if not isinstance(view, dict):
        raise ViewError("The workbook request is not a view.")
    for k, t in (("pages", list), ("issues", list), ("layers", dict)):
        if not isinstance(view.get(k), t):
            raise ViewError(f"The view has no {k} list." if t is list else "The view names no Show layers.")
    layers = {k: bool(v) for k, v in view["layers"].items()}
    by_layer = {k: checks for k, _, _, checks in LAYERS}
    seen = set()
    for p in view["pages"]:
        path = p.get("path") if isinstance(p, dict) else None
        if not isinstance(path, str) or path not in pages:
            raise ViewError(f"This run's data holds no page {path!r}.")
        if path in seen:
            raise ViewError(f"The view lists page {path} twice.")
        seen.add(path)
        if p.get("state") not in STATE_DEFS:
            raise ViewError(f"Page {path}'s result {p.get('state')!r} is not a word this workbook defines.")
    ids, listed_under = set(), {}
    for i in view["issues"]:
        iid = i.get("id") if isinstance(i, dict) else None
        if not isinstance(iid, str) or iid not in issues:
            raise ViewError(f"This run's data holds no issue {iid!r}. {STALE_TAB}")
        if iid in ids:
            raise ViewError(f"The view lists issue {iid} twice.")
        ids.add(iid)
        status, want = i.get("status"), settled_status(issues[iid].get("state"))
        if status not in STATUSES and not (isinstance(status, str) and SETTLED_STATUS.fullmatch(status)):
            raise ViewError(f"Issue {iid}'s status {status!r} is not Open, Not a problem, Resolved or Superseded by "
                            f"another issue.")
        # Python owns the claim: a settled issue is sent under issues.csv's own word, and only a settled one is
        if status != want and (want is not None or status not in STATUSES):
            raise ViewError(f"Issue {iid}'s status {status!r} is not what this run's data says of it "
                            f"({want or 'Open or Not a problem'}). {STALE_TAB}")
        check = issues[iid]["check"]
        if "layer" in i:  # the Show layer the page lists it under (the page owns what is shown)
            layer = i["layer"]
            if layer not in LAYER_WORD and layer != "notes":
                raise ViewError(f"Issue {iid} is listed under {layer!r}, which is no Show layer this workbook knows.")
            if not layers.get(layer, layer == "notes"):  # notes: on unless the view says otherwise
                word = NOTES_WORD if layer == "notes" else LAYER_WORD[layer]
                raise ViewError(f"Issue {iid} is listed under {word}, and the view does not show {word}.")
        else:  # no layer sent: the layer of its check
            layer = next((k for k, c in by_layer.items() if check in c), None)
            if layer is None:
                raise ViewError(f"Issue {iid}'s check {check} belongs to no Show layer this workbook knows.")
            if not layers.get(layer):
                raise ViewError(f"Issue {iid} is a {LAYER_WORD[layer]} issue, and the view does not show "
                                f"{LAYER_WORD[layer]}.")
        listed_under[iid] = layer
        if i["status"] == "Not a problem" and layers.get("not_a_problem") is False:
            raise ViewError(f"Issue {iid} is marked Not a problem, and the view does not show Not a problem.")
        if not seen & set(issues[iid]["page_paths"].split()):
            raise ViewError(f"Issue {iid} is on no page the view lists.")
    left = view.get("left_out") or {}
    if not isinstance(left, dict):
        raise ViewError("The view's left-out counts are not counts.")
    return layers, listed_under


def _not_run(layer, cell, state):
    """The words a check that did not run on the page reads (never 0), or None when it ran."""
    if state == dp.STATE_WORDS["notchecked"]:
        return "couldn't check"
    c = (cell or "not checked").strip()
    if layer == "a11y":
        if "HTTP error" in c:
            return "couldn't check"
        if "not checked" in c:
            return "not checked"
        if "not measured" in c:
            return "not measured"
        return "not compared" if c.startswith("not compared") else None
    if c in ("not checked", "couldn't check"):
        return c
    return "not compared" if c.startswith("not compared") else None


# ---- writing -------------------------------------------------------------------------------------------------------

BOLD = Font(bold=True)
WRAP = Alignment(wrap_text=True, vertical="top")
# layout ("the excel file looks crunched"): rules, a tall centred head row, air in every row, widths that
# fit what a column holds. Rules and type only: no fill (§4 check 1).
THIN = Side(style="thin", color="A6A6A6")
RULE = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
HEAD_RULE = Border(left=THIN, right=THIN, top=THIN, bottom=Side(style="medium", color="404040"))
HEAD_ALIGN = Alignment(wrap_text=True, horizontal="center", vertical="center")
LINE = Alignment(vertical="center")
CENTRE = Alignment(horizontal="center", vertical="center")
HEAD_HEIGHT, ROW_HEIGHT = 34, 20


def _head(ws, row, heads):
    for n, h in enumerate(heads, 1):
        c = ws.cell(row=row, column=n, value=h)
        c.font = BOLD
        c.alignment = HEAD_ALIGN
        c.border = HEAD_RULE
    ws.row_dimensions[row].height = HEAD_HEIGHT


def _rule(ws, first_row, last_row, ncols):
    for r in range(first_row, last_row + 1):
        for n in range(1, ncols + 1):
            ws.cell(row=r, column=n).border = RULE


def _head_width(head):
    """Room for a head on one line and its AutoFilter button: Excel wraps on width alone and draws the button over
    the text, so a head left to wrap near its width is clipped (seen in Excel 10-12)."""
    return len(str(head)) + 6


def _fit(ws, first_row, heads, floor=10, cap=80, fixed=None):
    """Each column wide enough for its longest value (to `cap`) and its head (_head_width); `fixed` overrides."""
    for n, h in enumerate(heads, 1):
        if fixed and h in fixed:
            w = fixed[h]
        else:
            longest = max([len(str(ws.cell(row=r, column=n).value or "")) for r in range(first_row, ws.max_row + 1)]
                          + [0])
            w = max(floor, min(longest + 2, cap), _head_width(h))
        ws.column_dimensions[get_column_letter(n)].width = w


def _review_colours(ws, ref):
    for word, colour, ink in REVIEW_WORDS:
        ws.conditional_formatting.add(ref, CellIsRule(operator="equal", formula=[f'"{word}"'], font=Font(color=ink),
                                                      fill=PatternFill("solid", start_color=colour, end_color=colour)))


# ---- the first sheet: their layout ----------------------------------------------

def _words(seg):
    return " ".join(w.capitalize() for w in seg.split("-"))


def page_labels(paths):
    """{path: the Page column's name}: the last segment in words; a generic last one (landing, index) keeps its parent;
    two pages with one name add their first segment, and any still shared fall back to the path itself."""
    def base(path):
        segs = [x for x in path.strip("/").split("/") if x]
        if not segs:
            return "Home"
        if segs[-1] in ("landing", "index") and len(segs) > 1:
            return f"{_words(segs[-2])} {_words(segs[-1])}"
        return _words(segs[-1])
    bases = {p: base(p) for p in paths}
    shared = [b for b in bases.values()]
    names = {p: (f"{b} ({p.strip('/').split('/')[0]})" if shared.count(b) > 1 and p.strip("/") else b)
             for p, b in bases.items()}
    taken = list(names.values())
    return {p: (p if taken.count(n) > 1 else n) for p, n in names.items()}


def _sheet_title(run_name, n):
    """Theirs reads "Batch 2 (14 pages)": the run name after " - ", with the count unless it already names pages."""
    rest = (run_name or "").partition(" - ")[2].strip()
    title = rest if rest and "page" in rest.lower() else f"{rest or 'Review'} ({n} pages)"
    return re.sub(r"[\\/*?:\[\]]", "-", title)[:31]


def _psi(url):
    return f"https://pagespeed.web.dev/analysis?url={urllib.parse.quote(url, safe='')}&form_factor=mobile"


NAVY, BLUE, LBLUE, ORANGE, YELLOW = "FF1F4E78", "FF2E75B6", "FF5B9BD5", "FFFFC000", "FFFFFF00"
_SOLID = lambda rgb: PatternFill("solid", fgColor=rgb)
_TINT = lambda theme, tint: PatternFill("solid", fgColor=Color(theme=theme, tint=tint))
PEACH = _TINT(9, 0.8)
T_HEAD = Font(name="Calibri", size=14, bold=True, color="FFFFFFFF")
T_BODY = Font(name="Calibri", size=14)
T_BOLD = Font(name="Calibri", size=14, bold=True)
T_LINK = Font(name="Calibri", size=14, color="FF0563C1", underline="single")
T_WRAP = Alignment(wrap_text=True, vertical="top")
T_MID = Alignment(wrap_text=True, horizontal="center", vertical="center")
T_BOX = Border(*(Side(style="thin", color="FFBFBFBF"),) * 4)
# their widths (a customer's weekly review workbook), by head
THEIR_WIDTHS = {"Page": 30, "Original URL": 66, "Migrated URL": 72, "Improvements made in migrated version": 50,
                "Scan date": 13, "Original Link": 9, "Original Performance": 19, "Original Accessibility": 20,
                "Migrated Link": 9, "Migrated Performance": 19, "Migrated Accessibility": 22, "Review Owner": 20,
                "Content": 16, "Images & Assets": 16, "Layout & Presentation": 19, "Responsive Behavior": 20,
                "Links, CTAs & Functionality": 23, "Performance Score": 19, "Accessibility": 22,
                "Migration Team Feedback Response/Status": 32}


def _their_sheet(ws, prow, view, pages, band, band_vals, links):
    """Their columns and heads, our band after Scan date, one row per listed page, their legend and Guidelines."""
    L = get_column_letter
    run_name = prow[0].get("run_name") if prow else ""
    customer = (run_name or "").partition(" - ")[0].strip() if " - " in (run_name or "") else "the customer"
    labels = page_labels([p["path"] for p in view["pages"]])
    # LEAVE-OUT-PAGES (PAGES-OUT-JS-OWNS): the page's run line, with what the reviewer left out, is the sheet's first
    # row, merged across the page's identity and our band, frozen with the heads so it shows on open; every row below
    # moves down by one (t). With no run line the sheet is laid out as before
    t = 1 if view.get("run_line") else 0

    def head(c0, r0, c1, r1, text, fill, font=T_HEAD):
        r0, r1 = r0 + t, r1 + t
        if (c0, r0) != (c1, r1):
            ws.merge_cells(start_row=r0, start_column=c0, end_row=r1, end_column=c1)
        ws.cell(row=r0, column=c0, value=text)
        for r in range(r0, r1 + 1):
            for c in range(c0, c1 + 1):
                x = ws.cell(row=r, column=c)
                x.fill, x.border, x.font, x.alignment = fill, T_BOX, font, T_MID

    names = ["Page", "Original URL", "Migrated URL", "Improvements made in migrated version", "Scan date"]
    for n, text in enumerate(names, 1):
        head(n, 1, n, 3, text, _SOLID(NAVY))
    b0, b1 = 6, 5 + len(band)
    head(b0, 1, b1, 1, "Applitools check (this run)", _SOLID(NAVY))
    head(b0, 2, b1, 2, "filled by Applitools and this tool; not a review verdict", _SOLID(LBLUE),
         Font(name="Calibri", size=12, bold=True, color="FFFFFFFF"))
    for n, text in enumerate(band, b0):
        head(n, 3, n, 3, text, _SOLID(NAVY))
    names += band
    p0 = b1 + 1
    head(p0, 1, p0 + 5, 1, "Performance Scores", _SOLID(BLUE))
    for k, side in enumerate(("Original", "Migrated")):
        head(p0 + 3 * k, 2, p0 + 3 * k + 2, 2, side, _SOLID(LBLUE))
        for j, text in enumerate(("Link", "Performance", "Accessibility")):
            head(p0 + 3 * k + j, 3, p0 + 3 * k + j, 3, text, _SOLID(NAVY))
            names.append(f"{side} {text}")
    owner = p0 + 6
    head(owner, 1, owner, 2, "Assigned by", _SOLID(YELLOW), Font(name="Calibri", size=14, bold=True, color="FFFF0000"))
    head(owner, 3, owner, 3, "Review Owner", _SOLID(NAVY))
    names.append("Review Owner")
    c0 = owner + 1
    head(c0, 1, c0 + len(REVIEWER_COLS) - 1, 1, f"Review By {customer}", _TINT(2, -0.5))
    for n, text in enumerate(REVIEWER_COLS, c0):
        head(n, 2, n, 3, text, _TINT(2, -0.75))
    names += REVIEWER_COLS
    v0 = c0 + len(REVIEWER_COLS)
    head(v0, 1, v0 + 5, 1, "Validation Notes with Screenshots of issues/gaps found", _SOLID(BLUE))
    for k in range(6):
        head(v0 + k, 2, v0 + k, 3, f"Reviewer {k + 1}", _SOLID(NAVY))
        names.append(f"Reviewer {k + 1}")
    fb = v0 + 6
    head(fb, 1, fb, 3, "Migration Team Feedback Response/Status", _SOLID(ORANGE),
         Font(name="Calibri", size=16, bold=True, color="FFFFFFFF"))
    names.append("Migration Team Feedback Response/Status")
    for r, h in ((1, 24), (2, 24), (3, 35.5)):
        ws.row_dimensions[r + t].height = h

    scan = None
    if prow and prow[0].get("run_started"):
        try:
            scan = datetime.datetime.fromisoformat(prow[0]["run_started"].replace("Z", "+00:00"))
            scan = scan.astimezone(datetime.timezone.utc).replace(tzinfo=None, hour=0, minute=0, second=0,
                                                                  microsecond=0)
        except ValueError:
            scan = None

    def put(r, n, value, align=T_WRAP, link=None, fill=None):
        c = ws.cell(row=r + t, column=n, value=value)
        c.font, c.alignment, c.border = T_BODY, align, T_BOX
        if link:
            c.hyperlink, c.font = link, T_LINK
        if fill:
            c.fill = fill
        return c

    col = {h: n for n, h in enumerate(names, 1)}
    for r, vp in enumerate(view["pages"], 4):
        p = pages[vp["path"]]
        prod, mig = p.get("production_url") or "not recorded", p.get("migrated_url") or "not recorded"
        put(r, 1, labels[vp["path"]])
        put(r, 2, prod, link=prod if prod.startswith("http") else None)
        put(r, 3, mig, link=mig if mig.startswith("http") else None)
        put(r, 4, None)
        put(r, 5, scan if scan else "not recorded", T_MID).number_format = "d-mmm-yy"
        for h in band:
            v = band_vals[r - 4].get(h)
            link = links[r - 4].get(h)
            put(r, col[h], v, T_WRAP if h == "Result" else T_MID, link=link)
        for side, url in (("Original", prod), ("Migrated", mig)):
            put(r, col[f"{side} Link"], "PSI ↗" if url.startswith("http") else "not recorded", T_MID,
                link=_psi(url) if url.startswith("http") else None)
            put(r, col[f"{side} Performance"], None, T_MID)
            put(r, col[f"{side} Accessibility"], None, T_MID)
        put(r, owner, None, fill=PEACH)
        for h in REVIEWER_COLS:
            put(r, col[h], "Not Started", T_MID)
        for k in range(6):
            put(r, v0 + k, None)
        put(r, fb, None, fill=PEACH)
        ws.row_dimensions[r + t].height = 42.75
    last = 3 + len(view["pages"])

    if last >= 4:
        ref = f"{L(c0)}{4 + t}:{L(c0 + len(REVIEWER_COLS) - 1)}{last + t}"
        dv = DataValidation(type="list", formula1='"' + ",".join(w for w, *_ in REVIEW_WORDS) + '"', allow_blank=True)
        ws.add_data_validation(dv)
        dv.add(ref)
        _review_colours(ws, ref)
    leg = len(names) + 1
    put(4, leg, "Validation status legend", T_MID).font = T_BOLD
    for r, (word, colour, ink) in enumerate(REVIEW_WORDS, 5):
        c = put(r, leg, word, T_MID, fill=_SOLID("FF" + colour))
        c.font = Font(name="Calibri", size=14, color="FF" + ink)
    if t:
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=b1)
        c = ws.cell(row=1, column=1, value=str(view["run_line"]))
        c.font, c.alignment = T_BOLD, T_WRAP
        ws.row_dimensions[1].height = 42.75
    ws.freeze_panes = f"B{4 + t}"
    ws.auto_filter.ref = f"A{3 + t}:{L(len(names))}{max(last, 3) + t}"

    row23 = {m.min_col for m in ws.merged_cells.ranges if m.min_row == 2 + t and m.max_row == 3 + t and m.min_col == m.max_col}
    for h, n in col.items():
        w = THEIR_WIDTHS.get(h, 30 if h.startswith("Reviewer ") else 0)
        if h in band or h.startswith("Applitools ") or h in ("Original URL", "Migrated URL"):
            longest = max([len(str(ws.cell(row=r + t, column=n).value or "")) for r in range(4, last + 1)] + [0])
            w = max(w, min(longest + 2, 80), 12)
        own = ws.cell(row=3 + t, column=n).value or (ws.cell(row=2 + t, column=n).value if n in row23 else None)
        if own and not isinstance(ws.cell(row=3 + t, column=n), MergedCell) or n in row23:
            # a one-column head on rows 2-3 sits on one line beside the AutoFilter button (theirs has none): 14pt bold
            # is ~1.6 default characters a letter, plus the button (1.3 still clipped "Performance" in Excel 10-12)
            w = max(w, math.ceil(len(own) * 1.6) + 7)
        ws.column_dimensions[L(n)].width = w
    ws.column_dimensions[L(leg)].width = 24

    # their Review Guidelines block, below the pages
    g = last + 2

    def band_row(row, text, fill, c1=4):
        row += t
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=c1)
        c = ws.cell(row=row, column=1, value=text)
        c.fill, c.font, c.alignment = fill, T_BOLD, T_WRAP
        ws.row_dimensions[row].height = 24

    def pair(row, a, b, h=42.75):
        put(row, 1, a).font = T_BOLD
        put(row, 2, b)
        ws.row_dimensions[row + t].height = h

    band_row(g, "Review Guidelines", _TINT(9, 0.6))
    band_row(g + 2, "Review Timeline", _TINT(5, 0.8), 2)
    pair(g + 3, "Feedback requested by (on date):", None)
    pair(g + 4, f"Feedback requested from {customer} (on date):", None)
    band_row(g + 6, f"What we would like {customer} to review", _TINT(5, 0.8), 2)
    pair(g + 7, "For the pages listed:", "Review the migrated experience against the current/original page, with "
                                         "particular focus on:")
    sizes = {}
    for vp in view["pages"]:
        p = pages[vp["path"]]
        for k in sorted(x[:-len("_width")] for x in p if x.endswith("_width")):
            if str(p.get(f"{k}_width") or "").isdigit():
                sizes.setdefault(f"{p[k + '_width']}px ({k})", None)
    pair(g + 8, "Screen sizes this run captured:", (", ".join(sizes) + "; the same width on both sites") if sizes
         else "no capture")
    guide = [("Content:", "Validate that the expected content has been migrated and is accurate/complete."),
             ("Images & Assets:", "Validate that the correct images, videos, and assets are displayed."),
             ("Layout & Presentation:", "Review overall page structure, content placement, spacing, and visual "
                                        "presentation."),
             ("Responsive Behavior:", "Validate that pages render and behave correctly across the screen sizes above."),
             ("Links, CTAs & Functionality:", "Validate links, buttons, and navigation points, and highlight anything "
                                              "that does not behave as expected."),
             ("Migration differences (logged in the Validation Notes columns):", "Call out any differences from the "
              "current site that should be addressed before finalization."),
             ("Applitools check (this run):", OTHER_DEFS["Applitools check (this run)"] + " Open goes to the page's "
              "step in Applitools.")]
    for i, (a, b) in enumerate(guide):
        pair(g + 10 + i, a, b, 61.75 if len(b) > 90 else 42.75)
    band_row(g + 11 + len(guide), f"What {customer} should not review in this batch", _TINT(5, 0.8), 2)
    pair(g + 12 + len(guide), None, None)


_FORMULA_LEAD = ("=", "+", "-", "@", "\t", "\r")


def _as_text(wb):
    """Formula injection guard: this workbook writes no formulas, so any string cell that a spreadsheet could read as
    one (a leading = + - @ tab or CR) is stored as an explicit string. The reader sees the text exactly as typed."""
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for c in row:
                if isinstance(c.value, str) and c.value.startswith(_FORMULA_LEAD):
                    c.data_type = "s"


def build(page_dir, view):
    """The workbook's bytes for `view` over the review built in `page_dir` (see the module doc)."""
    prow = _csv(page_dir, "pages.csv")
    pages = {p["page"]: p for p in prow}
    issues = {i["id"]: i for i in _csv(page_dir, "issues.csv")}
    if isinstance(view, dict) and isinstance(view.get("pages"), list):
        view = {**view, "pages": [{**p, "state": legacy_state(p["state"])}
                                  if isinstance(p, dict) and isinstance(p.get("state"), str) else p
                                  for p in view["pages"]]}
    layers, listed_under = _check(view, pages, issues)
    shown = [(k, head, col, checks) for k, head, col, checks in LAYERS if layers.get(k)]
    sizes = [k[:-len("_applitools_link")] for k in (prow[0] if prow else {}) if k.endswith("_applitools_link")]
    listed = [p["path"] for p in view["pages"]]
    open_ids = [issues[i["id"]] for i in view["issues"] if i["status"] == "Open"]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = _sheet_title(prow[0].get("run_name") if prow else "", len(view["pages"]))
    a11y_cells = {}

    # -- the first sheet (their layout): our band's values, page by page, in the view's order
    band = ["Result", "Needs a look"] + [h for _, h, _, _ in shown]
    if layers.get("a11y"):
        band.append("Accessibility result")
    band += [f"Applitools {s}" for s in sizes]
    band_vals, links = [], []
    for vp in view["pages"]:
        p, state = pages[vp["path"]], vp["state"]
        vals = {"Result": f"{state} · Applitools: {p.get('applitools_status') or 'not reported'}",
                "Needs a look": "No" if state in SETTLED else "Yes"}
        link = {}
        for k, head, col, _ in shown:
            word = _not_run(k, p.get(col), state)
            vals[head] = word if word else sum(1 for i in open_ids if listed_under[i["id"]] == k
                                               and p["page"] in i["page_paths"].split())
            if not word and k == "layout" and f"({PARTIAL})" in (p.get(col) or ""):
                vals[head] = f"{vals[head]} ({PARTIAL})"   # the limit stays beside the count
        if layers.get("a11y"):
            cell = p.get("Accessibility") or "not checked"
            vals["Accessibility result"] = cell
            a11y_cells[cell] = None
        for s in sizes:
            url = p.get(f"{s}_applitools_link") or "no capture"
            vals[f"Applitools {s}"] = "Open" if url.startswith("http") else url
            if url.startswith("http"):
                link[f"Applitools {s}"] = url
        band_vals.append(vals)
        links.append(link)
    _their_sheet(ws, prow, view, pages, band, band_vals, links)

    # -- Issues
    wi = wb.create_sheet("Issues")
    # With a link-check issue listed, each row carries issues.csv's state and the answers
    # by the computer that built the file -- the seen and now answers with their times ("none" where it holds none)
    answers = [(k, h) for k, h in LINK_STATE_HEADS] if any(issues[vi["id"]].get("source") == "link check"
                                                           for vi in view["issues"]) else []
    iheads = ["ID", "Issue", "Type", "Check", "Pages", "Which pages", "Status", *(h for _, h in answers), "Reviewer notes"]
    _head(wi, 1, iheads)
    for r, vi in enumerate(view["issues"], 2):
        i = issues[vi["id"]]
        on = [path for path in listed if path in set(i["page_paths"].split())]
        which = "every listed page" if len(on) == len(listed) else "; ".join(on)   # one line, however many pages
        status = vi["status"] + (f" (marked by {vi['by']})" if vi["status"] == "Not a problem" and vi.get("by") else "")
        wi.row_dimensions[r].height = ROW_HEIGHT
        for n, v in enumerate([i["id"], i["issue"], i.get("type") or "not recorded", i["check"], len(on), which,
                               status, *(i.get(k) or "none" for k, _ in answers), None], 1):
            c = wi.cell(row=r, column=n, value=v)
            c.alignment = CENTRE if iheads[n - 1] in ("Pages", "Check") else LINE
    wi.freeze_panes = "B2"
    wi.auto_filter.ref = f"A1:{get_column_letter(len(iheads))}{max(1 + len(view['issues']), 1)}"
    _rule(wi, 1, 1 + len(view["issues"]), len(iheads))
    _fit(wi, 2, iheads, fixed={"Which pages": 60, "Reviewer notes": 60})

    # -- Marks: one row per page mark, with who made it and when, as the page sent them; a mark saved
    # before marks kept their own signer reads "name not given" / "time not recorded". Only when the view sends marks, so a
    # view without any keeps R-19's four sheets. MARK-BY-AT: a page mark put back to open is a row
    # of its own, Status "Reopened", By and At who reopened it and when, Earlier mark the mark it lifted.
    # EXCEL-AREA-MARKS: so is every area (box) mark and area reopen, its Area cell naming the box
    marks = [m for m in (view.get("marks") or []) if isinstance(m, dict) and m.get("id") in issues]
    if marks:
        wm = wb.create_sheet("Marks")
        mheads = ["ID", "Issue", "Page", "Area", "Status", "By", "At", "Earlier mark"]
        _head(wm, 1, mheads)

        def _sig(by, at):
            return f"{f'by {by}' if by else 'name not given'} · {at or 'time not recorded'}"

        for r, m in enumerate(marks, 2):
            status = str(m.get("status") or "Not a problem")
            was = m.get("was") if isinstance(m.get("was"), dict) else None
            earlier = f"Not a problem, {_sig(was.get('by'), was.get('at'))}" if status == "Reopened" and was is not None else None
            # EXCEL-AREA-MARKS: an area mark names its area; a page mark reads Whole page
            for n, v in enumerate([m["id"], issues[m["id"]]["issue"], str(m.get("path") or ""),
                                   str(m.get("area") or "Whole page"), status,
                                   str(m.get("by") or "name not given"), str(m.get("at") or "time not recorded"), earlier], 1):
                wm.cell(row=r, column=n, value=v).alignment = LINE
        wm.freeze_panes = "B2"
        _rule(wm, 1, 1 + len(marks), len(mheads))
        _fit(wm, 2, mheads)

    # -- Definitions
    wd = wb.create_sheet("Definitions")
    _head(wd, 1, ["Word", "What it means", "Chosen by"])
    rows = [(w, d, "this tool (the review page's result)") for w, d in STATE_DEFS.items()]
    rows += [(w, d, "Applitools") for w, d in STATUS_DEFS.items()]
    rows += [("Applitools: <status>", "Beside a page's result: Applitools' own status for the page, as read when the "
              "run's data was fetched. Where screen sizes differ, each is named, separated by /.", "Applitools")]
    rows += [(w, d, "this tool") for w, d in OTHER_DEFS.items()]
    rows += [(w, d, "this tool (an issue count's place)") for w, d in COUNT_DEFS.items()]
    if answers:
        rows += [(w, d, "this tool's live link check") for w, d in LINK_STATE_DEFS.items()]
    for cell in a11y_cells:
        d = a11y_definition(cell)
        if d is None:
            raise ViewError(f"The accessibility result {cell!r} is not a word this workbook defines.")
        rows.append((cell, d, "this tool's accessibility check (Lighthouse)"))
    for s in {s for p in view["pages"] for s in (pages[p["path"]].get("applitools_status") or "").split(" / ")}:
        if s and s not in STATUS_DEFS:
            rows.append((s, "Applitools' status for the page, as Applitools gave it; this workbook does not define "
                            "it further.", "Applitools"))
    legend = len(rows) + 2
    for w, *_ in REVIEW_WORDS:
        rows.append((w, {"Not Started": "No reviewer has started this category for the page.",
                         "In Review": "A reviewer is working on this category for the page.",
                         "Validated": "A reviewer checked this category for the page and found it right.",
                         "Gaps Found": "A reviewer checked this category for the page and found something to fix."}[w],
                     "chosen by a reviewer"))
    for r, row in enumerate(rows, 2):
        for n, v in enumerate(row, 1):
            wd.cell(row=r, column=n, value=v).alignment = WRAP
    _rule(wd, 1, 1 + len(rows), 3)
    _review_colours(wd, f"A{legend}:A{legend + len(REVIEW_WORDS) - 1}")
    for n, w in enumerate([40, 100, 32], 1):
        wd.column_dimensions[get_column_letter(n)].width = w

    # -- About
    wa = wb.create_sheet("About")
    p0 = prow[0] if prow else {}
    left = view.get("left_out") or {}
    pages_out = [e for e in (view.get("pages_out") or []) if isinstance(e, dict) and e.get("path")]
    off = [LAYER_WORD[k] for k, *_ in LAYERS if not layers.get(k)]
    about = [
        ("Run", p0.get("run_id") or "not recorded"),
        ("Run name", p0.get("run_name") or "not recorded"),
        ("Ran", p0.get("run_started") or "not recorded"),
        ("Data fetched", p0.get("run_fetched") or "not recorded"),
        ("Production site", p0.get("production_host") or "not recorded"),
        ("Migrated site", p0.get("migrated_host") or "not recorded"),
        ("Applitools' run status", p0.get("run_applitools_status") or "not reported"),
        ("Tool version", _build_stamp(page_dir)),
        ("Locked copy", "Saved with a locked copy" if view.get("locked") else "Not saved with a locked copy"),
        ("Show layers selected", ", ".join(LAYER_WORD[k] for k, *_ in LAYERS if layers.get(k)) or "none"),
        ("Show layers left out", ", ".join(off) or "none"),
        ("Layout drift threshold", _layout_threshold(page_dir)),
        (NOTES_WORD, "always shown" if layers.get("notes", True) else "not shown"),
        ("Level", str(view.get("level") or "not recorded")),
        ("Pages listed", len(view["pages"])),
        ("Issues listed", len(view["issues"])),
        ("Pages the view left out", left.get("pages", 0)),
        ("Issues the view left out", left.get("issues", 0)),
        ("Every row", "pages.csv and issues.csv keep every page and issue of the run; this workbook holds only what "
                      "the view it was made from shows.") if not pages_out else
        ("Every row", f"pages.csv and issues.csv keep every page and issue kept in review; "
                      f"{len(pages_out)} page{'' if len(pages_out) == 1 else 's'} left out by the reviewer "
                      f"{'is' if len(pages_out) == 1 else 'are'} listed below; this workbook holds only what the view "
                      "it was made from shows."),
    ]
    if pages_out:
        about.append(("Pages in the run", len(prow)))
        about.append(("Pages left out by the reviewer", len(pages_out)))
        for e in pages_out:
            about.append(("Left out by the reviewer", " · ".join(
                [str(e.get("path")), str(e.get("by") or "name not given"), str(e.get("at") or "time not recorded")]
                + ([str(e["why"])] if e.get("why") else []))))
    for r, (k, v) in enumerate(about, 1):
        wa.cell(row=r, column=1, value=k).font = BOLD
        wa.cell(row=r, column=2, value=v).alignment = WRAP
    wa.column_dimensions["A"].width = 28
    wa.column_dimensions["B"].width = 90

    _as_text(wb)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def filename(prefix, locked=False):
    """The download's name, beside the locked HTML's (sealed.name_for)."""
    return f"migration-check-{prefix}{'-final' if locked else ''}.xlsx"
