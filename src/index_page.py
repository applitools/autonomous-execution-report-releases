"""The demo index — one page that fronts every run whose evidence is on disk.

RENDERS, NEVER COMPUTES. This page loads no bundle through `execution_report.collect`
and runs no verdict cascade. It reads the vendor's own status off the fetched bundle,
labels it with the vendor's name, and links whatever artifacts exist beside it.

That restraint is the whole design. `src/record_verdict.py` exists because Applitools'
status and this record's verdict disagree -- a baseline-only run reads `passed` at the vendor and
`Baseline established` in the record, because nothing was compared. A menu that reprinted
one as the other would contradict the PDF it is linking to, on the same screen. So the
column names its source and the page says, in `status_style.VENDOR_STATUS_NOTE`, that no
verdict has been derived here. Generate the record to get one.
"""
import glob
import html as _html
import json
import os
import sys
from dataclasses import dataclass, field

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sealed
import status_style as ss


@dataclass(frozen=True)
class Artifact:
    label: str
    href: str
    kind: str      # 'pdf' | 'html' | 'csv'
    bytes: int = 0


@dataclass
class Run:
    run_id: str
    name: str
    vendor_status: str
    started_at: str
    bundle: str
    artifacts: list = field(default_factory=list)
    # Filled by `results_list.merge`, which joins these rows against the account's own
    # run list. `collect` leaves both at their defaults: everything it returns came
    # from a bundle on this machine, which is what `on_disk` means. `full_id` is the
    # whole run UUID where it is known -- a bundle is named by eight hex characters,
    # which is too few to ask the API about the run again. The HTML page ignores both.
    on_disk: bool = True
    full_id: str = ""


# What each artifact is FOR, in the reader's terms. The filename is the tool's vocabulary;
# a customer reading this page has never seen it.
_KINDS = (
    ("-Execution-Report.pdf", "Execution record", "pdf",
     "The sealed, tamper-evident record of what ran."),
    ("-Comparison.pdf", "Page comparison", "pdf",
     "Page-by-page differences, one defect per row."),
    ("-Results.html", "Triage view", "html",
     "The same findings, sortable, for working through."),
    ("-comparisons.csv", "Pages (CSV)", "csv", "One page comparison per row."),
    ("-defects.csv", "Defects (CSV)", "csv", "One defect per row."),
    ("-occurrences.csv", "Occurrences (CSV)", "csv", "One occurrence per row."),
)

# An unlocked build (report.py --no-lock) writes -UNLOCKED names, and compare_report names its CSVs after its PDF.
# Tested BEFORE _KINDS: "-Comparison-UNLOCKED-comparisons.csv" also ends with "-comparisons.csv". The labels must
# not start with "Execution record" / "Page comparison": artifact_for, record_only and record_index match by that.
_UNLOCKED_NOTE = "Not locked: nothing stops it being edited. The locked record, if made, is a separate file."
_UNLOCKED = (
    ("-Execution-Report-UNLOCKED.pdf", "Unlocked draft · execution record", "pdf", _UNLOCKED_NOTE),
    ("-Comparison-UNLOCKED.pdf", "Unlocked draft · page comparison", "pdf", _UNLOCKED_NOTE),
    ("-Comparison-UNLOCKED-comparisons.csv", "Unlocked draft · pages (CSV)", "csv", _UNLOCKED_NOTE),
    ("-Comparison-UNLOCKED-defects.csv", "Unlocked draft · defects (CSV)", "csv", _UNLOCKED_NOTE),
    ("-Comparison-UNLOCKED-occurrences.csv", "Unlocked draft · occurrences (CSV)", "csv", _UNLOCKED_NOTE),
)

# The same artifacts under the tool's own working filenames. `results-<id>.html` and
# `whatran-<id>.html` are what the generators write when no report name was given; the
# reader has never seen either word, so the page names the thing, not the file.
_PREFIXES = (
    ("results-", "Triage view", "html"),
    ("whatran-", "What ran", "html"),
    ("cmp-", "Page comparison", "pdf"),
)


def _pretty_size(n):
    if n >= 1_048_576:
        return f"{n / 1_048_576:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


