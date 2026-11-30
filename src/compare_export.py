"""The three CSVs of §4 — one page comparison per row, one defect per row, and the join.

Spec: the design notes

A page comparison and a defect are different observational units and belong in different
tables; `occurrences.csv` is the join that keeps the pages recoverable from the register.

Nothing here decides anything. Every value is read off `compare_model`, which owns the
comparability gate — an export that could promote a suppressed rectangle back into a defect
would defeat the gate from the far side of the module boundary, so this file derives only
presentation: the three fix-scope words, the Jira summary line, and the formatting Excel
needs.

**Two departures from §4's literal column list**, both narrowing what the record claims:

* `severity` is emitted and never populated. §9 lists it as an open question whose stated
  risk is "a fabricated priority order", and honesty rule 1 settles it — pass, side and
  priority are printed only when known. The run establishes no severity, so the record
  asserts none. The column survives because Jira's importer reads it: it is a form field
  for the reader to fill before import, not an observation.
* `region_left` / `region_top` / `region_width` / `region_height` are named
  `example_region_*` and travel with `region_count`. An occurrence is not a rectangle —
  `compare_model._visual` folds every rectangle carrying the same
  `(category, before, after)` into one occurrence, and that fold is the first half of the
  821 -> 158 -> 34 fan-in. Printing one rectangle's coordinates under a bare name asserts
  a single location for a finding that has several, which is the same over-precision the
  gate exists to prevent. This is the idiom §4.2 already uses for `example_page_path`.
"""
import argparse
import csv
import io
import json
import os

import compare_model as cm

#: §4.1 — one row per page x breakpoint.
COMPARISON_COLUMNS = (
    "comparison_id", "page_id", "page_path",
    "url_baseline", "url_current", "arm_labelling", "url_production", "url_migrated",
    "url_baseline_basis", "url_current_basis",
    "breakpoint", "viewport_width", "viewport_height",
    "device", "browser", "browser_version", "os",
    # The baseline HOST's status in this run, never the baseline image's.
    "http_status_baseline_host_this_run", "http_status_current",
    "comparison_state", "vendor_status", "vendor_status_source", "evidence_basis",
    "diff_regions_total", "diff_regions_classified", "diff_regions_unclassified",
    "baseline_size", "checkpoint_size", "viewport_size",
    "defect_count", "evidence_url", "evidence_image", "evidence_sha256", "run_started_at",
    "other_captures",
)

#: §4.2 — one defect per row. `Summary` is first because Jira's importer requires it.
DEFECT_COLUMNS = (
    "Summary", "defect_id", "defect_key", "defect_class", "category",
    "baseline_value", "checkpoint_value", "arm_labelling", "description", "severity",
    "pages_affected", "pages_in_scope", "coverage_pct",
    "breakpoints_affected", "breakpoints_in_scope", "occurrence_count",
    "example_page_path", "example_url_production", "example_url_migrated",
    "example_breakpoint",
    "evidence_url", "figure_ref", "detection_basis",
)

#: §4.3 — the join.
OCCURRENCE_COLUMNS = (
    "occurrence_id", "defect_id", "comparison_id", "page_path", "breakpoint",
    "example_region_left", "example_region_top",
    "example_region_width", "example_region_height", "region_count",
    "baseline_value", "checkpoint_value", "evidence_url",
)

#: Jira truncates a longer summary, so the record does it visibly instead.
SUMMARY_MAX = 255

# --- Formatting -------------------------------------------------------------------------

def _size(d):
    """A width x height dict as the reader sees it elsewhere in the record.

    The three sizes print in one shape so the reader can compare them by eye, which is
    what replaced §1.7's retracted `capture_extent_match` boolean.
    """
    if not isinstance(d, dict):
        return ""
    w, h = d.get("width"), d.get("height")
    return f"{w}×{h}" if w is not None and h is not None else ""


