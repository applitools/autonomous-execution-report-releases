"""ReportLab flowables for the record's new sections: conclusion, coverage, deviations,
definitions and approvals. Models come from record_verdict and record_visits; this module
only lays them out — it does not import make_pdf and does not decide section order.
"""
import re
from datetime import datetime, timezone

from reportlab.lib.units import inch
from reportlab.platypus import CondPageBreak, KeepTogether, Paragraph

import execution_report as er
import record_verdict as rv
import record_visits as rvs

# The same colour execution_report.py uses for a figure caption's muted note — computed
# from er.MUTED rather than re-typed, so the two cannot drift.
MUTED_HEX = f"#{er.MUTED.hexval()[2:]}"

_DEVIATION_KIND_TERM = {"open": "Open", "informational": "Informational",
                        "limitation": "Limitation"}


def _n(count, word):
    return f"{count} {word if count == 1 else word + 's'}"


def acceptability_line(verdict, open_items=None):
    """The record's one sentence on whether the results may be declared acceptable.

    Blocked exactly where the record verdict is Unresolved or Incomplete — an open
    disposition or an incomplete run must never read as settled. `open_items` is the
    count of Deviations rows marked Open; it is the only source of that number (never
    re-derived from the tally) because passes the count the Deviations section
    actually rendered.

    `open_items == 0` is not the same fact as `open_items is None` and must not share
    its sentence. A Pass-shaped step record with a nonzero `results.unresolved` (or any
    other run whose totals disagree with its rows) can reach `record_verdict` ==
    Unresolved or Incomplete while Deviations has no row marked Open at all — the run
    totals and the step record disagree. Printing "every item ... has a disposition"
    there would name zero items and read as satisfied; the record must say the
    contradiction out loud instead of rounding it away.
    """
    if verdict in ("Unresolved", "Incomplete"):
        if open_items == 0:
            return (f"Acceptability for intended use: Cannot be declared: the record "
                    f"verdict is {verdict}, yet no item in Deviations, exceptions and "
                    f"limitations is marked Open. The run totals and the step record "
                    f"disagree and must be reconciled before this record is issued.")
        if open_items is not None:
            return (f"Acceptability for intended use: Cannot be declared until the "
                    f"{_n(open_items, 'item')} marked Open in Deviations, exceptions and "
                    f"limitations {'has' if open_items == 1 else 'have'} a disposition.")
        return ("Acceptability for intended use: Cannot be declared until every item "
                "marked Open in Deviations, exceptions and limitations has a disposition.")
    return "Acceptability for intended use: To be declared by the approver (Approvals)."


def conclusion_section(model, n_pages, envs, s, width, open_items=None, notes=()):
    """`notes` are the reconciliation sentences against the vendor's own numbers (built
    from api_totals / api_counts) — the two paragraphs the deleted "Summary of step
    results" block used to print. They survive here, after the fact strip and before the
    one-sentence acceptability line, so a reader who wants to check the record's counts
    against Applitools' own aggregate finds both in the section that opens the record."""
    verdict = rv.record_verdict(model["result"], model["tally"], model.get("not_served", 0))
    # `er.section(...)` and `er.verdict_block(...)` each already return their own
    # KeepTogether. Wrapping THOSE in a further KeepTogether nests one inside another —
    # KeepTogether.wrap always reports a sentinel height (0xffffff, "please call split
    # instead of trusting this") so the containing frame calls split rather than laying
    # it out directly; a KeepTogether that is itself only ever wrap'd (never split'd,
    # which is what happens when it sits inside another KeepTogether's content list) hands
    # that sentinel to reportlab's height arithmetic as if it were real, so the combined
    # "height" comes out in the tens of millions of points and no page could ever hold it.
    # The verdict block was pushed to a fresh page even when the current one had thirty-odd
    # percent of its height still free. Flattening into ONE KeepTogether over the raw
    # flowables (the heading rule + heading, then the verdict rules + word) keeps the same
    # "never split across a page break" guarantee without nesting the containers.
    out = [KeepTogether(list(er.section("Conclusion", s, width)._content) +
                        list(er.verdict_block(verdict, None, s, width)._content))]
    for p in rv.conclusion_paragraphs(model, n_pages, len(envs)):
        out.append(Paragraph(er.esc(p), s["body"]))
    strip = rv.fact_strip(model, n_pages, len(envs))
    if open_items is not None:
        strip = strip + [("Deviations open", str(open_items),
                          "Deviations, exceptions and limitations")]
    rows = [[Paragraph(er.esc(h), s["colhead"]) for h in ("Measure", "Value", "Source")]]
    for label, value, source in strip:
        rows.append([Paragraph(er.esc(label), s["cell"]),
                     Paragraph(f"<b>{er.esc(value)}</b>", s["cell"]),
                     Paragraph(er.esc(source), s["cell"])])
    out.append(er.data_table(rows, [2.4 * inch, 1.3 * inch, width - 3.7 * inch]))
    for nline in notes:
        out.append(Paragraph(er.esc(nline), s["body"]))
    acc = acceptability_line(verdict, open_items)
    out.append(Paragraph(f"<b>{er.esc(acc)}</b>", s["body"]))
    return out


