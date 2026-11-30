"""One command from a pasted Applitools result URL to the two sealed records, the
results page and the three page-comparison CSVs.

    python3 src/report.py <result URL | run id | existing bundle.json> [-o out]

This module authors no claim. It finds the run id in whatever was pasted, fetches the run
with its screens through `fetch_run.py`, and then builds the execution record and the page
comparison record through `execution_report.py` and `compare_report.py`, each run as a
subprocess under the same interpreter. Every honesty rule stays in those three programs;
what lives here is the plumbing a customer trips on first thing in the morning: the URL
parse, the `.env` load, the file names, a plain explanation of the one failure we have
actually hit (a key whose team does not contain the run reads as a 404), and `--check`:
the rows QUICKSTART.md's Step 2 and Step 3 can be verified against, which also run before
any fetch so a stale venv is named as "re-run Step 2" rather than as a traceback.

The key is loaded into the environment and never printed. Every line the subprocesses
write back passes through `api.redact` before it is shown.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import textwrap

import api
import proc_compat
import results_list
import triage
from fetch_run import EXIT_PARTIAL, completeness_words, new_bundle_name, slug

SRC = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(SRC)

UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


def run_id_from(text):
    """The run id named by a pasted result URL or a bare id.

    Every URL the Autonomous UI shows for a run — the run's tests page and each test's
    flow page — carries the run id as the segment after `/results/`. A bare id is accepted
    as well. Anything else is refused by name rather than guessed at.
    """
    text = str(text or "").strip().strip("\ufeff").strip()   # a BOM from a pasted file name is not part of the id
    m = re.search(r"/results/(%s)" % UUID, text)
    if m:
        return m.group(1).lower()
    if re.fullmatch(UUID, text):
        return text.lower()
    raise ValueError(
        f"{text!r} does not name a run. Paste the URL of a result page (it contains "
        "/results/<run id>) or the run id itself.")


# The .env reader lives in api.py so the packaged review's server (stdlib only, no report.py) uses the
# same one; report.load_env stays the name every caller and test already uses.
load_env = api.load_env


PACKAGES = ("reportlab", "pikepdf", "PIL")       # what the records need, by import name
SERVER_PACKAGES = ("fastapi", "uvicorn")          # the review page's server (review_asgi.py), and only it


def required_packages():
    """The packages the setup check asks for. The review server's pair only where its module sits beside this one: the
    Python-only deploy (tools/build-python-deploy.sh) ships no review_asgi.py and a requirements.txt without them."""
    return PACKAGES + (SERVER_PACKAGES if os.path.exists(os.path.join(SRC, "review_asgi.py")) else ())


def preflight_rows(environ=None, env_path=None, offline=False):
    """The setup, one row per thing QUICKSTART.md asks for: (ok, label, fix).

    `ok` is True, False, or None for "not checked" -- a key we could not reach the
    validator for is not a bad key, and a key we have not been given is not a missing
    package. `offline=True` stops at the two rows that need no network and no `.env`;
    that is the gate the fetch path runs, because the fetch is itself the network call
    and its own 401/403 explanation is the one the customer already reads. Every `fix`
    is written in the quickstart's step numbers, and no row ever carries a value.
    """
    environ = os.environ if environ is None else environ
    rows = []

    venv = os.path.join(ROOT, ".venv")
    right_python = os.path.realpath(sys.prefix) == os.path.realpath(venv)
    if right_python:
        rows.append((True, "python", ""))
    else:
        rows.append((False, "python",
                     f"This is not the project's Python. Type {proc_compat.venv_python()}, not python3 "
                     "-- see Step 2. (If .venv does not exist, run Step 2 first.)"))

    missing = []
    for name in required_packages():
        try:
            __import__(name)
        except ImportError:
            missing.append(name)
    if not right_python:
        # Whatever this interpreter has or lacks says nothing about the venv.
        rows.append((None, "packages", "Not checked: fix the python line first."))
    elif missing:
        rows.append((False, "packages",
                     f"Not installed in .venv: {', '.join(missing)}. Re-run both lines of "
                     "Step 2 -- `python3 -m venv .venv` then `" + proc_compat.venv_python() + " -m pip "
                     "install -r requirements.txt`. This also happens when the Mac's Python "
                     "was upgraded after Step 2 was done; re-running Step 2 is safe."))
    else:
        rows.append((True, "packages", ""))
    if offline:
        return rows

    env_path = env_path or os.path.join(ROOT, ".env")
    for name in ("APPLITOOLS_API_KEY", "APPLITOOLS_ACCOUNT_ID"):
        if environ.get(name):
            rows.append((True, name, ""))
        else:
            # Settings first : Settings wins over .env, so it is named first
            where = (f"set it in Settings ({api.SETTINGS_AT}) on the review page, or "
                     + ("add it as a line in .env" if os.path.exists(env_path) else "put it in a .env file (there is none yet)"))
            rows.append((False, name, f"{name} is missing: {where}. See Step 3."))

    key_value = environ.get("APPLITOOLS_API_KEY")
    if not key_value:
        rows.append((None, "key", "Not checked: there is no key yet. Do Step 3, then run "
                                  "this again."))
        return rows
    import preflight
    kr = preflight.check_key(key_value, account_override=environ.get("APPLITOOLS_ACCOUNT_ID"))
    if kr.can_read:
        rows.append((True, "key", ""))
    elif kr.validated is None:
        rows.append((None, "key", "Could not check the key: Applitools did not answer. "
                                  f"That is the network, not the key. {kr.problem}"))
    else:
        rows.append((False, "key",
                     "This key cannot read results (declared permissions: "
                     f"{', '.join(kr.permissions) or 'none'}). Get a key with read "
                     "permission from the team that owns the run -- see Step 3."))
    return rows


def output_paths(run_name, run_id, out_dir, unlocked=False):
    """Where the bundle and both records go, named after the run and its id prefix.
    `unlocked` names the two PDFs -UNLOCKED, so an unlocked record never takes a locked one's name."""
    tag = "-UNLOCKED" if unlocked else ""
    prefix = str(run_id).split("-")[0][:8]
    base = slug(run_name, run_id)
    return {
        "bundle": os.path.join(out_dir, f"run-{prefix}-bundle.json"),
        "execution": os.path.join(out_dir, f"{base}-Execution-Report{tag}.pdf"),
        "comparison": os.path.join(out_dir, f"{base}-Comparison{tag}.pdf"),
        "html": os.path.join(out_dir, f"{base}-Results.html"),
    }