def _num(value):
    """Pass integers through as numbers so Excel can sort and filter the column.

    Everything else is quoted (`QUOTE_NONNUMERIC`), which is what keeps every URL quoted
    and every prefixed id out of Excel's date and scientific-notation coercions.
    """
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else ""


def _text(value):
    return "" if value is None else str(value)


def _clip(text, limit=SUMMARY_MAX):
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --- Derived presentation ------------------------------------------------------------------

# `likely_fix_scope` (`Template` / `Global stylesheet` / `Single page` / `Infrastructure`)
# was specified here and is CUT (2026-09-17). It read a fix LOCATION off a coverage shape,
# and the two are different axes: `breakpoints_affected / breakpoints_in_scope` measures
# whether a change is responsive-conditional, while a global stylesheet rule is
# unconditional and therefore shows at EVERY breakpoint — which the rule read as
# `Template`. On the one worked example in hand, one run's four font-family renames,
# it returned `Template` on all four rows. Two further failures: with one breakpoint in
# scope `affected >= in_scope` is a tautology, so every multi-page defect read `Template`;
# and a breakpoint that never ran was indistinguishable from one that matched, so missing
# evidence silently asserted the NARROWER scope.
#
# The two values it could derive honestly were restatements: `Infrastructure` fired iff
# `defect_class` was `Availability`/`Missing page`, `Not established` iff `Unclassified` —
# both already printed on the row. So the column's whole marginal content was the invented
# part. Settled the same way as `severity`: the run establishes no fix scope, so the record
# asserts none. `breakpoints_in_scope` is printed in its place — the denominator the reader
# needs to make the shape read themselves, which appeared in no CSV before.


def detection_basis(defect, example):
    """What established this defect — honesty rule 1, carried onto every register row."""
    if defect.defect_class == cm.AVAILABILITY:
        return example.evidence_basis or "run issues statusCode"
    if defect.defect_class == cm.UNCLASSIFIED:
        return "Eyes diff regions, no description returned"
    return "Eyes diff region descriptions"


def summary(defect, regions=0):
    """The Jira issue title: the class, the category, and the change itself.

    `regions` is the defect's total rectangle count. It carries the number that used to
    live in the `Unclassified` defect key — the key now decides identity only, so the
    measurement has to reach the reader through the prose instead of through the grouping.
    """
    if defect.defect_class == cm.UNCLASSIFIED:
        return _clip(f"{defect.defect_class}: {regions} region"
                     f"{'s' if regions != 1 else ''} differ, cause not attributable")
    change = (f"{defect.baseline_value} → {defect.checkpoint_value}"
              if defect.baseline_value else defect.checkpoint_value)
    return _clip(f"{defect.defect_class}: {defect.category} — {change}"
                 if defect.category != defect.defect_class
                 else f"{defect.defect_class}: {change}")


