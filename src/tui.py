"""Full-screen menu: arrow keys, a highlighted row, Enter to open.

`curses` is in the standard library, so this adds no dependency and cannot fail to
install. It is a DRIVER over `menu.py` -- it owns the screen and the keystrokes, and
takes every value and every word from `menu` and `index_page`. It computes nothing.

The colour rule is `status_style`'s and is not re-decided here: did-not-run is grey,
unresolved is yellow, an unrecognised status is cyan. A menu that colours aborted red
teaches the reader the opposite of what the PDF teaches.

`menu.py` keeps the plain-text path. This is the front end; that is the fallback, and
the one that runs when there is no terminal at all.

Making records never leaves the screen (the menu "should not just vomit output that
trashes the clean look of the menu with a hit return to continue"). `report.py` runs as a child with
its whole output in a log file under `out/.menu-logs/`, while the menu shows a spinner and Esc
cancels. The honesty rule is unchanged -- report.py's warnings reach the operator VERBATIM, never
paraphrased by a menu -- and is kept two ways: the Applitools status and Record verdict lines are
quoted from the log word for word, and the whole log is one key away (`l`) in the menu's own viewer,
which opens by itself whenever report.py exits non-zero.

Enter is routed by run kind: a custom flow (`is_custom_flow`) has one file, its execution record, so Enter
opens it -- made first if missing -- with no action screen and no files screen, and its legend offers g and
l in place of p and s. Every other run gets the action screen; the review page line and
s, f and e only on a URL-list run (`opens_review_page`).
"""
import curses
import glob
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import index_page as ip
import results_list as rl
import review_launch
import menu_choices
import menu_help
import sealed
import menu as _menu
import proc_compat
import status_style as ss

# curses colour pair ids, in the order `_init_colours` registers them.
_PAIR = {"green": 1, "red": 2, "yellow": 3, "grey62": 4, "cyan": 5}
_HEAD, _SEL, _DIM = 6, 7, 8


def _init_colours():
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(_PAIR["green"], curses.COLOR_GREEN, -1)
    curses.init_pair(_PAIR["red"], curses.COLOR_RED, -1)
    curses.init_pair(_PAIR["yellow"], curses.COLOR_YELLOW, -1)
    # grey62 -> the terminal's own dim. No bespoke colour: the point is that it does
    # not read as a verdict, not that it is a particular shade.
    curses.init_pair(_PAIR["grey62"], curses.COLOR_WHITE, -1)
    curses.init_pair(_PAIR["cyan"], curses.COLOR_CYAN, -1)
    curses.init_pair(_HEAD, curses.COLOR_CYAN, -1)
    curses.init_pair(_SEL, curses.COLOR_BLACK, curses.COLOR_CYAN)
    curses.init_pair(_DIM, curses.COLOR_WHITE, -1)


def _attr_for(status):
    style = ss.style_for(status)
    attr = curses.color_pair(_PAIR.get(style, _PAIR["cyan"]))
    if style == "grey62":
        attr |= curses.A_DIM
    else:
        attr |= curses.A_BOLD
    return attr


# What a keystroke MEANS, so both screens share one vocabulary and neither re-decides
# which byte is "down".
UP, DOWN, TOP, BOTTOM, PAGE_UP, PAGE_DOWN, ENTER, BACK, QUIT, GENERATE, INDEX, \
    REFRESH, FILES, STOP, FINALIZE, PACKAGE, LOG, NONE = (
        "up", "down", "top", "bottom", "page_up", "page_down", "enter", "back", "quit",
        "generate", "index", "refresh", "files", "stop", "finalize", "package", "log", "none")
# The Make screen's two: right changes a value everywhere it is read; left does only through `read_make_key`,
# since left is BACK on every other screen.
LEFT, RIGHT = "left", "right"
# The search field's own two: `/` opens it from the list, Backspace edits inside it.
SEARCH, BACKSPACE = "search", "backspace"
# `?` on every screen: the help document, opened at that screen's section (`_help`).
HELP = "help"
#: Every legend offers it just before `q quit` (the bar gains `? help` and loses no key).
_HELP_PAIR = ("?", "help")

#: The only documentation this screen has, so it names every key that does something and
#: no key that does not. `a` was removed from both at once: Enter now opens the file list
#: it used to, and a binding the footer does not mention is worse than no binding.
#: (key, label) pairs rather than one string, because a flat string cannot be
#: coloured: the abbreviation and its meaning are fused in it, and a reader scanning
#: for "which key opens this" is hunting the abbreviation. A `None` key is a plain
#: segment, not a binding -- the position counter is not something you can press.
LIST_KEYS = (("\u2191\u2193", "{pos}"), ("\u23ce", "open"), ("p", "files"), ("s", "stop"),
             ("r", "refresh"), ("i", "index"), ("/", "search"), _HELP_PAIR, ("q", "quit"))
# `/ search` took the columns "move" held: the arrows now carry the position
# ("\u2191\u2193 3/12"), which says both what they do and where you are. With "move" kept the legend
# measured 85 columns at a 3-digit position and clipped `q quit` on an 80-column terminal.
# PgUp/PgDn and < > still page and jump; they left the legend because it measured 120 columns
# once Enter, p and s joined it, which clips on an 80-column terminal.

#: The artifacts screen's own legend. It lived as an inline string at its one call
#: site, which is how it drifted out of step with this list.
ARTIFACT_KEYS = (("\u2191\u2193", "move"), ("\u23ce", "open"),
                 ("g", "make records"), ("f", "save locked copy"), ("e", "zip"), ("l", "log"), ("b", "back"),
                 _HELP_PAIR, ("q", "quit"))

#: A run with no review page -- a custom flow, or a run whose bundle cannot say what it is -- has no server
#: to stop, no locked copy and no zip, so its legends do not offer s, f or e.
FLOW_LIST_KEYS = tuple(p for p in LIST_KEYS if p[0] != "s")
FLOW_ARTIFACT_KEYS = tuple(p for p in ARTIFACT_KEYS if p[0] not in ("f", "e"))
#: A custom-flow row: its one file is the execution record, so Enter opens it, g makes it again,
#: l shows the last report.py output, and there is no p (no file list) and no s (no server).
RECORD_ONLY_KEYS = (("\u2191\u2193", "{pos}"), ("\u23ce", "open"), ("g", "remake"), ("l", "log"),
                    ("r", "refresh"), ("i", "index"), ("/", "search"), _HELP_PAIR, ("q", "quit"))

#: The log viewer's and the run's action screen's legends.
LOG_KEYS = (("\u2191\u2193", "scroll"), ("PgUp PgDn", "page"), ("b", "back"), _HELP_PAIR, ("q", "quit"))
MAKE_KEYS = (("\u2191\u2193", "move"), ("\u2190\u2192", "change"), ("\u23ce", "make"), ("b", "back"), _HELP_PAIR,
             ("q", "quit"))
ACTION_KEYS = (("\u2191\u2193", "move"), ("\u23ce", "do it"), ("l", "log"), ("b", "back"), _HELP_PAIR, ("q", "quit"))
#: The help's own legend: inside it `?`, `b` and Esc all close it.
HELP_KEYS = (("\u2191\u2193", "scroll"), ("PgUp PgDn", "page"), ("b", "back"), ("q", "quit"))

#: The run's action screen: Enter on a run offers these, in this order for every run.
OPEN_RECORD, OPEN_RESULTS, OPEN_REVIEW, ALL_FILES, REMAKE = "record", "results", "review", "all-files", "remake"
ACTION_LABELS = {OPEN_RECORD: "Open the execution record (PDF)", OPEN_RESULTS: "Open the results page (HTML)",
                 OPEN_REVIEW: "Open the review page", ALL_FILES: "All files\u2026",
                 REMAKE: "Make the records again"}
#: Which of the run's files each open line means, by `index_page`'s own label for it.
_ACTION_ARTIFACT = {OPEN_RECORD: "Execution record", OPEN_RESULTS: "Triage view"}


def _test_kinds(bundle):
    from execution_report import shapes_of_tests
    return shapes_of_tests(bundle)


def opens_review_page(bundle):
    """True only for a run the review page is built for: a URL-list run (the site-migration shape -- pages compared
    across hosts). the server "does make sense for the url tests like for [the customer], but was
    confusing when I opened the custom flow".

    The signal is the one the execution record already uses (`execution_report.run_shape`'s first rule):
    Applitools reports each test's type, url_list_test or custom_flow_test, in run.result.tests. Every test
    must be a URL-list test; a custom flow, a mixed run, an unknown type, or a bundle that names no type at
    all is NOT one -- never the server on a guess. `run_shape`'s step-type inference is deliberately not
    borrowed: with no rows to read it answers "site-scan", the wrong default here."""
    kinds = _test_kinds(bundle)
    return bool(kinds) and all(k == "site-scan" for k in kinds)