def fetch_command(run_id, bundle_path):
    """`--new-only`: fetch_run refuses a path that exists, before it asks and again at write (O_EXCL)."""
    return [sys.executable, os.path.join(SRC, "fetch_run.py"),
            "--run", run_id, "--images", "--new-only", "-o", bundle_path]


def new_bundle_path(path, run_id):
    """Where a fetch writes so that no run file is ever written over (2026-10-04; the 09-29
    incident ran through this command's in-place re-read, 12 captures -> 11): `path` itself while nothing is there,
    else a new timestamped name beside it, by fetch_run's one naming rule (-2, -3 within one second)."""
    if not os.path.exists(path):
        return path
    folder = os.path.dirname(path)
    return os.path.join(folder, new_bundle_name(folder or ".", str(run_id).split("-")[0][:8]))


def refresh_decision(environ, offline=False):
    """Whether `report.py <bundle.json>` re-reads the run from Applitools before building,
    and the sentence saying why not when it does not.

    A note is the one thing in a bundle that can change after the run has ended, so a
    rebuild from a file reprints a person's sentence as it stood when that file was
    fetched -- one run's was edited a day after its run, with records already filed.
    Re-reading is therefore the default and `--offline` is the escape, not the reverse.
    The WHOLE run is re-read, never the annotation subtree alone, so `report.fetched_at`
    keeps meaning one thing: when this bundle was read, in one go. `stamp_fetched_at`
    calls annotations the FIRST content that can change without the run changing, not the
    only, and a partial refresh would bet against exactly that sentence.

    Neither refusal below is an error. A reader holding a bundle and no key still gets
    their records, and those records are honest: they print the bundle's own `fetched_at`,
    which is precisely when these notes were true.

    The account-id refusal is the load-bearing one. `fetch_command` asks for `--images`,
    and `fetch_run` gathers `vendor_annotations` only on that pass; with no account id the
    pass is skipped and the key is written nowhere at all. Refreshing would then REPLACE a
    bundle carrying a person's sentences with one carrying none, and the record would
    print the empty state -- a silent loss, in the direction that reads as an all-clear.
    """
    if offline:
        return False, ("--offline was given, so the run was not re-read from Applitools.")
    if not environ.get("APPLITOOLS_API_KEY"):
        return False, ("APPLITOOLS_API_KEY is not set, so the run was not re-read from "
                       "Applitools.")
    if not environ.get("APPLITOOLS_ACCOUNT_ID"):
        return False, ("APPLITOOLS_ACCOUNT_ID is not set. Re-reading without it fetches no "
                       "screens, and any note a person left would come back absent -- so "
                       "the run was not re-read.")
    return True, ""


#: The one console line a custom-flow run gets in place of the builds it does not get.
CUSTOM_FLOW_ONLY = "Custom flow: the execution record only; no page comparison, CSVs or results page."


def builds_for(bundle):
    """Which records this run gets. A custom flow (every test a custom_flow_test, `execution_report.is_custom_flow`)
    gets the execution record only -- "custom flows only should have Execution record and not the
    others". Every other run, including one whose bundle cannot say what it is, gets all three, as before."""
    from execution_report import is_custom_flow
    if is_custom_flow(bundle):
        return ("execution",)
    return ("execution", "comparison", "html")


def execution_command(bundle_path, pdf_path, diff_layout=None, fmt=None, screens=None, no_lock=False):
    argv = [sys.executable, os.path.join(SRC, "execution_report.py"), bundle_path, "-o", pdf_path]
    if diff_layout:
        argv += ["--diff-layout", diff_layout]
    if fmt:
        argv += ["--format", fmt]
    if screens is not None:
        argv += ["--screens", screens]
    if no_lock:
        argv += ["--no-lock"]
    return argv


def comparison_command(bundle_path, pdf_path, csv_dir=None, abridged=False, no_lock=False):
    """The comparison record, and with `csv_dir` the three CSVs of §4 beside it.

    R2 and R3 of the customer's requirements both require CSV export in as many words.
    `compare_export.write_all` has always produced it, reachable through
    `compare_report.py --csv-dir` and through `compare_export.py`'s own CLI -- but not
    through this command, the one a customer is actually told to run. The requirement
    named most explicitly was the deliverable that needed a second command remembered.

    It is a flag on this build rather than a fourth subprocess because `--csv-dir` fills
    `figure_ref` from the record it is building. A standalone `compare_export` run leaves
    that column empty by construction, since a figure number identifies a figure inside a
    record and that path builds none.
    """
    argv = [sys.executable, os.path.join(SRC, "compare_report.py"), bundle_path,
            "-o", pdf_path]
    if csv_dir:
        argv += ["--csv-dir", csv_dir]
    if abridged:
        argv += ["--abridged"]
    if no_lock:
        argv += ["--no-lock"]
    return argv