def _state_clause(states):
    """The state each comparison under a defect is in, counted — the verdict the data
    carries. Never inferred: with no states given, the sentence names none."""
    if not states:
        return ""
    counts = {}
    for state in states:
        counts[state] = counts.get(state, 0) + 1
    parts = [f"{state} on {n} comparison{'s' if n != 1 else ''}"
             for state, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    return f" Comparison state: {'; '.join(parts)}."


def description(defect, breakpoints_affected, regions=0, states=None):
    """One sentence, carrying its own denominator (§3.4).

    Gate G2: a visual row claims what the run established — Eyes DETECTED a described
    difference, and each comparison is in the state `states` names — never that the
    category "differs". Eyes' description is not a verified change (45 false positives
    on record, the customer's requirements), and an unresolved comparison has no verdict.
    `states` is one comparison state per distinct comparison under the defect.
    """
    pages = (f"{defect.pages_affected} of {defect.pages_in_scope} page"
             f"{'s' if defect.pages_in_scope != 1 else ''} ({defect.coverage_pct}%)")
    at = (f"{breakpoints_affected} breakpoint"
          f"{'s' if breakpoints_affected != 1 else ''}")
    if defect.defect_class == cm.AVAILABILITY:
        return f"The page was not retrieved — {defect.checkpoint_value}. {pages}, {at}."
    if defect.defect_class == cm.UNCLASSIFIED:
        return (f"{regions} region{'s' if regions != 1 else ''} differ with no description "
                f"returned by the API. {pages}, {at}. This is a limit of what the run "
                f"can attribute, not a page-specific defect.")
    return (f"{defect.category} difference detected on {pages}, {at}: "
            f"{defect.baseline_value or '(empty)'} → "
            f"{defect.checkpoint_value or '(empty)'}.{_state_clause(states)}")


# --- Writers -------------------------------------------------------------------------------

def _render(columns, rows):
    """RFC 4180, one header row, no blank rows, UTF-8 BOM.

    The BOM is not decoration: without it Excel mis-decodes the first header and the
    reader's first column is unusable. `QUOTE_NONNUMERIC` quotes every string — so every
    URL is quoted and no prefixed id is coerced — while leaving real numbers bare so the
    reader can still sort and filter the counts.
    """
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=list(columns), lineterminator="\r\n",
                            quoting=csv.QUOTE_NONNUMERIC, extrasaction="raise")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return "﻿" + buf.getvalue()


def _side(model, c, role):
    """Under a Supplied mapping the CSV prints the same URL and basis as §2
    (`cm.side_url`, one rule); otherwise the row's own URL and no basis."""
    own = c.url_baseline if role == "production" else c.url_current
    if c.arm_labelling != cm.SUPPLIED:
        return _text(own), ""
    url, basis, _ = cm.side_url(model, c.page_path, role)
    return _text(url), _text(basis)


def other_captures_cell(c):
    """"Status: test X, step N, on host; ..." per Eyes session status, the
    groups joined by " | ", least conclusive first; "" where the row has none."""
    groups = []
    for status, items in cm.other_capture_groups(c):
        groups.append(f"{status or 'no Eyes session status'}: " + "; ".join(
            f"test {str(o['test_id'])[:8] if o.get('test_id') else 'not reported'}, "
            f"step {'not reported' if o.get('ui_step') is None else o.get('ui_step')}, "
            f"on {o.get('host')}" for o in items))
    return " | ".join(groups)


def comparisons_csv(model):
    rows = []
    for c in model.comparisons:
        viewport = c.viewport_size if isinstance(c.viewport_size, dict) else {}
        base, base_basis = _side(model, c, "production")
        cur, cur_basis = _side(model, c, "migrated")
        supplied = c.arm_labelling == cm.SUPPLIED
        rows.append({
            "comparison_id": c.comparison_id, "page_id": c.page_id,
            "page_path": c.page_path,
            "url_baseline": base, "url_current": cur,
            "arm_labelling": c.arm_labelling,
            "url_production": base if supplied else _text(c.url_production),
            "url_migrated": cur if supplied else _text(c.url_migrated),
            "url_baseline_basis": base_basis, "url_current_basis": cur_basis,
            "breakpoint": c.breakpoint,
            "viewport_width": _num(viewport.get("width")),
            "viewport_height": _num(viewport.get("height")),
            "device": _text(c.device), "browser": _text(c.browser),
            "browser_version": _text(c.browser_version), "os": _text(c.os),
            "http_status_baseline_host_this_run": _num(c.http_status_baseline),
            "http_status_current": _num(c.http_status_current),
            # `comparison_state`, not `state`: the reader is filtering a sheet of many
            # columns, and `state` beside a URL reads as a US state.
            "comparison_state": c.state, "vendor_status": _text(c.vendor_status),
            # "Passed" and "passed" come from two different sources; the row
            # names which, and §7 defines both.
            "vendor_status_source": _text(getattr(c, "vendor_status_source", None)),
            "evidence_basis": _text(c.evidence_basis),
            "diff_regions_total": c.diff_regions_total,
            "diff_regions_classified": c.diff_regions_classified,
            "diff_regions_unclassified": c.diff_regions_unclassified,
            "baseline_size": _size(c.baseline_size),
            "checkpoint_size": _size(c.checkpoint_size),
            "viewport_size": _size(c.viewport_size),
            "defect_count": c.defect_count,
            "evidence_url": _text(c.evidence_url),
            "evidence_image": _text(c.evidence_image),
            "evidence_sha256": _text(c.evidence_sha256),
            # The value is the run's start, so the column says so.
            "run_started_at": _text(c.compared_at),
            # Every capture of this page x breakpoint the row does not report.
            "other_captures": other_captures_cell(c),
        })
    return _render(COMPARISON_COLUMNS, rows)


