"""The results list: the account's runs joined to the bundles on this machine.

`disk_rows` reads the run files on disk, one row per file. `plan-executions` lists the account's runs.
Neither alone is the results list -- the first omits every run nobody here has fetched,
the second omits every bundle older than the page guard -- so this module joins them and
marks every row with the side it came from. A row from the account that read as a run
whose evidence is on this machine would put a button in front of a reader with nothing
behind it.

RENDERS AND JOINS, NEVER DERIVES. Like `index_page`, this module loads no bundle through
`execution_report.collect` and runs no verdict cascade. The status column is the
vendor's own, under the vendor's name, carrying `status_style.VENDOR_STATUS_NOTE` -- and
for a not-fetched row there is not even a bundle to derive a verdict from.

Two claims this module makes about ITSELF, which the list must print or it lies:

- **When the account was listed.** The snapshot is a cache. A cached list that does not
  say when it was taken reads as live, and the run the product owner started two minutes ago is
  missing from it for a reason the reader cannot see.
- **Whether the walk finished.** `api.paginate` stops at a page guard. A list that read
  the newest 50 of 200 runs and prints them as the account's runs is the same defect as a
  count quoted at the wrong grain: every row true, the total a lie.

The snapshot is `out/results.json`, and it is NOT `out/runs.json`. That file means
"fetched here": every line carries a `fetched_at`, and it is the only copy of the
prefix -> full id mapping. Writing a run nobody has fetched into it would make that stamp
false for the row and put the one mapping that cannot be rebuilt at risk.
"""
import glob
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import api
import index_page as ip
from execution_report import is_custom_flow
import status_style as ss

SNAPSHOT_NAME = "results.json"

# Every run file on this machine, not index_page's `run-*-bundle.json`: report.py's re-read and File › Open's fetch
# write `run-<p>-bundle.<stamp>Z.json` and never write over a file, so the narrow glob listed the OLD file of a run
# that had been re-read and never listed a run fetched only by Open. A glob is a claim about what it excludes.
# open_runs (File › Open) and review_launch (the menu's launcher) take the glob and the name rule from here, so the
# menu and Open list the same files and key them alike.
GLOB = "run-*-bundle*.json"
_NAME = re.compile(r"^run-(.+?)-bundle(.*)\.json$")


def bundle_names(out_dir):
    """Every file the glob sees that the name rule can key: `run--bundle.json` matches GLOB with no run in its name,
    and keying it raised at server start, in /api/runs and in the menu (Fable M1) -- it is skipped, never a crash."""
    return sorted(n for n in (os.path.basename(p) for p in glob.glob(os.path.join(out_dir, GLOB))) if _NAME.match(n))


def bundle_key(name):
    """`1a2b3c4d` for run-1a2b3c4d-bundle.json; `1a2b3c4d--analyze-2026-09-29` for the analyze file. "--" never
    collides with the backup dirs on disk (review-1a2b3c4d.old, review-1a2b3c4d.bak-2210)."""
    m = _NAME.match(name or "")
    if not m:
        raise ValueError(f"{name!r} is not a run file name")
    prefix, suffix = m.group(1)[:8], m.group(2).lstrip(".")
    return prefix if not suffix else f"{prefix}--{re.sub(r'[^A-Za-z0-9._-]', '_', suffix)}"


@dataclass
class FileRun(ip.Run):
    """One run FILE as a list row. A run can have several files (a re-read never writes over the one it read), and
    each builds a different page, so the row's identity is its filename (`bundle`); `fetched_at` orders a run's
    files newest first."""
    fetched_at: str = ""


def disk_rows(out_dir="out"):
    """One row per run file, the run's records on every row of the run (they name the run, not the file).

    A file that cannot be read is left out, as `index_page.collect` leaves it out."""
    rows = []
    for name in bundle_names(out_dir):
        try:
            with open(os.path.join(out_dir, name)) as fh:
                bundle = json.load(fh)
            result = (bundle.get("run") or {}).get("result") or {}
            fetched = (bundle.get("report") or {}).get("fetched_at") or ""
        except (OSError, ValueError, AttributeError):
            continue
        prefix = bundle_key(name).split("--")[0]
        rows.append(FileRun(run_id=prefix, name=result.get("name") or "(unnamed run)",
                            vendor_status=result.get("status") or "",
                            started_at=result.get("started_at") or "", bundle=name,
                            artifacts=ip.artifacts_for(out_dir, prefix, record_only=is_custom_flow(bundle)),
                            full_id=str(result.get("id") or ""), fetched_at=str(fetched)))
    return rows