#: The mirror rule ("custom flows only should have Execution record and not the others"): true
#: only when every test is a custom flow. Such a run has one file, so Enter opens it -- no action screen, no files
#: screen. Defined beside TEST_TYPE_SHAPE in execution_report so report.py and index_page apply the same rule.
from execution_report import is_custom_flow  # noqa: E402


def kind_words(bundle):
    """The action screen's header words for the run's kind: "Custom flow, 1 test", "URL list, 2 tests"."""
    kinds = _test_kinds(bundle)
    if not kinds:
        return "kind not recorded"
    n = f"{len(kinds)} test{'s' if len(kinds) != 1 else ''}"
    if all(k == "site-scan" for k in kinds):
        return f"URL list, {n}"
    if all(k == "custom-flow" for k in kinds):
        return f"Custom flow, {n}"
    return f"Mixed, {n}"


_KIND_CACHE = {}


def run_kind(run, out_dir):
    """(has a review page, header words) for a row, read from its bundle once per file version. A run only
    listed (no bundle here) cannot say, so it has no review page until it is fetched."""
    return _kind(run, out_dir)[:2]


def _kind(run, out_dir):
    """(has a review page, header words, is a custom flow), cached per file version."""
    if not (getattr(run, "on_disk", False) and getattr(run, "bundle", None)):
        return False, "not fetched yet", False
    path = os.path.join(out_dir, run.bundle)
    try:
        stamp = os.stat(path).st_mtime_ns
    except OSError:
        return False, "kind not recorded", False
    hit = _KIND_CACHE.get(path)
    if hit and hit[0] == stamp:
        return hit[1]
    import json
    try:
        with open(path, encoding="utf-8") as f:
            bundle = json.load(f)
        answer = (opens_review_page(bundle), kind_words(bundle), is_custom_flow(bundle))
    except (OSError, ValueError):
        answer = (False, "kind not recorded", False)
    _KIND_CACHE[path] = (stamp, answer)
    return answer


def is_flow_row(run, out_dir):
    """A row whose bundle is here and is a custom flow. A run only listed cannot say, so it is not one."""
    return _kind(run, out_dir)[2]


def has_review_page(run, out_dir):
    return run_kind(run, out_dir)[0]


def action_rows(review):
    """The action screen's lines. Same order for every run; the review page line only for a run that has one."""
    return [a for a in (OPEN_RECORD, OPEN_RESULTS, OPEN_REVIEW, ALL_FILES, REMAKE) if review or a != OPEN_REVIEW]


def default_action(rows, review):
    """Where the cursor starts: the review page for a URL run (D-27: its finalized HTML is the migration
    deliverable), the execution record for everything else."""
    return rows.index(OPEN_REVIEW if review else OPEN_RECORD)


def artifact_for(run, action):
    want = _ACTION_ARTIFACT.get(action)
    return next((a for a in run.artifacts if want and a.label.startswith(want)), None)


def needs_records(run, action):
    """Make the records before this action? Only for REMAKE, or an open line whose file is not here yet.
    A file that exists is opened as it is: report.py re-reads the run from Applitools into a new bundle every
    time, so regenerating silently would change the record under the reader."""
    if action == REMAKE:
        return True
    return action in _ACTION_ARTIFACT and artifact_for(run, action) is None


def list_keys(review, flow=False):
    if flow:
        return RECORD_ONLY_KEYS
    return LIST_KEYS if review else FLOW_LIST_KEYS


def artifact_keys(review):
    return ARTIFACT_KEYS if review else FLOW_ARTIFACT_KEYS


def list_action(act, review, flow=False):
    """What a key does on the selected row: `s` means nothing on a row with no review page. On a custom-flow row
    `p` means nothing (its one file is what Enter opens) and `g` and `l` act; on any other row g and l are the
    action and files screens' keys, not the list's."""
    if flow:
        return NONE if act in (FILES, STOP) else act
    if act in (GENERATE, LOG) or (not review and act == STOP):
        return NONE
    return act


def files_action(act, review):
    """What a key does on a run's files screen. f and e are review-page work: nothing on a run without one."""
    if not review and act in (FINALIZE, PACKAGE):
        return NONE
    return act


_STATUS_PREFIXES = ("Applitools status:", "Record verdict:")


def report_status_lines(text):
    """report.py's own "Applitools status: …" and "Record verdict: …" lines, word for word.

    report.py wraps each at 92 columns with its continuation indented two deeper; the pieces are
    rejoined with one space, which is exactly the paragraph report.py wrapped. Nothing is reworded."""
    out, cur, indent = [], None, None
    for line in text.splitlines():
        body = line.lstrip()
        lead = len(line) - len(body)
        if cur is not None and body and lead > indent:
            cur += " " + body.strip()
            continue
        if cur is not None:
            out.append(cur)
            cur = None
        if body.startswith(_STATUS_PREFIXES):
            cur, indent = body.strip(), lead
    if cur is not None:
        out.append(cur)
    return out


def log_path(out_dir, key, when=None):
    """Where one report.py run's output goes: out/.menu-logs/<bundle key>-<UTC>.log."""
    when = when or datetime.now(timezone.utc)
    return os.path.join(out_dir, ".menu-logs", f"{key}-{when.strftime('%Y%m%dT%H%M%SZ')}.log")


def latest_log(out_dir, key):
    """The newest log for this key, or None. The UTC stamp sorts as text."""
    found = sorted(glob.glob(os.path.join(glob.escape(out_dir), ".menu-logs", glob.escape(key) + "-*Z.log")))
    return found[-1] if found else None


def scroll(top, act, count, page):
    """The log viewer's first visible line. Clamped so the last page is full and never past the end."""
    last = max(0, count - page)
    step = max(1, page)
    top = {UP: top - 1, DOWN: top + 1, PAGE_UP: top - step, PAGE_DOWN: top + step,
           TOP: 0, BOTTOM: last}.get(act, top)
    return min(max(0, top), last)

#: The sealed-or-editable screen's legend. Shown only when a run HAS a sealed copy.
CHOICE_KEYS = (("\u2191\u2193", "move"), ("\u23ce", "open"), ("b", "back"), _HELP_PAIR, ("q", "quit"))


class Choice:
    """One row of the sealed-or-editable screen: its words, and the sealed copy it opens, or
    None for the editable review page."""
    __slots__ = ("label", "sealed")

    def __init__(self, label, sealed_copy):
        self.label, self.sealed = label, sealed_copy


def choice_rows(copies):
    """The screen's rows: every sealed copy, newest first as `sealed.list_sealed` gives them, then
    the editable page LAST. Pure, so the order is pinned without a terminal."""
    rows = [Choice(sealed.describe(s), s) for s in copies]
    rows.append(Choice("Editable review page · built and served now; notes read live from Applitools, "
                       "marks and notes can change", None))
    return rows


def choice_default(rows):
    """Where the cursor opens: on the newest sealed copy. The screen exists only when one does."""
    return 0


def read_key(win, left=BACK):
    """One keystroke, normalised. `left` is what the left arrow means: BACK on every screen but the Make screen.

    `keypad(True)` should turn an arrow into KEY_UP/KEY_DOWN, and usually does. It does
    not always: driven through a pty the escape sequence arrived as three separate reads
    and every arrow was lost. So a bare ESC is followed up by hand -- `[` then `A`/`B` --
    and the app decodes what curses did not.

    ESC ALONE (no `[` or `O` follows within the read window) means BACK, never QUIT: it is
    the first byte of every arrow, so a mistimed press can still deliver a lone ESC when
    the rest of the sequence has not arrived yet. Binding that to QUIT once closed the
    whole menu on an ordinary arrow keystroke -- unrecoverable, the operator's place was
    gone. BACK is the same mistake with a harmless outcome: worst case a slow arrow bumps
    the screen back a level, and the operator presses Enter again. QUIT stays on its own
    key and nothing else reaches it.
    """
    k = win.getch()
    if k == 27:
        win.nodelay(True)
        try:
            nxt = win.getch()
            if nxt in (ord("["), ord("O")):
                final = win.getch()
                if final == ord("A"):
                    return UP
                if final == ord("B"):
                    return DOWN
                if final == ord("D"):
                    return left
                if final == ord("C"):
                    return RIGHT
                if final in (ord("H"), ord("1")):
                    return TOP
                if final in (ord("F"), ord("4")):
                    return BOTTOM
                if final in (ord("5"), ord("6")):
                    # `ESC [ 5 ~`. The tilde is consumed so it cannot arrive on its own
                    # and be read as an unrelated keystroke.
                    win.getch()
                    return PAGE_UP if final == ord("5") else PAGE_DOWN
            elif nxt == -1:
                # Nothing followed within the window -- a real, standalone ESC press,
                # not the lead byte of a sequence still arriving.
                return BACK
        finally:
            win.nodelay(False)
        return NONE
    if k in (curses.KEY_UP, ord("k")):
        return UP
    if k in (curses.KEY_DOWN, ord("j")):
        return DOWN
    if k in (curses.KEY_ENTER, 10, 13):
        return ENTER
    if k == curses.KEY_LEFT:
        return left
    if k == curses.KEY_RIGHT:
        return RIGHT
    if k == ord("b"):
        return BACK
    if k == ord("q"):
        return QUIT
    if k == ord("i"):
        return INDEX
    if k == ord("r"):
        return REFRESH
    if k == ord("g"):
        return GENERATE
    if k == ord("p"):
        return FILES
    if k == ord("s"):
        return STOP
    if k == ord("f"):
        return FINALIZE
    if k == ord("e"):
        return PACKAGE
    if k == ord("/"):
        return SEARCH
    if k == ord("l"):
        return LOG
    if k == ord("?"):
        return HELP
    if k in (curses.KEY_HOME, ord("<")):
        return TOP
    if k in (curses.KEY_END, ord(">")):
        return BOTTOM
    if k == curses.KEY_PPAGE:
        return PAGE_UP
    if k == curses.KEY_NPAGE:
        return PAGE_DOWN
    return NONE