def defects_csv(model, figure_refs=None):
    by_id = {c.comparison_id: c for c in model.comparisons}
    by_occurrence = {o.occurrence_id: o for o in model.occurrences}
    breakpoints_in_scope = len({c.breakpoint for c in model.comparisons})

    rows = []
    for d in model.defects:
        occurrences = [by_occurrence[i] for i in d.occurrence_ids]
        breakpoints = len({o.breakpoint for o in occurrences})
        example = by_id[occurrences[0].comparison_id]
        regions = sum(o.region_count for o in occurrences)
        states = [by_id[cid].state
                  for cid in dict.fromkeys(o.comparison_id for o in occurrences)]
        rows.append({
            "Summary": summary(d, regions), "defect_id": d.defect_id,
            # The key is printed so two records of the same estate can be diffed by it —
            # it is what decides that two rows are the same defect.
            "defect_key": " | ".join(_text(p) for p in d.defect_key),
            "defect_class": d.defect_class, "category": d.category,
            "baseline_value": _text(d.baseline_value),
            "checkpoint_value": _text(d.checkpoint_value),
            "arm_labelling": example.arm_labelling,
            "description": description(d, breakpoints, regions, states),
            # Deliberately empty. See the module docstring: the run establishes no
            # severity, and a derived one would be a fabricated priority order.
            "severity": "",
            "pages_affected": d.pages_affected, "pages_in_scope": d.pages_in_scope,
            "coverage_pct": d.coverage_pct,
            "breakpoints_affected": breakpoints,
            # §3.4: "3 breakpoints" means nothing without "of how many". Denominates what
            # the run ATTEMPTED, exactly as `pages_in_scope` does — a breakpoint whose
            # comparisons all 404'd is still in scope, and both denominators carry the
            # same open question about what the run attempted versus what exists.
            "breakpoints_in_scope": breakpoints_in_scope,
            "occurrence_count": len(occurrences),
            "example_page_path": example.page_path,
            "example_url_production": _text(example.url_production),
            "example_url_migrated": _text(example.url_migrated),
            "example_breakpoint": example.breakpoint,
            "evidence_url": _text(example.evidence_url),
            # Only `compare_report` knows which defects got a picture, so it supplies
            # the map and this writer never invents one. Empty where the report drew no
            # figure — and empty for every defect when the CSVs are written without a
            # report, rather than absent, so the two files always share a shape.
            "figure_ref": (figure_refs or {}).get(d.defect_id, ""),
            "detection_basis": detection_basis(d, example),
        })
    return _render(DEFECT_COLUMNS, rows)


def occurrences_csv(model):
    by_comparison = {c.comparison_id: c for c in model.comparisons}
    defect_of = {i: d.defect_id for d in model.defects for i in d.occurrence_ids}

    rows = []
    for o in model.occurrences:
        rect = o.example_region if isinstance(o.example_region, dict) else {}
        comparison = by_comparison.get(o.comparison_id)
        rows.append({
            "occurrence_id": o.occurrence_id,
            "defect_id": defect_of.get(o.occurrence_id, ""),
            "comparison_id": o.comparison_id, "page_path": o.page_path,
            "breakpoint": o.breakpoint,
            "example_region_left": _num(rect.get("left")),
            "example_region_top": _num(rect.get("top")),
            "example_region_width": _num(rect.get("width")),
            "example_region_height": _num(rect.get("height")),
            "region_count": o.region_count,
            "baseline_value": _text(o.before), "checkpoint_value": _text(o.after),
            "evidence_url": _text(comparison.evidence_url if comparison else None),
        })
    return _render(OCCURRENCE_COLUMNS, rows)


