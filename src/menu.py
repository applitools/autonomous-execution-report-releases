"""The menu. PRESENTATION ONLY -- it computes nothing and claims nothing.

`src/menu.py` is the ONE command the quickstart teaches. With a terminal it hands over to
`tui.py`, the full-screen version that redraws in place and moves with the arrow keys;
without one -- a pipe, a CI job -- it prints the plain list below and stops, because a
menu that blocks on a prompt nobody can answer is a hang.

The pure functions here (`when`, `status_cell`, `render_list`) are the shared vocabulary:
`tui.py` imports them, so the two surfaces cannot disagree about what a status means or
how a start time is written.

The inventory comes from `results_list.rows`: one row per run file (the glob File › Open uses), a run's newest
fetched file first, so Enter and `g` on a run name the same file; generating a record shells to the one
command in `src/report.py`, so there is exactly one implementation of the honesty rules
and this module is not a second one.

The colour rule is the reason this module is testable. `src/status_style.py`: "A menu that
colours aborted red teaches the reader the opposite of what the PDF teaches." Aborted and
skipped did not run and are grey; unresolved awaits a human and is yellow; an unrecognised
status is cyan and is never guessed into a verdict.

Deliberately touches no network and no key: it reads what is already on disk. Fetching a
new run is still `src/fetch_run.py`.
"""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import index_page as ip
import menu_help
import results_list as rl
import status_style as ss

ANSI_RED = "\033[31m"
ANSI_GREEN = "\033[32m"
ANSI_YELLOW = "\033[33m"
ANSI_GREY = "\033[90m"
ANSI_CYAN = "\033[36m"
ANSI_BOLD = "\033[1m"
ANSI_DIM = "\033[2m"
ANSI_OFF = "\033[0m"

# The single mapping, derived from `status_style.style_for` so the menu and any other
# console cannot disagree about what a status means.
_ANSI = {"green": ANSI_GREEN, "red": ANSI_RED, "yellow": ANSI_YELLOW,
         "grey62": ANSI_GREY, "cyan": ANSI_CYAN}


def status_cell(run):
    """The vendor's status, coloured by the record's rules, padded for the column."""
    colour = _ANSI.get(ss.style_for(run.vendor_status), ANSI_CYAN)
    return f"{colour}{ss.label_for(run.vendor_status):<11}{ANSI_OFF}"


def when(run):
    """The run's own start, as `status_style.when_text` writes it everywhere."""
    return ss.when_text(run.started_at)


def search_text(run):
    """Everything a search looks at, in the words the list prints: name, short and full run id, the status
    label (so a run with no status is found by "not reported"), the run file, and the start time as `when`
    writes it (so "2026-09-15 15:12" finds what the reader sees, not the raw ISO stamp)."""
    return " ".join([run.name or "", run.run_id or "", getattr(run, "full_id", "") or "",
                     ss.label_for(run.vendor_status), run.bundle or "", when(run)]).lower()


def matches(run, query):
    """Case-insensitive substring match; several words must ALL match. An empty query matches every run."""
    hay = search_text(run)
    return all(word in hay for word in (query or "").lower().split())


def filter_runs(runs, query):
    """The runs a search keeps, in the list's own order. Pure: the full screen and `--search` share it."""
    return [r for r in runs if matches(r, query)]


def render_list(runs, snapshot=None):
    """The results list as one string. Pure -- takes runs, returns text, prints nothing.

    The title says "results", not "runs on this machine", because after a refresh the list
    holds both: bundles here and runs nobody here has fetched. Which one each row is, is
    the EVIDENCE cell's job, and `results_list.scope_lines` says what the list as a whole
    could and could not see.
    """
    out = [f"\n{ANSI_BOLD}  Applitools Autonomous — results{ANSI_OFF}\n",
           f"  {ANSI_DIM}{'#':>3}  {ss.VENDOR_STATUS_HEADER:<11}  "
           f"{'RUN':<10}  {'STARTED':<16}  {'EVIDENCE':<11}  NAME{ANSI_OFF}"]
    for i, r in enumerate(runs, 1):
        cell = rl.evidence_cell(r)
        # A not-fetched row is dimmed whole: there is nothing here to open, and a row that
        # looks like the others invites a keystroke that can only answer "nothing".
        evidence = (f"{ANSI_DIM}{cell:<11}{ANSI_OFF}" if not r.on_disk or not r.artifacts
                    else f"{cell:<11}")
        out.append(f"  {i:>3}  {status_cell(r)}  {r.run_id:<10}  "
                   f"{ANSI_DIM}{when(r):<16}{ANSI_OFF}  {evidence}  {rl.name_cell(r)}")
    out.append("")
    for line in rl.scope_lines(snapshot):
        out.append(f"  {ANSI_DIM}{line}{ANSI_OFF}")
    # The list's own limit, in the words the record already uses.
    out.append(f"\n  {ANSI_DIM}{ss.VENDOR_STATUS_NOTE}{ANSI_OFF}\n")
    return "\n".join(out)


def print_list(out_dir="out", query=""):
    """The plain list, or with `query` only the runs it matches. No prompt, no screen control -- safe
    down a pipe."""
    runs, snapshot = rl.rows(out_dir)
    print(render_list(filter_runs(runs, query), snapshot))
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("-h", "--help"):
        # The same document `?` opens in the menu, made from the same function: the help cannot drift from it.
        print(menu_help.text())
        return 0
    if argv and argv[0] == "--search":
        if len(argv) < 2:
            print(menu_help.USAGE_LINE, file=sys.stderr)
            return 2
        return print_list(argv[2] if len(argv) > 2 else "out", argv[1])
    out_dir = argv[0] if argv else "out"
    # A full screen needs a terminal. Imported here, not at module scope: `tui` imports
    # this module for its vocabulary, and a top-level import either way is a cycle.
    if sys.stdin.isatty() and sys.stdout.isatty():
        import tui
        return tui.run(out_dir)
    return print_list(out_dir)


if __name__ == "__main__":
    raise SystemExit(main())