def _common_host(rows):
    """The scheme and host every page-visit row's URL shares, or None if they do not
    share one. Coverage rows are page visits (site-scan) or bare checkpoint steps — they
    do not all carry diff shots, so er.common_host (which reads only rows with diff
    shots) is the wrong function here: it is None for a baseline-only run, whose visits have no diff
    shot at all."""
    hosts, seen = set(), False
    for r in rows:
        url = r.get("url")
        if not url:
            continue
        m = re.match(r"(https?://[^/]+)(/.*)?$", str(url))
        if not m:
            return None
        seen = True
        hosts.add(m.group(1))
    return hosts.pop() if seen and len(hosts) == 1 else None


def coverage_section(model, envs, s, width, matrix=None):
    cm = matrix if matrix is not None else rvs.coverage_matrix(model, envs)
    out = [CondPageBreak(2 * inch), er.section("Coverage", s, width)]
    if not cm["rows"]:
        out.append(Paragraph("No page visit or checkpoint step was found in the step "
                              "record, so there is nothing to place.", s["body"]))
        return out
    n_rows, n_envs = len(cm["rows"]), len(envs)
    if model.get("shape") == "site-scan":
        # A row is a page VISIT -- one run visits 12 URLs twice each
        # and the rows are 24 -- so the count is named for what it counts.
        lead = (f"Each page this run checked, in each environment: "
                f"{_n(n_rows, 'page visit')} × {_n(n_envs, 'environment')}.")
    else:
        lead = (f"Each checkpoint step of this run, in each environment: "
                f"{_n(n_rows, 'step')} × {_n(n_envs, 'environment')}.")
    host = _common_host(cm["rows"])
    if host:
        lead += f" Every page is on {host}; the Page column gives the path."
    out.append(Paragraph(er.esc(lead), s["body"]))
    short = er.short_environments(envs)
    col_w = min(1.3 * inch, (width - 2.6 * inch) / max(1, n_envs))
    rows = [[Paragraph(er.esc(h), s["colhead"])
             for h in ["Step", "Page"] + [short.get(e, e) for e in envs]]]
    for r in cm["rows"]:
        page_text = r["url"] or "(no URL reported)"
        if host and page_text.startswith(host):
            page_text = page_text[len(host):] or "/"
        page_html = er.esc(page_text)
        if r["findings"]:
            page_html += (f'<br/><font size="7.8" color="{MUTED_HEX}">Findings: '
                          f'{er.esc(" ".join(r["findings"]))}</font>')
        row = [Paragraph(er.esc(r["label"]), s["cell"]), Paragraph(page_html, s["cell"])]
        for e in envs:
            word, basis = r["cells"][e]
            cell = er.status_cell(word, s)
            if basis == "Derived":
                # (the basis travels on the cell itself, so the
                # reader never has to infer which Matched/New cells were worked out.
                cell = Paragraph(er.esc(er.glyphed(word))
                                 + f'<br/><font size="7" color="{MUTED_HEX}">Derived</font>',
                                 cell.style)
            row.append(cell)
        rows.append(row)
    widths = [0.6 * inch, width - 0.6 * inch - col_w * n_envs] + [col_w] * n_envs
    out.append(er.data_table(rows, widths, separators=n_rows > 8))
    out.append(Paragraph(er.esc(cm["basis_note"]), s["body"]))
    return out