def _order(r):
    """Newest run first; within a run, its newest fetched file first -- the row the cursor reaches first, so Enter
    and `g` on a run name the same file by default. A file with no fetch stamp sorts below every stamped one."""
    return (r.started_at or "", r.run_id, getattr(r, "fetched_at", "") or "", r.bundle or "")

# The command a reader runs to take a new snapshot. One string, because the list prints it
# in three different sentences and they must not drift apart.
REFRESH_COMMAND = "python3 src/report.py --refresh"


def row_from_item(item):
    """One `plan-executions` item, reduced to what a list row needs.

    `combined_status` is the vendor's status and the only one taken: `ui_status` is a
    second vendor field that agreed with it on all 50 rows read from the live account
    2026-09-22, and where two vendor fields CAN disagree, silently preferring whichever is
    present would publish a status no single field asserted. A run the vendor gave no
    status is left empty for `status_style.label_for` to write as "Not reported", never
    guessed into one.

    The full run id is kept whole. The bundle on disk is named by the first eight hex
    characters, which is not enough to ask the API about the run again -- so dropping the
    rest here would make a not-fetched row unfetchable.
    """
    meta = item.get("metadata") or {}
    res = item.get("resource") or {}
    run_id = str(meta.get("id") or "")
    return {"run_id": run_id,
            "prefix": run_id[:8],
            "name": res.get("name") or "",
            "vendor_status": res.get("combined_status") or "",
            "run_type": res.get("run_type") or "",
            "started_at": res.get("started_at") or ""}


def refresh(account_id, limit=50, max_pages=20, key_value=None, now=None):
    """Read the account's runs and return a snapshot. Touches the network; writes nothing.

    `max_pages` is the guard, and whether it was reached is recorded rather than hidden:
    `api.paginate` fills `state`, and `complete`/`reason` travel into the snapshot so
    every surface that prints the list can also print what the list could not see.
    """
    state = {}
    params = {"accountId": account_id, "order": "desc", "order_by": "created_at"}
    items = [row_from_item(i) for i in
             api.paginate("plan-executions", params, limit=limit, max_pages=max_pages,
                          key_value=key_value, state=state)]
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return {"refreshed_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "account_id": account_id,
            "complete": bool(state.get("complete")),
            "reason": state.get("reason"),
            "pages": state.get("pages", 0),
            "items": items}


def snapshot_path(out_dir="out"):
    return os.path.join(out_dir, SNAPSHOT_NAME)


def write_snapshot(snapshot, out_dir="out"):
    """Write the snapshot, and nothing else. `runs.json` is never opened from here."""
    os.makedirs(out_dir, exist_ok=True)
    path = snapshot_path(out_dir)
    with open(path, "w") as fh:
        json.dump(snapshot, fh, indent=1)
    return path


def read_snapshot(out_dir="out"):
    """The snapshot, or None when there is not a readable one.

    None means "the account has not been listed here", which the list prints as such. It
    must never be softened into an empty list of runs: "no runs in this account" and "this
    machine has never asked" are different sentences and the reader acts differently on
    each.

    Unreadable text is moved aside under `.bad` rather than deleted -- the same rule
    `fetch_run.record_run` follows for `runs.json`. A snapshot is rebuildable, but a file
    silently destroyed on read is how a reader loses the evidence of what went wrong.
    """
    path = snapshot_path(out_dir)
    try:
        with open(path) as fh:
            snapshot = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        try:
            os.replace(path, path + ".bad")
        except OSError:
            pass
        return None
    return snapshot if isinstance(snapshot, dict) else None


def read_index(out_dir="out"):
    """`runs.json` as a list, or empty. Read only -- this module never writes it."""
    try:
        with open(os.path.join(out_dir, "runs.json")) as fh:
            rows = json.load(fh)
    except (OSError, ValueError):
        return []
    return rows if isinstance(rows, list) else []


