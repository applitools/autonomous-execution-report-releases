"""PageSpeed Insights lane: Google's own Performance and Accessibility scores, mobile and desktop, for
each compared page on both hosts -- the columns the weekly review sheet keeps.

PSI runs Lighthouse in Google's data centre, so its scores will not equal a run on this machine. They are kept in their
own file, out/a11y/<run8>/psi.json, never in a11y-perf.json, and every reading carries the label "PageSpeed Insights":
a PSI number is never printed as ours, and ours is never printed as PSI's.

Unauthenticated by default; PSI_API_KEY (environment) is used when set. The key goes into the request only: it is
never printed, never written, and is scrubbed from any error words PSI sends back.
"""

import argparse
import concurrent.futures
import datetime
import fcntl
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode

import a11y_lane

API = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"
ANALYSIS = "https://pagespeed.web.dev/analysis"
LABEL = "PageSpeed Insights"
FORMS = ("mobile", "desktop")
SIDES = ("prod", "mig")
CATEGORIES = ("performance", "accessibility")
FILE = "psi.json"
WORKERS = 2
TIMEOUT = 120   # PSI takes ~20-40 s per call; a minute and more is not unusual for a heavy page
MEASURED, NOT_MEASURED = "measured", "not measured"
QUOTA_429 = "PageSpeed Insights refused: daily quota used up (HTTP 429)"
QUOTA_NONE_NO_KEY = "PageSpeed Insights refused: no daily quota without an API key (HTTP {status})"
QUOTA_NONE_KEY = "PageSpeed Insights refused: this API key has no daily quota (HTTP {status})"
RATE_LIMIT = "PageSpeed Insights refused: rate limit (HTTP {status})"     # A per-minute quota, not the day's
NOT_A_REPORT = "PageSpeed Insights answered with something that is not a report"


def api_url(url, strategy, key=None):
    """The PSI v5 request for one page in one form factor, both categories."""
    if strategy not in FORMS:
        raise ValueError(f"strategy must be one of {FORMS}, not {strategy!r}")
    q = [("url", url), ("strategy", strategy), *(("category", c) for c in CATEGORIES)]
    if key:
        q.append(("key", key))
    return API + "?" + urlencode(q)


def analysis_url(url, form):
    """The human link: PageSpeed Insights' own page for this URL and form factor. the review sheet links a stored report
    (pagespeed.web.dev/analysis/<slug>/<report id>?form_factor=...); the API returns no report id, so this link starts
    a fresh analysis of the same URL and form factor rather than pointing at the run whose numbers we hold."""
    return f"{ANALYSIS}?url={quote(url, safe='')}&form_factor={form}"


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _score(x):
    """0..1 -> 0..100 rounded half up, as PSI's page shows it (JavaScript Math.round); None stays None, never 0."""
    if not isinstance(x, (int, float)) or isinstance(x, bool) or not 0 <= x <= 1:   # NaN fails the range too
        return None
    return int(x * 100 + 0.5)


def _http_fetch(url, timeout):
    """GET url -> (HTTP status, parsed JSON body or None). A timeout or a dropped connection raises TimeoutError."""
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
        try:
            return status, json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return status, raw   # not JSON: _read says it is not a report
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
        except (ValueError, OSError):
            body = None
        return e.code, body
    except (urllib.error.URLError, OSError) as e:   # socket.timeout is an OSError
        raise TimeoutError(str(getattr(e, "reason", e))) from e


def _message(body):
    err = (body or {}).get("error") if isinstance(body, dict) else None
    return str((err or {}).get("message") or "").strip() if isinstance(err, dict) else ""


def _is_quota(status, body):
    if status == 429:
        return True
    if status == 403:
        m = _message(body).lower()
        reasons = " ".join(str(e.get("reason", "")) for e in ((body or {}).get("error") or {}).get("errors") or []
                           if isinstance(e, dict)).lower()
        return "quota" in m or "ratelimit" in reasons or "dailylimit" in reasons or "quota" in reasons
    return False