def artifacts_for(out_dir, run_id, record_only=False):
    """The records on disk that name this run id, as `collect` lists them for its row. One rule: the results
    list calls it for a run whose only file is a timestamped re-read, which `collect`'s glob does not see.

    `record_only` is a custom flow's ("custom flows only should have Execution record and not
    the others"): only its execution record is listed. A comparison, results page or CSV an older build left on
    disk is not deleted -- it is simply not offered."""
    if record_only:
        return [a for a in artifacts_for(out_dir, run_id) if a.label.startswith("Execution record")]
    arts = []
    for fn in sorted(os.listdir(out_dir)):
        if run_id not in fn or fn.endswith("-bundle.json"):
            continue
        full = os.path.join(out_dir, fn)
        if not os.path.isfile(full):
            continue
        label, kind = None, None
        for suffix, lab, k, _ in _UNLOCKED + _KINDS:
            if fn.endswith(suffix):
                label, kind = lab, k
                break
        if label is None:
            for prefix, lab, k in _PREFIXES:
                if fn.startswith(prefix):
                    label, kind = lab, k
                    break
        if label is None:
            ext = fn.rsplit(".", 1)[-1].lower()
            if ext not in ("pdf", "html", "csv"):
                continue
            kind = ext
            label = fn
        arts.append(Artifact(label=label, href=fn, kind=kind,
                             bytes=os.path.getsize(full)))
    # The run's finalized copies live in their own folder (`sealed.dir_for`),
    # never flat in out/, and each is a record the reader can open. The sidecar beside a
    # copy is its facts, not a file of its own, so it is not listed.
    for s in sealed.list_sealed(out_dir, run_id):
        arts.append(Artifact(label="Sealed record", kind="html", bytes=s.bytes,
                             href=os.path.relpath(s.path, out_dir)))
    # The records lead, the spreadsheets follow: a reader opening this page wants the
    # document, and the CSV is what they take away afterwards. Within a kind, the
    # order the `_KINDS` table declares.
    _order = {"pdf": 0, "html": 1, "csv": 2}
    _decl = {lab: i for i, (_, lab, _k, _d) in enumerate(_KINDS + _UNLOCKED)}
    arts.sort(key=lambda a: (_order.get(a.kind, 9), _decl.get(a.label, 99), a.href))
    # Two files can legitimately answer to the same name -- a named record and the
    # generator's own working copy are both a triage view. Two identical buttons is a
    # worse answer than a longer one, so a repeated label carries its filename.
    seen = [a.label for a in arts]
    arts = [Artifact(label=(f"{a.label} · {a.href.rsplit('.', 1)[0]}"
                           if seen.count(a.label) > 1 else a.label),
                     href=a.href, kind=a.kind, bytes=a.bytes)
            for a in arts]
    return arts


def collect(out_dir="out"):
    """Every fetched bundle, newest first, with the artifacts that name its run id.

    An artifact is claimed for a run only when the run id appears in its filename. A PDF
    that does not name its run is not attributed to one -- guessing here would put the
    wrong record behind the right button.
    """
    runs = []
    for path in sorted(glob.glob(os.path.join(out_dir, "run-*-bundle.json"))):
        base = os.path.basename(path)
        run_id = base[len("run-"):-len("-bundle.json")]
        try:
            with open(path) as fh:
                bundle = json.load(fh)
        except (OSError, ValueError):
            continue
        result = (bundle.get("run") or {}).get("result") or {}
        from execution_report import is_custom_flow
        arts = artifacts_for(out_dir, run_id, record_only=is_custom_flow(bundle))
        runs.append(Run(run_id=run_id,
                        name=result.get("name") or "(unnamed run)",
                        vendor_status=result.get("status") or "",
                        started_at=result.get("started_at") or "",
                        bundle=base,
                        artifacts=arts))
    runs.sort(key=lambda r: (r.started_at or "", r.run_id), reverse=True)
    return runs


def _esc(s):
    return _html.escape(str(s if s is not None else ""))


# The badge classes mirror `html_report.py` so a status looks the same on every surface.
# Aborted and skipped are grey, not red: they did not run, and that is not a failure.
_BADGE = {"passed": "b-passed", "failed": "b-failed", "error": "b-failed",
          "unresolved": "b-unresolved", "aborted": "b-notrun", "skipped": "b-notrun"}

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
.wrap{max-width:64rem;margin:0 auto;padding:2.75rem 1.25rem 5rem}
header.top{border-bottom:1px solid var(--rule);padding-bottom:1.4rem;margin-bottom:1.5rem}
.eyebrow{font-size:.75rem;letter-spacing:.09em;text-transform:uppercase;color:var(--muted);
 font-weight:600;margin:0 0 .45rem}
h1{font-size:clamp(1.6rem,1.1rem + 1.8vw,2.3rem);line-height:1.15;margin:0 0 .5rem;
 letter-spacing:-.018em}
.sub{color:var(--muted);font-size:.95rem;margin:0;max-width:46rem}
.note{font-size:.86rem;color:var(--muted)}
.limit{background:var(--warn-bg);border:1px solid color-mix(in srgb,var(--warn) 30%,transparent);
 border-radius:12px;padding:.85rem 1.05rem;margin:0 0 2rem;font-size:.89rem}
.limit strong{color:var(--warn)}
.run{background:var(--panel);border:1px solid var(--rule);border-radius:16px;
 padding:1.15rem 1.3rem 1.25rem;box-shadow:var(--shadow);margin:0 0 1.1rem;
 transition:box-shadow .16s ease,transform .16s ease}
.run:hover{box-shadow:0 2px 4px rgba(20,20,30,.07),0 12px 32px rgba(20,20,30,.09)}
.rhead{display:flex;flex-wrap:wrap;gap:.6rem 1rem;align-items:baseline;margin-bottom:.15rem}
.rhead h2{font-size:1.12rem;margin:0;letter-spacing:-.008em;flex:1 1 18rem}
.badge{display:inline-block;padding:.14em .6em;border-radius:999px;font-size:.78rem;
 font-weight:650;border:1px solid var(--rule);background:var(--panel);white-space:nowrap}