def deviations_section(items, s, width):
    out = [CondPageBreak(2 * inch), er.section("Deviations, exceptions and limitations", s, width)]
    if not items:
        out.append(Paragraph("No deviations, exceptions or limitations were recorded.", s["body"]))
        return out
    rows = [[Paragraph(er.esc(h), s["colhead"]) for h in ("Item", "Source", "Disposition")]]
    for i in items:
        disp = er.esc(i["disposition"])
        if i.get("kind") == "open":
            disp = f"<b>{disp}</b>"
        rows.append([Paragraph(er.esc(i["item"]), s["cell"]),
                     Paragraph(er.esc(i["source"]), s["cell"]),
                     Paragraph(disp, s["cell"])])
    out.append(er.data_table(rows, [width - 4.6 * inch, 1.6 * inch, 3.0 * inch]))
    return out


def definitions_section(used_terms, s, width):
    rows = [[Paragraph(er.esc(h), s["colhead"]) for h in ("Term", "Kind", "Meaning")]]
    for term, kind, meaning in er.DEFINITIONS:
        if term in used_terms:
            rows.append([Paragraph(f"<b>{er.esc(term)}</b>", s["cell"]),
                         Paragraph(er.esc(kind), s["cell"]),
                         Paragraph(er.esc(meaning), s["cell"])])
    return [CondPageBreak(2 * inch), er.section("Definitions", s, width),
            Paragraph("Every result word, run verdict, basis tag and capture kind used in "
                      "this record, as defined for it.", s["body"]),
            er.data_table(rows, [1.7 * inch, 0.8 * inch, width - 2.5 * inch], separators=True)]


def approvals_section(model, generator, s, width, open_items=None, issued=None):
    """`issued` is the already-formatted UTC string the header prints (passes
    it); left None, this computes its own, but two independently-sampled clocks on one
    record is a defect the header exists to prevent — always has the string by
    the time it calls this."""
    verdict = rv.record_verdict(model["result"], model["tally"], model.get("not_served", 0))
    if issued is None:
        issued = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    out = [CondPageBreak(3 * inch), er.section("Approvals", s, width),
           Paragraph(er.esc(f"Record verdict: {verdict}. The approver declares, by signing, "
                            "whether the results are acceptable for the intended use, "
                            "having regard to every item marked Open in Deviations, "
                            "exceptions and limitations."), s["body"]),
           Paragraph(er.esc(acceptability_line(verdict, open_items)), s["body"])]
    head = [Paragraph(er.esc(h), s["colhead"]) for h in ("", "Name", "Role", "Date", "Signature")]
    rows = [
        head,
        [Paragraph("Prepared by", s["cell"]), Paragraph(er.esc(generator), s["cell"]),
         Paragraph("generator", s["cell"]), Paragraph(issued, s["cell"]),
         Paragraph("(generated)", s["cell"])],
        [Paragraph("Reviewed by", s["cell"]), Paragraph("", s["cell"]),
         Paragraph("", s["cell"]), Paragraph("", s["cell"]), Paragraph("", s["cell"])],
        [Paragraph("Approved by", s["cell"]), Paragraph("", s["cell"]),
         Paragraph("", s["cell"]), Paragraph("", s["cell"]), Paragraph("", s["cell"])],
    ]
    widths = [1.15 * inch, 1.95 * inch, 1.3 * inch, 1.0 * inch, width - 5.4 * inch]
    extra = [("TOPPADDING", (0, 1), (-1, -1), 14), ("BOTTOMPADDING", (0, 1), (-1, -1), 14)]
    # (a signature block split across pages lets the approval
    # line travel apart from the record it approves. The whole section -- heading, the
    # verdict it signs against, and every signature row -- is kept on one page; keeping
    # only the table whole stranded it under a repeated header, away from its heading.
    out.append(er.data_table(rows, widths, extra=extra))
    return [KeepTogether(out)]