def _zero_quota(body):
    """True when Google's ErrorInfo says the quota limit itself is 0 (unauthenticated callers get none), as opposed
    to a quota that was there and is used up."""
    err = (body or {}).get("error") if isinstance(body, dict) else None
    details = (err or {}).get("details") if isinstance(err, dict) else None
    for d in details or []:
        meta = d.get("metadata") if isinstance(d, dict) else None
        if isinstance(meta, dict) and str(meta.get("quota_limit_value", "")).strip() == "0":
            return True
    return False


def _per_minute(body):
    """True when Google's ErrorInfo names a per-minute quota (a rate limit), not the day's."""
    err = (body or {}).get("error") if isinstance(body, dict) else None
    details = (err or {}).get("details") if isinstance(err, dict) else None
    for d in details if isinstance(details, list) else []:
        meta = d.get("metadata") if isinstance(d, dict) else None
        if isinstance(meta, dict) and "perminute" in str(meta.get("quota_limit", "")).lower():
            return True
    return "per minute" in _message(body).lower()


def _quota_reason(status, body, key):
    if _zero_quota(body):
        return (QUOTA_NONE_KEY if key else QUOTA_NONE_NO_KEY).format(status=status)
    if _per_minute(body):
        return RATE_LIMIT.format(status=status)
    return QUOTA_429 if status == 429 else f"PageSpeed Insights refused: quota used up (HTTP {status})"


def _scrub(text, key):
    text = text if len(text) <= 300 else text[:297] + "..."
    return text.replace(key, "<key>") if key else text


def _entry(url, form, **kw):
    e = {"form": form, "url": url, "analysis_url": analysis_url(url, form), "fetched_at": _now(),
         "status": NOT_MEASURED, "reason": None, "performance": None, "accessibility": None,
         "lighthouse_version": None, "final_url": None, "fetch_seconds": None}
    e.update(kw)
    return e


def _fetch(url, form, fetch, key):
    """(entry, quota_refused). One retry for a 5xx or a timeout; none for a 4xx; a quota refusal stops at once."""
    fetch = fetch or _http_fetch
    req = api_url(url, form, key)
    for attempt in (1, 2):
        t0 = time.monotonic()
        try:
            status, body = fetch(req, TIMEOUT)
        except TimeoutError:
            secs = round(time.monotonic() - t0, 1)
            if attempt == 1:
                continue
            return _entry(url, form, fetch_seconds=secs,
                          reason=f"PageSpeed Insights did not answer in time (gave up after {TIMEOUT} s, twice)"), False
        secs = round(time.monotonic() - t0, 1)
        if _is_quota(status, body):
            reason = _quota_reason(status, body, key)
            return _entry(url, form, fetch_seconds=secs, reason=reason), True
        if status >= 500 and attempt == 1:
            continue
        if status != 200:
            m = _scrub(_message(body), key)
            what = "failed" if status >= 500 else "refused the request"
            return _entry(url, form, fetch_seconds=secs,
                          reason=f"PageSpeed Insights {what} (HTTP {status})" + (f": {m}" if m else "")), False
        return _read(url, form, body, secs, key), False


def _read(url, form, body, secs, key):
    if body is not None and not isinstance(body, dict):
        return _entry(url, form, fetch_seconds=secs, reason=NOT_A_REPORT)
    lr = (body or {}).get("lighthouseResult") or {}
    if not isinstance(lr, dict):
        return _entry(url, form, fetch_seconds=secs, reason=NOT_A_REPORT)
    cats = lr.get("categories") if isinstance(lr.get("categories"), dict) else {}
    scores = {c: _score(cats[c].get("score")) if isinstance(cats.get(c), dict) else None for c in CATEGORIES}
    common = dict(fetch_seconds=secs, lighthouse_version=lr.get("lighthouseVersion"),
                  final_url=lr.get("finalDisplayedUrl") or lr.get("finalUrl"), **scores)
    rt = lr.get("runtimeError") if isinstance(lr.get("runtimeError"), dict) else {}
    if rt and rt.get("code") not in (None, "NO_ERROR"):
        m = _scrub(str(rt.get("message") or rt.get("code")), key)
        return _entry(url, form, reason=f"Lighthouse at PageSpeed Insights could not measure the page: {m}", **common)
    if not lr:
        return _entry(url, form, reason="PageSpeed Insights answered without a Lighthouse report", **common)
    missing = [c for c in CATEGORIES if scores[c] is None]
    if missing:
        return _entry(url, form, reason="PageSpeed Insights' report has no " + " or ".join(missing) + " score",
                      **common)
    return _entry(url, form, status=MEASURED, **common)