def html_command(bundle_path, html_path):
    """The reading surface. It ships from the same command as the two records because a
    deliverable that needs a second command remembered is a deliverable that is missing
    on the day someone else runs this."""
    return [sys.executable, os.path.join(SRC, "html_report.py"), bundle_path, "-o", html_path]


def explain_failure(text, run_id):
    """Keep the program's own line, and add what it means when we know."""
    text = api.redact(text).rstrip()
    if "does not exist" in text or " 404" in text:
        text += (f"\nThe key in use cannot see run {run_id} in the account APPLITOOLS_ACCOUNT_ID "
                 "names: either the run belongs to another account, or the id is wrong. Open the "
                 "run in Applitools and check that the accountId in its address is "
                 "APPLITOOLS_ACCOUNT_ID, and that the key is from that account.")
    return text


def redact(text):
    """`api.redact` masks the API key; the PDF owner password is the other secret this
    command may have loaded, and the generators must never be able to echo it through here."""
    text = api.redact(text)
    pw = os.environ.get("APPLITOOLS_PDF_OWNER_PASSWORD")
    if pw:
        text = text.replace(pw, "<OWNER-PASSWORD>")
    return text


def _run(argv):
    """Run one of the three programs; return (exit code, redacted combined output)."""
    proc = subprocess.run(argv, capture_output=True, text=True)
    return proc.returncode, redact((proc.stdout or "") + (proc.stderr or ""))


def report_lines(out):
    """Every non-empty line a generator wrote, in order. Nothing is selected or summarised:
    the generators print their NOTE to stderr, which lands last, and a fixed-size tail would
    show the lock and the digest while dropping the verdict. Choosing lines is paraphrase."""
    return [line.strip() for line in out.splitlines() if line.strip()]


def _incomplete(bundle_path):
    """Spec §1.1: a fetch that arrives incomplete stops with exit 3 and builds nothing (no PDF from a partial run)."""
    try:
        with open(bundle_path) as fh:
            w = completeness_words(json.load(fh).get("fetch"))
    except (OSError, ValueError, AttributeError):
        w = {"summary": "the run file it wrote could not be read", "lines": []}
    _say(f"The run arrived incomplete: {w['summary']}.")
    for line in w["lines"][1:]:
        _say(f"  {line}")
    _say(f"Nothing was built. {bundle_path} is kept; run this again to read only what is missing.")
    return EXIT_PARTIAL


CANCELLED_FETCH = "Cancelled. The fetch was stopped before it finished, so nothing was built."
SIGTERM_EXITS = (143, -15)      # 128+15 from fetch_run's handler; -15 from a child killed before it installed one


def _say(text):
    print(redact(text))


def load_bundle(path):
    """The bundle's run result, or None with a reason when the file is not a bundle."""
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        return None, f"{path} could not be read as JSON: {exc}"
    result = ((data.get("run") or {}).get("result") if isinstance(data, dict) else None)
    if not isinstance(result, dict) or not result.get("id"):
        return None, (f"{path} is not a bundle: it has no run.result.id. A bundle is what "
                      "fetch_run.py writes; pass a result URL or run id to fetch one.")
    return result, None


# ---------------------------------------------------------------- the run reading
#
# Two headlines and one annotation, printed after the records are built.
#
# Neither headline existed here before. The command that a customer is told to run echoed
# the generators' progress lines and never said what the run came to, so the reader had to
# open a PDF to learn whether anything had failed -- and there was nothing for a triage
# annotation to sit beside. An annotation printed alone WOULD BE READ AS THE VERDICT, which
# is the one thing triage must never become.
#
# Claim review's standing ruling, which the code below is shaped by rather than merely obeying:
#
#   * Triage is an ANNOTATION. `record_verdict` is called with the same arguments whether
#     the store holds a thousand rules or does not exist, and no triage value is in scope
#     at that call. Neither headline can move because a judgement exists.
#   * The words "resolved" and "cleared" are never printed about a difference. A judgement
#     records that a person EXPECTED something; nothing has gone away.
# * An Expected count never appears without its denominator, and (
#     mid-flight: "will want global scope too. there will be multiple plans") that
#     denominator NAMES ITS SCOPE. "Unreachable" alone is not well defined once rules sit
#     at several tiers, so the block separates a region NO rule at any scope could ever
#     describe -- Applitools recorded no description for it -- from one that is described
#     and simply not judged at any scope in force for this run.
#   * An adopted rule's scope is DERIVED. A migration chose that tier; the reviewer chose
#     only the difference. Blank `scope_source` is "not recorded", never "reviewer" and
#     never "Reported".
#   * Nothing is summed across scopes. The same change filed at the global tier and at a
#     plan is ONE change; adding the per-scope rows would report two. The rows are printed
#     per scope and the only total is an explicit union, said to be one.

IND1 = "  "
IND2 = "    "
IND3 = "      "