def read_make_key(win):
    """The Make screen's keystroke: the left arrow changes a value there (LEFT); `b` and Esc stay BACK."""
    return read_key(win, left=LEFT)


def read_search_key(win):
    """One keystroke while the search field is open: the character typed, or ENTER, BACK (Esc),
    BACKSPACE, or NONE. Every printable key TYPES here -- `q` is a letter in a run name, not quit.
    An arrow's escape sequence is swallowed whole (NONE), so it can neither cancel the search nor
    type `[A` into it; a lone Esc cancels, decoded with the same look-ahead as `read_key`."""
    k = win.getch()
    if k == 27:
        win.nodelay(True)
        try:
            nxt = win.getch()
            if nxt == -1:
                return BACK
            if nxt in (ord("["), ord("O")):
                final = win.getch()
                if final in (ord("5"), ord("6"), ord("1"), ord("4")):
                    win.getch()
        finally:
            win.nodelay(False)
        return NONE
    if k in (curses.KEY_ENTER, 10, 13):
        return ENTER
    if k in (curses.KEY_BACKSPACE, 127, 8):
        return BACKSPACE
    if 32 <= k < 127:
        return chr(k)
    return NONE


def edit_query(text, key):
    """The query after one search keystroke. Pure. A single character is typed; BACKSPACE removes
    the last one; anything else leaves the text as it was."""
    if key == BACKSPACE:
        return text[:-1]
    if isinstance(key, str) and len(key) == 1:
        return text + key
    return text


def pick(runs, query, sel):
    """The run the cursor is on: position `sel` among the rows the search SHOWS, never among all
    runs. With a filter on, indexing the full list opens a run the reader is not looking at."""
    shown = _menu.filter_runs(runs, query)
    return shown[sel] if 0 <= sel < len(shown) else None


def list_subtitle(runs, query):
    """The list's subtitle: the usual count, or while filtered "N of M runs · search: <text>"."""
    if query.strip():
        shown = _menu.filter_runs(runs, query)
        return f"{len(shown)} of {len(runs)} run{'s' if len(runs) != 1 else ''} · search: {query}"
    here = sum(1 for r in runs if r.on_disk)
    return (f"{len(runs)} run{'s' if len(runs) != 1 else ''}, "
            f"{here} fetched to this machine")


def no_match(query):
    """What an empty search result says, instead of a blank list."""
    return f"No run matches '{query}' — Esc clears"


def move(sel, act, count, page):
    """Where the selection goes. Pure, so 173 rows can be navigated in a test.

    EVERY movement clamps. Up stops on the first row and down on the last: an arrow is
    a step, and a step off the end of a list is not a request to be somewhere else
    entirely. Wrapping was the older behaviour, justified by "go to the end" being a
    173-keystroke journey -- but `<` and `>` are that journey in one key, so the wrap
    bought nothing and cost the reader their place. Home/End and PageUp/PageDown clamp
    for the reason they always did: they are absolute requests. A page is whatever the
    terminal is currently showing, so the jump matches what the reader sees.
    """
    if not count:
        return 0
    if act == UP:
        return max(0, sel - 1)
    if act == DOWN:
        return min(count - 1, sel + 1)
    if act == TOP:
        return 0
    if act == BOTTOM:
        return count - 1
    step = max(1, page)
    if act == PAGE_UP:
        return max(0, sel - step)
    if act == PAGE_DOWN:
        return min(count - 1, sel + step)
    return sel


_VERSION = None


def version():
    """The build this is, resolved once and cached.

    Derived from git, not declared: nothing in this repo carries a version -- no
    `pyproject.toml`, no `setup.py`, no `VERSION` file -- and a literal would be a
    number nobody updates. `--dirty` is the point of it. During a demo the question is
    "is this the build I committed", and a tree with uncommitted changes has to say so
    itself rather than render identically to a clean one.

    Returns "" when git cannot answer -- a tarball, no git on PATH, a timeout. The
    footer then prints no version, which is the honest answer to "which build is this".
    """
    global _VERSION
    if _VERSION is None:
        try:
            out = subprocess.run(
                ["git", "-C", os.path.dirname(os.path.abspath(__file__)),
                 "describe", "--always", "--dirty"],
                capture_output=True, text=True, timeout=2)
            _VERSION = out.stdout.strip() if out.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            _VERSION = ""
    return _VERSION


def _put(win, y, x, text, attr=0):
    """Write clipped to the window. A narrow terminal must not raise."""
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x >= w:
        return
    win.addnstr(y, x, text, max(0, w - x - 1), attr)


def _wrap(text, width):
    words, lines, cur = text.split(), [], ""
    for word in words:
        if len(cur) + len(word) + 1 > width:
            lines.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}".strip()
    if cur:
        lines.append(cur)
    return lines


# The list row's fixed columns end where NAME begins (status at 5, then RUN STARTED EVIDENCE from 18).
NAME_COL = 18 + 10 + 2 + 16 + 2 + 11 + 2
# What the list's footer tells the reader to do for a new snapshot: the key, not report.py's command.
REFRESH_KEY_WORDS = "press r"


def list_header():
    """The list's heading lines, drawn from the status column like the rows: each heading starts where its data
    does. The vendor's status heading is wider than its 11-column field, so it wraps above the others, whole."""
    words, status = ss.VENDOR_STATUS_HEADER.split(), [""]
    for word in words:
        if status[-1] and len(status[-1]) + 1 + len(word) > 11:
            status.append(word)
        else:
            status[-1] = f"{status[-1]} {word}".strip()
    rest = f"{'RUN':<10}  {'STARTED':<16}  {'EVIDENCE':<11}  NAME"
    return status[:-1] + [f"{status[-1]:<11}  {rest}"]


def name_width(cols):
    """Columns the NAME cell has on a `cols`-wide list: curses leaves the last column unwritten."""
    return max(0, cols - NAME_COL - 1)


def file_tag(run):
    """The part of a run file's name that tells it from the run's other files: `analyze-2026-09-29` for
    run-1a2b3c4d-bundle.analyze-2026-09-29.json, `bundle.json` for the plain fetch. The RUN column already says the
    run, so the rest of the file name repeats it."""
    suffix = rl._NAME.match(run.bundle or "")
    return (suffix.group(2).lstrip(".") if suffix else "") or "bundle.json"


def _clip(text, width):
    return text if len(text) <= width else (text[:width - 1] + "…" if width > 1 else text[:width])


def name_fit(run, width, runs):
    """The NAME cell, never wider than `width`. Pure.

    A run with several files here gets one row per file (each builds a different page), so each row carries its
    file's tag, kept whole: the name gives way first, and only when no name is left is the tag itself cut from the
    left (its date end is what tells re-reads apart). A run with one file shows its name; the cursor line names the
    file in full."""
    several = run.on_disk and run.bundle and sum(
        1 for r in runs if r.on_disk and r.bundle and r.run_id == run.run_id) > 1
    if not several:
        return _clip(run.name, width)
    tag = file_tag(run)
    room = width - len(tag) - 3
    if len(run.name) <= room:
        return f"{run.name} · {tag}"
    if room >= 4:
        return f"{_clip(run.name, room)} · {tag}"
    return tag if len(tag) <= width else ("…" + tag[len(tag) - width + 1:] if width > 1 else tag[-width:])