def terms_used(model, matrix=None, verdict=None, devs=None, vendor_status=None):
    """The DEFINITIONS terms the rendered sections will actually print for this model.

    Every term but one is added only when the corresponding section will actually print
    it: a basis tag ("Reported", "Derived") only when `matrix` shows it was used for some
    cell, a disposition word only when `devs` carries a row of that kind — an earlier
    version of this module (the brief's) added "Reported"/"Derived" for every run, which
    would define a term the Coverage section never printed.

    "Open" is the one exception, added unconditionally. Approvals' standing instruction
    to the signer — "having regard to every item marked Open in Deviations, exceptions
    and limitations" — names it on every record whether or not this run's Deviations
    table has a row of that kind (a baseline-only run's doesn't), so Definitions must always be able to
    look it up.

    `vendor_status` is the header's own "Applitools status" word — a
    fact independent of `verdict` (the record's OWN reading of the run), and one that can
    print a word `verdict` never does (measured: vendor "Failed", record "Unresolved").
    """
    # Page 1's fact strip ("Eyes verdicts", "Eyes diff regions") prints on every record.
    used = {"Open", "Eyes"}
    used |= {k for k, v in model["tally"].items() if v}
    # Page 1 counts change signatures wherever the run compared anything and
    # found any (`conclusion_paragraphs`).
    f = model.get("findings") or {}
    from record_verdict import screens_basis
    if (screens_basis(model)["compared"]
            and (f.get("promoted") or f.get("demoted"))):
        used.add("change signature")
    # The Findings lead-in counts the long-text sentinel by this name.
    if f.get("long_text_not_returned") and f.get("comparisons"):
        used.add("long text not returned")
    if matrix is not None:
        for row in matrix["rows"]:
            for word, basis in row["cells"].values():
                used.add(word)
                used.add(basis)
                # The Coverage note defines a Reported cell as the Eyes session status.
                if basis == "Reported":
                    used.add("Eyes session status")
    # Page 1's Browser tested field names the endpoint its versions came from, or prints
    # "Not reported" for a browser with none.
    envs = (model.get("result") or {}).get("environments") or []
    versions = model.get("browser_versions") or {}
    for e in envs:
        if versions.get(e.get("name")) or versions.get(e.get("browser")):
            used.add("Undocumented endpoint")
        else:
            used.add("Not reported")
    if verdict:
        used.add(verdict)
    if vendor_status:
        used.add(vendor_status)
    if devs is not None:
        for d in devs:
            term = _DEVIATION_KIND_TERM.get(d.get("kind"))
            if term:
                used.add(term)
            # A row's Source can name the Eyes session status, and a quoted Applitools
            # issue message can use "region".
            if "Eyes session status" in str(d.get("source") or ""):
                used.add("Eyes session status")
            if re.search(r"(?<!\w)region(?!\w)", str(d.get("item") or "")):
                used.add("region")
    # The Screen index prints "(N region(s))" under every demoted change.
    if f.get("demoted"):
        used.add("region")
    for m in model["methods"]:
        for r in m["rows"]:
            for tag in ("Reported", "Attributed", "Derived", "Observed"):
                if tag in str(r.get("detail") or ""):
                    used.add(tag)
            for sh in r.get("shots") or []:
                cap = sh.get("capture")
                # These four checks are independent
                # facts about one shot, not branches of one question. Round 2 chained the
                # last two with `if / elif`, which made "diff"/"baseline" register only
                # for a shot whose note did NOT read "Screenshot verified" -- i.e. never,
                # on a run whose comparisons all verify (18 of one site scan's Screen-index rows
                # print an undefined "diff"). Every `if` here is a separate word a Capture
                # or Verification cell can print, on the SAME shot, at the SAME time.
                if cap in ("before", "after"):
                    used.add("before / after")
                if cap in ("diff", "baseline"):
                    used.add(cap)
                # SF: the Screen index's Environment column prints "Not reported" for any
                # shot with none, and its Verification column prints "Verified" for any
                # shot `verify_screenshot` matched — both independent of the step-result
                # tally, which is the only other source of either word.
                if not sh.get("environment"):
                    used.add("Not reported")
                if "Screenshot verified" in str(sh.get("note") or ""):
                    used.add("Verified")
                # The Screen index widening prints a row per baseline arm, and that row
                # is DERIVED -- there is no shot whose `capture` reads "baseline", so the
                # `cap` check above can never register it. This is the identical defect
                # the Fix-round-3 comment above describes, one layer further out: a word
                # the index prints from a source `terms_used` does not walk. The arm's
                # Verification word is registered from the same predicate that prints it.
                arm_state = (er.baseline_arm_state(sh)[0]
                             if er.baseline_arm_screen(sh) else None)
                if arm_state:
                    used.add("baseline")
                    used.add({"baseline_available": "Verified",
                              "baseline_mismatch": "MISMATCH",
                              "baseline_unchecked": "Not checked"}[arm_state])
    return used
