"""Status -> console style, encoding the record's honesty rules.

This exists as its own module for two reasons: the mapping must live in exactly one place,
and it must be testable without importing rich.

The rule that matters: aborted and skipped are NOT failures, and unresolved is neither a
pass nor a fail. A console that colours them red trains the reader to read the PDF wrong.
"""

_STYLES = {
    "passed": "green",
    "failed": "red",
    "error": "red",
    "aborted": "grey62",     # did not run - not a defect
    "skipped": "grey62",     # did not run - not a defect
    "unresolved": "yellow",  # awaiting a human verdict
}
# "completed" is deliberately NOT mapped: it is a lifecycle state this repo has never
# observed in either plan-executions or step-executions (docs/API-NOTES.md, docs/
# DATA-REFERENCE.md both record the observed set as passed|failed|aborted|skipped). An
# unobserved status falls through to _UNKNOWN rather than being guessed into a verdict.

# Anything unrecognised. Deliberately not green and not red: an unknown status must never
# be guessed into a verdict.
_UNKNOWN = "cyan"

# The run list shows the VENDOR's status and nothing else. `plan-executions` returns
# combined_status / ui_status; deriving this record's verdict needs the whole bundle, which
# the list does not have. So the column names its source, and the list states its own limit.
VENDOR_STATUS_HEADER = "Applitools status"

VENDOR_STATUS_NOTE = (
    "This column is Applitools' own status for the run. No verdict has been derived for "
    "these rows: deriving one needs the full run, which this list has not fetched. "
    "Generate the record to see this tool's verdict beside Applitools'."
)


def style_for(status):
    if not status:
        return _UNKNOWN
    return _STYLES.get(str(status).lower(), _UNKNOWN)


def label_for(status):
    if not status:
        return "Not reported"
    return str(status)


def when_text(raw):
    """`2026-09-21T12:34:17.940Z` -> `2026-09-21 12:34`. Verbatim, never converted.

    No timezone conversion: a run's `started_at` is what Applitools reported, and shifting
    it to this laptop's zone would make the console and the record disagree about when the
    run started. Anything that does not parse is shown as it arrived rather than blanked.

    Lives here rather than in the console because two surfaces print it -- the run list and
    the results list -- and "two code paths for one derived claim is the defect" applies to
    a rendered timestamp as much as to a count.
    """
    text = str(raw or "").strip()
    if not text:
        return "not reported"
    head = text.replace("T", " ")
    return head[:16]