TRIAGE_HEADER = (
    "Triage annotation — an annotation only: it is not an input to either line above, "
    "and neither of them moves because a judgement exists. A differing region is one "
    "rectangle Applitools marked as differing between the baseline and this run's "
    "capture. A scope is where a judgement is filed: one test, one plan, or every plan; "
    "a run is covered by every scope it sits inside. Expected records that a person saw "
    "the difference and intended it — the difference is still there, and the Applitools "
    "baseline is untouched.")


def _wrap(indent, text, width=92):
    """One paragraph, wrapped, with its continuation lines indented under it."""
    return textwrap.fill(" ".join(str(text).split()), width=width,
                         initial_indent=indent, subsequent_indent=indent + "  ")


def _plural(n, word):
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _of(n, total, unit="differing regions"):
    """A count with the denominator it was taken against. Never a bare number."""
    return f"{'none' if n == 0 else n} of {total} {unit}"


def scope_label(scope):
    """How one tier is named on the console.

    Written for tiers this module has not been told about. `triage` holds three today and
    The product owner has said more plans and a global tier are coming, so an unrecognised shape is
    spelled out from its own parts rather than guessed into a name or dropped.
    """
    scope = tuple(scope or ())
    if not scope:
        return "Scope not named"
    if scope == triage.GLOBAL:
        return "Global (every plan)"
    if scope[0] == "plan" and len(scope) >= 3:
        return 'Plan "%s" of %s' % (scope[2] or "(unnamed)", scope[1] or "(unnamed)")
    if scope[0] == "test" and len(scope) >= 4:
        return 'Test "%s" in plan "%s"' % (scope[3] or "(unnamed)", scope[2] or "(unnamed)")
    return " / ".join(str(p) for p in scope)


def scopes_in_force(result, screens):
    """Every scope covering this run, widest first, each named once.

    `triage.scopes_for` answers for one test at a time, so the run's answer is the union
    over its tests with the tiers above them. Deduplicated in first-seen order, which is
    already widest-first, so no precedence rule has to be written down here.
    """
    candidates = list(triage.scopes_for(result))
    for name in sorted({str(s.get("test_name") or "") for s in screens or []} - {""}):
        candidates.extend(triage.scopes_for(result, name))
    seen, out = set(), []
    for scope in candidates:
        key = tuple(scope)
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def triage_holdings(store_dir, scopes):
    """The scopes that actually hold a rule, with what they hold.

    Read per scope through `scope_path`, not through `triage.registry`, because the
    registry reports the scope a FILE records and a file written before that field
    existed records none. Asking for a tier by name answers what is in force at that
    tier, which is the question the annotation is about.
    """
    out = []
    for scope in scopes:
        rules, meta = triage.load_rules(triage.scope_path(store_dir, scope))
        if rules:
            out.append({"scope": scope, "rules": rules, "meta": meta})
    return out


def _rules_resolver(store_dir, result, screens):
    """The rules in force for each screen, resolved PER TEST.

    A judgement filed against one test must not colour a sibling test's regions, and
    which test a screen belongs to is a property of the screen -- so `summarise` is given
    the callable form rather than one flattened set.
    """
    base_rules, base_meta = triage.load_scoped(store_dir, triage.scopes_for(result))
    base = triage.active_rules(base_rules, base_meta)
    per = {}
    for name in sorted({str(s.get("test_name") or "") for s in screens or []}):
        rules, meta = triage.load_scoped(store_dir, triage.scopes_for(result, name))
        per[name] = triage.active_rules(rules, meta)
    return lambda screen: per.get(str(screen.get("test_name") or ""), base)


def scope_provenance(rules, meta):
    """Where THIS tier came from, in the words the store can support.

    `scope_source` records what put a rule at this tier. `adopted` is a migration
    re-filing an older mark; the reviewer chose the DIFFERENCE, never the tier. Blank
    means the file does not say, which is not the same as a reviewer having said it -- so
    it reads "not recorded", and neither branch ever reads "Reported".

    Bucketed by the literal value rather than tested against a list of known ones, so a
    source added later is still Derived and still names itself. `triage` is growing
    `widened` while this is being written; a fall-through to "not recorded" would have
    told the reader the file is silent about a tier the file explains.
    """
    by_source = {}
    for sig in rules:
        by_source.setdefault(str((meta.get(sig) or {}).get("scope_source") or ""),
                             []).append(sig)
    parts = []
    for source in sorted(by_source):
        sigs = by_source[source]
        runs = sorted({str((meta.get(s) or {}).get("filed_from_run") or "")
                       for s in sigs} - {""})
        share = "" if len(by_source) == 1 else " for %d of %d" % (len(sigs), len(rules))
        if not source:
            parts.append("Scope not recorded%s: the file does not say what chose this "
                         "tier, so nothing here claims a reviewer chose it." % share)
        elif source == "adopted":
            where = (" (adopted from run %s)" % ", ".join(runs)) if runs else ""
            parts.append("Scope Derived%s%s: a migration filed it at this tier, not "
                         "stated by a reviewer." % (share, where))
        else:
            where = (", from run %s" % ", ".join(runs)) if runs else ""
            parts.append('Scope Derived%s (recorded as "%s"%s): the file names what put '
                         "it at this tier, and it was not stated by a reviewer."
                         % (share, source, where))
    return " ".join(parts)


