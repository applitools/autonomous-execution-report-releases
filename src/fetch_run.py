#!/usr/bin/env python3
"""
Fetch an Applitools Autonomous run and assemble a bundle for execution_report.py.

    # execute a plan and wait for it, then build the bundle
    python3 src/fetch_run.py --plan  <plan_id>  -o out/run.json

    # same for a single test
    python3 src/fetch_run.py --test  <test_id>  -o out/run.json

    # or just fetch a run that already happened
    python3 src/fetch_run.py --run   <run_id>   -o out/run.json

Reads the key from APPLITOOLS_API_KEY. The key is never printed, never written into
the bundle, and never included in any saved URL.

Endpoint notes, all verified against a live account on 2026-09-14:

  POST /api/plan/{plan_id}/execute   -> {"result": {"id", "read_token"}}
  POST /api/test/{test_id}/execute   -> same
  GET  /api/result/{run_id}          -> the run
  GET  /api/images?path=images/<sha256>.png&accountId=...   -> image/png

The images endpoint is UNDOCUMENTED. It works with apiKey as a query parameter and
serves content-addressed PNGs whose file name is the SHA-256 of the bytes. Treat it as
reconnaissance, not as a contract: it can change without notice.

The documented API returns aggregate pass/fail only, never a per-step status, so the
report derives what it can and marks the rest. See docs/API-NOTES.md.
"""

import argparse
import hashlib
import html
import io
import json
import os
import re
import signal
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import api
import integrity
from api import BASE, ApiError, call, key, redact  # noqa: F401

TERMINAL = {"passed", "failed", "aborted", "unresolved", "completed", "error"}
EXIT_PARTIAL, EXIT_LOCKED = 3, 75      # 0 complete, 3 partial (bundle written), 75 run locked, 1 other
_LOCK = None


def lock_path(out_dir, run_id):
    """Where a fetch of `run_id` holds its lock: beside the run file."""
    return os.path.join(out_dir or ".", ".locks", f"fetch-{run_id}.lock")


def _beat():
    """Keep this fetch's lock fresh (§1.6: older than 10 minutes reads stale). A no-op with no lock held."""
    if _LOCK is not None:
        _LOCK.touch()


def _on_term(signum, frame):
    raise SystemExit(128 + signum)      # Cancel (open_runs SIGTERM): the finally blocks remove .part files and the lock


def _locked_sentence(run_id, held):
    """An empty or unreadable lock body records neither value; the sentence says so rather than print None."""
    pid = held.get("pid")
    pid = f"pid {pid}" if isinstance(pid, int) and not isinstance(pid, bool) else "pid not recorded"
    return (f"locked: run {run_id} is already being fetched on this computer "
            f"({pid}, started {held.get('started_at') or 'at a time not recorded'})")


def execute(kind, ident):
    out = call(f"{kind}/{ident}/execute", method="POST")
    res = (out or {}).get("result") or {}
    run_id = res.get("id")
    if not run_id:
        sys.exit(f"execute returned no run id: {json.dumps(out)[:300]}")
    print(f"started {kind} {ident} -> run {run_id}")
    return run_id, res.get("read_token")


def poll(run_id, read_token=None, every=10, limit=1800, account_id=None):
    """`account_id` asks for the run IN that account: without it the route looks only in the key's own team, so a
    key from another team of the same account gets 404 on a run it can list (measured 2026-11-09, one run)."""
    waited = 0
    while True:
        _beat()                         # a run still executing is polled for up to `limit` s (preflight I4)
        params = {"read_token": read_token} if read_token else {}
        if account_id:
            params["accountId"] = account_id
        params = params or None
        run = call(f"result/{run_id}", params)
        status = str(((run or {}).get("result") or {}).get("status", "")).lower()
        if status in TERMINAL:
            print(f"run {run_id} finished: {status} (after {waited}s)")
            return run
        if waited >= limit:
            print(f"giving up after {limit}s, last status {status!r}", file=sys.stderr)
            return run
        print(f"  status {status or 'pending'} ... {waited}s")
        time.sleep(every)
        waited += every


IMG_RE = r"images/[0-9a-f]{64}\.png"


def step_executions(run_id, test_id, account_id, state=None, totals_steps=None):
    """UNDOCUMENTED. Returns one record per EXECUTED step, in execution order, which is
    the same numbering the Applitools UI shows and the failure banner quotes.

        GET /api/step-executions?accountId=&plan_execution_id=<run>
            &testsuite_execution_id=<test>&withScreenshotInfo=v2&withNlpData=true
            &withSessionExecutions=true&showAllSteps=true&limit=1000&order=asc
            &order_by=created_at

    Found by capturing the XHR the Test Analyzer view makes; verified on 2026-09-14 to
    work with an API key alone (no cookie, no browser session), which is what makes it
    automatable. It is NOT a documented contract and can change without notice.

    Each record carries `combined_status` — the per-step pass/fail the documented Get
    Results endpoint does not return. Cross-checked on one run: rolling these up
    reproduced totals.nlp and totals.checkpoints exactly, and the single failed step
    landed on the same position as issues[].params.step_exec_index + 1.

    Paged by api.paginate's cursor protocol, up to 50 pages. What the endpoint does past
    1,000 rows was never probed, so the walk is marked `cut` (a partial cause) in `state` when it
    stops on a guard, or when its last page is exactly full and Applitools' total is absent or larger
    than what was read.
    """
    st = {}
    items = list(api.paginate("step-executions", {
        "accountId": account_id, "plan_execution_id": run_id, "testsuite_execution_id": test_id,
        "order": "asc", "order_by": "created_at", "withScreenshotInfo": "v2", "withNlpData": "true",
        "withSessionExecutions": "true", "showAllSteps": "true"}, limit=1000, max_pages=50, state=st))
    full = st.get("last_items") == 1000 and (totals_steps is None or len(items) < totals_steps)
    if state is not None:
        state.update(pages_read=st.get("pages", 0),
                     list="cut" if (not st.get("complete") or full) else "ok")
    return items


def screens_from_steps(items, test_id=None, test_name=None):
    """Map every screen this endpoint reports to the step that produced it.

    Every record carries the id of the test it came from. Step numbering restarts at 1
    for each test in a run, so a screen identified by ui_step alone cannot be attributed
    to a test at all — and the generator, which loops over tests, would hand it to every
    one of them.

    Evidence class matters more than the image here. Applitools captures a `before` and
    an `after` view around action steps; those are context, because nothing was compared
    against a baseline. A checkpoint's VALIDATED screens are rendered once per
    environment and are not in this response at all — confirmed by viewport: every image
    here is captured at the automation browser's own viewport (1919x992 on this run),
    which matches none of the run's render environments. So everything this function
    returns is labelled `capture: before|after` and never as a validated screen.
    """
    shots, seen = [], set()
    for n, it in enumerate(items, 1):                    # n is the UI step number
        r = it.get("resource") or {}
        images = ((r.get("screenshotInfo") or {}).get("images") or {})
        for kind, url in images.items():
            m = re.search(IMG_RE, str(url))
            if not m:
                continue
            path = m.group(0)
            if (n, path) in seen:
                continue
            seen.add((n, path))
            shots.append({
                "ui_step": n,
                "capture": kind,                          # before | after
                "step_type": r.get("type"),
                "step_status": r.get("combined_status"),
                "path": path,
                "test_id": test_id,
                "test_name": test_name,
                "source": "step-executions (undocumented endpoint)",
            })
    return shots


def step_statuses(items, test_id=None, test_name=None, secret_params=()):
    """Per-step outcome in execution space, which the documented API does not provide.

    Stamped with the test it belongs to, for the same reason as the screens above: ui_step
    restarts at 1 per test, so the number alone names no subject."""
    rows = [{"ui_step": n,
             "type": (it.get("resource") or {}).get("type"),
             "status": (it.get("resource") or {}).get("combined_status"),
             # The raw HTTP status the navigation got, per step and therefore per arm.
             # This is the comparability gate's primary signal: a page that was not
             # served has no visual differences, and only this field says so on the
             # positive side too. run.result.issues[] lists failures only, so it can
             # evidence a 404 but can never evidence a 200 -- and "the page WAS served"
             # is exactly what the gate's one-directional rule needs. Verified live
             # against one run: 200 on all 12 steps of the www arm, 404 on all 12 of
             # the www2 arm. None means the API did not report one, which is a
             # different claim from 0.
             "status_code": (it.get("resource") or {}).get("status_code"),
             # The requested URL with {baseurl} resolved, so it names the arm. The
             # templated step_snapshot.page cannot: both arms share it verbatim. Note
             # this is the REQUESTED url, not a final one -- step-executions exposes no
             # post-redirect address, so the Redirected state has no source here.
             "page_url": ((it.get("resource") or {}).get("step_snapshot") or {})
                         .get("page_url"),
             # Enough to say an error occurred with no status ("no response"), without
             # carrying the body, which holds the message and the response headers.
             "error_code": ((it.get("resource") or {}).get("error") or {}).get("code"),
             # The id the Applitools UI puts in `selectedStepId` when a step is opened —
             # what makes a per-step deep link possible. Observed in the UI's own URL and
             # confirmed against this endpoint: the id in that URL was this record's
             # metadata.id for UI step 1 of that test.
             "step_exec_id": (it.get("metadata") or {}).get("id"),
             # TWO forms, and the record wants both: what the step was AUTHORED as,
             # with its variables unexpanded, beside what it actually RAN as. There is
             # no `nlpData.instruction` -- this read exactly that field for four days,
             # so branch one always returned None and fell to `step_snapshot.name`,
             # which only CHECKPOINT steps carry. That one wrong name is the whole
             # origin of "Applitools does not expose instruction text".
             #
             # The name fallback is kept because it is right for checkpoints, but it
             # may never stand in for an nlp step's instruction.
             "instruction": ((it.get("resource") or {}).get("step_snapshot") or {}).get("instruction")
                            or ((it.get("resource") or {}).get("step_snapshot") or {}).get("name"),
             # Null on a step that did not run -- the VENDOR's evidence for did-not-run
             # rather than our inference, which is what the honesty rule needs to keep
             # it distinguishable from failure. Never back-filled from the authored text.
             "instruction_as_run": ((it.get("resource") or {}).get("nlpData") or {})
                                   .get("parsed_instruction"),
             "test_id": test_id,
             "test_name": test_name,
             "source": "step-executions (undocumented endpoint)"}
            for n, it in enumerate(items, 1)]
    # What each step returned and set. Projected only where reported, so a row with no
    # values has no key and older bundles read exactly as before.
    for row, it in zip(rows, items):
        values = project_step_values((it.get("resource") or {}).get("nlpData"))
        if values is not None:
            row["values"] = values
    # These are one test's rows (fetch_images calls this per test), which is the scope a
    # secret variable set in one step can be echoed in by a later one.
    secrets = []
    for it in items:
        nlp = (it.get("resource") or {}).get("nlpData")
        nlp = nlp if isinstance(nlp, dict) else {}
        for v in _variable_entries(nlp):
            name, cur = v.get("name"), v.get("current")
            if not isinstance(cur, dict):           # cannot tell: its name is treated as a secret's
                secrets.append((name, None))
            elif cur.get("secret"):
                secrets.append((name, cur.get("value")))
        # A URL's user and password are secrets wherever they are echoed, at any length.
        req = nlp.get("httpRequest")
        url = req.get("url") if isinstance(req, dict) else None
        if isinstance(url, dict):
            for k in ("user", "password"):
                if url.get(k) not in (None, ""):
                    secrets.append((None, url[k]))
    # The test's secret parameters (tests_parameters), which no step's variables[] carries.
    secrets += list(secret_params or ())
    return scrub_secrets(rows, secrets)