def cursor_line(run):
    """The cursor row whole, below the list: the name the cell may have cut and the file Enter and `g` will use."""
    return f"▸ {rl.name_cell(run)}"


def _chrome(win, title, subtitle=""):
    h, w = win.getmaxyx()
    _put(win, 0, 2, title, curses.color_pair(_HEAD) | curses.A_BOLD)
    if subtitle:
        _put(win, 1, 2, subtitle, curses.A_DIM)
    _put(win, 2, 2, "─" * max(0, w - 4), curses.A_DIM)
    return 3


def legend_width(pairs, pos=""):
    """The column `_footer`'s x reaches after the last pair: start 2, each pair key + space + label + 2."""
    return 2 + sum((len(k) + 1 if k else 0) + len(label.format(pos=pos)) + 2 for k, label in pairs)


def _drop_order(pairs):
    """The order pairs leave a legend too wide for its room. Right to left starting just
    before `? help` -- never the first two, `b`, `?` or `q` -- with `i index` first; then `b back`, then the first two,
    so `? help  q quit` always survive."""
    keys = [k for k, _ in pairs]
    start = keys.index("?") - 1 if "?" in keys else len(pairs) - 1
    # `i index` goes first (spec section 3; `/ search` is newer and stays), then right to left.
    order = [i for i in range(start, 1, -1) if pairs[i][0] == "i"]
    order += [i for i in range(start, 1, -1) if pairs[i][0] not in ("i", "b", "?", "q")]
    order += [i for i in range(len(pairs)) if pairs[i][0] == "b"] + [i for i in (1, 0) if i < len(pairs)
                                                                      and pairs[i][0] not in ("?", "q")]
    return [pairs[i] for i in order]


def fit_legend(pairs, pos, width):
    """The legend as ONE row on a `width`-column terminal. Whole whenever it fits (to
    column width - 1, the last never being written); narrower, pairs leave in `_drop_order` until it fits."""
    kept = list(pairs)
    for pair in _drop_order(tuple(pairs)):
        if legend_width(kept, pos) <= width - 1:
            break
        kept.remove(pair)
    return tuple(kept)


def _two_rows(pairs, pos, width):
    """`pairs` broken between two pairs into two rows that both fit, the rows as even as they can be (ties give the
    first row more), with `? help  q quit` kept together on the second; None when no break fits."""
    keys = [k for k, _ in pairs]
    last = keys.index("?") if "?" in keys else (keys.index("q") if "q" in keys else len(pairs) - 1)
    best = None
    for cut in range(1, last + 1):
        a, b = pairs[:cut], pairs[cut:]
        wa, wb = legend_width(a, pos), legend_width(b, pos)
        if wa <= width - 1 and wb <= width - 1 and (best is None or max(wa, wb) <= best[0]):
            best = (max(wa, wb), (tuple(a), tuple(b)))
    return best and best[1]


def legend_rows(pairs, pos, width):
    """The legend as drawn on a `width`-column terminal ("That menu can go 2 lines if necessary").
    One row whenever it fits; else two, broken between pairs, in legend order, `? help  q quit` ending the second.
    Only when two rows still do not fit do pairs leave, in's `_drop_order`, until they do."""
    kept = list(pairs)
    order = _drop_order(tuple(pairs))
    while True:
        if legend_width(kept, pos) <= width - 1:
            return (tuple(kept),)
        rows = _two_rows(kept, pos, width)
        if rows:
            return rows
        if not order:
            return (tuple(kept),)
        kept.remove(order.pop(0))


def legend_extra(win, pairs, pos=""):
    """The rows the body gives up to a wrapped legend: 1 when it takes two rows at this width, else 0."""
    return len(legend_rows(pairs, pos, win.getmaxyx()[1])) - 1


def _footer(win, pairs, pos=""):
    """The key legend, and flush right the build it belongs to.

    Keys carry the header's own cyan and their meanings stay dim, so the eye lands on
    the abbreviation it is hunting for. The build id sits flush right on the rule above
    them, and is DROPPED whole, never truncated, on a terminal too narrow to hold it:
    half a build id still looks like an answer.
    """
    h, w = win.getmaxyx()
    rows = legend_rows(pairs, pos, w)
    top = h - len(rows)                       # the first key row; the rule sits on the row above it
    # The build id rides the rule, not the key row. Measured: at 100 columns the list
    # legend already reaches column 88, so a version sharing that row would be dropped
    # on nearly every real terminal -- visible only where it was least needed.
    rule = max(0, w - 4)
    build = version()
    if build and rule > len(build) + 4:
        rule = max(0, w - 6 - len(build))
        _put(win, top - 1, w - len(build) - 2, build, curses.A_DIM)
    _put(win, top - 1, 2, "─" * rule, curses.A_DIM)
    key_attr = curses.color_pair(_PAIR["cyan"]) | curses.A_BOLD
    for y, row in enumerate(rows, start=top):
        x = 2
        for key, label in row:
            text = label.format(pos=pos)
            if key:
                _put(win, y, x, key, key_attr)
                x += len(key) + 1
            if text:
                _put(win, y, x, text, curses.A_DIM)
                x += len(text)
            # two columns between pairs, not three, and g reads "make records": with "save locked copy" the run screen's pairs need
            # 81 columns at three and the last, q quit, fell off an 80-column terminal (whose last column is never written)
            x += 2


def the_report(run):
    """THE report for this run -- the one the cursor starts on, not a pick from six.

    A non-technical reader does not know what an occurrences CSV is, and opening a run
    onto six equal choices is asking them to already understand the tool. So the run has
    one answer and it is the one already selected when the file list opens; the rest are
    an arrow away for whoever wants them. `default_index` is what applies this.

    The TRIAGE VIEW wins when it exists. Someone standing at this menu is working
    through findings -- sorting them, reading them, deciding what to fix -- and that is
    what the HTML page is for; the two PDFs are the locked regulated-run record (for a
    migration the record is the finalized review file, D-27), a thing you file rather than
    a thing you work in. Both are one arrow from the cursor. This
    reverses the earlier order, which led with the page comparison on the reasoning that
    the reader's question is "what changed": true of the question, wrong about the
    surface, because the same findings are in the triage view and can be acted on there.

    Falls back to the page comparison, then to the execution record. A run with nothing
    compared has neither a triage view nor a comparison, and the execution record is the
    right answer for exactly that case: a baseline-only run compared nothing, and its record says so.

    The order is explicit rather than left to the last-resort arm below, which prefers
    `kind == "pdf"` -- the triage view is html, so falling through to it would hand back
    a PDF while this docstring promised the page.
    """
    for want in ("Triage view", "Page comparison", "Execution record"):
        for a in run.artifacts:
            if a.label.startswith(want):
                return a
    for a in run.artifacts:
        if a.kind == "pdf":
            return a
    return run.artifacts[0] if run.artifacts else None


def default_index(run):
    """Where the cursor sits when a run's file list opens: on THE report.

    "the triage defaulted on a second enter." One rule and not two --
    `the_report` already ranks triage over page comparison over execution record, and is
    the function this defers to, so the two can never drift into disagreeing about which
    file a run leads with.

    A run that was only listed has no artifacts at all; the cursor still has to be
    somewhere legal, and 0 is what the empty screen draws.
    """
    report = the_report(run)
    if report is None:
        return 0
    try:
        return run.artifacts.index(report)
    except ValueError:
        return 0