def triage_annotation(result, screens, store_dir=None, run_facts=None):
    """The annotation's lines, measured over THIS run's regions only.

    Three counts over one population, and they partition it: `summarise` counts every
    region exactly once into Expected or Unreviewed, and a region carrying no description
    is always Unreviewed, so `unreviewed - undescribed` is the described-and-unjudged
    remainder and the three sum to the run's region count. Nothing is aggregated across
    plans or across tiers, so no count here can be a sum over overlapping sets.

    `run_facts` carries what the RECORD already established about the run -- how many
    steps failed to retrieve their page, and whether anything was compared. It travels in
    one direction only: these facts shape what the annotation may say, and no value the
    annotation computes is returned to anything that decides a verdict.

    The unjudged is printed BEFORE the judged (a record is an exception report), and a
    run with unserved pages says so before either, because a reviewer who files an
    Expected rule harvested from a 404 error page files it at PLAN scope, where it then
    marks the genuine regression Expected the day the page is fixed.
    """
    screens = screens or []
    facts = run_facts or {}
    not_served = int(facts.get("not_served") or 0)
    n_steps = int(facts.get("steps") or 0)
    compared = facts.get("compared")
    new_baselines = facts.get("new")
    problem = None
    if store_dir is None:
        try:
            store_dir = triage.default_store()
        except ValueError as exc:
            problem = str(exc)

    if problem is None:
        resolve = _rules_resolver(store_dir, result, screens)
        holdings = triage_holdings(store_dir, scopes_in_force(result, screens))
    else:
        resolve, holdings = (lambda screen: set()), []

    totals = triage.summarise(screens, resolve)["totals"]
    n, expected = totals["regions"], totals["expected"]
    unreachable = totals["undescribed"]
    described_unjudged = totals["unreviewed"] - unreachable

    lines = [_wrap(IND1, TRIAGE_HEADER)]

    # The not-retrieved line LEADS, matching `compare_report`'s ladder, where
    # `Not retrieved` outranks both `Differs` states: a run whose pages were never served
    # is less conclusive than one that compared and found differences. Printed only when
    # there is something to report -- a reassuring zero in an exception report's first
    # line is the failure mode this whole block exists to avoid.
    if not_served:
        import record_verdict as _rv
        lines.append(_wrap(IND2,
            "Not retrieved: %s — the site "
            "returned no page to compare. Nothing about the appearance of those pages is "
            "established by this run. Read the counts below with that first: they measure "
            "the regions this run recorded, and a difference captured where no page was "
            "served describes an error page. A judgement filed from one is a rule keyed "
            "on that error page, held at the scope it was filed at, and it will mark the "
            "genuine difference Expected once the page is served again."
            % _rv.not_served_phrase(facts, n_steps)))

    def zero_region_line():
        # A run that compared nothing and a run that compared everything and matched both
        # arrive here with zero regions, and used to produce the BYTE-IDENTICAL sentence.
        # The causal half of it -- "nothing for a judgement to mark" -- is a conclusion
        # about review that only holds in the second case. `did-not-run is not failure`,
        # and it is not a pass either. WHY a run has no differing regions is a property of
        # the RUN, so it is said whether or not the judgement store can be read: the
        # store-refused branch used to return before reaching it, and a not-compared run
        # and a matched run read identically again, one branch over.
        if compared == 0 and (new_baselines or 0) > 0:
            return _wrap(IND2,
                "This run compared nothing: all %d screens were saved as new baselines, "
                "so 0 differing regions is the absence of a comparison and not because "
                "every page matched. There is nothing for a judgement to mark because "
                "nothing was judged against anything." % new_baselines)
        if compared:
            return _wrap(IND2,
                "This run compared %d screens and recorded 0 differing regions between "
                "them, so there is nothing for a judgement to mark and nothing for a rule "
                "to miss." % compared)
        return _wrap(IND2,
            "This run recorded 0 differing regions. This bundle does not say whether "
            "that is because nothing was compared or because every comparison matched, "
            "so neither is claimed here.")

    if problem is not None and n == 0:
        # 0 of 0 IS a closed partition. There are no regions to tell apart into judged
        # and unjudged, so the three `not known` counts and the "cannot be closed"
        # warning all assert doubt about an empty set -- and the warning's own arithmetic
        # read "0 of 0 accounted for and the remaining 0 are split between judged and
        # unjudged". What is genuinely unknown here is only what is FILED, so that is the
        # only thing said as unknown.
        lines.append(zero_region_line())
        lines.append(_wrap(IND2, "Judgements in force for this run: not known — the store "
                                 "could not be read, so this block cannot say whether "
                                 "anything is filed at any scope, here or anywhere. "
                                 "It does not change the counts above: this run recorded "
                                 "no differing region for a judgement to reach. "
                                 + problem))
        return lines

    if problem is not None:
        # The store is the only half of this that can be unavailable. The undescribed
        # count is a property of the run, so it is still true and still printed; the
        # Expected count is UNKNOWN, and unknown is never rounded to zero.
        # All three counts, in the same order and the same words as the working branch,
        # two of them reading `not known`. Dropping them silently turned the block's
        # stated three-count partition into one known number and an unstated remainder,
        # which reads as though the rest were zero.
        lines.append(_wrap(IND2, "Described, not judged at any scope in force for this "
                                 "run: not known — the judgement store could not be read, "
                                 "so this run's regions cannot be told apart into judged "
                                 "and unjudged. " + problem))
        lines.append(_wrap(IND2, "No rule at any scope can reach: %s — Applitools recorded "
                                 "no description of what changed there, so no judgement "
                                 "can describe them, however many are filed. This one is a "
                                 "property of the run, not of the store, so it is still "
                                 "true." % _of(unreachable, n)))
        lines.append(_wrap(IND2, "Marked Expected: not known — same reason: with no store "
                                 "to read, no region can be shown to have been judged, and "
                                 "none can be shown not to have been."))
        lines.append(_wrap(IND2, "The partition cannot be closed: %d of %d differing "
                                 "regions are accounted for and the remaining %d are split "
                                 "between judged and unjudged by a store that could not be "
                                 "read. Nothing here says that remainder is zero."
                           % (unreachable, n, n - unreachable)))
        lines.append(_wrap(IND2, "Judgements in force for this run: not known — the store "
                                 "could not be read, so this block cannot say whether "
                                 "anything is filed at any scope, here or anywhere."))
        return lines

    if n == 0:
        lines.append(zero_region_line())
    else:
        # The exception first. `Marked Expected` is the count of work already done, and a
        # record that leads with it reads as an all-clear before the reader has reached
        # what is outstanding.
        lines.append(_wrap(IND2, "Described, not judged at any scope in force for this "
                                 "run: %s." % _of(described_unjudged, n)))
        lines.append(_wrap(IND2, "No rule at any scope can reach: %s — Applitools recorded "
                                 "no description of what changed there, so no judgement "
                                 "can describe them, however many are filed."
                           % _of(unreachable, n)))
        if expected == 0:
            lines.append(_wrap(IND2, "Marked Expected: %s — no difference this run found "
                                     "has been judged at any scope. That is an absence of "
                                     "review, not a clean run." % _of(expected, n)))
        else:
            lines.append(_wrap(IND2, "Marked Expected: %s." % _of(expected, n)))

    if not holdings:
        lines.append(_wrap(IND2, "Judgements in force for this run: none, at any scope. "
                                 "Nothing filed anywhere covers it."))
        return lines

    head = ("1 scope holds rules covering it" if len(holdings) == 1
            else "%d scopes hold rules covering it" % len(holdings))
    # The union is folded into the scope line rather than standing as one of its own. It
    # is a count a reader acts on nothing for -- but it must still be said, because
    # without it the per-scope rows below invite being added up, and the same change
    # filed at two tiers is one change.
    if len(holdings) > 1:
        union = set()
        for h in holdings:
            union |= h["rules"]
        head += (", describing %s between them — a union, and not the sum of the "
                 "per-scope rows below, because the same change can be filed at more than "
                 "one scope" % _plural(len(union), "distinct change"))
    lines.append(_wrap(IND2, "Judgements in force for this run: " + head + "."))
    for h in holdings:
        lines.append(_wrap(IND3, "- %s: %s. %s" % (scope_label(h["scope"]),
                                                   _plural(len(h["rules"]), "rule"),
                                                   scope_provenance(h["rules"], h["meta"]))))
    return lines