def merge(disk_runs, snapshot, index=None):
    """Bundles on disk joined to the account's listed runs, newest first.

    A listed run is claimed as on disk only when a bundle here is THIS run's evidence. A file that holds the run's
    full id is joined by it (a run fetched only into a timestamped file is still this run's evidence). Otherwise:
    Two runs can share eight hex characters; `runs.json` maps a prefix to the full id it
    was fetched from, so when it names a different run the bundle here is not this run's
    and the listed run stays a not-fetched row of its own. Where the index says nothing,
    the prefix is taken at face value -- that is the only claim available, and it is the
    one the bundle filename already makes.

    Every disk run survives the join. A run older than the refresh's page guard is absent
    from the snapshot and present here; dropping it would lose a record the reader has.
    """
    by_id, by_prefix = {}, {}
    for run in disk_runs:
        run.on_disk = True
        if run.full_id:
            by_id.setdefault(run.full_id, run)
        else:
            by_prefix.setdefault(run.run_id, []).append(run)
    known = {str(r.get("prefix") or ""): str(r.get("run_id") or "")
             for r in (index or []) if isinstance(r, dict)}

    rows = list(disk_runs)
    for item in (snapshot or {}).get("items", []):
        if item["run_id"] in by_id:          # the file holds this run's full id: the strongest claim there is
            continue
        prefix = item.get("prefix") or ""
        here = by_prefix.get(prefix)
        mapped = known.get(prefix)
        same_run = bool(here) and (not mapped or mapped == item["run_id"])
        if same_run:
            for run in here:
                run.full_id = item["run_id"]
            continue
        rows.append(ip.Run(run_id=prefix, name=item.get("name") or "(unnamed run)",
                           vendor_status=item.get("vendor_status") or "",
                           started_at=item.get("started_at") or "",
                           bundle="", artifacts=[], on_disk=False,
                           full_id=item["run_id"]))
    rows.sort(key=_order, reverse=True)
    return rows


def rows(out_dir="out"):
    """The merged list and the snapshot it was merged against."""
    snapshot = read_snapshot(out_dir)
    return merge(disk_rows(out_dir), snapshot,
                 index=read_index(out_dir)), snapshot


def evidence_cell(run):
    """What this row has here, in the words the reader's next action needs.

    "none" is a claim about a run's artifacts. A run nobody fetched has no artifacts
    BECAUSE nobody fetched it, and the reader's next action differs: generate the records
    from a bundle that is here, or fetch the run first.
    """
    if not run.on_disk:
        return "not fetched"
    n = len(run.artifacts)
    return f"{n} file{'s' if n != 1 else ''}" if n else "none"


def name_cell(run):
    """The row's name, and for a run file the file itself: one run can have several, and the list must say which
    one Enter and `g` will use."""
    return f"{run.name} · {run.bundle}" if run.on_disk and run.bundle else run.name


def scope_lines(snapshot, refresh=None):
    """What the list could and could not see, as sentences. Always at least one.

    `refresh` is how the reader takes a new snapshot, as a verb phrase; the default runs the command. The terminal
    menu passes "press r" -- its `r` key does it, and naming a shell command there sends the reader out of the menu.

    Silence here is the failure mode: a list with no stamp reads as live, and a list that
    stopped at the page guard reads as the whole account.
    """
    how = refresh or f"run `{REFRESH_COMMAND}`"
    if not snapshot:
        return [f"This machine has not been listed against the account, so these are only "
                f"the runs whose evidence is already here. {how[:1].upper() + how[1:]} to "
                f"list the account's runs."]
    stamp = ss.when_text(snapshot.get("refreshed_at"))
    listed = len(snapshot.get("items") or [])
    if snapshot.get("complete"):
        head = (f"The account was listed {stamp} UTC: {listed} run(s). ")
    else:
        head = (f"The account was listed {stamp} UTC and the list did not finish, so this "
                f"is at least {listed} run(s) and may not be all of them "
                f"({snapshot.get('reason') or 'the walk stopped short'}). ")
    return [head + f"Runs started since then are not here; {how} again."]


def render(rows_, snapshot):
    """The results list as one string. Pure -- takes rows, returns text, prints nothing."""
    out = ["\n  Applitools Autonomous — results\n",
           f"  {'#':>3}  {ss.VENDOR_STATUS_HEADER:<11}  {'RUN':<10}  {'STARTED':<16}  "
           f"{'EVIDENCE':<11}  NAME"]
    for i, r in enumerate(rows_, 1):
        out.append(f"  {i:>3}  {ss.label_for(r.vendor_status):<11}  {r.run_id:<10}  "
                   f"{ss.when_text(r.started_at):<16}  {evidence_cell(r):<11}  {name_cell(r)}")
    out.append("")
    for line in scope_lines(snapshot):
        out.append(f"  {line}")
    out.append(f"\n  {ss.VENDOR_STATUS_NOTE}\n")
    return "\n".join(out)