def fetch_one(url, form, fetch=None, key=None):
    """One page, one form factor, at PageSpeed Insights -> its entry (see the module doc). Never raises for PSI's
    answers: anything but two scores is "not measured" with the reason in plain words."""
    return _fetch(url, form, fetch, key)[0]


# --- the run ------------------------------------------------------------------------------------------------------

_pages = a11y_lane.pages        # the same page set and side URLs the accessibility lane measures
_WRITE_LOCK = threading.Lock()


def _load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write(out_dir, doc):
    """psi.json, replaced whole and atomically (a reader never sees half a file)."""
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=FILE + ".", suffix=".tmp", dir=out_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=1)
        os.replace(tmp, os.path.join(out_dir, FILE))
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _head(run_id, hosts):
    return {"lane": "psi", "source": LABEL, "api": "pagespeedonline v5", "run": run_id,
            "hosts": {"prod": hosts[0], "mig": hosts[1]}, "fetched_at": _now(), "pages": {}}


def _update_page(out_dir, run_id, hosts, path, urls, psi):
    """Re-read psi.json, put one page's readings in, write it back atomically; every other page stays as it was."""
    os.makedirs(out_dir, exist_ok=True)
    with _WRITE_LOCK, open(os.path.join(out_dir, FILE + ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        doc = _load(os.path.join(out_dir, FILE))
        if not doc or doc.get("run") != run_id:
            doc = _head(run_id, hosts)
        doc.update({k: v for k, v in _head(run_id, hosts).items() if k != "pages"})
        kept = doc.setdefault("pages", {})
        for k in a11y_lane.legacy_keys(kept, path):   # This write replaces the page whole; its old-form key goes
            del kept[k]
        kept[path] = {"urls": urls, "psi": psi}
        _write(out_dir, doc)
        return doc


def run(bundle_path, prod, mig, forms=FORMS, out_dir=None, fetch=None, workers=WORKERS, again=False, pages=None):
    """PSI for every compared page of the bundle, each form, both sides -> the psi.json document (also written, page by
    page). Entries already measured are kept unless `again`. A quota refusal stops the whole run: nothing more is
    asked of PSI, and every entry not yet measured records the refusal."""
    bundle = _load(bundle_path)
    full_id = ((bundle.get("run") or {}).get("result") or {}).get("id") or "unknown"
    run_id = full_id[:8]
    prod, mig = prod.lower(), mig.lower()
    pg = _pages(bundle, prod, mig)
    pg = {p: pg[p] for p in sorted(pg)[:pages]}
    out_dir = out_dir or os.path.join("out", "a11y", run_id)
    key = os.environ.get("PSI_API_KEY") or None
    old = _load(os.path.join(out_dir, FILE))
    old_pages = a11y_lane.stored_pages(old.get("pages")) if old.get("run") == run_id else {}
    stop = threading.Event()
    refusal = {}

    def one(path):
        urls = pg[path]
        prev = (old_pages.get(path) or {}).get("psi") or {}
        psi = {}
        for form in forms:
            psi[form] = {}
            for side in SIDES:
                kept = (prev.get(form) or {}).get(side)
                if not again and kept and kept.get("status") == MEASURED and kept.get("url") == urls[side]:
                    psi[form][side] = kept
                    continue
                if stop.is_set():
                    psi[form][side] = _entry(urls[side], form, reason=refusal["reason"])
                    continue
                e, quota = _fetch(urls[side], form, fetch, key)
                if quota:
                    refusal.setdefault("reason", e["reason"])
                    stop.set()
                psi[form][side] = e
        return _update_page(out_dir, run_id, (prod, mig), path, urls, psi)

    doc = None
    if workers <= 1:
        for path in pg:
            doc = one(path)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            for d in ex.map(one, list(pg)):
                doc = d
    return _load(os.path.join(out_dir, FILE)) if doc is not None else _head(run_id, (prod, mig))


def reading(psi_doc, path):
    """One page's PSI readings for the page builder: {"label", form: {side: {performance, accessibility, analysis_url,
    status, reason, label}}}, or None when psi.json has no such page. Always labelled "PageSpeed Insights"."""
    # a URL, or a URL's path (".html", a trailing "/"), is normalised once; a page path is already the key --
    # page_path is never re-run on one (/foo/index, a directory named index, is its own page)
    url = "://" in path or path.endswith(".html") or (path.endswith("/") and path != "/")
    page = a11y_lane.stored_page((psi_doc or {}).get("pages"), a11y_lane.page_path(path) if url else path)
    if not page:
        return None
    out = {"label": LABEL}
    for form, sides in (page.get("psi") or {}).items():
        out[form] = {side: {"performance": e.get("performance"), "accessibility": e.get("accessibility"),
                            "analysis_url": e.get("analysis_url"), "status": e.get("status"),
                            "reason": e.get("reason"), "label": LABEL}
                     for side, e in sides.items()}
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="PageSpeed Insights scores (Performance, Accessibility) of each page, "
                                             "production vs migrated -- Google's numbers, kept apart from ours")
    ap.add_argument("bundle")
    ap.add_argument("--prod", required=True, help="the production host")
    ap.add_argument("--mig", required=True, help="the migrated host")
    ap.add_argument("--forms", default="mobile,desktop", help="comma list of mobile, desktop")
    ap.add_argument("--pages", type=int, help="only the first N pages (by path)")
    ap.add_argument("--workers", type=int, default=WORKERS)
    ap.add_argument("--again", action="store_true", help="re-fetch entries already measured")
    ap.add_argument("--out", help="default out/a11y/<run>")
    a = ap.parse_args(argv)
    forms = tuple(f.strip() for f in a.forms.split(",") if f.strip())
    bad = [f for f in forms if f not in FORMS]
    if bad or not forms:
        ap.error(f"--forms takes mobile and/or desktop, not {','.join(bad) or a.forms!r}")
    doc = run(a.bundle, a.prod, a.mig, forms=forms, out_dir=a.out, fetch=_http_fetch, workers=a.workers,
              again=a.again, pages=a.pages)
    if not doc.get("pages"):
        print(f"no page of {a.bundle} is compared between {a.prod} and {a.mig}", file=sys.stderr)
        return 2
    n = {f: {s: 0 for s in SIDES} for f in forms}
    joined = a11y_lane.stored_pages(doc["pages"])   # one row per page, an old-form key joined
    for path in sorted(joined):
        for form in forms:
            row = (joined[path].get("psi") or {}).get(form) or {}
            cells = []
            for side in SIDES:
                e = row.get(side) or {}
                if e.get("status") == MEASURED:
                    n[form][side] += 1
                    cells.append(f"{side} perf {e['performance']} / a11y {e['accessibility']}")
                else:
                    cells.append(f"{side} not measured ({e.get('reason')})")
            print(f"{LABEL} {form} {path}: " + "; ".join(cells))
    total = len(joined)
    for form in forms:
        print(f"{LABEL} {form}: measured prod {n[form]['prod']}/{total}, mig {n[form]['mig']}/{total}")
    print(f"wrote {os.path.join(a.out or os.path.join('out', 'a11y', doc['run']), FILE)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
