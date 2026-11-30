"""What the menu does with every flag of every script it runs.

EXPOSE: a reader would choose it, so it becomes a line on the Make screen. HIDDEN: dev/test-only, machine
protocol, a typed file path, or dangerous; command-line only, listed on the ? commands page as such. SET: the menu
fixes its value, by passing it or by deliberately taking the script's default. tests/test_menu_inventory.py fails
when a script gains a flag this table does not classify.
"""
import argparse
import importlib
import json
import os
import shlex
import sys
from typing import NamedTuple

EXPOSE, SET, HIDDEN = "expose", "set", "hidden"

# The scripts the menu reaches, in the help's order.
MENU_SCRIPTS = ("report", "execution_report", "compare_report", "fetch_run", "html_report",
                "demo_page", "demo_serve", "package_review")

_SRC = os.path.dirname(os.path.abspath(__file__))

_PASSED = "report.py names it"

# Flags belong in build_parser: parser_flags reads only that, so a flag added in main after build_parser
# escapes the drift test in tests/test_menu_inventory.py.
INVENTORY = {
    "report": {
        "target": (SET, "the row's bundle (or full run id)"),
        "-o": (SET, "the menu's OUT_DIR"),
        "--offline": (EXPOSE, "Read the run from Applitools first: No. Builds from the file here, no key, no network"),
        "--diff-layout": (EXPOSE, "already a report.py flag; the menu passes crop or shrink from the Page comparison layout line"),
        "--refresh": (SET, "is the r key"),
        "--check": (SET, "./menu runs it before the menu opens; the ? page names the command"),
        "--clear-setting": (HIDDEN, "edits the review page's Settings; that dialog owns it"),
        "--format": (EXPOSE, "protocol/full is the main choice a QA reader makes"),
        "--screens": (EXPOSE, "after/main/all/none only; a typed step list (2,4,6) stays command-line"),
        "--no-lock": (EXPOSE, "one 'Lock the PDFs' line drives both records' --no-lock"),
        "--abridged": (EXPOSE, "Page comparison register: Complete / Left out"),
    },
    "execution_report": {
        "input": (SET, _PASSED),
        "-o": (SET, _PASSED),
        "--format": (EXPOSE, "protocol/full is the main choice a QA reader makes; report.py passes it"),
        "--screens": (EXPOSE, "after/main/all/none only; a typed step list stays command-line"),
        "--diff-layout": (EXPOSE, "via report.py"),
        "--no-lock": (EXPOSE, "the 'Lock the PDFs' line; report.py passes it"),
        "--owner-password": (HIDDEN, "lands in shell history; the environment variable is the route"),
    },
    "compare_report": {
        "input": (SET, _PASSED),
        "-o": (SET, _PASSED),
        "--csv-dir": (SET, _PASSED),
        "--abridged": (EXPOSE, "Page comparison register: Complete / Left out; report.py passes it"),
        "--no-lock": (EXPOSE, "the same 'Lock the PDFs' line"),
        "--arms": (HIDDEN, "declares an estate role the data cannot show; command line only (ruled)"),
        "--no-csv": (HIDDEN, "R2/R3 require the CSVs; a menu must not offer to drop a requirement"),
        "--owner-password": (HIDDEN, "lands in shell history; the environment variable is the route"),
    },
    "fetch_run": {
        "--run": (SET, "report.py's fetch_command"),
        "-o": (SET, "report.py's fetch_command"),
        "--images": (SET, "report.py's fetch_command"),
        "--new-only": (SET, "report.py's fetch_command"),
        "--account-id": (SET, "report.py loads .env into the environment"),
        "--plan": (HIDDEN, "executes tests with an execute key; the menu makes records, it does not run tests"),
        "--test": (HIDDEN, "executes tests with an execute key; the menu makes records, it does not run tests"),
        "--interval": (HIDDEN, "only means something with --plan/--test"),
        "--timeout": (HIDDEN, "only means something with --plan/--test"),
    },
    "html_report": {
        "bundle": (SET, _PASSED),
        "-o": (SET, _PASSED),
    },
    "demo_page": {
        "bundle": (SET, "review_launch.build_cmd"),
        "-o": (SET, "review_launch.build_cmd"),
        "--production": (SET, "review_launch.build_cmd; hosts are inferred or asked"),
        "--migrated": (SET, "review_launch.build_cmd; hosts are inferred or asked"),
        "--fetch-clean": (SET, "review_launch.build_cmd"),
        "--check-links": (SET, "review_launch.build_cmd"),
        "--offline": (EXPOSE, "the same 'Read the run from Applitools first: No' line, applied to the review page"),
        "--layout-threshold": (HIDDEN, "the Layout drift threshold is a per-site-pair setting beside WCAG; Settings > Applitools keys... owns it (the --clear-setting analogue)"),
        "--layout-threshold-kept": (HIDDEN, "internal: carries the threshold the page being rebuilt was built at; the Settings dialog's Apply passes it"),
        "--check-links-again": (HIDDEN, "the review page's File > Check links again owns it"),
        "--progress": (HIDDEN, "machine protocol for File > Open's dialog"),
        "--link-store": (HIDDEN, "a typed file path whose default is right"),
        "--speed-file": (HIDDEN, "a typed file path whose default is right"),
        "--psi-file": (HIDDEN, "a typed file path whose default is right"),
        "--sheet-csv": (HIDDEN, "a typed file path whose default is right"),
        "--sheet-xlsx": (HIDDEN, "a typed file path whose default is right"),
    },
    "demo_serve": {
        "page_dir": (SET, "review_launch"),
        "--port": (SET, "review_launch picks a free port"),
    },
    "package_review": {
        "review_dir": (SET, "the run's page"),
        "--out": (SET, "~/Downloads, printed after the zip is made"),
        "--marks": (HIDDEN, "the menu cannot see the browser's marks (it says so)"),
    },
}