.b-unresolved{color:var(--warn);background:var(--warn-bg);
 border-color:color-mix(in srgb,var(--warn) 35%,transparent)}
.b-failed{color:var(--bad);border-color:color-mix(in srgb,var(--bad) 35%,transparent)}
.b-passed{color:var(--good);border-color:color-mix(in srgb,var(--good) 35%,transparent)}
.b-notrun,.b-unknown{color:var(--muted)}
.meta{font-size:.82rem;color:var(--muted);margin:0 0 .9rem}
.meta code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:.95em}
.arts{display:flex;flex-wrap:wrap;gap:.55rem;margin:0}
a.art{display:inline-flex;align-items:center;gap:.5rem;text-decoration:none;
 border:1px solid var(--rule);border-radius:10px;padding:.5rem .8rem;color:var(--ink);
 background:var(--bg);font-size:.88rem;font-weight:560;
 transition:border-color .14s ease,background .14s ease}
a.art:hover{border-color:var(--accent);background:var(--panel)}
a.art .sz{color:var(--muted);font-weight:400;font-size:.82em}
a.art .ic{width:1.15rem;height:1.15rem;flex:none;color:var(--accent)}
.none{font-size:.86rem;color:var(--muted);font-style:italic;margin:0}
.none code{font-style:normal;background:var(--bg);border:1px solid var(--rule);
 border-radius:6px;padding:.1em .4em;font-size:.92em}
footer{border-top:1px solid var(--rule);padding-top:1.2rem;margin-top:2.5rem;
 font-size:.83rem;color:var(--muted)}
"""

_ICON = {
    "pdf": "<svg class='ic' viewBox='0 0 24 24' fill='none' stroke='currentColor' "
           "stroke-width='1.7'><path d='M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 "
           "0 2-2V8z'/><path d='M14 3v5h5'/></svg>",
    "html": "<svg class='ic' viewBox='0 0 24 24' fill='none' stroke='currentColor' "
            "stroke-width='1.7'><rect x='3' y='4' width='18' height='16' rx='2'/>"
            "<path d='M3 9h18'/></svg>",
    "csv": "<svg class='ic' viewBox='0 0 24 24' fill='none' stroke='currentColor' "
           "stroke-width='1.7'><rect x='3' y='4' width='18' height='16' rx='2'/>"
           "<path d='M3 10h18M9 10v10'/></svg>",
}


def render(runs, title="Applitools Autonomous — execution records"):
    """The page. Every value comes from the caller; this function decides only wording."""
    cards = []
    for r in runs:
        cls = _BADGE.get((r.vendor_status or "").lower(), "b-unknown")
        badge = (f"<span class='badge {cls}'>{_esc(ss.label_for(r.vendor_status))}</span>")
        if r.artifacts:
            links = "".join(
                f"<a class='art' href='{_esc(a.href)}'>{_ICON.get(a.kind, '')}"
                f"<span>{_esc(a.label)}</span>"
                f"<span class='sz'>{_pretty_size(a.bytes)}</span></a>"
                for a in r.artifacts)
            arts = f"<div class='arts'>{links}</div>"
        else:
            # A run with nothing generated is listed, not hidden: its absence from the
            # page would read as "this run does not exist", which is a different claim.
            # The sentence says what was actually checked. A record whose filename
            # omits its run id -- `Some-Name-Execution-Report.pdf` -- exists on this
            # machine and is simply not attributable to a run by name. "No record
            # generated yet" would be a claim about the world; "none names this run"
            # is a claim about the search, which is the only thing this page ran.
            arts = ("<p class='none'>No record here names this run — "
                    f"<code>src/report.py {_esc(r.run_id)}</code></p>")
        when = f" · started {_esc(r.started_at)}" if r.started_at else ""
        cards.append(
            "<article class='run'>"
            f"<div class='rhead'><h2>{_esc(r.name)}</h2>{badge}</div>"
            f"<p class='meta'><code>{_esc(r.run_id)}</code>{when}</p>"
            f"{arts}</article>")

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(title)}</title><style>{CSS}</style></head>
<body><div class="wrap">
<header class="top">
  <p class="eyebrow">Applitools Autonomous</p>
  <h1>{_esc(title)}</h1>
  <p class="sub">Every run fetched to this machine, with the records generated from it.
  Each record is self-contained: it defines its own terms and carries its own evidence.</p>
</header>
<div class="limit"><strong>{ss.VENDOR_STATUS_HEADER}.</strong>
{ss.VENDOR_STATUS_NOTE}</div>
{''.join(cards) if cards else "<p class='none'>No runs fetched yet.</p>"}
<footer>{len(runs)} run{'s' if len(runs) != 1 else ''} listed.
This index links records; it does not author a claim about any of them.</footer>
</div></body></html>
"""


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    out_dir = argv[0] if argv else "out"
    runs = collect(out_dir=out_dir)
    dest = os.path.join(out_dir, "index.html")
    with open(dest, "w") as fh:
        fh.write(render(runs))
    print(f"{dest}  ({len(runs)} runs, "
          f"{sum(len(r.artifacts) for r in runs)} artifacts)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