SECRET_TEXT = "(secret, not shown)"


def strip_userinfo(href):
    """`href` with any `user:pass@` dropped from its netloc; None stays None."""
    if not href:
        return href
    parts = urllib.parse.urlsplit(href)
    if "@" not in parts.netloc:
        return href
    return urllib.parse.urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[1]))


def _variable_entries(nlp):
    """The dict entries of `nlpData.variables`; anything else there (a dict for the list, a string entry) is
    skipped rather than allowed to stop the fetch of an undocumented endpoint."""
    vs = nlp.get("variables")
    return [v for v in vs if isinstance(v, dict)] if isinstance(vs, list) else []


def project_step_values(nlp):
    """The values a custom-flow step reported in `nlpData`: variables it set, the HTTP
    request it sent and the response it got, and a JavaScript result.

    The step-executions endpoint is undocumented and none of these fields is promised:
    absence is normal (most steps report none), and returns None so the row gets no key.
    Headers and cookies are never kept, nor the URL's user/password; a secret variable's
    value never leaves this function, nor does one whose `current` is malformed (it may be
    a secret, so only its name is kept)."""
    if not isinstance(nlp, dict):
        return None
    out = {}
    variables = []
    for v in _variable_entries(nlp):
        cur = v.get("current")
        if not isinstance(cur, dict) or cur.get("secret"):
            variables.append({"name": v.get("name"), "secret": True})
        else:
            variables.append({"name": v.get("name"), "value": cur.get("value")})
    if variables:
        out["variables"] = variables
    req = nlp.get("httpRequest")
    resp = nlp.get("httpResponse")
    req = req if isinstance(req, dict) else {}
    resp = resp if isinstance(resp, dict) else {}
    url = req.get("url")
    href = url.get("href") if isinstance(url, dict) else (url if isinstance(url, str) else None)
    http = {"url": strip_userinfo(href) or None,
            "request_body": req.get("body"),
            "status": resp.get("status"),
            "statustext": resp.get("statustext"),
            "response_body": resp.get("body")}
    if any(v is not None for v in http.values()):
        out["http"] = http
    if nlp.get("jsResult") is not None:
        out["js_result"] = nlp["jsResult"]
    return out or None