def run_reading_lines(bundle, store_dir=None):
    """The whole block: the vendor's status, the record's verdict, then the annotation.

    `record_verdict` is called here with the result, the tally and `not_served`, and
    NOTHING ELSE. There is no triage value in scope at that call and none is passed, so
    the derived verdict cannot depend on a judgement; the annotation is assembled
    afterwards and printed beneath both headlines, never in place of either.
    """
    import execution_report
    import record_verdict

    model = execution_report.collect(bundle)
    result = model["result"]
    vendor = str(result.get("status") or "").strip()
    verdict = record_verdict.record_verdict(result, model["tally"],
                                            model.get("not_served", 0))
    # Facts about the RUN, read from the same model the verdict was derived from, handed
    # DOWN to the annotation. The direction is the whole safety argument: the record tells
    # triage what it established, and triage tells the record nothing.
    # `screens_basis`, the execution record's own: an absent `steps_existing` is Derived
    # from the bundle's Eyes comparisons or None (Not reported), never a 0 that reads
    # "compared nothing" of a run that compared (one run).
    basis = record_verdict.screens_basis(model)
    facts = {"not_served": model.get("not_served", 0),
             "not_served_unattributed": model.get("not_served_unattributed", 0),
             "steps": sum(model["tally"].values()),
             "compared": basis["compared"], "new": basis["new"]}
    lines = [
        "Run reading",
        _wrap(IND1, "Applitools status: %s — what Applitools reported for this run."
              % (vendor.title() if vendor else execution_report.NOT_REPORTED)),
        _wrap(IND1, "Record verdict: %s — derived here from the run's own steps, and "
                    "printed beside the vendor's status, never instead of it." % verdict),
    ]
    screens = (bundle.get("screenshots") if isinstance(bundle, dict) else None) or []
    return lines + triage_annotation(result, screens, store_dir, facts)