def _open(path):
    # AER_MENU_OPENER: a test (or an operator) names the program that opens a file instead of the desktop's.
    opener = os.environ.get("AER_MENU_OPENER")
    if not opener:
        proc_compat.open_path(path)
        return
    subprocess.run([opener, path], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _choice_screen(win, run, rows, out_dir):
    """Sealed record or editable page. Returns the chosen row, None for back, "quit" to leave."""
    sel = choice_default(rows)
    while True:
        win.erase()
        h, w = win.getmaxyx()
        h -= legend_extra(win, CHOICE_KEYS)
        y = _chrome(win, run.name, f"{run.run_id} · started {_menu.when(run)} · open which?")
        for i, r in enumerate(rows):
            if y + i >= h - 5:
                break
            mark = "▸" if i == sel else " "
            _put(win, y + i, 2, f" {mark} {r.label} ".ljust(w - 4),
                 curses.color_pair(_SEL) if i == sel else 0)
        note = ("A sealed record is read-only: nothing in it can be marked, changed or sent to "
                "Applitools, and it opens from the copy kept beside this tool when it was saved. "
                "The editable page is the live review.")
        for i, line in enumerate(_wrap(note, w - 6)):
            _put(win, min(h - 3, y + len(rows) + 1 + i), 3, line, curses.A_DIM)
        _footer(win, CHOICE_KEYS)
        win.refresh()
        act = read_key(win)
        if act == QUIT:
            return "quit"
        if act == BACK:
            return None
        if act == HELP:
            if _help(win, "choice") == "quit":
                return "quit"
            continue
        if act in (UP, DOWN):
            sel = move(sel, act, len(rows), 1)
        elif act == ENTER:
            return rows[sel]


OFFLINE_REVIEW_WORDS = (menu_choices.made_with({**menu_choices.DEFAULTS, "read": "no"}) + " \u2014 the review page uses "
                        "only the screenshots already on this computer.")


def _review(win, run, out_dir):
    """The action screen's "Open the review page": the whole path to an open review page.

    A run that has a sealed copy asks first -- open the sealed record
    (read-only, from the copy kept beside the tool) or the editable page. A run with none is not
    asked and opens the editable page as before, so nobody is asked twice.

    A run that is only listed is fetched first, inside the menu like every report.py run. The build
    and the server launch then run OUTSIDE curses: review_launch's host prompts are ordinary terminal
    input and its build output reaches the operator verbatim."""
    copies = sealed.list_sealed(out_dir, run.run_id[:8])
    if copies:
        pick = _choice_screen(win, run, choice_rows(copies), out_dir)
        if pick is None or pick == "quit":
            return pick
        if pick.sealed is not None:
            _open(pick.sealed.path)
            return None
    fresh = run
    if not (run.on_disk and run.bundle):
        fresh, _status, code = _records(win, run, out_dir)  # its status ("Made with") is dropped: unreachable today
        if code == "quit":
            return "quit"
        if code != 0:
            return None

    def go():
        try:
            if not fresh.bundle:
                print("\n  The run could not be fetched, so there is nothing to review.")
                return
            offline = menu_choices.load(out_dir)["read"] == "no"
            if offline:
                print("\n  " + OFFLINE_REVIEW_WORDS)
            review_launch.launch(os.path.join(out_dir, fresh.bundle), out_dir, offline=offline)
        except review_launch.LaunchError as e:
            print(f"\n  {e}")
    _shell_out(win, go)


def _fresh(run, out_dir):
    """The run as the list now reads it -- after a fetch it has a bundle and files."""
    return next((r for r in rl.rows(out_dir)[0] if r.run_id == run.run_id), run)


def _actions(win, run, out_dir):
    """Enter on a run: what to do with it, one line each, the same order for every run.

    The cursor starts on the review page for a URL run and on the execution record for everything else
    (`default_action`). An open line opens the file that is here; only when it is missing are the
    records made first (`needs_records`) -- never silently again."""
    review, words = run_kind(run, out_dir)
    rows = action_rows(review)
    sel, status = default_action(rows, review), None
    while True:
        win.erase()
        h, w = win.getmaxyx()
        y = _chrome(win, f"{run.name} \u00b7 {run.run_id[:8]} \u00b7 {words}", f"started {_menu.when(run)}")
        for i, a in enumerate(rows):
            mark = "\u25b8" if i == sel else " "
            _put(win, y + i, 2, f" {mark} {ACTION_LABELS[a]} ".ljust(w - 4),
                 curses.color_pair(_SEL) if i == sel else 0)
        _status_block(win, status, y + len(rows) + 1, legend_extra(win, ACTION_KEYS))
        _footer(win, ACTION_KEYS)
        win.refresh()
        act = read_key(win)
        if act == QUIT:
            return "quit"
        if act == BACK:
            return None
        if act == HELP:
            if _help(win, "action") == "quit":
                return "quit"
            continue
        if act in (UP, DOWN, TOP, BOTTOM):
            sel = move(sel, act, len(rows), 1)
            continue
        if act == LOG:
            path = latest_log(out_dir, serve_key(run))
            if path and _log_viewer(win, path, f"report.py output · {run.name} ({run.run_id[:8]})") == "quit":
                return "quit"
            continue
        if act != ENTER:
            continue
        what, status = rows[sel], None
        if what == ALL_FILES:
            got = _run_screen(win, run, out_dir)
        elif what == OPEN_REVIEW:
            got = _review(win, run, out_dir)
        else:
            if needs_records(run, what):
                run, status, got = (_remake(win, run, out_dir) if what == REMAKE else _records(win, run, out_dir))
                if got is None:                       # back from the Make screen: nothing was made
                    continue
                if got != 0:
                    if got == "quit":
                        return "quit"
                    continue
                review, words = run_kind(run, out_dir)
                if is_flow_row(run, out_dir):
                    # Fetched from here and a custom flow: its one file is the record (`_open_record`).
                    art = artifact_for(run, OPEN_RECORD)
                    if art and what != REMAKE:
                        _open(os.path.join(out_dir, art.href))
                    return None
                if what == REMAKE:
                    got = _run_screen(win, run, out_dir, status=status)
            else:
                got = None
            art = artifact_for(run, what)
            if what != REMAKE:
                if art:
                    _open(os.path.join(out_dir, art.href))
                else:
                    status = (status or []) + [f"report.py made no {_ACTION_ARTIFACT[what].lower()} for this run."]
        if got == "quit":
            return "quit"
        run = _fresh(run, out_dir)


def _open_record(win, run, out_dir, remake=False):
    """Enter on a custom-flow row: open its execution record, making it first, in the menu, only when it is not here
    (`remake`, which is `g`, makes it again and opens nothing). Returns the status lines for the list to show, None
    when there are none, or "quit"."""
    status = None
    if remake or artifact_for(run, OPEN_RECORD) is None:
        run, status, code = (_remake if remake else _records)(win, run, out_dir)
        if code is None:                              # back from the Make screen
            return None
        if code == "quit":
            return "quit"
        if code != 0 or remake:
            return status
    art = artifact_for(run, OPEN_RECORD)
    if art is None:
        return (status or []) + ["report.py made no execution record for this run."]
    _open(os.path.join(out_dir, art.href))
    return status


def _enter(win, run, out_dir):
    """`p` on a run: make the records if they are missing, then open the run's own file list with the
    report already under the cursor, so Enter opens it. Making them happens inside the menu (`_records`)."""
    status = None
    if not the_report(run):
        run, status, code = _records(win, run, out_dir)
        if code == "quit":
            return "quit"
    return _run_screen(win, run, out_dir, status=status)


def _shell_out(win, fn):
    """Leave curses, run something that prompts, come back.

    Only the review page's paths use it now (the launch's host prompts, Save locked copy's prompts, the
    zip): they ask questions on the plain terminal. report.py never runs here -- see `_records`."""
    curses.endwin()
    fn()
    try:
        input("\n  [enter] to return to the menu ")
    except (EOFError, KeyboardInterrupt):
        pass
    win.clear()
    curses.doupdate()


_SPIN = "|/-\\"


def _run_report(win, cmd, out_dir, key, doing, will=None):
    """Run report.py as a child with stdout and stderr in a log file, curses up the whole time.

    The screen shows "<doing> … <n>s" beside a spinner; Esc cancels (the child's process group gets
    SIGTERM, which report.py ends as exit 143 "Cancelled"). `will` (menu_choices.will_run) is the log's first line,
    "Will run: …", so `l` shows later what was run. Returns (exit code, log path)."""
    path = log_path(out_dir, key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    start, tick, cancelled = time.monotonic(), 0, False
    with open(path, "wb") as log:
        if will:
            log.write(f"Will run: {will}\n".encode("utf-8"))
            log.flush()
        child = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 **proc_compat.group_kwargs())
        while child.poll() is None:
            win.erase()
            y = _chrome(win, "Applitools Autonomous \u2014 execution records")
            secs = int(time.monotonic() - start)
            word = "Cancelling" if cancelled else doing
            _put(win, y + 1, 2, f"{_SPIN[tick % 4]} {word} \u2026 {secs}s", curses.A_BOLD)
            _put(win, y + 3, 4, f"report.py's output is going to {path}", curses.A_DIM)
            _footer(win, (("esc", "cancel"),))
            win.refresh()
            tick += 1
            win.timeout(150)
            if read_key(win) == BACK and not cancelled:
                cancelled = True
                proc_compat.terminate_group(child)
        win.timeout(-1)
    # Windows ends a cancelled child outright (exit 1, not report.py's 143): the cancel is the menu's to say
    return (143 if cancelled and proc_compat.windows() else child.returncode), path


def _read_log(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _log_viewer(win, path, title):
    """A log, scrollable inside the menu: arrows, PgUp/PgDn, < >, b or Esc back, ? help, q quit."""
    return _viewer(win, _read_log(path).expandtabs(4).splitlines(), title, path)


def _viewer(win, lines, title, subtitle, top=0, keys=LOG_KEYS):
    """Lines, scrollable inside the menu. Long lines are broken at the screen edge, never cut, so every character is
    on some row. `top` is the first line shown (the help opens at its screen's section). With `keys=HELP_KEYS` this
    IS the help, and `?` closes it; anywhere else `?` opens the help at the log's section."""
    is_help = keys is HELP_KEYS
    first_line, top = top, None               # `top` arrives as a LINE index; on screen it is a ROW index
    while True:
        win.erase()
        h, w = win.getmaxyx()
        width = max(10, w - 5)
        rows, starts = [], []
        for line in lines:
            starts.append(len(rows))
            rows += (_hang(line, width) if is_help else
                     [line[i:i + width] for i in range(0, max(1, len(line)), width)])
        if top is None:
            top = starts[first_line] if first_line < len(starts) else 0
        y = _chrome(win, title, subtitle)
        page = max(1, h - 2 - y - legend_extra(win, keys))
        top = scroll(top, NONE, len(rows), page)
        where = f"{top + 1}\u2013{min(top + page, len(rows))} of {len(rows)}"
        if len(title) + len(where) + 8 < w:
            _put(win, 0, w - len(where) - 2, where, curses.A_DIM)
        for i, line in enumerate(rows[top:top + page]):
            _put(win, y + i, 2, line)
        _footer(win, keys)
        win.refresh()
        act = read_key(win)
        if act == QUIT:
            return "quit"
        if act == BACK or (act == HELP and is_help):
            return None
        if act == HELP:
            if _help(win, "log") == "quit":
                return "quit"
            continue
        top = scroll(top, act, len(rows), page)


def _hang(line, width):
    """A help line broken at spaces with a hanging indent (`menu_help.hang`, which `menu.py --help` uses too)."""
    return menu_help.hang(line, width)


def _help(win, screen):
    """`?`: the one help document, opened at `screen`'s section. Returns "quit" or None (closed: the caller redraws
    with its selection untouched)."""
    lines, at = menu_help.document(screen)
    return _viewer(win, lines, f"Help \u00b7 {menu_help.TITLES[screen]}",
                   "?, b or Esc closes this help \u00b7 q quits the menu", top=at, keys=HELP_KEYS)


def _target(run, out_dir):
    """What report.py is given: the bundle here, or the full id of a run only listed (report.py fetches it)."""
    return os.path.join(out_dir, run.bundle) if run.on_disk and run.bundle else run.full_id


def _shape(run, out_dir):
    """(flow, on_disk) for menu_choices: which lines apply to this run."""
    on_disk = bool(run.on_disk and run.bundle)
    return (on_disk and bool(is_flow_row(run, out_dir))), on_disk


def _unlocked_line(text, flow, locked=True, locked_comparison=None):
    """After an Unlocked make: the drafts by name (report.py's "Execution record: <path>" / "Comparison record:
    <path>" lines), then which locked records exist and are unchanged and which were never made. `locked` is
    whether a locked execution record is on disk, `locked_comparison` whether a locked page comparison is
    (None: not asked, a custom flow has the execution record only)."""
    names = []
    for line in text.splitlines():
        line = line.strip()
        for label in ("Execution record: ", "Comparison record: "):
            if line.startswith(label) and not line.startswith(label + "FAILED"):
                names.append(os.path.basename(line[len(label):].strip()))
    if len(names) == 1:
        out = f"Unlocked draft made: {names[0]}."
    else:
        out = "Unlocked drafts made: " + ", ".join(names) + "." if names else "Unlocked drafts made."
    if flow or locked_comparison is None:
        out += (" The locked record is unchanged." if locked else
                " No locked record has been made for this run.")
    elif locked and locked_comparison:
        out += " The locked execution record and page comparison are unchanged."
    elif locked:
        out += (" The locked execution record is unchanged; no locked page comparison has been made for this "
                "run.")
    elif locked_comparison:
        out += (" No locked execution record has been made for this run; the locked page comparison is "
                "unchanged.")
    else:
        out += " No locked execution record or page comparison has been made for this run."
    return out if flow else out + " All files\u2026 lists them."


def _records(win, run, out_dir, choices=None):
    """Make this run's records inside the menu. Returns (the run as now listed, status lines, code).

    `choices` are the Make screen's; None is an implicit make (an open line whose file is missing), which uses
    the remembered choices (`menu_choices.load`: Locked always) and says which ones when any is not the default.
    On success the status lines are report.py's own "Applitools status: …" and "Record verdict: …", word
    for word, plus "l full output". On failure the log opens by itself; code is then report.py's exit
    code, or "quit" if the operator quit from the viewer."""
    implicit = choices is None
    if implicit:
        choices = menu_choices.load(out_dir)
    flow, on_disk = _shape(run, out_dir)
    target = _target(run, out_dir)
    code, path = _run_report(win, report_cmd(target, *menu_choices.flags(choices, flow, on_disk), "-o", out_dir), out_dir,
                             serve_key(run), f"Making records for {run.name} ({run.run_id[:8]})",
                             will=menu_choices.will_run(target, choices, flow, on_disk, out_dir))
    fresh = _fresh(run, out_dir)
    if code != 0:
        if _log_viewer(win, path, f"report.py exited {code} \u00b7 {run.name} ({run.run_id[:8]})") == "quit":
            return fresh, None, "quit"
        return fresh, None, code
    text = _read_log(path)
    status = report_status_lines(text)
    made = menu_choices.made_with(choices, flow, on_disk) if implicit else None
    if made:
        status = [made] + status
    if choices.get("lock") == "unlocked":
        status.append(_unlocked_line(
            text, flow, locked=artifact_for(fresh, OPEN_RECORD) is not None,
            locked_comparison=None if flow else any(a.label.startswith("Page comparison")
                                                    for a in fresh.artifacts)))
    if getattr(choices, "saved", True) is False:
        status.append(f"Your choices could not be saved in {out_dir}; they apply to this make only.")
    return fresh, status + ["l full output"], 0


def _remake(win, run, out_dir):
    """A deliberate make: the Make screen, then the records with what was chosen. Code None: back, nothing made."""
    chosen = _make_screen(win, run, out_dir)
    if chosen is None:
        return run, None, None
    if chosen == "quit":
        return run, None, "quit"
    return _records(win, run, out_dir, choices=chosen)


class _Chosen(dict):
    """The Make screen's choices, and whether `menu_choices.save` could keep them."""
    saved = True


def _chosen(choices, saved=True):
    got = _Chosen(choices)
    got.saved = saved
    return got


def make_rows():
    return [ln.key for ln in menu_choices.LINES] + ["make", "defaults"]


_LINE = {ln.key: ln for ln in menu_choices.LINES}


def cycle(choices, line_key, step):
    """The next (step 1) or previous (step -1) value of one line, wrapping. Returns a new dict."""
    ids = [v[0] for v in _LINE[line_key].values]
    cur = choices.get(line_key, menu_choices.DEFAULTS[line_key])
    i = ids.index(cur) if cur in ids else 0
    return dict(choices, **{line_key: ids[(i + step) % len(ids)]})


def _will_lines(text, width=77, indent=11):
    """"Will run:" and the command, wrapped at `width` with a hanging indent under the command. A word longer than
    the room under the indent (an absolute path) is broken across lines, never clipped."""
    head = "Will run:".ljust(indent)
    room = max(1, width - indent)
    words, lines, cur = [], [], head
    for word in text.split(" "):
        words += [word[i:i + room] for i in range(0, len(word), room)] or [word]
    for word in words:
        if cur.strip() and len(cur) + len(word) + (0 if cur.endswith(" ") else 1) > width and cur != head:
            lines.append(cur)
            cur = " " * indent + word
        else:
            cur = cur + word if cur.endswith(" ") else f"{cur} {word}"
    lines.append(cur)
    return lines


def _make_screen(win, run, out_dir):
    """Make the records: the six lines with ←→, then Enter on "Make them".

    Returns the chosen dict on Make them (already saved: Unlocked never is), None on back, "quit" to leave."""
    choices = menu_choices.load(out_dir)
    flow, on_disk = _shape(run, out_dir)
    target = _target(run, out_dir)
    _review_page, words = run_kind(run, out_dir)
    rows, sel = make_rows(), 0
    while True:
        win.erase()
        h, w = win.getmaxyx()
        y = _chrome(win, f"{run.name} \u00b7 {run.run_id[:8]} \u00b7 {words}", f"started {_menu.when(run)}")
        _put(win, y, 2, "Make the records \u2014 choose with \u2190\u2192, then Enter on \"Make them\"")
        y += 2
        for i, key in enumerate(rows):
            row_y = y + i + (1 if key in ("make", "defaults") else 0)
            mark = "\u25b8" if i == sel else " "
            attr = curses.color_pair(_SEL) if i == sel else 0
            if key == "make":
                _put(win, row_y, 2, f"{mark} Make them".ljust(w - 4), attr | curses.A_BOLD)
                continue
            if key == "defaults":
                _put(win, row_y, 2, f"{mark} Back to the defaults".ljust(w - 4), attr)
                continue
            ln = _LINE[key]
            _put(win, row_y, 2, f"{mark} {ln.label}".ljust(w - 4), attr)
            why = menu_choices.applies(key, choices, flow, on_disk)
            value = choices.get(key, menu_choices.DEFAULTS[key])
            if why is not None:
                # No ‹ › here: the words are the spec's and show whole (the longest is 41 characters).
                _put(win, row_y, 34, why, curses.A_DIM)
                continue
            text = next((v[1] for v in ln.values if v[0] == value), value)
            _put(win, row_y, 34, text,
                 curses.color_pair(_PAIR["yellow"]) if value != menu_choices.DEFAULTS[key] else attr)
            _put(win, row_y, max(34, min(w, 80) - 9), "\u2039 \u203a", curses.A_DIM)
        y += len(rows) + 2
        key = rows[sel]
        if key in _LINE:
            value = choices.get(key, menu_choices.DEFAULTS[key])
            definition = next((v[2] for v in _LINE[key].values if v[0] == value), "")
            for line in _wrap(definition, min(w, 80) - 6):
                _put(win, y, 2, line, curses.A_DIM)
                y += 1
        y += 1
        # _put draws w - x - 1 characters from column 2: wrap at that, so every character of the argv is drawn.
        for line in _will_lines(menu_choices.will_run(target, choices, flow, on_disk, out_dir), width=min(w, 80) - 3):
            _put(win, y, 2, line)
            y += 1
        _footer(win, MAKE_KEYS)
        win.refresh()
        act = read_make_key(win)
        if act == QUIT:
            return "quit"
        if act == BACK:
            return None
        if act == HELP:                       # the unsaved choices and the cursor are this loop's: kept
            if _help(win, "make") == "quit":
                return "quit"
            continue
        if act in (UP, DOWN, TOP, BOTTOM):
            sel = move(sel, act, len(rows), 1)
        elif act in (LEFT, RIGHT) and key in _LINE:
            choices = cycle(choices, key, 1 if act == RIGHT else -1)
        elif act == ENTER:
            if key == "make":
                return _chosen(choices, menu_choices.save(out_dir, choices))
            if key == "defaults":
                choices = dict(menu_choices.DEFAULTS)
            else:
                sel = rows.index("make")      # Enter on a line: onto "Make them", one more Enter makes


def _status_block(win, lines, y_min, extra=0):
    """Status lines just above the footer rule, wrapped, never cut. `extra` is `legend_extra`: a wrapped legend's
    rule sits that many rows higher."""
    if not lines:
        return
    h, w = win.getmaxyx()
    h -= extra
    wrapped = [(l, i == len(lines) - 1) for i, line in enumerate(lines) for l in _wrap(line, w - 6)]
    y = max(y_min, h - 3 - len(wrapped))
    for i, (line, last) in enumerate(wrapped):
        _put(win, y + i, 3, line, curses.A_DIM if last else curses.A_BOLD)


def record_index(run):
    """The execution record's row, else THE report's."""
    for i, a in enumerate(run.artifacts):
        if a.label.startswith("Execution record"):
            return i
    return default_index(run)


def _run_screen(win, run, out_dir, status=None):
    review = has_review_page(run, out_dir)
    sel = record_index(run) if status else default_index(run)
    while True:
        win.erase()
        h, w = win.getmaxyx()
        keys = artifact_keys(review)
        extra = legend_extra(win, keys)
        h -= extra
        y = _chrome(win, run.name,
                    f"{run.run_id} · started {_menu.when(run)}")
        _put(win, y, 2, ss.label_for(run.vendor_status),
             _attr_for(run.vendor_status))
        _put(win, y, 2 + len(ss.label_for(run.vendor_status)) + 2,
             f"({ss.VENDOR_STATUS_HEADER.lower()})", curses.A_DIM)
        y += 2
        shown = h - 3 - (len(status) + 2 if status else 0)
        if not run.artifacts:
            _put(win, y, 4, "No record here names this run.", curses.A_DIM)
            y += 1
            _put(win, y, 4, "Press g to generate one.", curses.A_DIM)
        for i, a in enumerate(run.artifacts):
            if y + i >= shown:
                break
            mark = "▸" if i == sel else " "
            attr = curses.color_pair(_SEL) if i == sel else 0
            _put(win, y + i, 2,
                 f" {mark} {a.label}  ({ip._pretty_size(a.bytes)}) ".ljust(w - 4),
                 attr)
        # A run generated before the one command started writing CSVs has PDFs and no
        # spreadsheets, and a short list looks like a tool that cannot make them rather
        # than a record that predates them. Say which it is.
        if run.artifacts and not status and not any(a.kind == "csv" for a in run.artifacts):
            _put(win, min(h - 4, y + len(run.artifacts) + 1), 4,
                 "No CSVs for this run — press g to rebuild and add them.",
                 curses.A_DIM)
        _status_block(win, status, y + len(run.artifacts) + 1, extra)
        _footer(win, keys)
        win.refresh()

        act = files_action(read_key(win), review)
        if act == QUIT:
            return "quit"
        if act == BACK:
            return None
        if act == HELP:
            if _help(win, "files") == "quit":
                return "quit"
            continue
        if act == GENERATE:
            run, got, code = _remake(win, run, out_dir)
            if code is None:                          # back from the Make screen: nothing was made
                continue
            if code == "quit":
                return "quit"
            status = got
            run.artifacts = ip.artifacts_for(out_dir, run.run_id)
            # Onto the execution record after making it, not onto row 0.
            sel = record_index(run) if got else default_index(run)
        elif act == LOG:
            path = latest_log(out_dir, serve_key(run))
            if path is None:
                status = ["No log for this run yet: the menu keeps one each time it makes the records (g)."]
            elif _log_viewer(win, path, f"report.py output \u00b7 {run.name} ({run.run_id[:8]})") == "quit":
                return "quit"
        elif act == FINALIZE:
            # The menu finalizes the run, with prompts for what the file shows; the
            # sealed copy it keeps is then among the run's files, and Enter on the run offers it.
            _shell_out(win, lambda: _finalize(run, out_dir))
            run.artifacts = ip.artifacts_for(out_dir, run.run_id)
            sel = default_index(run)
        elif act == PACKAGE:
            _shell_out(win, lambda: _package(run, out_dir))
        elif act in (UP, DOWN) and run.artifacts:
            # Through `move`, never a second copy of it. This screen went on wrapping
            # after the list screen stopped, because the same question -- where does
            # the cursor go -- was being answered in two places.
            sel = move(sel, act, len(run.artifacts), 1)
        elif act == ENTER and run.artifacts:
            _open(os.path.join(out_dir, run.artifacts[sel].href))


def _finalize(run, out_dir):
    """Finalize this run from the menu: four prompts with defaults, then the file and its fingerprint.

    Runs OUTSIDE curses (through `_shell_out`) so the prompts are ordinary terminal input and the
    page builder's own output reaches the operator verbatim."""
    import finalize_run
    print(f"\n  Save a locked copy of {run.run_id}: Enter on every prompt saves the file the page itself would.\n")
    try:
        c = finalize_run.choices(lambda q, d: (input(f"  {q} [{d}] ").strip() or d))
        bundle = os.path.join(out_dir, run.bundle) if run.on_disk and run.bundle else None
        s = finalize_run.finalize(out_dir, run.run_id[:8], c, bundle_path=bundle)
        print(f"\n  Sealed record: {s.path}")
    except finalize_run.FinalizeError as e:
        print(f"\n  {e}")
    except (EOFError, KeyboardInterrupt):
        print("\n  Not saved.")


def _package(run, out_dir):
    """Package for sending: the run's review folder zipped for someone else to continue it (package_review.py).

    The menu cannot see the browser the marks live in, so this package carries none, and says so."""
    import finalize_run
    import package_review
    prefix = run.run_id[:8]
    print(f"\n  Packaging the review of {prefix} for sending …\n")
    try:
        bundle = os.path.join(out_dir, run.bundle) if run.on_disk and run.bundle else None
        page = finalize_run._ensure_page(out_dir, prefix, bundle, None, print)
        got = package_review.package(page, marks=None)
    except (finalize_run.FinalizeError, ValueError, OSError) as e:
        print(f"\n  Not packaged: {e}")
        return
    print(f"  {got['path']}\n  {ip._pretty_size(got['bytes'])} · SHA-256 {got['sha256'][:12]}…\n")
    print("  No marks are in it: this menu cannot see your browser, where the marks are kept.\n"
          "  Marks are carried when you package from the page: Export → Package for sending…\n"
          "  The person you send it to unzips it, double-clicks Start Review, and uses their own Applitools key.")


def serve_key(run):
    """The serving record a row's `s` stops: its FILE's key (review_launch keys by filename), or the run's 8
    characters for a row with no file here."""
    return review_launch.bundle_key(run.bundle) if run.on_disk and run.bundle else run.run_id[:8]


def report_cmd(*args):
    """report.py, the only thing that builds a record, by its path beside this file. A run whose bundle is
    here is named by the bundle; a run only LISTED by its full id, and report.py fetches it first."""
    return [sys.executable, os.path.join(HERE, "report.py"), *args]


def _list_screen(stdscr, out_dir):
    all_runs, snapshot = rl.rows(out_dir)
    sel = 0
    # The search. `query` is the filter in force; `typing` is None on the list and
    # the text being edited while the search field is open. While typing, the list filters on the
    # text live; Esc puts `query` back as it was, Enter keeps the text. The filter outlives `r` and a
    # return from a run's screen: it is applied to whatever rows are read next.
    query, typing, status = "", None, None
    while True:
        live = query if typing is None else typing
        runs = _menu.filter_runs(all_runs, live)
        sel = min(sel, max(0, len(runs) - 1))
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        # The legend is chosen first: when it wraps to two rows the list and its notes give one up.
        chosen = pick(all_runs, query, sel) if runs else None
        flow = bool(chosen) and is_flow_row(chosen, out_dir)
        if typing is None:
            legend = list_keys(bool(chosen) and has_review_page(chosen, out_dir), flow=flow)
            pos = f"{sel + 1 if runs else 0}/{len(runs)}"
        else:
            legend, pos = (("/", typing + "\u2581"), ("\u23ce", "keep"), ("esc", "cancel")), ""
        h -= legend_extra(stdscr, legend, pos)
        y = _chrome(stdscr, "Applitools Autonomous — execution records",
                    list_subtitle(all_runs, live))
        head = list_header()
        for i, line in enumerate(head):
            _put(stdscr, y + i, 5, line, curses.A_DIM | (curses.A_UNDERLINE if i == len(head) - 1 else 0))
        y += len(head)
        # The note is a disclosure, so it is measured and given its lines BEFORE the
        # list is allotted the rest. A note truncated mid-sentence -- "which this list"
        # and then nothing -- is worse than no note: it reads as a page that ran out of
        # room while admitting a limit. The list scrolls; the disclosure does not.
        note_lines = [l for line in (status or []) for l in _wrap(line, w - 6)]
        here = pick(all_runs, live, sel) if runs else None
        cursor = _wrap(cursor_line(here), w - 6) if here else []
        for line in rl.scope_lines(snapshot, refresh=REFRESH_KEY_WORDS):
            note_lines += _wrap(line, w - 6)
        note_lines += _wrap(ss.VENDOR_STATUS_NOTE, w - 6)
        note_y = max(y + 2, h - 3 - len(note_lines) - len(cursor))
        page = max(1, note_y - y - 1)
        # Keep the selection on screen from either end: paging up must scroll back, which
        # a `top` derived only from the bottom edge never does.
        top = min(max(0, sel - (note_y - y - 2)), sel)
        if not runs and live.strip():
            _put(stdscr, y, 5, no_match(live.strip()), curses.color_pair(_PAIR["yellow"]))
        for i, r in enumerate(runs[top:], start=top):
            row = y + i - top
            if row >= note_y - 1:
                break
            attr = curses.color_pair(_SEL) if i == sel else 0
            mark = "▸" if i == sel else " "
            _put(stdscr, row, 2, f" {mark} ".ljust(w - 4), attr)
            _put(stdscr, row, 5, f"{ss.label_for(r.vendor_status):<11}",
                 attr if i == sel else _attr_for(r.vendor_status))
            _put(stdscr, row, 18,
                 f"{r.run_id:<10}  {_menu.when(r):<16}  "
                 f"{rl.evidence_cell(r):<11}  {name_fit(r, name_width(w), all_runs)}", attr)
        for i, line in enumerate(cursor):
            _put(stdscr, note_y + i, 3, line)
        # The list's own limit, in the record's own words, always on screen and whole.
        for i, line in enumerate(note_lines):
            _put(stdscr, note_y + len(cursor) + i, 3, line, curses.A_DIM)
        here = chosen
        _footer(stdscr, legend, pos=pos)
        stdscr.refresh()

        if typing is not None:
            key = read_search_key(stdscr)
            if key == ENTER:
                query, typing, sel = typing.strip(), None, 0
            elif key == BACK:
                typing = None
            else:
                typing = edit_query(typing, key)
                sel = 0
            continue

        act = read_key(stdscr)
        status = None
        if runs:
            act = list_action(act, has_review_page(here, out_dir), flow=flow)
        if act == QUIT:
            return
        if act == SEARCH:
            typing = ""
            continue
        if act == HELP:
            if _help(stdscr, "list") == "quit":
                return
            continue
        if act == BACK and query:
            query, sel = "", 0
            continue
        if act in (UP, DOWN, TOP, BOTTOM, PAGE_UP, PAGE_DOWN) and runs:
            sel = move(sel, act, len(runs), page)
        elif act == REFRESH:
            # Re-listing is a network read. It runs inside the menu like every report.py run; a
            # failure -- including one to reach the account -- opens report.py's own words in the viewer.
            code, path = _run_report(stdscr, report_cmd("--refresh", "-o", out_dir), out_dir, "refresh",
                                     "Refreshing the run list from Applitools")
            if code != 0 and _log_viewer(stdscr, path, f"report.py --refresh exited {code}") == "quit":
                return
            all_runs, snapshot = rl.rows(out_dir)
        elif act == INDEX:
            ip.main([out_dir])
            _open(os.path.join(out_dir, "index.html"))
        elif act in (ENTER, GENERATE) and flow:
            # "custom flows only should have Execution record and not the others. So no menu to
            # select these others" -- Enter opens the record, g makes it again; no action screen, no files screen.
            status = _open_record(stdscr, here, out_dir, remake=act == GENERATE)
            if status == "quit":
                return
            all_runs, snapshot = rl.rows(out_dir)
        elif act == LOG and flow:
            path = latest_log(out_dir, serve_key(here))
            if path is None:
                status = ["No log for this run yet: the menu keeps one each time it makes the record (g)."]
            elif _log_viewer(stdscr, path, f"report.py output \u00b7 {here.name} ({here.run_id[:8]})") == "quit":
                return
        elif act == ENTER and runs:
            # Enter offers what can be done with the run (`_actions`); the review
            # page is one line of it, for a URL run only. The PDFs and CSVs are still `p`.
            if _actions(stdscr, pick(all_runs, query, sel), out_dir) == "quit":
                return
            all_runs, snapshot = rl.rows(out_dir)
        elif act == FILES and runs:
            if _enter(stdscr, pick(all_runs, query, sel), out_dir) == "quit":
                return
            all_runs, snapshot = rl.rows(out_dir)
        elif act == STOP and runs:
            _shell_out(stdscr, lambda: print(
                "\n  Server stopped." if review_launch.stop(out_dir, serve_key(pick(all_runs, query, sel)))
                else "\n  No review server is running for this run."))


def _main(stdscr, out_dir):
    curses.curs_set(0)
    # No set_escdelay here. A short delay makes curses decide "bare ESC" before the
    # rest of an arrow sequence has been read -- which broke every arrow key when this
    # was driven through a pty. ESC is bound to nothing, so the default delay costs the
    # operator nothing and the arrows arrive whole.
    _init_colours()
    stdscr.keypad(True)
    _list_screen(stdscr, out_dir)


def run(out_dir="out"):
    """Take the screen. The caller has already established there is a terminal."""
    curses.wrapper(_main, out_dir)
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    out_dir = argv[0] if argv else "out"
    # No terminal, no full screen. Fall back to the plain list rather than failing:
    # a pipe or a CI job still gets the inventory. `print_list`, not `menu.main` --
    # that would bounce straight back here.
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return _menu.print_list(out_dir)
    return run(out_dir)


if __name__ == "__main__":
    raise SystemExit(main())