def _string_leaves(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _string_leaves(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _string_leaves(v)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        yield _num_text(value)


def _num_text(x):
    return str(int(x)) if isinstance(x, float) and x.is_integer() else str(x)


def _encoded_forms(s):
    """`s` as a URL, a JSON string or HTML would carry it, so an encoded echo is masked too."""
    return {s, urllib.parse.quote(s), urllib.parse.quote(s, safe=""), urllib.parse.quote_plus(s),
            json.dumps(s)[1:-1], json.dumps(s, ensure_ascii=False)[1:-1], html.escape(s)}


# Not value-masked: the AUTHORED instruction (it names variables, never holds their values;
# the whole-row rule reads it; only literal URL userinfo is stripped from it), the test's
# name (the definition's, not step output) and fixed id/enum fields Applitools sets.
SCRUB_SKIP_KEYS = ("instruction", "test_name", "ui_step", "type", "status", "status_code", "error_code",
                   "step_exec_id", "test_id", "source")

_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)(?:" + re.escape(SECRET_TEXT) + r"|[^/\s@?#])*@")


def scrub_secrets(rows, secrets=()):
    """Mask, across one test's rows, every echo of a secret, so the bundle holds none.

    `secrets` is (name, value) pairs: the test's secret variables, its secret parameters
    (value None where only the name is known) and, nameless, each URL user and password.
    Every field of every row is walked except SCRUB_SKIP_KEYS (instruction, test_name,
    ui_step, type, status, status_code, error_code, step_exec_id, test_id, source); the
    authored `instruction` has only `scheme://user:pass@` userinfo removed. In each string:
    - a string or number EQUAL to a secret, at any length, becomes SECRET_TEXT;
    - a secret of 4+ characters, and its URL/JSON/HTML-encoded forms, is replaced inside
      any string; this runs BEFORE userinfo removal, so a password holding `@` goes whole;
    - `scheme://user:pass@` userinfo is removed.
    The projection's own keys (values, variables, name, value, secret, http, url, ...) are
    never rewritten; dict keys are masked only inside user data (variable values, request
    and response bodies, js_result), and two keys masked alike are both kept (" 2", " 3").
    A row whose authored instruction references `{name…}` of a secret has its
    `instruction_as_run` replaced whole, unless it is None (the step did not run)."""
    equal, sub = set(), set()
    for name, val in secrets:
        for s in _string_leaves(val):
            if not s:
                continue
            equal.add(s)
            if len(s) >= 4:
                sub.update(f for f in _encoded_forms(s) if f)
    # The marker itself is the first alternative and is put back as it was, so a needle
    # that occurs inside it ("shown", "secret") never nests a second marker.
    pattern = (re.compile("|".join([re.escape(SECRET_TEXT)]
                                   + [re.escape(n) for n in sorted(sub, key=len, reverse=True)]))
               if sub else None)

    def text(s):
        if s in equal:
            return SECRET_TEXT
        if pattern:
            s = pattern.sub(lambda m: SECRET_TEXT, s)
        return _USERINFO.sub(r"\1", s)

    def walk(v, keys=False):
        if isinstance(v, str):
            return text(v)
        if isinstance(v, bool) or v is None:
            return v
        if isinstance(v, (int, float)):
            return SECRET_TEXT if _num_text(v) in equal else v
        if isinstance(v, dict):
            out = {}
            for k, x in v.items():
                nk = text(k) if keys and isinstance(k, str) else k
                base, n = nk, 1
                while nk in out:
                    n += 1
                    nk = f"{base} {n}"
                out[nk] = walk(x, keys)
            return out
        if isinstance(v, (list, tuple)):
            return [walk(x, keys) for x in v]
        return v

    def walk_values(values):
        if not isinstance(values, dict):
            return walk(values)
        out = dict(values)
        if isinstance(out.get("variables"), list):
            out["variables"] = [({**e, "value": walk(e["value"], True)} if isinstance(e, dict) and "value" in e
                                 else e) for e in out["variables"]]
        if isinstance(out.get("http"), dict):
            h = dict(out["http"])
            for k in ("url", "statustext", "status"):
                if k in h:
                    h[k] = walk(h[k])
            for k in ("request_body", "response_body"):
                if k in h:
                    h[k] = walk(h[k], True)
            out["http"] = h
        if "js_result" in out:
            out["js_result"] = walk(out["js_result"], True)
        return out

    names = [re.compile(r"\{\s*" + re.escape(name) + r"\b", re.I)
             for name, _ in secrets if isinstance(name, str) and name]
    for row in rows:
        for k in list(row):
            if k == "values":
                row[k] = walk_values(row[k])
            elif k == "instruction" and isinstance(row[k], str):
                row[k] = _USERINFO.sub(r"\1", row[k])
            elif k not in SCRUB_SKIP_KEYS:
                row[k] = walk(row[k])
        if row.get("instruction_as_run") is not None and any(
                p.search(row.get("instruction") or "") for p in names):
            row["instruction_as_run"] = SECRET_TEXT
    return rows


def scrub_parameter_secrets(statuses, secrets_by_test):
    """Scrub step rows, test by test, with that test's secret parameters
    ({test execution id: [(name, value)]}, as `tests_parameters(..., secrets=)` fills it)."""
    for test_id, pairs in (secrets_by_test or {}).items():
        if pairs:
            scrub_secrets([r for r in statuses if r.get("test_id") == test_id], pairs)
    return statuses


def browser_versions_from(items):
    """session_executions carries browser_version per environment — the field the
    documented environments[] omits. Keyed by browser name, which is how the report
    looks it up. Only recorded where the API actually returned a version."""
    out = {}
    for it in items:
        for se in ((it.get("resource") or {}).get("session_executions") or []):
            r = se.get("resource") or {}
            name, ver = r.get("browser_name"), r.get("browser_version")
            if name and ver:
                out.setdefault(name, str(ver))
    return out


ANNOTATIONS_KEY = "vendor_annotations"

# The nine arrays Applitools kept side by side under `annotations` on 2026-09-22. This is
# a KNOWN ORDER, not a filter: rows are emitted in it so two fetches of one run agree
# whatever order the API serialised the dict in. A group not on this list is still walked,
# after these and in sorted order -- the endpoint is undocumented and may grow a tenth, and
# a person's sentence must not vanish because the fetcher was holding a list.
ANNOTATION_GROUPS = ("ignore", "layout", "strict", "content", "dynamic",
                     "remarks", "floating", "mismatching", "accessibility")


def _group_order(groups):
    """The known groups in their canonical order, then anything new, sorted."""
    known = [g for g in ANNOTATION_GROUPS if g in groups]
    return known + sorted(set(groups) - set(ANNOTATION_GROUPS))


def _is_human_annotation(a):
    """A person's sentence, not a match-setting rectangle.

    Those nine arrays hold TWO structurally distinct populations, measured 2026-09-22
    across all ten bundles in `out/` (45 appOutputResolutions, 25 region objects):

      HUMAN ANNOTATION -- `caption` non-null, `name` a pin-number string ("1", "2").
                          Seen only in `mismatching` and `remarks`. 4 in the corpus.
      MATCH SETTINGS   -- no `caption` and no `name` key at all; carries paddingTop/
                          Bottom/Left/Right and usually `domSelector`. Seen only in
                          ignore/layout/floating. 21 in the corpus.

    Zero match-settings regions carry a caption and zero human annotations carry padding,
    so the caption alone separates them. It is also the right predicate on meaning rather
    than on shape: the caption IS the annotation. A region with no sentence is
    configuration, and projecting it would stand 21 silent rectangles beside 4 sentences
    as though a person had said something about each.

    `externalIds` is NOT the discriminator, although three of the four carry it: the
    `remarks` annotation on one run has no such key.
    """
    return isinstance(a, dict) and a.get("caption") is not None


def _annotation_row(a, group, aor, sr, r, n, test_id, test_name, withdrawn):
    """One row. Everything the vendor recorded, nothing derived from it."""
    return {
        # ui_step restarts at 1 for EVERY test in a run, so this number names no subject
        # on its own -- the same trap screens_from_steps and step_statuses are stamped
        # against. test_id/test_name below are what make the row attributable at all.
        "ui_step": n,
        "test_id": test_id,
        "test_name": test_name,
        # The vendor's own array name, verbatim. `mismatching` is not renamed to "bug"
        # and `remarks` is not renamed to "info": what the person MEANT by drawing a box
        # in one array rather than the other is a reading, and a reading belongs where
        # the record is written, not in the fetch. Renaming here would also destroy the
        # evidence for that reading.
        "group": group,
        "caption": a.get("caption"),
        # The console's pin number as a string ("1", "2") -- what the annotation is
        # labelled with on the screen it was drawn on, not an identity.
        "name": a.get("name"),
        "annotation_id": a.get("id"),
        # Carried exactly as the vendor set it and deliberately NOT interpreted. Three of
        # the four annotations in the corpus are `isDisabled: true` and nothing on disk
        # says what the console means by it; inventing an "active" or "dismissed" field
        # beside it would be this fetcher deciding.
        "is_disabled": a.get("isDisabled"),
        "external_ids": a.get("externalIds"),
        # The box the sentence was drawn on, in checkpoint-image space. A later task
        # crops the evidence to it.
        "rect": {k: a.get(k) for k in ("top", "left", "width", "height")},
        # True for a row recovered from `removedAnnotations`. Withdrawn rows are kept in
        # their own list as well, so a consumer that iterates the live list can never
        # print a retracted sentence; this flag is for a consumer holding one row.
        "withdrawn": withdrawn,
        # These four belong to the RESOLUTION, not to the annotation. `lastUpdatedBy` is
        # the last person to touch this step's resolution -- it is present on resolutions
        # carrying no annotation at all, so it evidences who edited the step, and only
        # attributes the sentence where nobody else has edited since. Named for what the
        # vendor calls it rather than "author" for exactly that reason.
        "last_updated_by": aor.get("lastUpdatedBy"),
        "last_updated_at": aor.get("lastUpdatedAt"),
        "created_at": aor.get("createdAt"),
        "has_match_regions_defined": aor.get("hasMatchRegionsDefined"),
        "is_manually_rejected": aor.get("isManuallyRejected"),
        "is_auto_rejected": aor.get("isAutoRejected"),
        "is_resolved_by_automaintenance": aor.get("isResolvedByAutomaintenance"),
        # The VENDOR's own bug flag for this session execution -- their assertion, not
        # ours. Measured 2026-09-22 across all ten bundles: true on exactly the 2
        # appOutputResolutions whose `mismatching` array is non-empty and false on the
        # other 43, no exceptions. Carried rather than re-derived, because it is the
        # vendor speaking.
        "has_issues": sr.get("has_issues"),
        # The page and outcome the row is about, so it can be traced without a join on a
        # step number that restarts. `step_snapshot.name` is the URL on checkpoint steps.
        "page": (r.get("step_snapshot") or {}).get("name"),
        "step_type": r.get("type"),
        "step_status": r.get("combined_status"),
        "status_code": r.get("status_code"),
        # Same identifiers the diff rows carry, so a row can be put beside the figure of
        # the comparison it annotates.
        "eyes_batch_id": sr.get("eyes_batch_id"),
        "eyes_session_id": sr.get("eyes_session_id") or sr.get("session_id"),
        "source": "step-executions (undocumented endpoint)",
    }


def annotations_from(items, test_id=None, test_name=None):
    """The human annotations a person wrote in the Applitools console, which this endpoint
    already returns on every fetch and the projection threw away until 2026-09-22.

        item.resource.session_executions[i].resource.eyes_session
            .appOutputResolution[j].annotations.<group>[k]     the reviewer's staged set, or
            .expectedAppOutput[j].annotations.<group>[k]       the baseline's when none is staged

    The side is chosen per step by `api.step_annotations` (staged = a reviewer touched the
    resolution, the same rule the review server reads and writes with; each row
    says which in `annotation_set` ("staged" | "baseline"). A baseline note whose id the staged
    `removedAnnotations` names is never live (api.step_annotations drops it, so the page agrees). Until 2026-10-09 the baseline side was never
    read, so an unresolved step's notes were dropped.

    A caption is the only place in the entire payload where a PERSON says what a
    difference means. Everything else the record holds is machinery describing pixels.

    Returns a dict, not a list, because a list cannot tell two different zeroes apart:

        rows                 live annotations, each stamped with its test
        withdrawn            annotations recovered from `removedAnnotations`, kept apart
                             from the live ones so no consumer can print a retracted
                             sentence as a finding. Empty on all ten bundles in `out/`.
        resolutions_examined how many compared screens were looked at for notes: one per
                             step output holding a staged entry OR a baseline (the key keeps
                             its old name so earlier bundles still read)

    `resolutions_examined` is what makes "nothing was ever compared, so there was nowhere
    for an annotation to live" distinguishable from "this run WAS compared and nobody
    annotated it". Both give zero rows and they are not the same claim -- and a bundle
    fetched before this change has no key at all, which is a third state again: unknown.
    """
    rows, withdrawn, examined = [], [], 0
    for n, it in enumerate(items, 1):                    # n is the UI step number
        r = it.get("resource") or {}
        for se in r.get("session_executions") or []:
            sr = se.get("resource") or {}
            sess = sr.get("eyes_session") or {}
            staged = sess.get("appOutputResolution") or []
            base = sess.get("expectedAppOutput") or []
            for j in range(max(len(staged), len(base))):
                aor = staged[j] if j < len(staged) and isinstance(staged[j], dict) else None
                if aor is None and not (j < len(base) and isinstance(base[j], dict)):
                    continue                              # no place a note could live
                examined += 1
                aor = aor or {}
                side = "staged" if api.staged_entry(sess, j) is not None else "baseline"
                removed = aor.get("removedAnnotations") or {}
                for dest, groups, flag in ((rows, api.step_annotations(sess, j), False),
                                           (withdrawn, removed, True)):
                    for group in _group_order(groups):
                        for a in (groups.get(group) or []):
                            if not _is_human_annotation(a):
                                continue
                            # A baseline row still carries this step's resolution fields
                            # (lastUpdatedBy etc.): they are STEP-grain ("step last edited by"),
                            # never the note's author -- and are empty when nothing is staged.
                            row = _annotation_row(a, group, aor, sr, r, n, test_id, test_name, flag)
                            row["annotation_set"] = "staged" if flag else side
                            # ("only show the bug/comment on the side that it belongs to"): the
                            # image the note's box is drawn on, by the payload it was read from --
                            # appOutputResolution is the checkpoint's, expectedAppOutput the baseline's. A withdrawn
                            # note is read from appOutputResolution.removedAnnotations, so it is the checkpoint's.
                            row["side"] = "checkpoint" if flag or side == "staged" else "baseline"
                            dest.append(row)
    return {"rows": rows, "withdrawn": withdrawn, "resolutions_examined": examined}


# The one notes rule, shared with the review server; it lives in api.py because a packaged review
# ships api.py and not this file.
step_annotations = api.step_annotations


SLUG_MAX = 48


def slug(name, ident):
    """Directory name for a run or a test: the readable name plus the id that makes it
    unique.

    The name alone will not do. All five tests in the `Locales` plan run are named
    `Locale`, so a name-only directory would silently merge screens captured by
    different tests — the same wrong-subject attribution error the screen-mapping guard in
    execution_report.py exists to catch, expressed in the filesystem instead of in a
    caption. The id alone would be unique but unreadable. Both, then.
    """
    clean = re.sub(r"[^A-Za-z0-9._-]+", "-", str(name or ""))
    clean = re.sub(r"-{2,}", "-", clean).strip("-")[:SLUG_MAX].strip("-") or "unnamed"
    short = str(ident or "").split("-")[0][:8] or "noid"
    return f"{clean}-{short}"


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def disk_index(root):
    """sha256 -> path, for every content-addressed image already held under `root`.

    Lets a screen captured by one test be copied from another test's directory instead of
    re-fetched. The index is a hint about where bytes might be, never evidence about what
    they are: everything it points at is hashed before use, and the copy is hashed again.
    """
    out = {}
    for dirpath, _, files in os.walk(root):
        for f in files:
            if len(f) == 68 and f.lower().endswith(".png"):
                out.setdefault(f[:-4].lower(), os.path.join(dirpath, f))
    return out


def ensure_image(claimed, api_path, dest, account_id, index=None, why=None):
    """Establish that the bytes at `dest` hash to `claimed`, and say how that was achieved.

    Returns ("downloaded" | "reused" | "copied", dest), or None if it could not be
    established. There is no path through this function that returns a file it has not
    hashed during this call — including after writing one, which catches a truncated write
    as well as a wrong download.

    `why`, when a list is given, gets the reason of a None: the fetch exception's `api.reason_of`,
    `digest_mismatch` for bytes that do not hash to their name, `write_failed` for an OSError from the write.

    This replaces a version that skipped the check entirely whenever the file already
    existed, while the caller went on printing "downloaded and digest-verified" for it.
    Neither half of that sentence was true for a cached file, and a record that overstates
    its own verification is the one failure this tool exists to prevent.
    """
    index = index or {}

    def no(reason):
        if why is not None:
            why.append(reason)
        return None
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)

    if os.path.exists(dest):
        if file_sha256(dest) == claimed:
            return "reused", dest
        print(f"  {claimed[:12]}…: cached copy does not match its content-addressed name "
              "— discarded and re-fetched", file=sys.stderr)
        os.remove(dest)

    held = index.get(claimed)
    if held and os.path.abspath(held) != os.path.abspath(dest) and os.path.exists(held):
        with open(held, "rb") as fh:
            data = fh.read()
        if hashlib.sha256(data).hexdigest() == claimed:
            try:
                integrity.write_atomic(dest, data)
            except OSError as exc:              # disk full: a partial cause, never a fetch with no bundle (m-3)
                print(f"  {claimed[:12]}…: could not be written: {redact(exc)}", file=sys.stderr)
                return no("write_failed")
            if file_sha256(dest) == claimed:
                return "copied", dest
            os.remove(dest)
        else:
            print(f"  {claimed[:12]}…: a copy held at {held} does not match its own name "
                  "— ignored, fetching instead", file=sys.stderr)

    try:
        with api.doing(f"screen {claimed[:12]}"):
            data = call("images", {"path": api_path, "accountId": account_id})
    except Exception as exc:
        print(f"  {claimed[:12]}…: {redact(exc)}", file=sys.stderr)
        return no(api.reason_of(exc))
    if hashlib.sha256(data).hexdigest() != claimed:
        print(f"  {claimed[:12]}…: DIGEST MISMATCH "
              f"({hashlib.sha256(data).hexdigest()[:12]}…) — not embedded", file=sys.stderr)
        return no("digest_mismatch")
    try:
        integrity.write_atomic(dest, data)
    except OSError as exc:
        print(f"  {claimed[:12]}…: could not be written: {redact(exc)}", file=sys.stderr)
        return no("write_failed")
    if file_sha256(dest) != claimed:
        print(f"  {claimed[:12]}…: written file does not match — not embedded",
              file=sys.stderr)
        os.remove(dest)
        return no("digest_mismatch")
    return "downloaded", dest


class WriteFailed(Exception):
    """A write of a fetched image, or of the arm cache, failed (disk full, permissions). The ONLY exception that reads
    reason `write_failed`: HTTPError and URLError are OSError subclasses, so mapping
    OSError there would call a 503 or a DNS failure a full disk."""


class BadImage(Exception):
    """A fetched body is not a readable PNG (`integrity.png_ok` rejects it, or PIL cannot decode it): reason
    `bad_image`, never `connection`, which would send the reader to their network. A retry may
    fix it; it is never cached."""


def _write_failed(path, exc):
    """WriteFailed naming the file by its basename only: an OSError's text carries the absolute temp
    path, and with it the OS user, into a bundle that travels."""
    return WriteFailed(f"{os.path.basename(str(path))} could not be written: "
                       f"{getattr(exc, 'strerror', None) or exc}")


def _guarded(fn, /, *args, **kw):
    try:
        return fn(*args, **kw)
    except OSError as exc:
        raise _write_failed(args[0] if args else "", exc) from exc


def _reason(exc):
    if isinstance(exc, WriteFailed):
        return "write_failed"
    from PIL import UnidentifiedImageError
    if isinstance(exc, (BadImage, UnidentifiedImageError)):
        return "bad_image"
    return api.reason_of(exc)


def arm_path(clean_dir, sid, arm):
    """The unpainted Eyes arm of session `sid` (`checkpoint` | `baseline`) in the clean cache."""
    return os.path.join(clean_dir, f"{sid}-{arm}.png")


def ids_path(clean_dir, sid):
    """The session's immutable image and DOM ids in the clean cache."""
    return os.path.join(clean_dir, f"{sid}-ids.json")


def _cached_base_id(clean_dir, sid):
    """The baseline image id the cached baseline arm was fetched under, from its verified ids file, or None."""
    try:
        return json.loads(integrity.get(ids_path(clean_dir, sid)) or b"null").get("baseline_image_id")
    except (ValueError, AttributeError):
        return None


def _arm(clean_dir, sid, arm, fetch, base_id=None):
    """The unpainted arm: the cached bytes when they verify (or a legacy file adopts), else fetched and cached
    before anything is drawn on them. Id-addressed bytes only; the session record is never cached.
    A body that is not a whole PNG raises BadImage and is never cached: a sidecar over it would verify it on every
    retry.

    The baseline arm (`base_id`, the image the session names now) is reused only when the cached ids file says it
    was fetched under that same id: the ids' immutability is the spec's premise, not a measured fact,
    and a reused arm under a changed id would carry a digest proving the wrong origin."""
    if clean_dir is None:
        return fetch()
    p = arm_path(clean_dir, sid, arm)
    if arm != "baseline" or _cached_base_id(clean_dir, sid) == base_id:
        got = _guarded(integrity.adopt, p, integrity.png_ok, write=True)
        if got is not None:
            return got
    body = fetch()
    if not integrity.png_ok(body):
        raise BadImage(f"{sid}-{arm}: the image Applitools served is not a readable PNG")
    _guarded(integrity.put, p, body)
    return body


def _put_ids(clean_dir, sid, session):
    if clean_dir is None:
        return
    exp = ((session.get("expectedAppOutput") or [None])[0] or {}).get("image") or {}
    act = ((session.get("actualAppOutput") or [None])[0] or {}).get("image") or {}
    ids = {"baseline_image_id": exp.get("id"), "checkpoint_dom_id": act.get("domId"),
           "baseline_dom_id": exp.get("domId")}
    _guarded(integrity.put, ids_path(clean_dir, sid), json.dumps(ids, sort_keys=True).encode())


def write_image(path, data, keep=False):
    """Write `data` to `path` and return the path the bytes are at.

    keep (--new-only, Fable M3): never write over a file. A refetch wrote diff-*.png and match-*.png over the files an
    earlier bundle had recorded, so that bundle's export_sha256 no longer matched its own image. An existing file
    holding these very bytes is reused as it is; one holding other bytes is left alone, and the bytes go to
    `<name>.<first 12 of their sha256>.png` -- the path the caller records. Both writes are exclusive (a hard link
    from a whole temp file, so the name never holds part of the bytes). Any OSError raises WriteFailed."""
    try:
        return _write_image(path, data, keep)
    except OSError as exc:
        raise _write_failed(path, exc) from exc


def _write_image(path, data, keep):
    if not keep:
        return integrity.write_atomic(path, data)
    digest = hashlib.sha256(data).hexdigest()
    stem, ext = os.path.splitext(path)
    for cand in (path, f"{stem}.{digest[:12]}{ext}"):
        try:
            return integrity.write_atomic(cand, data, exclusive=True)
        except FileExistsError:
            if file_sha256(cand) == digest:
                return cand
            continue
    raise FileExistsError(f"{os.path.basename(path)}: both it and its digest-named copy hold other bytes; "
                          "--new-only writes over neither")


def download(shots, out_dir, account_id, index=None, why=None):
    """Establish every screen in `shots` under `out_dir`, and report how.

    A screen that cannot be proved against its content-addressed name is not written and
    not carried into the bundle: a record must never embed an image it cannot prove.
    Returns (established_shots, tally) where the tally counts what actually happened, so
    the caller can say so instead of asserting one blanket claim over all of them.
    """
    index = {} if index is None else index
    got, tally = [], {"downloaded": 0, "reused": 0, "copied": 0, "rejected": 0}
    for sh in shots:
        _beat()
        p = sh["path"]
        claimed = p.rsplit("/", 1)[-1][:-4]
        dest = os.path.join(out_dir, claimed + ".png")
        outcome = ensure_image(claimed, p, dest, account_id, index, why=why)
        if outcome is None:
            tally["rejected"] += 1
            continue
        how, dest = outcome
        tally[how] += 1
        index.setdefault(claimed, dest)
        got.append({**sh, "file": dest})
    return got, tally


EYES = "https://eyes.applitools.com/api"
DIFF_FILL = (255, 105, 180, 96)      # the pink Applitools' own UI uses, at ~38% opacity
DIFF_EDGE = (220, 0, 120, 255)


def eyes_call(path, account_id, params=None, timeout=60):
    """Eyes REST, read key. Routes verified 2026-09-15 against a live session (see the
    session note of that date): the checkpoint image, the step's diff regions and the
    session record. The API key travels as a query parameter, as the Eyes UI's own
    client sends it; it is redacted from any error by the same mechanism as call."""
    q = dict(params or {})
    q.update(accountId=account_id, apiKey=key())
    url = f"{EYES}/{path}?{urllib.parse.urlencode(q)}"

    def once():
        with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as r:
            body = r.read()
            ctype = r.headers.get("Content-Type", "")
        return json.loads(body.decode("utf-8")) if "json" in ctype else body
    return api.retrying(once, attempts=2 if timeout >= 300 else 3)


def highlight(png_bytes, rects):
    """Draw Applitools' diff regions on the checkpoint screen.

    The comparison is Applitools': the regions come from its diff endpoint, in the
    checkpoint's own coordinate space. The DRAWING is ours — Applitools serves the regions
    and the screen separately and its dashboard composites them client-side, exactly as
    this does. The record says both things, in that order."""
    from PIL import Image, ImageDraw
    import io
    im = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    layer = Image.new("RGBA", im.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for r in rects:
        box = [r["left"], r["top"], r["left"] + r["width"], r["top"] + r["height"]]
        d.rectangle(box, fill=DIFF_FILL, outline=DIFF_EDGE, width=2)
    out = io.BytesIO()
    Image.alpha_composite(im, layer).convert("RGB").save(out, format="PNG")
    return out.getvalue()


def describe_regions(rects):
    """Applitools' diff regions with what it says changed in each one.

    Beside every rectangle the diff response carries diffDescriptions: the DOM-level
    change Applitools attributes to that region (category, baseline value, checkpoint
    value). A region without any is a pixel difference Applitools could not tie to a
    DOM change. Both are kept: the record can then say WHAT differed, not only where."""
    out = []
    for r in rects:
        out.append({"left": r["left"], "top": r["top"], "width": r["width"], "height": r["height"],
                    "descriptions": [{"category": d.get("category"),
                                      "baseline": d.get("baselineValue"),
                                      "checkpoint": d.get("checkpointValue")}
                                     for d in (r.get("diffDescriptions") or [])
                                     if d.get("category")]})
    return out


def environment_label(env, fallback):
    """Name a session's environment unambiguously: browser, device, viewport.

    step-executions names only the browser, which left a 360-wide and a 1440-wide Chrome
    session of one step both labelled "Chrome 153.0". The Eyes session record carries
    the device and display size, so those are added when present."""
    env = env or {}
    size = env.get("displaySize") or {}
    parts = [env.get("hostingApp") or fallback, env.get("deviceInfo")]
    if size.get("width") and size.get("height"):
        parts.append(f"{size['width']}\u00d7{size['height']}")
    return ", ".join(p for p in parts if p) or fallback


def eyes_diffs(items, test_id, test_name, dest_dir, account_id, matching=None, keep=False, missing=None,
               clean_dir=None):
    """One highlighted comparison per (checkpoint step x environment) that has a baseline
    and does not match it. Steps with no baseline ("new") have nothing to compare against
    and get no comparison, which the record then says rather than showing a bare screen
    as if it had been compared.

    PASSED-PAGES-FETCHED: a comparison Applitools PASSED is still a
    comparison. Given a `matching` list, each one is appended to it as a matching capture
    (see `matching_capture`), never returned among the diff captures: eighteen readers count
    `capture: "diff"` as a flagged comparison. It still counts under skipped["matching"],
    which counts what was not highlighted. Without the list it is dropped, as before.

    Correction 2 : with a `matching` list, skipped["matching"] counts only the passed comparisons
    KEPT; one whose images fail is an error and, given a `missing` list, recorded there with its reason, never
    counted as matching. `missing` gets one dict per comparison, passed comparison or baseline arm a retry could
    fetch and this call did not: {ui_step, environment, session, kind, reason, detail}. What Applitools recorded
    as absent (no baseline, no baseline image id) is a fact and is never added.

    `clean_dir`: each compared session's unpainted arms and ids are kept there, and an arm the cache
    holds and verifies is not fetched again. The session record itself is read every time. None: no cache."""
    shots, skipped = [], {"no baseline": 0, "matching": 0, "error": 0}

    def miss(n, env, sid, kind, exc_or_reason, detail=""):
        if missing is None:
            return
        reason = exc_or_reason if isinstance(exc_or_reason, str) else _reason(exc_or_reason)
        missing.append({"ui_step": n, "environment": env or None, "session": sid, "kind": kind,
                        "reason": reason, "detail": redact(str(detail or exc_or_reason))[:200]})

    os.makedirs(dest_dir, exist_ok=True)
    for n, it in enumerate(items, 1):
        r = it.get("resource") or {}
        if r.get("type") != "checkpoint":
            continue
        for se in r.get("session_executions") or []:
            _beat()
            sr = se.get("resource") or {}
            bid, sid = sr.get("eyes_batch_id"), sr.get("eyes_session_id") or sr.get("session_id")
            if not (bid and sid):
                continue
            env = " ".join(x for x in (sr.get("browser_name"), sr.get("browser_version")) if x)
            with api.doing(f"comparison step {n}, {env or sid}"):
                session = None
                try:
                    session = eyes_call(f"sessions/batches/{bid}/{sid}", account_id)
                    step = (session.get("actualAppOutput") or [None])[0] or {}
                    # A baseline exists iff expectedAppOutput[0] is set. actualAppOutput[0]
                    # .expectedImage is populated even for a NEW checkpoint (verified live:
                    # it echoes the checkpoint itself), so it says nothing about a baseline.
                    if not (session.get("expectedAppOutput") or [None])[0]:
                        skipped["no baseline"] += 1
                        continue
                    if step.get("isMatching"):
                        if matching is None:
                            skipped["matching"] += 1
                            continue
                        why = []
                        m = matching_capture(n, it, se, session, env, test_id, test_name, dest_dir, account_id,
                                             keep=keep, why=why, clean_dir=clean_dir)
                        if m:
                            matching.append(m)
                            skipped["matching"] += 1
                        elif why:
                            skipped["error"] += 1
                            miss(n, environment_label(session.get("env"), env), sid, "passed comparison", *why[0])
                        else:
                            skipped["no baseline"] += 1
                        continue
                    diff = eyes_call(f"sessions/batches/{bid}/{sid}/0/diff", account_id)
                    rects = [x for x in (diff.get("image2") or [])
                             if all(k in x for k in ("left", "top", "width", "height"))]
                    regions = describe_regions(rects)
                    # The diff response describes BOTH arms. `image1` is baseline-space
                    # geometry, and it was discarded right here until 2026-09-21 -- which is
                    # the whole reason every figure could show only one panel.
                    #
                    # The two lists are INDEPENDENT segmentations of one comparison, not a
                    # before/after tally: probed live on one run, one session carries 89
                    # baseline rectangles against 17 checkpoint ones, and the baseline arm is
                    # the less described of the two (11 descriptions against 22). So they are
                    # counted separately, and no consumer may sum or pair them.
                    base_rects = [x for x in (diff.get("image1") or [])
                                  if all(k in x for k in ("left", "top", "width", "height"))]
                    base_regions = describe_regions(base_rects)
                    png = _arm(clean_dir, sid, "checkpoint", lambda: eyes_call(
                        f"sessions/batches/{bid}/{sid}/steps/1/images/checkpoint", account_id))
                    out = highlight(png, rects)
                    env = environment_label(session.get("env"), env)
                except Exception as exc:
                    print(f"    diff for step {n} on {env or sid}: {redact(exc)}", file=sys.stderr)
                    skipped["error"] += 1
                    # every kind of miss names its environment as environment_label does (review m-4); with no
                    # session record read, the step-executions label is all there is
                    miss(n, environment_label((session if isinstance(session, dict) else {}).get("env"), env),
                         sid, "comparison", exc)
                    continue
                digest = hashlib.sha256(out).hexdigest()
                eyes_status = str(session.get("status") or "")
                # A session whose images do not match but whose status is Passed was resolved
                # by a person accepting the differences into the baseline. Say so, and by whom:
                # a Pass row carrying highlighted differences is a contradiction otherwise.
                resolution = ("accepted" if eyes_status.lower() == "passed"
                              else "unresolved" if eyes_status.lower() == "unresolved"
                              else eyes_status.lower() or None)
                try:
                    f = write_image(os.path.join(dest_dir, f"diff-{n}-{sid}.png"), out, keep)
                except WriteFailed as exc:      # disk full: a partial cause with a bundle, never exit 1 (m-3)
                    print(f"    diff for step {n} on {env or sid}: {redact(exc)}", file=sys.stderr)
                    skipped["error"] += 1
                    miss(n, env, sid, "comparison", exc)
                    continue
                # The two arms as EYES resolved them. `expectedAppOutput[0].tag` is the
                # baseline's URL and `actualAppOutput[0].tag` the checkpoint's -- verified
                # live 18/18 on one run and 12/12 on another. For a `custom_flow_test` this
                # is the only place the page's real identity appears at all: the step carries
                # "Locale - Step 2" and its `page_url` an unexpanded `{locale}`
                # template, so without these the run cannot be placed and exports nothing.
                baseline_out = (session.get("expectedAppOutput") or [None])[0] or {}
                # The baseline arm's pixels, drawn with the baseline arm's OWN rectangles.
                #
                # Fetched and digested separately from the checkpoint, and allowed to fail on
                # its own: a comparison whose baseline PNG is unreachable still ships its
                # checkpoint arm, but it records WHY there is no second panel. Silently
                # rendering one panel would be indistinguishable from the defect this
                # replaced, and nothing downstream could tell the two apart.
                #
                # The id is `se~<uuid>` -- an identifier, not a content hash -- so the digest
                # has to be taken here or the embedded image has no proof of origin later.
                # `steps/1/images/baseline` is not a route; this one is, verified live.
                base_f = base_digest = base_unavailable = None
                base_image_id = (baseline_out.get("image") or {}).get("id")
                if not base_image_id:
                    base_unavailable = "Applitools recorded no baseline image id for this step"
                else:
                    try:
                        base_png = _arm(clean_dir, sid, "baseline",
                                        lambda: eyes_call(f"images/{base_image_id}", account_id),
                                        base_id=base_image_id)
                        base_composite = highlight(base_png, base_rects)
                        base_digest = hashlib.sha256(base_composite).hexdigest()
                        base_f = write_image(os.path.join(dest_dir, f"diff-{n}-{sid}-baseline.png"),
                                             base_composite, keep)
                        _put_ids(clean_dir, sid, session)        # after both arms
                    except Exception as exc:
                        base_f = base_digest = None
                        base_unavailable = redact(str(exc)) or "baseline image could not be retrieved"
                        print(f"    baseline arm for step {n} on {env or sid}: {redact(exc)}",
                              file=sys.stderr)
                        miss(n, env, sid, "baseline arm", exc)
                shots.append({"ui_step": n, "capture": "diff", "step_type": "checkpoint",
                              "baseline_url": baseline_out.get("tag") or None,
                              "checkpoint_url": step.get("tag") or None,
                              "step_status": r.get("combined_status"), "path": f, "file": f,
                              "export_sha256": digest, "diff_regions": len(rects),
                              "classified_regions": sum(1 for r in regions if r["descriptions"]),
                              "unclassified_regions": sum(1 for r in regions if not r["descriptions"]),
                              "regions": regions,
                              # Stamped on BOTH paths, success and failure. It says only
                              # "this fetcher reached for the baseline arm" -- which is what
                              # separates a failed fetch from a bundle written before the
                              # arm existed. Read it via er.baseline_arm_state; never
                              # infer the state from baseline_path being missing.
                              "baseline_fetch_attempted": True,
                              "baseline_path": base_f, "baseline_file": base_f,
                              "baseline_export_sha256": base_digest,
                              "baseline_unavailable": base_unavailable,
                              "baseline_diff_regions": len(base_rects),
                              "baseline_classified_regions":
                                  sum(1 for r in base_regions if r["descriptions"]),
                              "baseline_unclassified_regions":
                                  sum(1 for r in base_regions if not r["descriptions"]),
                              "baseline_regions": base_regions,
                              "baseline_size": diff.get("image1Size"),
                              "checkpoint_size": diff.get("image2Size"),
                              "viewport": ((session.get("env") or {}).get("displaySize")),
                              "match_level": match_level(session),
                              "eyes_status": eyes_status or None, "resolution": resolution,
                              "saved_by": session.get("savedBy") if resolution == "accepted" else None,
                              "environment": env or None, "eyes_batch_id": bid,
                              "eyes_session_id": sid, "test_id": test_id, "test_name": test_name,
                              # The three ids the Applitools Analyze view opens ONE comparison
                              # from: `step=`, `session=` (this session execution's own
                              # metadata.id) and `stepEnvironment=`. Taken from this capture's
                              # own session execution, never joined by URL -- issues[].params
                              # carries the same ids but resolves only 4 of 12 captures on
                              # one run, where both hosts share paths. Verified live against
                              # the UI's URL for one run test another step 4.
                              "step_exec_id": (it.get("metadata") or {}).get("id"),
                              "session_exec_id": (se.get("metadata") or {}).get("id"),
                              "environment_exec_id": sr.get("environment_execution_id"),
                              "source": "Eyes REST: diff regions from sessions/batches/{b}/{s}/0/diff "
                                        "-- image2 drawn by fetch_run.py on images/checkpoint, "
                                        "image1 on the baseline image the session names"})
    return shots, skipped


def match_level(session):
    """The match level Applitools compared this session's checkpoint under, as it names it
    (`Layout2`, `Strict`, ...), or None. Under Layout a Passed is not a pixel match: the
    level is the basis of the status, and is kept beside it."""
    step = (session.get("actualAppOutput") or [None])[0] or {}
    return (step.get("imageMatchSettings") or {}).get("matchLevel") or None


def _png_size(body):
    from PIL import Image
    with Image.open(io.BytesIO(body)) as im:
        return {"width": im.width, "height": im.height}


def matching_capture(n, it, se, session, env, test_id, test_name, dest_dir, account_id, keep=False, why=None,
                     clean_dir=None):
    """A comparison Applitools passed (`isMatching`), kept with both images as Applitools
    served them. `capture: "matching"` and `matching: True`, never "diff": it has no
    differing region to highlight and nothing was flagged. There is no `/0/diff` call (a
    matching session has no differences), so the sizes are read from the images themselves.
    The digests are of the bytes as served -- nothing is drawn on a passed comparison.
    None, with the reason printed, when either image cannot be fetched: a passed page with
    one arm is not a comparison.

    `why`, when a list is given, gets `(reason, exc)` for a fetch that failed. A baseline image id Applitools never
    recorded appends nothing: that is a recorded fact, which eyes_diffs counts under "no baseline" (:
    it is no_baseline, not missing -- otherwise it reads as a hole no retry can fix, a permanent Incomplete)."""
    r = it.get("resource") or {}
    sr = se.get("resource") or {}
    bid, sid = sr.get("eyes_batch_id"), sr.get("eyes_session_id") or sr.get("session_id")
    step = (session.get("actualAppOutput") or [None])[0] or {}
    base = (session.get("expectedAppOutput") or [None])[0] or {}
    env = environment_label(session.get("env"), env)
    base_id = (base.get("image") or {}).get("id")
    if not base_id:
        print(f"    passed comparison for step {n} on {env or sid}: Applitools recorded no baseline image id",
              file=sys.stderr)
        return None
    try:
        png = _arm(clean_dir, sid, "checkpoint",
                   lambda: eyes_call(f"sessions/batches/{bid}/{sid}/steps/1/images/checkpoint", account_id))
        base_png = _arm(clean_dir, sid, "baseline", lambda: eyes_call(f"images/{base_id}", account_id),
                        base_id=base_id)
        _put_ids(clean_dir, sid, session)                # after both arms
        sizes = _png_size(base_png), _png_size(png)
        f = write_image(os.path.join(dest_dir, f"match-{n}-{sid}.png"), png, keep)
        base_f = write_image(os.path.join(dest_dir, f"match-{n}-{sid}-baseline.png"), base_png, keep)
    except Exception as exc:
        # every failure after the session read is this passed comparison's, never a bare "comparison" (m-3)
        print(f"    passed comparison for step {n} on {env or sid}: {redact(exc)}", file=sys.stderr)
        if why is not None:
            why.append((_reason(exc), exc))
        return None
    eyes_status = str(session.get("status") or "")
    return {"ui_step": n, "capture": "matching", "matching": True, "step_type": "checkpoint",
            "baseline_url": base.get("tag") or None, "checkpoint_url": step.get("tag") or None,
            "step_status": r.get("combined_status"), "path": f, "file": f,
            "export_sha256": hashlib.sha256(png).hexdigest(),
            "diff_regions": 0, "classified_regions": 0, "unclassified_regions": 0, "regions": [],
            "baseline_fetch_attempted": True, "baseline_path": base_f, "baseline_file": base_f,
            "baseline_export_sha256": hashlib.sha256(base_png).hexdigest(), "baseline_unavailable": None,
            "baseline_diff_regions": 0, "baseline_classified_regions": 0,
            "baseline_unclassified_regions": 0, "baseline_regions": [],
            "baseline_size": sizes[0], "checkpoint_size": sizes[1],
            "viewport": ((session.get("env") or {}).get("displaySize")),
            "match_level": match_level(session),
            "eyes_status": eyes_status or None, "resolution": eyes_status.lower() or None,
            "environment": env or None, "eyes_batch_id": bid, "eyes_session_id": sid,
            "test_id": test_id, "test_name": test_name,
            "step_exec_id": (it.get("metadata") or {}).get("id"),
            "session_exec_id": (se.get("metadata") or {}).get("id"),
            "environment_exec_id": sr.get("environment_execution_id"),
            "source": "Eyes REST: a comparison Applitools passed (isMatching) -- images/checkpoint "
                      "and the baseline image the session names, as served, nothing drawn"}


def fetch_images(run, out_dir, account_id, matching=None, keep=False, ledger=None):
    """Populate screenshots[] automatically. The documented run payload carries no image
    paths at all; they come from the undocumented step-executions endpoint above.

    Screens are grouped `out_dir/<run>/<test>/<sha256>.png`. The grouping is not
    cosmetic: it is what lets the fetch keep each test's evidence separate, which is the
    same thing the test_id stamped onto every record does inside the bundle.

    `ledger`, a Completeness, records per test what was expected and what was got. Without one nothing
    is recorded and nothing else changes.
    """
    result = (run or {}).get("result") or {}
    run_id = result.get("id")
    run_dir = slug(result.get("name"), run_id)
    # what a dead fetch left in this run's cache. Swept here, where the cache dir is an argument, so a
    # caller that fakes the image fetch never walks the real images/ (preflight I6).
    for line in integrity.sweep(None, [os.path.join(out_dir, run_dir), os.path.join(out_dir, "demo-clean")]):
        print(line, file=sys.stderr)
    index = disk_index(out_dir)

    all_shots, statuses, versions = [], [], {}
    annotations = {"rows": [], "withdrawn": [], "resolutions_examined": 0}
    tally = {"downloaded": 0, "reused": 0, "copied": 0, "rejected": 0}
    requested = 0

    for test in result.get("tests") or []:
        _beat()
        test_id, test_name = test.get("id"), test.get("name")
        t = ledger.test(test_id, test_name, test) if ledger is not None else None
        st = {}
        total_steps = (t or {}).get("steps", {}).get("applitools_total")
        if not isinstance(total_steps, int) or isinstance(total_steps, bool):
            total_steps = None
        try:
            with api.doing(f"the step list of {test_name}"):
                items = step_executions(run_id, test_id, account_id, state=st, totals_steps=total_steps)
        except Exception as exc:
            # Includes an answer with no items list at all: the test's steps were not read.
            print(f"  step-executions failed for test {test_name}: {redact(exc)}",
                  file=sys.stderr)
            if t is not None:
                ledger.missing["tests"] += 1
                ledger.reason("step_list_failed")
            continue
        if t is not None:
            t["steps"].update(got=len(items), pages_read=st.get("pages_read", 1), list=st.get("list", "ok"))
            if t["steps"]["list"] == "cut":
                ledger.cut = True
                ledger.reason("step_list_cut")
        print(f"  test {test_name}: {len(items)} executed steps")

        shots = screens_from_steps(items, test_id, test_name)
        statuses += step_statuses(items, test_id, test_name)
        versions.update(browser_versions_from(items))
        ann = annotations_from(items, test_id, test_name)
        annotations["rows"] += ann["rows"]
        annotations["withdrawn"] += ann["withdrawn"]
        annotations["resolutions_examined"] += ann["resolutions_examined"]

        sub = os.path.join(out_dir, run_dir, slug(test_name, test_id))
        requested += len(shots)
        why_screens = []
        got, t_ = download(shots, sub, account_id, index, why=why_screens)
        for k in tally:
            tally[k] += t_[k]
        all_shots += got
        if t is not None:
            t["screens"] = {"expected": len(shots), "established": len(got), "rejected": t_["rejected"]}
            ledger.missing["screens"] += t_["rejected"]
            for r in why_screens:
                ledger.reason(r)

        miss_list = []
        kept_before = len(matching) if matching is not None else 0
        diffs, skipped = eyes_diffs(items, test_id, test_name, sub, account_id, matching=matching, keep=keep,
                                    missing=miss_list, clean_dir=os.path.join(out_dir, "demo-clean"))
        if t is not None:
            kept = (len(matching) - kept_before) if matching is not None else 0
            comp_missing = [m for m in miss_list if m["kind"] != "baseline arm"]
            expected = sum(1 for it in items if ((it.get("resource") or {}).get("type") == "checkpoint")
                           for se in ((it.get("resource") or {}).get("session_executions") or [])
                           if (se.get("resource") or {}).get("eyes_batch_id")
                           and ((se.get("resource") or {}).get("eyes_session_id")
                                or (se.get("resource") or {}).get("session_id")))
            t["comparisons"] = {"expected": expected, "applitools_total": t["_cp_total"],
                                "captured": len(diffs), "matching": kept, "no_baseline": skipped["no baseline"],
                                "missing": miss_list}
            t["totals_agree"] = totals_agree(t["_cp_total"], len(diffs), kept, skipped["no baseline"],
                                             len(comp_missing))
            ledger.missing["comparisons"] += len(comp_missing)
            ledger.missing["baseline_arms"] += len(miss_list) - len(comp_missing)
            for m in miss_list:
                ledger.reason(m["reason"])
        if diffs or any(skipped.values()):
            print(f"  {len(diffs)} Applitools comparison(s) highlighted for {test_name} "
                  f"(skipped: {skipped['no baseline']} with no baseline, "
                  f"{skipped['matching']} matching, {skipped['error']} errors)")
        all_shots += diffs

    note = (f"{tally['downloaded']} downloaded, {tally['reused']} already on disk, "
            f"{tally['copied']} copied from another test")
    n_ctx = sum(1 for sh in all_shots if sh.get("capture") != "diff")
    print(f"  {n_ctx} of {requested} screens established ({note}) — every one "
          "re-hashed this run against the content-addressed name Applitools stored it under"
          + (f"; {tally['rejected']} rejected" if tally["rejected"] else ""))
    n_ann = len(annotations["rows"])
    print(f"  {n_ann} human annotation(s) carried from "
          f"{annotations['resolutions_examined']} compared screen(s)"
          + (f"; {len(annotations['withdrawn'])} withdrawn, kept separate"
             if annotations["withdrawn"] else ""))
    return all_shots, statuses, versions, annotations


REASON_WORDS = {"timeout": "timeout", "connection": "connection", "digest_mismatch": "digest mismatch",
                "write_failed": "write failed", "bad_image": "image unreadable"}
_NOT_ITEM_REASONS = ("not_finished", "step_list_failed", "step_list_cut")
_KIND = {"tests": ("test", "tests"), "screens": ("step screenshot", "step screenshots"),
         "comparisons": ("comparison", "comparisons"), "baseline_arms": ("baseline image", "baseline images")}


def _reason_word(r):
    r = str(r)
    return f"HTTP {r[5:]}" if r.startswith("http_") else REASON_WORDS.get(r, r)


def _noun(kind, n):
    one, many = _KIND[kind]
    return one if n == 1 else many


def _was(k):
    return "was" if k == 1 else "were"


def _screen_reasons(block, rows):
    """The screens' reasons: the block's reason counts minus those the comparison rows account for, minus the
    reasons that are not items (the block keeps one `reasons` tally across kinds, as the spec's format has it)."""
    left = dict(block.get("reasons") or {})
    for m in rows:
        left[m["reason"]] = left.get(m["reason"], 0) - 1
    return ", ".join(f"{_reason_word(r)}: {k}" for r, k in sorted(left.items())
                     if k > 0 and r not in _NOT_ITEM_REASONS)


def completeness_words(block):
    """Every sentence the dialog, the page and report.py print about completeness (N is the sum of
    `missing`, a failed step list counting 1). A complete block, or one this reader does not know, says nothing.
    Lines begin lower-case: callers place them after "The run arrived incomplete: " or in About's list."""
    none = {"missing_n": 0, "summary": "", "lines": []}
    if not isinstance(block, dict) or block.get("schema") != 1 or block.get("verdict") != "partial":
        return none
    tests = block.get("tests") or []
    miss = block.get("missing") or {}
    known = [t for t in tests if t.get("comparisons") is not None]
    rows = [m for t in known for m in t["comparisons"]["missing"]]
    lines = []
    if not block.get("run_finished", True):
        lines.append("the run had not finished when it was read")
    if miss.get("tests"):
        failed = [t.get("test_name") or t.get("test_id") for t in tests if t["steps"]["list"] == "failed"]
        lines.append(f"{miss['tests']} of {len(tests)} {_noun('tests', len(tests))} could not be read "
                     f"({', '.join(failed)})")
    for t in tests:
        if t["steps"]["list"] == "cut":
            total = t["steps"]["applitools_total"]
            lines.append(f"the step list of {t.get('test_name') or t.get('test_id')} stopped at {t['steps']['got']} "
                         f"of {total if total is not None else 'an unknown number of'} steps")
    causes = list(lines)
    if miss.get("screens"):
        total = sum(t["screens"]["expected"] for t in known)
        why = _screen_reasons(block, rows)
        lines.append(f"{miss['screens']} of {total} {_noun('screens', total)} {_was(miss['screens'])} not fetched"
                     + (f" ({why})" if why else ""))
    for kind, kinds in (("comparisons", ("comparison", "passed comparison")), ("baseline_arms", ("baseline arm",))):
        these = [m for m in rows if m["kind"] in kinds]
        if not these:
            continue
        # a baseline arm belongs to a captured (diff) comparison, so its total is the captured count
        total = sum(t["comparisons"]["expected" if kind == "comparisons" else "captured"] for t in known)
        where = "; ".join(f"{_reason_word(m['reason'])}: "
                          + ", ".join(([f"step {m['ui_step']}"] if m.get("ui_step") is not None else [])
                                      + [m.get("environment") or "environment not recorded"])
                          for m in these)
        lines.append(f"{len(these)} of {total} {_noun(kind, total)} {_was(len(these))} not fetched ({where})")
    n = sum(v for v in miss.values() if isinstance(v, int) and not isinstance(v, bool))
    kinds = [f"{miss[k]} {_noun(k, miss[k])}" for k in ("tests", "screens", "comparisons", "baseline_arms")
             if miss.get(k)]
    if len(lines) == 1:
        summary = lines[0]
    elif n:
        count = f"{n} {'item was' if n == 1 else 'items were'} not fetched ({', '.join(kinds)})"
        # a cause (run unfinished, a list cut, a test unread) leads: the count alone would read as a short re-fetch
        summary = "; ".join(causes + [count])
    else:
        summary = "; ".join(lines) or "the fetch did not finish reading the run"
    return {"missing_n": n, "summary": summary, "lines": lines}


def totals_agree(applitools_total, captured, matching, no_baseline, missing):
    """Do the comparisons accounted for add up to Applitools' own checkpoint total? None when Applitools gave no
    total: unknown, never False. A disagreement is recorded, never a partial cause."""
    if not isinstance(applitools_total, int) or isinstance(applitools_total, bool):
        return None
    return captured + matching + no_baseline + missing == applitools_total


class Completeness:
    """What fetch_images expected and what it got, per test. A fetch is partial when something a retry
    could fetch was not fetched; what Applitools itself recorded as absent is a fact and never makes it partial."""

    def __init__(self, account_id, images):
        self.account_id, self.images, self.tests = account_id, images, []
        self.missing = {"tests": 0, "screens": 0, "comparisons": 0, "baseline_arms": 0}
        self.reasons = {}
        self.cut = False

    def reason(self, r, k=1):
        self.reasons[r] = self.reasons.get(r, 0) + k

    def test(self, test_id, test_name, applitools):
        totals = (applitools or {}).get("totals") or {}
        cp = totals.get("checkpoints") or {}
        t = {"test_id": test_id, "test_name": test_name,
             "steps": {"applitools_total": totals.get("steps"), "got": None, "pages_read": 0, "list": "failed"},
             "screens": None, "comparisons": None, "totals_agree": None,
             "_cp_total": cp.get("total") if isinstance(cp, dict) else None}
        self.tests.append(t)
        return t

    def block(self, run_finished):
        if not run_finished:
            self.reason("not_finished")
        tests = [{k: v for k, v in t.items() if not k.startswith("_")} for t in self.tests]
        partial = (not run_finished or self.cut or any(self.missing.values()))
        return {"schema": 1, "account_id": self.account_id, "images": self.images,
                "verdict": "partial" if partial else "complete", "run_finished": bool(run_finished),
                "tests": tests, "missing": dict(self.missing), "reasons": dict(self.reasons),
                "retries": dict(api.RETRIES)}


def fetch_state(bundle):
    """complete | partial | not recorded. Q1 (ruled by default): a bundle fetched before this block existed reads
    `not recorded`, never Incomplete. The schema gates the reader: an unknown schema claims nothing."""
    f = (bundle or {}).get("fetch")
    if not isinstance(f, dict) or f.get("schema") != 1 or f.get("verdict") not in ("complete", "partial"):
        return "not recorded"
    return f["verdict"]


def record_run(index_path, run_id, name, account_id, now=None):
    """Append (or refresh) one line in runs.json, the prefix -> full run id index.

    A bundle is named after the first 8 characters of the run UUID, which is not enough
    to ask the API about the run again. This index is the only place that mapping is
    kept, so it is written on every fetch and an existing run is updated in place rather
    than duplicated -- the file stays one line per run, in first-seen order.
    """
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    entry = {
        "prefix": run_id[:8],
        "run_id": run_id,
        "name": name or None,
        "account_id": account_id or None,
        "fetched_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    runs = []
    try:
        with open(index_path) as fh:
            text = fh.read()
    except FileNotFoundError:
        text = ""
    if text.strip():
        try:
            runs = json.loads(text)
            if not isinstance(runs, list):
                raise ValueError("not a list of runs")
        except (ValueError, TypeError) as exc:
            # A damaged index must never cost the caller a fetch that already succeeded,
            # and must never cost them the mappings already in the file -- this index is
            # the only copy. Move the unreadable text aside under .bad, name it in the
            # warning so it can be repaired by hand, and start a fresh list.
            kept = index_path + ".bad"
            try:
                os.replace(index_path, kept)
            except OSError as move_exc:
                kept = f"not kept: {move_exc}"
            print(f"warning: {index_path} was unreadable ({exc}); "
                  f"original moved to {kept}, rewriting it", file=sys.stderr)
            runs = []

    for i, existing in enumerate(runs):
        if isinstance(existing, dict) and existing.get("run_id") == run_id:
            runs[i] = entry
            break
    else:
        runs.append(entry)

    integrity.write_atomic(index_path, json.dumps(runs, indent=2))
    return runs


def stamp_fetched_at(bundle, now=None):
    """Record WHEN this bundle was read from Applitools, in UTC.

    Vendor annotations are the first bundle content that can change without the run
    changing -- a note can be added, edited or removed long after the run ended, and
    one run's was edited a day after its run, after records of that run already
    existed. Two honest records of one run will therefore differ here legitimately.
    Only this stamp lets an auditor tell that from tampering.

    The record's generation time cannot stand in for it: one bundle can be rendered
    any number of times later, so generation time answers a different question and
    would overstate how fresh the notes are.
    """
    when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    bundle.setdefault("report", {})["fetched_at"] = when.strftime("%Y-%m-%dT%H:%M:%SZ")
    return bundle


def tests_parameters(result, account_id, secrets=None):
    """{execution id: {parameter name: value} | None} for each test of a run, as Applitools recorded them.

    The result payload does not carry the values a run was started with; the test execution does
    (docs/API-NOTES.md, probed 10-08). A parameter its definition marks `is_secret` is stored as
    "(secret)", never the value. A read that fails -- of the execution or of the definition -- maps
    that execution to None: without the definition we cannot tell which values are secret, so we
    store none of them, nor of a name the definition does not list with an explicit is_secret.
    No account id -> None (no reads). An addition to the record, never a gate: nothing here fails the fetch.

    `secrets`, a dict, if given is filled {execution id: [(name, value)]} with each secret parameter's real
    value -- failing closed: a value its definition does not classify, or every read value when the definition
    could not be read, counts as secret -- held in memory only so the step rows can be scrubbed of it (scrub_parameter_secrets); never stored.
    """
    if not account_id:
        # accountId=None would be urlencoded as the literal string "None"; without an account id we
        # read nothing and the bundle carries no key (an older-bundle look: About prints nothing).
        return None
    out = {}
    for t in ((result or {}).get("tests") or []):
        exec_id = t.get("id") if isinstance(t, dict) else None
        if not exec_id or exec_id in out:
            continue
        values = None
        try:
            q = {"accountId": account_id}
            ex = (call(f"testsuite-executions/{exec_id}", q) or {}).get("resource") or {}
            values = ex.get("parameter_values")
            def_id = ex.get("testsuite_def_id")
            if not isinstance(values, dict) or not def_id:
                raise ValueError("execution has no parameter_values or definition id")
            d = (call(f"testsuite-defs/{def_id}", q) or {}).get("resource") or {}
            defs = {}
            for p in (d.get("parameter_defs") or []):
                r = (p or {}).get("resource") or {}
                if r.get("name") is not None and isinstance(r.get("is_secret"), bool):
                    defs[r["name"]] = r["is_secret"]
            if secrets is not None:
                # Fail closed, in memory only: a value its definition does not classify is a secret's.
                secrets[exec_id] = [(k, v) for k, v in values.items() if defs.get(k, True)]
            if any(k not in defs for k in values):
                # a value we could not classify is never stored
                raise ValueError("a parameter is not classified by its definition")
            out[exec_id] = {k: ("(secret)" if defs[k] else v) for k, v in values.items()}
        except Exception as exc:
            if secrets is not None and isinstance(values, dict) and exec_id not in secrets:
                # Values were read but not the definition: none can be told apart, so every one is a secret's.
                secrets[exec_id] = list(values.items())
            print(f"  parameters of {str(exec_id)[:12]}…: not read: {redact(exc)}", file=sys.stderr)
            out[exec_id] = None
    return out


def add_tests_parameters(bundle, params):
    """Record `tests_parameters` in the bundle; called before the `fetch` ledger block is added, which stays last."""
    bundle["tests_parameters"] = params
    return bundle


def new_bundle_name(out_dir, prefix, now=None):
    """A new run file's name: never an existing one. The stamp is to the second, so two fetches of one run in one
    second get -2, -3 (File › Open and report.py share this rule; """
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    name, k = f"run-{prefix}-bundle.{stamp}.json", 1
    while os.path.exists(os.path.join(out_dir, name)):
        k += 1
        name = f"run-{prefix}-bundle.{stamp}-{k}.json"
    return name


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--plan", help="plan id: Plans page, next to a plan, Copy plan ID")
    g.add_argument("--test", help="test id: Tests page, next to a test, Copy test ID")
    g.add_argument("--run", help="an existing run id, skips execution")
    ap.add_argument("-o", "--output", default="out/run-bundle.json", help="the bundle to write (default: out/run-bundle.json)")
    ap.add_argument("--account-id", default=os.environ.get("APPLITOOLS_ACCOUNT_ID"),
                    help="accountId from the Autonomous URL, needed only for images (default: $APPLITOOLS_ACCOUNT_ID; this script reads no .env, report.py does)")
    ap.add_argument("--images", action="store_true", help="also download any screens")
    ap.add_argument("--interval", type=int, default=10, help="seconds between polls while the run executes (default: 10)")
    ap.add_argument("--timeout", type=int, default=1800,
                    help="seconds to wait for the run to finish before assembling what there is (default: 1800)")
    ap.add_argument("--new-only", action="store_true",
                    help="never write over a file: refuse when -o exists, before fetching and again at write, and "
                         "never write over an image under images/ (File › Open's fetch and report.py; the 09-29 "
                         "incident)")
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.new_only and os.path.exists(args.output):
        sys.exit(f"refused: {args.output} already exists, and --new-only never writes over a file; "
                 "nothing was fetched.")

    global _LOCK
    def request_failed(exc):
        code = getattr(exc, "code", None)
        sys.exit(f"request failed: {f'HTTP {code}: ' if code else ''}{redact(exc)}")

    token = None
    if args.run:
        run_id = args.run
    else:
        try:
            run_id, token = execute("plan" if args.plan else "test", args.plan or args.test)
        except Exception as exc:
            request_failed(exc)

    # / §1.7: one fetch of a run at a time on this computer, after sweeping what a dead one left. For
    # --plan/--test the run only exists once execute has started it, so there is nothing to lock before that.
    out_dir = os.path.dirname(args.output) or "."
    for line in integrity.sweep(out_dir):
        print(line, file=sys.stderr)
    lp = lock_path(out_dir, run_id)
    try:
        _LOCK = integrity.lock(lp, "fetch", run_id)
        api.on_attempt = _beat          # every attempt of a retried request keeps the lock fresh (review I-2)
    except integrity.Locked as exc:
        print(_locked_sentence(run_id, exc.holder or integrity.holder(lp)), file=sys.stderr)
        sys.exit(EXIT_LOCKED)
    try:                                # installed only once the lock is ours, restored in the finally
        previous = signal.signal(signal.SIGTERM, _on_term)
    except ValueError:                  # not the main thread: no handler to install
        previous = None
    try:
        api.reset_retries()
        ledger = Completeness(args.account_id, bool(args.images and args.account_id))
        try:
            run = poll(run_id, token, args.interval, args.timeout, account_id=args.account_id)
        except Exception as exc:
            request_failed(exc)

        bundle = {
            "report": {
                "title": f'{((run.get("result") or {}).get("name") or run_id)} — Execution Report',
                "subtitle": "Generated from the Applitools Autonomous Get Results API for run "
                            f"{run_id}.",
                "footer": "Execution record — generated from Get Results API data",
                "provenance": [
                    "Run metadata is taken verbatim from the Get Results API response for the "
                    "run id shown.",
                    "The steps array carries no status field. Per-step outcomes are Attributed "
                    "(named by the issues list), Derived (unambiguous arithmetic on the run or "
                    "test totals), or Observed (read from the Applitools UI by a named reviewer). "
                    "Anything else reads Not reported.",
                    "The product version under test is not returned by the API at any level "
                    "and must be supplied by the test itself.",
                ],
            },
            "run": run,
        }

        if args.images:
            if not args.account_id:
                print("--images needs --account-id (or APPLITOOLS_ACCOUNT_ID)", file=sys.stderr)
            else:
                matching = []
                shots, statuses, versions, annotations = fetch_images(
                    run, "images", args.account_id, matching=matching, keep=args.new_only, ledger=ledger)
                if shots:
                    bundle["screenshots"] = shots
                if statuses:
                    bundle["step_statuses"] = statuses
                if versions:
                    bundle["browser_versions"] = versions
                # Written whenever step-executions was reached, INCLUDING when it found
                # nothing -- unlike its neighbours above, which are omitted when empty. A
                # missing key here means the bundle predates this projection and the record
                # knows nothing either way; a present key with no rows means the vendor
                # recorded no annotation on `resolutions_examined` compared screens. The
                # record must be able to tell those two apart, so the key cannot be the
                # thing that carries "none found".
                bundle[ANNOTATIONS_KEY] = annotations
                # PASSED-PAGES-FETCHED: the comparisons Applitools passed, under their own key
                # and never in screenshots[], whose every non-diff capture the records count as a
                # screen. Written whenever step-executions was reached, like the annotations: an
                # empty list is "none passed", an absent key "fetched before these were kept".
                bundle["matching_captures"] = matching
                if shots or statuses:
                    bundle["report"]["provenance"].append(
                        "Screens, per-step outcomes and browser versions in this bundle came "
                        "from GET /api/step-executions, which Applitools does not document. It "
                        "was found by capturing the call the Test Analyzer view makes, and it "
                        "authenticates with an API key alone. It is reconnaissance, not a "
                        "supported contract, and may change without notice: a production "
                        "record must not depend on it silently. Every screen embedded from it "
                        "was re-hashed against the content-addressed name Applitools stored it "
                        "under before being included.")
                    bundle["report"]["provenance"].append(
                        "Each step number in this record links to that step in the Applitools "
                        "Test Analyzer. That link is not a documented route: it is the URL the "
                        "Applitools UI itself displays when a step is selected, and its "
                        "selectedStepId was confirmed to be the id of the step's own record in "
                        "the step-executions endpoint above. A step for which no such id was "
                        "returned is not linked, rather than linked to something approximate.")
                    bundle["report"]["provenance"].append(
                        "Annotations in this bundle are the captioned regions a person drew "
                        "and wrote on in the Applitools console, read from the same "
                        "undocumented step-executions response and recorded with the group "
                        "name Applitools filed them under. Uncaptioned regions in those same "
                        "arrays are match settings -- ignore, layout and floating "
                        "configuration -- and are not carried, because nobody said anything "
                        "about them. Annotations the author later withdrew are kept in a "
                        "separate list and are never counted among the live ones. The count "
                        "of screens examined is recorded beside them, so a run nobody "
                        "annotated is distinguishable from a run where nothing was compared.")
                    bundle["report"]["provenance"].append(
                        "Screens reported by that endpoint are the before/after views captured "
                        "around each step at the automation browser's own viewport. They are "
                        "context, not evidence of a verification: no baseline comparison was "
                        "performed on them. A checkpoint's validated screens are rendered once "
                        "per environment and are not returned by it.")

        stamp_fetched_at(bundle)
        param_secrets = {}
        params = tests_parameters((run or {}).get("result"), args.account_id, secrets=param_secrets)
        # A secret parameter's value is never written: the step rows are scrubbed of it here, before the bundle is.
        if bundle.get("step_statuses"):
            scrub_parameter_secrets(bundle["step_statuses"], param_secrets)
        if params is not None:
            add_tests_parameters(bundle, params)
        # last, so every existing key keeps its order. A run not yet finished is partial.
        run_finished = str(((run or {}).get("result") or {}).get("status", "")).lower() in TERMINAL
        bundle["fetch"] = ledger.block(run_finished)
        text = json.dumps(bundle, indent=2)
        if args.new_only:
            try:
                integrity.write_atomic(args.output, text, exclusive=True)
            except FileExistsError:
                sys.exit(f"refused: {args.output} appeared while the run was being fetched; it was left as it is "
                         "and nothing was written.")
        else:
            integrity.write_atomic(args.output, text)
        print(f"wrote {args.output}")
        index_path = os.path.join(os.path.dirname(args.output) or ".", "runs.json")
        record_run(index_path, run_id, (run.get("result") or {}).get("name"), args.account_id)
        print(f"indexed in {index_path}")
        print(f"next: python3 src/execution_report.py {args.output} -o out/report.pdf")
        if bundle["fetch"]["verdict"] == "partial":
            sys.exit(EXIT_PARTIAL)      # the file is written; inside the try, so the lock is released
    finally:
        _LOCK.release()
        _LOCK = None
        api.on_attempt = None
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)     # in-process callers (the tests) get their handler back

if __name__ == "__main__":
    main()