# Programs the menu does not run: every flag is HIDDEN and the ? page lists one line each.
OTHER_PROGRAMS = {
    "a11y_lane": "The accessibility (and, on demand, speed) lane's engine: neither is measured by Applitools.",
    "psi_lane": "PageSpeed Insights scores (Performance, Accessibility) of each compared page on both hosts.",
    "compare_export": "The three CSVs of the page comparison: one page per row, one defect per row, and the join.",
    "pair_urls": "Derives the production to migrated URL pairing from both sitemaps.",
    "templatize": "Turns raw URLs into the {baseurl} / {fileextension} form Autonomous parameterises over.",
    "triage_ui": "A local triage surface: every difference a run found, and mark the ones that are fine.",
}


def parser_flags(module):
    """The flags of src/<module>.py's build_parser: each option's first string, or a positional's dest."""
    if _SRC not in sys.path:
        sys.path.insert(0, _SRC)
    ap = importlib.import_module(module).build_parser()
    return {(a.option_strings[0] if a.option_strings else a.dest)
            for a in ap._actions if not isinstance(a, argparse._HelpAction)}


class Line(NamedTuple):
    key: str
    label: str
    values: tuple  # ((value_id, words, definition), ...); the first is the default


LINES = (
    Line("format", "Execution record", (
        ("protocol", "Protocol (compact)",
         "The compact record: a header, one tally row, the step table and compact back matter, six to seven pages for a 20-step flow."),
        ("full", "Full (complete)",
         "The complete record, with Conclusion, Coverage, Findings and Approvals."),
    )),
    Line("screens", "Screens in the record", (
        ("after", "After each step",
         "Embeds the screen each step that ran left behind."),
        ("main", "Image checks and failed steps",
         "Embeds the screens of image validations and of every failed step."),
        ("all", "Every screen",
         "Embeds every screen the run captured."),
        ("none", "None",
         "Embeds no screens. Screens not embedded are still accounted for: counted in the Deviations (Protocol) or listed in the screen index (Full)."),
    )),
    Line("diff_layout", "Comparison pictures", (
        ("stack", "Stacked",
         "Each comparison with a baseline shows the regions Applitools described, cut out, with the baseline above the checkpoint at full width."),
        ("crop", "Cropped, side by side",
         "Each comparison with a baseline shows the baseline beside the checkpoint, each pair cut to the described regions at half size or more, the rest counted in words."),
        ("shrink", "Shrunk to fit",
         "Each comparison with a baseline shows every differing area whole, side by side, scaled to fit the page."),
    )),
    Line("register", "Page comparison register", (
        ("complete", "Complete",
         "The page comparison record carries the defect register, the complete per-defect enumeration."),
        ("left_out", "Left out",
         "The page comparison record leaves out the defect register and says so on page 1, with the count it omitted; it is a different record, not a view of the complete one."),
    )),
    Line("lock", "Lock the PDFs", (
        ("locked", "Locked",
         "A reader can open and print it; nothing can change it."),
        ("unlocked", "Unlocked",
         "A draft: nothing stops it being edited. Saved as \u2026-UNLOCKED.pdf, beside the locked record, never over it."),
    )),
    Line("read", "Read the run from Applitools", (
        ("yes", "Yes, read it again first",
         "Tries to read the run from Applitools again before building. If it cannot (no key, or the read fails), it builds from the file here and says so."),
        ("no", "No, build from the file here",
         "Builds from the run file already here, as it stands: no key and no network."),
    )),
)