def write_all(model, directory, prefix="", figure_refs=None):
    """Write the three CSVs and return their paths, in §4's order."""
    os.makedirs(directory, exist_ok=True)
    stem = f"{prefix}-" if prefix else ""
    written = []
    for name, text in (("comparisons", comparisons_csv(model)),
                       ("defects", defects_csv(model, figure_refs)),
                       ("occurrences", occurrences_csv(model))):
        path = os.path.join(directory, f"{stem}{name}.csv")
        # `newline=""` so csv's own \r\n is not translated again on write.
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        written.append(path)
    return written


# --- CLI ---------------------------------------------------------------------------------
#
# §4's three CSVs are a customer's stated requirement in their own right ("details for failed
# pages must be exportable as a table or .csv"), and until now they were reachable only
# through `compare_report.py --csv-dir`, which builds, locks and hashes a PDF on the way.
# The export is not downstream of the record; both are surfaces over `compare_model`.


def parse_arms(value):
    """`--arms host=production,host=migrated` — the operator's declaration, labelled
    `Supplied` wherever it is used. No bundle evidences it; see §4.1.

    It lives here, in the lower module, because BOTH entry points take this flag. Parsed
    in two places it could diverge, and the two surfaces over one run would then disagree
    about which estate is production — the one thing on the row that no payload can settle.
    """
    arms = {}
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        host, _, role = part.partition("=")
        role = role.strip().lower()
        if role not in ("production", "migrated"):
            raise SystemExit(f"--arms: '{part}' — role must be production or migrated")
        arms[host.strip()] = role
    return arms


def build_parser():
    ap = argparse.ArgumentParser(
        prog="compare_export",
        description="Write the three page-comparison CSVs of §4 from a run bundle: one "
                    "row per page x breakpoint, one defect per row, and the join that "
                    "keeps the pages recoverable from the register.")
    ap.add_argument("input", help="a run bundle assembled by src/fetch_run.py")
    ap.add_argument("-d", "--directory", default=".",
                    help="where to write the three CSVs (created if needed)")
    ap.add_argument("--prefix", default="",
                    help="filename prefix, so two runs can share one directory")
    ap.add_argument("--arms", default=None, metavar="HOST=ROLE,...",
                    help="declare which host is production and which is migrated. No "
                         "Applitools payload names an estate role, so without this the "
                         "export names only what it observed — baseline and current.")
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    with open(args.input) as fh:
        bundle = json.load(fh)
    model = cm.build(bundle, parse_arms(args.arms))

    # `figure_refs` is deliberately not passed. A figure number identifies a figure inside
    # a built record; this path builds none, so a populated column would point at a
    # picture that may not exist. The record path fills it in — see `compare_report.main`.
    written = write_all(model, args.directory, prefix=args.prefix)
    for path in written:
        print(f"wrote {path}")
    print(f"  {len(model.comparisons)} comparisons, {len(model.defects)} defects, "
          f"{sum(len(d.occurrence_ids) for d in model.defects)} occurrences")
    if model.unplaced or model.duplicate_captures:
        print(f"  NOTE: {model.unplaced} steps could not be placed, "
              f"{model.duplicate_captures} observations dropped as duplicates")
    print("  figure_ref is empty in a standalone export: figure numbers come from a "
          "record build (src/compare_report.py --csv-dir).")
    return written


if __name__ == "__main__":
    main()
