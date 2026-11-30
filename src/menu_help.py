"""The menu's one help document.

`?` on any menu screen opens it at that screen's own section; `menu.py --help` prints all of it. The keys' sentences
live here, one per key; the choices come from `menu_choices.LINES`; the commands and flags are READ LIVE from each
script's `build_parser` every time the document is made, so a flag's words cannot drift from the script.

Imports `tui` only inside `document`, never at module scope: `tui` imports `menu`, and `menu` imports this module,
so a top-level import here would be a cycle.
"""
import argparse
import importlib

import menu_choices

USAGE_LINE = "usage: menu.py [--search TEXT] [OUT_DIR]"

SCREENS = ("list", "action", "make", "files", "log", "choice", "help")

TITLES = {"list": "The list of runs", "action": "What to do with the run", "make": "Make the records",
          "files": "The run's files", "log": "report.py's output", "choice": "Sealed record or editable page",
          "help": "This help"}

_ESC_BACK = "the same as b"
_JK = "move up and down, as the arrows do"

#: Per screen, (key, sentence) for every key its legend shows, then the keys bound there but not shown.
KEY_WORDS = {
    "list": (
        ("↑↓", "move between the runs; the number beside them is where you are (3/12: the third of twelve)"),
        ("⏎", "what to do with the run (see WHAT EACH ACTION DOES); on a custom flow, open its execution "
                   "record, made first if missing"),
        ("p", "the run's files, the records made first if missing; not on a custom flow"),
        ("s", "stop the run's review server; only on a run with a review page"),
        ("g", "on a custom flow: make its execution record again, from the Make screen"),
        ("l", "on a custom flow: report.py's output from the last time the menu made the record"),
        ("r", "refresh the list from Applitools"),
        ("i", "the index page of every run, in the browser"),
        ("/", "search: type to filter on name, run id, status, run file and start time (every word must match); "
              "Enter keeps it, Esc cancels"),
        ("?", "this help, opened at this section; ?, b or Esc closes it"),
        ("q", "quit the menu"),
        ("PgUp PgDn", "move a page of runs at a time"),
        ("< >", "jump to the first or the last run"),
        ("Home End", "the same as < >"),
        ("j k", _JK),
        ("Esc", "with a search in force, clear it; otherwise nothing"),
    ),
    "action": (
        ("↑↓", "move between the lines"),
        ("⏎", "do the line under the cursor (see WHAT EACH ACTION DOES)"),
        ("l", "report.py's output from the last time the menu made the records"),
        ("b", "back to the list"),
        ("?", "this help, opened at this section; ?, b or Esc closes it"),
        ("q", "quit the menu"),
        ("< >", "the first or the last line"),
        ("Home End", "the same as < >"),
        ("j k", _JK),
        ("Esc", _ESC_BACK),
    ),
    "make": (
        ("↑↓", "move between the lines"),
        ("←→", "change the value of the line under the cursor"),
        ("⏎", "on \"Make them\": make the records with these choices; on \"Back to the defaults\": every line "
                   "back to its default; on any other line: onto \"Make them\""),
        ("b", "back to the run without making anything"),
        ("?", "this help, opened at this section; your choices are kept, and ?, b or Esc closes it"),
        ("q", "quit the menu"),
        ("< >", "the first or the last line"),
        ("Home End", "the same as < >"),
        ("j k", _JK),
        ("Esc", _ESC_BACK),
    ),
    "files": (
        ("↑↓", "move between the files"),
        ("⏎", "open the file"),
        ("g", "make the records again (src/report.py), from the Make screen"),
        ("f", "save locked copy: finalize the review page into a sealed, read-only copy; review-page runs only"),
        ("e", "zip the review for sending; review-page runs only"),
        ("l", "report.py's output from the last time the menu made the records"),
        ("b", "back"),
        ("?", "this help, opened at this section; ?, b or Esc closes it"),
        ("q", "quit the menu"),
        ("j k", _JK),
        ("Esc", _ESC_BACK),
    ),
    "log": (
        ("↑↓", "scroll a line"),
        ("PgUp PgDn", "scroll a page"),
        ("b", "back"),
        ("?", "this help, opened at this section; ?, b or Esc closes it"),
        ("q", "quit the menu"),
        ("< >", "the top or the bottom"),
        ("Home End", "the same as < >"),
        ("j k", "scroll, as the arrows do"),
        ("Esc", _ESC_BACK),
    ),
    "choice": (
        ("↑↓", "move between the sealed copies and the editable page"),
        ("⏎", "open the line under the cursor: a sealed copy read-only, or the editable review page"),
        ("b", "back"),
        ("?", "this help, opened at this section; ?, b or Esc closes it"),
        ("q", "quit the menu"),
        ("j k", _JK),
        ("Esc", _ESC_BACK),
    ),
    "help": (
        ("↑↓", "scroll a line"),
        ("PgUp PgDn", "scroll a page"),
        ("< >", "the top or the bottom"),
        ("Home End", "the same as < >"),
        ("j k", "scroll, as the arrows do"),
        ("b", "close the help: back to the screen and the line you were on"),
        ("? Esc", "the same as b"),
        ("q", "quit the menu"),
    ),
}