DEFAULTS = {ln.key: ln.values[0][0] for ln in LINES}

_FLAG = {  # (line, value) -> argv tokens; a line's default value adds none
    ("format", "full"): ["--format", "full"],
    ("screens", "main"): ["--screens", "main"], ("screens", "all"): ["--screens", "all"],
    ("screens", "none"): ["--screens", "none"],
    ("diff_layout", "crop"): ["--diff-layout", "crop"], ("diff_layout", "shrink"): ["--diff-layout", "shrink"],
    ("register", "left_out"): ["--abridged"],
    ("lock", "unlocked"): ["--no-lock"],
    ("read", "no"): ["--offline"],
}


def applies(line_key, choices, flow, on_disk):
    """None when the line applies; else the dim words drawn in place of its value."""
    if line_key == "diff_layout" and choices.get("format") == "full":
        return "applies to Protocol only"
    if line_key == "register" and flow:
        return "no comparison record for a custom flow"
    if line_key == "read" and not on_disk:
        return "Yes \u2014 there is no file here to build from"
    return None


def flags(choices, flow=False, on_disk=True):
    out = []
    for ln in LINES:
        if applies(ln.key, choices, flow, on_disk) is None:
            out += _FLAG.get((ln.key, choices.get(ln.key, DEFAULTS[ln.key])), [])
    return out


def will_run(target, choices, flow=False, on_disk=True, out_dir=None):
    """The command as the Make screen shows it. `-o <out_dir>` is shown only when the menu's folder is not
    the default ./out (the make always passes it)."""
    if os.path.isabs(target):
        rel = os.path.relpath(target)
        target = target if rel.startswith("..") else rel   # outside the working folder: the absolute path
    out = ["-o", shlex.quote(out_dir)] if out_dir and os.path.realpath(out_dir) != os.path.realpath("out") else []
    return " ".join(["report.py", shlex.quote(target)] + flags(choices, flow, on_disk) + out)


def made_with(choices, flow=False, on_disk=True):
    words = []
    for ln in LINES:
        v = choices.get(ln.key, DEFAULTS[ln.key])
        if v != DEFAULTS[ln.key] and applies(ln.key, choices, flow, on_disk) is None:
            w = next((w for i, w, _ in ln.values if i == v), None)
            if w is None:
                continue
            words.append(f"{ln.label}: " + (w.split(" (")[0] if w.endswith(")") else w))  # Each value names its line
    return "Made with: " + " \u00b7 ".join(words) if words else None


_STORE = ".menu-choices.json"


def load(out_dir):
    try:
        with open(os.path.join(out_dir, _STORE), encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    got = dict(DEFAULTS)
    for ln in LINES:
        val = raw.get(ln.key)
        if ln.key != "lock" and isinstance(val, str) and val in {v[0] for v in ln.values}:
            got[ln.key] = val
    return got


def save(out_dir, choices):
    """Every key but lock: Unlocked is never remembered. True when written; never raises OSError."""
    keep = {k: choices[k] for k in DEFAULTS if k != "lock" and k in choices}
    path = os.path.join(out_dir, _STORE)
    tmp = path + ".tmp"
    try:
        os.makedirs(out_dir, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(keep, f, indent=2)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