def refresh_results(out_dir="out"):
    """`--refresh`: re-read the account's results and print the list. Fetches no run.

    This is the only command here that asks Applitools a question whose answer is not
    about one run. It writes `out/results.json` and NOTHING else -- in particular not
    `out/runs.json`, which means "fetched here" and is the only copy of the
    prefix -> full run id mapping.

    A failed refresh costs the reader an up-to-date list, never the list: the snapshot
    already on disk is still true as of its own stamp, and `results_list.scope_lines`
    prints that stamp beside every row. So the old list is shown with the failure named
    above it rather than replaced by an error.
    """
    account = os.environ.get("APPLITOOLS_ACCOUNT_ID")
    if not account:
        _say("APPLITOOLS_ACCOUNT_ID is not set, and the account is what the list is of. "
             f"Set it in Settings ({api.SETTINGS_AT}) on the review page, or put it in .env beside the API key, then run "
             "this again.")
        return 2
    os.makedirs(out_dir, exist_ok=True)
    try:
        snapshot = results_list.refresh(account)
    except Exception as exc:                      # noqa: BLE001 - reported, never raised
        _say("The account could not be listed, so the list below is the one already on "
             "disk:\n  " + api.redact(str(exc)))
    else:
        path = results_list.write_snapshot(snapshot, out_dir)
        _say(f"listed {len(snapshot['items'])} run(s) from Applitools into {path}")
    rows, snapshot = results_list.rows(out_dir)
    print(results_list.render(rows, snapshot))
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target", nargs="?",
                    help="a result URL from Applitools, a run id, or an existing "
                         "bundle .json, which is re-read from Applitools first, into a new "
                         "file beside it (the one named is never written over), unless "
                         "--offline is given")
    ap.add_argument("-o", "--out-dir", default="out",
                    help="where the bundle, records, results page and CSVs are written (default: out)")
    ap.add_argument("--offline", action="store_true",
                    help="build from an existing bundle as it stands; do not re-read "
                         "the run from Applitools")
    ap.add_argument("--check", action="store_true",
                    help="verify the one-time setup (QUICKSTART Steps 2 and 3) and exit")
    ap.add_argument("--refresh", action="store_true",
                    help="re-read the account's list of results from Applitools and "
                         "print it; fetches no run and builds no record")
    ap.add_argument("--diff-layout", choices=("crop", "shrink", "stack"), default=None,
                    help="how the execution record draws a comparison with a baseline: "
                         "'stack' (the generator's default), 'crop' or 'shrink'; see "
                         "execution_report.py --help")
    ap.add_argument("--format", choices=("protocol", "full"), default=None,
                    help="the execution record's format; passed to execution_report.py, see its --help")
    ap.add_argument("--screens", metavar="WHICH", default=None,
                    help="which screens the execution record embeds (e.g. main, or 2,4,6); passed to "
                         "execution_report.py, which validates it, see its --help")
    ap.add_argument("--no-lock", action="store_true",
                    help="leave both records unlocked, written under -UNLOCKED names; passed to "
                         "execution_report.py and compare_report.py, see their --help")
    ap.add_argument("--abridged", action="store_true",
                    help="the comparison record only: abridged; passed to compare_report.py, see its --help")
    ap.add_argument("--clear-setting", metavar="NAME",
                    help="remove NAME (e.g. APPLITOOLS_API_KEY) from the review page's Settings; .env is untouched")
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.clear_setting:
        try:
            api.write_settings(ROOT, clear=[args.clear_setting])
        except ValueError as exc:
            _say(str(exc))           # names the variable, never a value
            return 2
        _say(f"Cleared {args.clear_setting} from Settings; .env applies again.")
        return 0
    if not args.check and not args.refresh and not args.target:
        ap.error("target is required unless --check or --refresh is given")

    before = dict(os.environ)
    sources = api.resolve_env(ROOT)       # Settings > .env > the shell; by hand the shell remains
    for where in (".env", "Settings"):
        loaded = sorted(k for k, v in sources.items() if v == where)
        if loaded:
            # say by NAME which shell values it replaced, never a value
            replaced = [k for k in loaded if before.get(k) and before[k] != os.environ[k]]
            _say(f"loaded from {where}: " + ", ".join(loaded)
                 + (f" (replaced the shell's {', '.join(replaced)})" if replaced else ""))

    if args.check:
        failed = []
        for ok, label, fix in preflight_rows():
            word = {True: "ok  ", False: "FAIL", None: "?   "}[ok]
            _say(f"{word} {label}" + (f"  -- {fix}" if fix else ""))
            if ok is not True:
                failed.append((ok, label, fix))
        if [(ok, label) for ok, label, _ in failed] == [(False, "key")] and \
                sources.get("APPLITOOLS_API_KEY") == "Settings":
            # a refused Settings key never locks the reader out; `review` (exit 3) opens the menu
            _say(f"The key set in Settings was refused by Applitools: {failed[0][2]}")
            _say("Fix it in Settings on the review page, or clear it so .env's key applies: "
                 f"{proc_compat.venv_python()} src/report.py --clear-setting APPLITOOLS_API_KEY")
            return 3
        _say("Setup is complete." if not failed else
             "Setup is not complete. Fix the lines above, then run this again.")
        return 1 if failed else 0

    if args.refresh:
        return refresh_results(args.out_dir)

    # The same two rows, before anything is fetched or spawned: a package the venv lost
    # would otherwise surface as a traceback from a subprocess, which the quickstart's
    # error table can only match by pattern.
    for ok, label, fix in preflight_rows(offline=True):
        if ok is False:
            _say(fix)
            return 2
    os.makedirs(args.out_dir, exist_ok=True)

    is_bundle = args.target.endswith(".json") and os.path.exists(args.target)
    if args.offline and not is_bundle:
        # Both readings of --offline against a run id are worse than refusing: fetching
        # anyway ignores the flag, and building nothing leaves the reader with no record
        # and no reason.
        _say(f"--offline builds from a bundle file that already exists, and {args.target} "
             "is not one. Drop --offline to fetch the run, or pass the path to a bundle "
             "fetch_run.py has already written.")
        return 2

    if is_bundle:
        bundle_path = args.target
        refresh, why = refresh_decision(os.environ, args.offline)
        if not refresh:
            _say(f"{why} Building from {bundle_path} as it stands.")
        else:
            # Opened here ONLY to learn which run to ask for -- the id the refresh uses is
            # the one THIS bundle names, never one parsed from what was typed. Kept inside
            # the refresh arm so the offline path still reads the bundle exactly once,
            # through the shared load below: a second read on a path that needs nothing
            # from it moved which failure a reader is shown when the file goes away.
            result, reason = load_bundle(bundle_path)
            if result is None:
                _say(reason)
                return 2
            fresh = new_bundle_path(bundle_path, result["id"])
            _say(f"re-reading run {result['id']} from Applitools into a new file, {fresh}; "
                 f"{bundle_path} is kept as it is ...")
            code, out = _run(fetch_command(result["id"], fresh))
            if code in SIGTERM_EXITS:
                _say(CANCELLED_FETCH)
                return 143
            if code == EXIT_PARTIAL:
                rc = _incomplete(fresh)
                _say(f"--offline builds from {bundle_path} as it stands.")
                return rc
            if code != 0 or not os.path.exists(fresh):
                # A failed re-read costs freshness, not the record. The bundle on disk is
                # still true as of its own fetched_at, and that stamp is what the record
                # prints -- so falling back overstates nothing, while failing the command
                # would cost the reader a record they could have had.
                _say("The run could not be re-read, so the records below were built "
                     f"offline from {bundle_path} as it stands:\n"
                     + explain_failure(out, result["id"]))
            else:
                for line in report_lines(out):
                    _say("  " + line)
                bundle_path = fresh
    else:
        try:
            run_id = run_id_from(args.target)
        except ValueError as exc:
            _say(str(exc))
            return 2
        if not os.environ.get("APPLITOOLS_API_KEY"):
            _say(f"APPLITOOLS_API_KEY is not set. Set it in Settings ({api.SETTINGS_AT}) on the review page, put it in "
                 ".env at the project root (APPLITOOLS_API_KEY=...), or export it in this shell.")
            return 2
        canonical = output_paths(None, run_id, args.out_dir)["bundle"]
        bundle_path = new_bundle_path(canonical, run_id)
        _say(f"fetching run {run_id} with screens into {bundle_path} ..."
             + (f" ({canonical} is kept as it is)" if bundle_path != canonical else ""))
        code, out = _run(fetch_command(run_id, bundle_path))
        if code in SIGTERM_EXITS:
            _say(CANCELLED_FETCH)
            return 143
        if code == EXIT_PARTIAL:
            return _incomplete(bundle_path)
        if code != 0:
            _say(explain_failure(out, run_id))
            return code
        # The fetcher warns on the SUCCESS path and never changes its exit code for it: a
        # screen whose digest did not match and was therefore not embedded, a test whose
        # step-executions could not be fetched at all, the "N of M established, K rejected"
        # tally. Using `out` only when the code was non-zero silenced every one of them, and
        # neither generator carries a rejected-screen count -- this console is the only
        # surface that ever says it. Selecting by exit code is selection; the same paraphrase
        # by omission this module was already fixed for, one call site away.
        for line in report_lines(out):
            _say("  " + line)

    result, reason = load_bundle(bundle_path)
    if result is None:
        _say(reason)
        return 2
    paths = output_paths(result.get("name"), result["id"], args.out_dir, unlocked=args.no_lock)

    try:
        with open(bundle_path) as fh:
            wanted = builds_for(json.load(fh))
    except (OSError, ValueError):
        wanted = builds_for(None)
    if wanted == ("execution",):
        _say(CUSTOM_FLOW_ONLY)

    failed = 0
    for key, label, path, argv_ in (("execution", "Execution record", paths["execution"],
                                     execution_command(bundle_path, paths["execution"], args.diff_layout,
                                                       fmt=args.format, screens=args.screens, no_lock=args.no_lock)),
                                    ("comparison", "Comparison record", paths["comparison"],
                                     comparison_command(bundle_path, paths["comparison"], csv_dir=args.out_dir,
                                                        abridged=args.abridged, no_lock=args.no_lock)),
                                    ("html", "Results page", paths["html"], html_command(bundle_path, paths["html"]))):
        if key not in wanted:
            continue
        code, out = _run(argv_)
        if code != 0:
            failed = code
            _say(f"{label}: FAILED (exit {code})\n" + out)
            continue
        _say(f"{label}: {path}")
        for line in report_lines(out):
            _say("  " + line)

    # Last, so it is what stays on screen. Derived from the bundle, not from the
    # generators, so a generator that failed does not take the run's reading with it.
    try:
        with open(bundle_path) as fh:
            bundle = json.load(fh)
    except (OSError, ValueError) as exc:
        # The records were written and the reading was not, so the command did not do
        # what it says it does. Returning the generators' 0 here reported a run whose
        # last and most-read block is missing as a clean run -- to a person skimming, and
        # to anything scripting this. `2` is the code `load_bundle` already uses for a
        # bundle this command cannot read, which is exactly what happened.
        _say(f"The run reading could not be assembled, so this run has no reading: {exc}")
        return failed or 2
    for line in run_reading_lines(bundle):
        _say(line)
    return failed


if __name__ == "__main__":
    sys.exit(main())