#: The action screen's lines, by `tui`'s action id; the label itself is read from `tui.ACTION_LABELS`.
ACTION_WORDS = {
    "record": "opens the execution record PDF that is here; only if it is missing are the records made first",
    "results": "opens the results page (HTML) that is here; only if it is missing are the records made first",
    "review": "builds and serves the review page, where differences are marked and noted (URL-list runs only)",
    "all-files": "the run's files: PDFs, CSVs, pages, and the locked copy and zip of a review",
    "remake": "the Make screen: choose the records' shape, then make them again (src/report.py)",
}

_USAGE = (
    USAGE_LINE,
    "",
    "The list of Applitools Autonomous runs: every run file in OUT_DIR (default: out) and every run the account",
    "listed at the last refresh. In a terminal it is full screen; down a pipe it prints the list once and stops.",
    "--search TEXT prints only the runs matching TEXT (name, run id, status, run file, start time; every word",
    "must match) and stops, terminal or not.",
    "",
    "A custom flow has one file, its execution record: Enter opens it (made first if missing), g makes it again,",
    "l shows report.py's output, and p, s and the action and files screens do not apply. report.py builds nothing",
    "else for it. s, f and e belong to the review page and do nothing on a run without one (a custom flow, or a run",
    "whose file does not say). Making records stays in the menu: report.py's output goes to out/.menu-logs/, its",
    "Applitools status and Record verdict lines are shown word for word, and a failure opens the log.",
    "",
    "Press ? on any screen of the menu for this document, opened at that screen's keys.",
)


def hang(line, width):
    """`line` broken at spaces into rows of at most `width`, continuation rows indented to where its words start
    (after a key or a label and its two spaces). Every character but the break spaces is kept; a word longer than a
    row is cut. The indent is capped at half the width, so every row makes progress on any width."""
    width = max(2, width)
    if len(line) <= width:
        return [line]
    lead = len(line) - len(line.lstrip(" "))
    gap = line.find("  ", lead)
    words_at = len(line) - len(line[gap:].lstrip(" ")) if gap > 0 else -1
    cap = width // 2
    hang_ = " " * min(words_at if 0 < words_at < cap else lead + 2, cap)
    rows, cur = [], " " * min(lead, cap)
    for word in line[lead:].split(" "):
        while len(hang_) + len(word) > width:                # unbreakable: cut it, every character kept
            sep = 1 if cur.strip() else 0
            room = width - len(cur) - sep
            if room <= 0:
                rows.append(cur)
                cur = hang_
                continue
            rows.append(cur + " " * sep + word[:room])
            word, cur = word[room:], hang_
        if cur.strip() and len(cur) + 1 + len(word) > width:
            rows.append(cur)
            cur = hang_ + word
        elif cur.strip():
            cur = cur + " " + word
        else:
            cur = (cur + " " if word == "" and len(cur) < width else cur) + word
    rows.append(cur)
    return rows


def _keys(screen):
    width = max(len(k) for k, _ in KEY_WORDS[screen]) + 2
    return [f"  {k:<{width}}{words}" for k, words in KEY_WORDS[screen]]


def _short(words):
    """A value's words as a flag line names them: "No, build from the file here" -> "No", "Full (complete)" -> "Full"."""
    return words.split(",")[0].split(" (")[0]


def _make_line_of_flag():
    """flag -> 'the Make-screen line = the value that passes it', read from menu_choices' own flag table: a flag
    one value passes names that value; a flag that carries several values says "the value chosen"."""
    by_flag = {}
    for (line_key, value), argv in menu_choices._FLAG.items():
        by_flag.setdefault(argv[0], []).append((line_key, value))
    out = {}
    for flag, pairs in by_flag.items():
        ln = next(ln for ln in menu_choices.LINES if ln.key == pairs[0][0])
        if len(pairs) == 1:
            value = _short(next(v[1] for v in ln.values if v[0] == pairs[0][1]))
        else:
            value = "the value chosen"
        out[flag] = f'"{ln.label}" = {value}'
    return out


def _where(module, flag, make_line):
    kind, reason = menu_choices.INVENTORY.get(module, {}).get(flag, (menu_choices.HIDDEN, ""))
    if kind == menu_choices.EXPOSE and flag in make_line:
        return f"menu: Make screen, {make_line[flag]}"
    if kind == menu_choices.SET:
        return f"menu: set ({reason})"
    return "command line only"


def _commands():
    """Each menu script's usage and flags, from its build_parser called now."""
    make_line = _make_line_of_flag()
    out = ["COMMANDS AND FLAGS  (read from each program just now)"]
    for module in menu_choices.MENU_SCRIPTS:
        ap = importlib.import_module(module).build_parser()
        ap.prog = f"src/{module}.py"
        # A fixed width, not the terminal's: the usage then fits the help viewer's rows and reads the same in a pipe.
        cls = ap.formatter_class
        ap.formatter_class = lambda prog, cls=cls: cls(prog, width=76)
        if hasattr(ap, "color"):              # Python 3.14+ colours on a terminal or under FORCE_COLOR: never here
            ap.color = False
        out.append("")
        out += ap.format_usage().rstrip("\n").splitlines()
        formatter = ap._get_formatter()
        for a in ap._actions:
            if isinstance(a, argparse._HelpAction) or a.help == argparse.SUPPRESS:
                continue
            flag = a.option_strings[0] if a.option_strings else a.dest
            names = ", ".join(a.option_strings) if a.option_strings else a.dest
            words = " ".join(formatter._expand_help(a).split()) if a.help else ""
            out.append(f"  {names}  {words}".rstrip())
            out.append(f"      {_where(module, flag, make_line)}")
    out += ["", "OTHER PROGRAMS  (the menu does not run them; each has its own --help)"]
    width = max(len(m) for m in menu_choices.OTHER_PROGRAMS) + len("python3 src/.py --help") + 2
    for module, purpose in menu_choices.OTHER_PROGRAMS.items():
        out.append(f"  {f'python3 src/{module}.py --help':<{width}}{purpose}")
    return out


def document(first=None):
    """All the help's lines, and the index where `first`'s THIS SCREEN section starts (0 for None, where the usage
    paragraph stands in its place). Plain text: no colour codes."""
    import tui  # lazily: see the module docstring
    lines = []
    if first is None:
        lines += list(_USAGE)
    else:
        lines += [f"THIS SCREEN — {TITLES[first]}"] + _keys(first)
    lines += ["", "WHAT EACH ACTION DOES  (⏎ on a run; p goes straight to All files…)"]
    width = max(len(v) for v in tui.ACTION_LABELS.values()) + 2
    for act, label in tui.ACTION_LABELS.items():
        lines.append(f"  {label:<{width}}{ACTION_WORDS[act]}")
    lines += ["  On a custom flow there is no action screen: ⏎ opens the execution record, g makes it again."]
    lines += ["", "THE CHOICES AND THEIR WORDS  (the Make screen; the first value of each line is its default)"]
    for ln in menu_choices.LINES:
        lines.append(f"  {ln.label}")
        for _id, words, definition in ln.values:
            lines.append(f"    {words}  {definition}")
    lines += ["", "OTHER SCREENS" if first else "THE SCREENS AND THEIR KEYS"]
    for screen in SCREENS:
        if screen == first:
            continue
        lines += ["", f"  {TITLES[screen]}"] + ["  " + k for k in _keys(screen)]
    lines += [""] + _commands()
    return lines, 0 if first is None else lines.index(f"THIS SCREEN — {TITLES[first]}")


def text():
    """The whole document, as `menu.py --help` prints it: wrapped at 100 columns with a hanging indent."""
    return "\n".join(row for line in document(None)[0] for row in hang(line, 100))
