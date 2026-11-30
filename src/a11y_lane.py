"""The accessibility + performance lane's engine (spec the design notes).
Applitools measures neither; this lane is ours, like the Links lane.

Lighthouse 12.8.2, pinned, runs each page on each side -- production and migrated, read from each URL's host, never
from Applitools' arms. Every report is kept unmodified with its SHA-256; this module reads those reports into the
claims the review page renders (PYTHON-OWNS-CLAIMS):

- accessibility (A11Y-LIFTS-PERF-BESIDE): at desktop, at the run's own captured viewport
  (A11Y-DESKTOP-DEFAULT, 10-07); an audit that fails on migrated and passes or does not apply on
  production is new on migrated, and lifts the page;
- speed: the median of 3 serial runs per side, shown beside, never a pass or fail (lab scores move by 5-10).

A run that errored, timed out, exited non-zero or gave no score is "not measured", never passed and never failed.
"""

import argparse
import concurrent.futures
import datetime
import fcntl
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import statistics
from urllib.parse import urlparse, urlsplit

import link_lane

VERSION = "12.8.2"


def _sha256(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def _audit_state(a):
    """One audit as pass / fail / na / manual / informative / error: Lighthouse's null score is never read as a pass."""
    mode = a.get("scoreDisplayMode")
    if mode in ("binary", "numeric", "metricSavings"):
        s = a.get("score")
        if s is None:
            return "error"
        return "pass" if s >= 1 else "fail"
    return {"notApplicable": "na", "manual": "manual", "informative": "informative"}.get(mode, "error")


def _items(a):
    return len(((a.get("details") or {}).get("items")) or [])


def reading(path, exit_code, category):
    """One Lighthouse run as a RUN record: measured only when Lighthouse exited 0, wrote a readable report
    with no runtimeError, and gave the category a numeric score."""
    out = {"measured": False, "reason": None, "score": None, "failing": {}, "audits": {},
           "raw": path, "sha256": _sha256(path), "requested": None, "final": None, "form": None, "viewport": None,
           "fetched": None,
           "lighthouse": None, "user_agent": None, "benchmark": None, "machine": socket.gethostname()}
    if out["sha256"] is None:
        out["reason"] = "Lighthouse wrote no report"
        return out
    try:
        with open(path, encoding="utf-8") as f:
            lhr = json.load(f)
    except (OSError, ValueError):
        out["reason"] = "Lighthouse's report could not be read"
        return out
    env = lhr.get("environment") or {}
    settings = lhr.get("configSettings") or {}
    out.update(requested=lhr.get("requestedUrl"), final=lhr.get("finalDisplayedUrl"),
               form=settings.get("formFactor"), viewport=_screen(settings.get("screenEmulation")),
               fetched=lhr.get("fetchTime"),
               lighthouse=lhr.get("lighthouseVersion"), user_agent=env.get("hostUserAgent"),
               benchmark=env.get("benchmarkIndex"))
    err = lhr.get("runtimeError")
    cat = (lhr.get("categories") or {}).get(category) or {}
    score = cat.get("score")
    if err:
        out["reason"] = f"Lighthouse could not measure the page: {err.get('code')}: {err.get('message')}"
        return out
    if exit_code != 0:
        out["reason"] = f"Lighthouse exited {exit_code}"
        return out
    if not isinstance(score, (int, float)) or isinstance(score, bool):
        out["reason"] = f"Lighthouse gave no {category} score"
        return out
    audits = lhr.get("audits") or {}
    for ref in cat.get("auditRefs") or []:
        a = audits.get(ref.get("id")) or {}
        state = _audit_state(a)
        out["audits"][ref["id"]] = state
        if state == "fail":
            out["failing"][ref["id"]] = {"title": a.get("title"), "items": _items(a)}
    out.update(measured=True, score=round(score * 100), metrics=_metrics(audits))
    return out


def _screen(se):
    """The screen Lighthouse says it emulated (configSettings.screenEmulation), never assumed: {width, height,
    device_scale_factor, mobile}; None when the report names none, or emulation was disabled."""
    if not isinstance(se, dict) or se.get("disabled"):
        return None
    w, h = se.get("width"), se.get("height")
    if not all(isinstance(x, int) and not isinstance(x, bool) and x > 0 for x in (w, h)):
        return None
    return {"width": w, "height": h, "device_scale_factor": se.get("deviceScaleFactor"), "mobile": se.get("mobile")}


METRICS = ("first-contentful-paint", "largest-contentful-paint", "total-blocking-time", "cumulative-layout-shift",
           "speed-index")


def _metrics(audits):
    """The five speed metrics' raw values (ms; CLS unitless) where the report holds them."""
    return {m: audits[m]["numericValue"] for m in METRICS
            if isinstance((audits.get(m) or {}).get("numericValue"), (int, float))}


def _audit(aid, prod, mig):
    p, m = prod["failing"].get(aid), mig["failing"].get(aid)
    return {"id": aid, "title": (m or p)["title"], "prod_items": p and p["items"], "mig_items": m and m["items"]}


def compare_a11y(prod, mig):
    """Production vs migrated, audit by audit. Only a failure on migrated whose production audit passed or
    did not apply is new, and only a production failure whose migrated audit passed or did not apply is fixed; an
    audit that errored or is missing on the other side leaves it unsettled. Either side not
    measured compares nothing."""
    out = {"compared": False, "reason": None, "new": [], "both": [], "fixed": [], "unsettled": []}
    for side, r in (("production", prod), ("migrated", mig)):
        if not r["measured"]:
            out["reason"] = f"{side} not measured: {r.get('reason') or 'not checked'}"
            return out
    out["compared"] = True
    for aid in sorted(mig["failing"]):
        before = prod["audits"].get(aid)
        kind = "both" if before == "fail" else "new" if before in ("pass", "na") else "unsettled"
        a = _audit(aid, prod, mig)
        if kind == "both":
            # MORE-ON-MIGRATED: a sub-state of "fails on both"; it lifts the page (A11Y-INHERITED-NOT-DIFFERENCE,
            # controller default 10-08; an equal-or-fewer one is an issue that never lifts: demo_page.a11y_case)
            a["more_on_migrated"] = a["mig_items"] > a["prod_items"]
        out[kind].append(a)
    for aid in sorted(prod["failing"]):
        if aid not in mig["failing"]:
            out["fixed" if mig["audits"].get(aid) in ("pass", "na") else "unsettled"].append(_audit(aid, prod, mig))
    return out


REPEATS = 3


def speed(runs):
    """A side's speed: the median of 3 measured runs of the score and each metric, every run kept. Fewer than
    3 measured runs give no median -- a single lab run moves by 5-10 and is never reported as the side's speed."""
    ok = [r for r in runs if r["measured"]]
    out = {"measured": False, "reason": None, "runs": list(runs), "median": None}
    if not runs:
        out["reason"] = "not run"
    elif len(ok) < REPEATS:
        out["reason"] = f"{len(ok)} of {len(runs)} runs completed"
    else:
        out["measured"] = True
        keys = ["score", *METRICS]
        vals = {k: [r["score"] if k == "score" else r.get("metrics", {}).get(k) for r in ok] for k in keys}
        out["median"] = {k: statistics.median(v) for k, v in vals.items() if None not in v}
    return out


_side_speed = speed   # run_lane's `speed` argument shadows the function


def speed_delta(prod, mig):
    """Migrated minus production, per median value both sides hold; None unless both were measured. No better/worse
    word: lab scores move by 5-10 between runs on one machine."""
    if not (prod["measured"] and mig["measured"]):
        return None
    return {k: mig["median"][k] - prod["median"][k] for k in prod["median"] if k in mig["median"]}


def page_path(url):
    """THE page path (task INDEX-READINGS: one normaliser): the review page lists its pages by it (demo_page.page_path
    is this function) and every readings store is written and joined through it. ".html" and a trailing slash dropped;
    a directory's index.html is that directory's page."""
    p = urlparse(url or "").path or "/"
    if p.endswith(".html"):
        p = p[:-5]
    if p == "/index" or p.endswith("/index"):
        p = p[:-6]
    return p.rstrip("/") or "/"


def _fetched(entry):
    """The latest "fetched" time anywhere in a stored page entry (each measured side and run records one) -- or
    "fetched_at", the name psi.json's entries record it under (psi_lane._entry, NB-B); None."""
    out, todo = None, [entry]
    while todo:
        x = todo.pop()
        if isinstance(x, dict):
            for t in (x.get("fetched"), x.get("fetched_at")):
                if not isinstance(t, str):
                    continue
                try:
                    t = datetime.datetime.fromisoformat(t.replace("Z", "+00:00"))
                    t = t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)
                    out = t if out is None or t > out else out
                except ValueError:
                    pass
            todo += list(x.values())
        elif isinstance(x, list):
            todo += x
    return out


def _legacy(key):
    return isinstance(key, str) and (key == "/index" or key.endswith("/index"))


def store_key(key, entry):
    """The page a stored key names. A key is the page path the writer computed, so it maps to
    itself -- page_path is never run on a key a second time (it is not idempotent: a directory named index, a path
    starting "//"). Only a legacy key (".../index", written before 88a6fd4e) is re-keyed, and then only from the URL
    the entry records itself (urls.prod, which the writer keyed it by, else urls.mig), and only when that URL names the
    key's own directory. With no URL, or one naming another page, the key stays as it is: a page is never guessed."""
    if not _legacy(key):
        return key
    urls = entry.get("urls") if isinstance(entry, dict) else None
    urls = urls if isinstance(urls, dict) else {}
    url = next((u for u in (urls.get("prod"), urls.get("mig")) if isinstance(u, str) and u), None)
    if url is None:
        return key
    target = page_path(url)
    return target if target == (key[:-6] or "/") else key


def stored_pages(pages):
    """A readings store's {key: entry} with every legacy key joined to its page (store_key), so an entry written under
    an older form of a page's path joins that page. Two keys naming one page are read as ONE entry, through the same
    fold the writer stores: a reader and a writer never disagree, and nothing is counted twice. A page
    held under one key reads its entry as stored."""
    if not isinstance(pages, dict):
        return {}
    out, legacy = {}, {}
    for k, v in pages.items():
        if not isinstance(k, str):
            continue
        p = store_key(k, v)
        if p == k:
            out[p] = v
        else:
            legacy[p] = v
    for p, v in legacy.items():
        out[p] = _fold(v, out[p]) if isinstance(v, dict) and isinstance(out.get(p), dict) else out.get(p, v)
    return out


def stored_page(pages, path):
    """One page's entry, as stored_pages would give it, reading only the keys that can name it (path and path +
    "/index"): one page's lookup never walks the whole store."""
    if not isinstance(pages, dict):
        return None
    keys = (path, ("" if path == "/" else path) + "/index")
    return stored_pages({k: pages[k] for k in keys if k in pages}).get(path)


def legacy_keys(pages, path):
    """The legacy keys of a store (stored_pages' own rule) that name page `path` -- what a write under `path` folds in."""
    k = ("" if path == "/" else path) + "/index"
    return [k] if k != path and k in (pages or {}) and store_key(k, pages[k]) == path else []


def _a11y_settled(side, base=False):
    """How settled one accessibility side reads: 0 not measured, 1 measured with a failing check, 2 measured clean.
    The BASE side reads 0 not measured, 1 measured, whatever it fails: a failing base check is what turns
    "new on migrated" into "fails on both", so ranking it less settled would pick the more reassuring reading."""
    if not isinstance(side, dict) or side.get("measured") is not True:
        return 0
    return 1 if base or side.get("failing") else 2


def _speed_settled(form):
    """How settled one speed form reads: 1 when both sides were measured, else 0."""
    return int(isinstance(form, dict) and all(isinstance(form.get(s), dict) and form[s].get("measured") is True
                                              for s in ("prod", "mig")))


def _pick(old, new, settled=lambda x: 0):
    """One slot's reading of two: both timed -- the later "fetched" (a tie: `new`); either untimed -- the times
    cannot be ordered, so the LESS settled reading (`settled`) wins, a tie `new`. Never "today's key wins", never
    "timed wins": the record never reads as more settled than the store."""
    to, tn = _fetched(old), _fetched(new)
    if to is not None and tn is not None:
        return old if to > tn else new
    return old if settled(old) < settled(new) else new


def _absent(side):
    return {"measured": False, "reason": "Base URL not checked" if side == "prod" else "Checkpoint not checked",
            "score": None, "audits": {}, "failing": {}}


def _fold_a11y(old, new):
    """An accessibility slot side by side: each side by _pick. When the two sides come from different entries
    the comparison is made again (compare_a11y); a side at another form factor never supplies the other side of a
    comparison: the later side is kept and the other reads not checked. `asked` follows the
    checkpoint side's entry, else the production side's."""
    if not (isinstance(old, dict) and isinstance(new, dict)):
        return _pick(old, new)
    src = {s: old if s in old and (s not in new or _pick(old[s], new[s],
                                                        lambda x, b=(s == "prod"): _a11y_settled(x, b)) is old[s])
           else new for s in ("prod", "mig")}
    if src["prod"] is src["mig"]:
        return src["prod"]
    out = {s: src[s].get(s) for s in ("prod", "mig")}
    asked = src["mig"].get("asked") or src["prod"].get("asked")
    if asked is not None:
        out["asked"] = asked
    if not all(isinstance(out[s], dict) for s in ("prod", "mig")):
        return out
    forms = {s: out[s].get("form") for s in ("prod", "mig")}
    if forms["prod"] and forms["mig"] and forms["prod"] != forms["mig"]:
        keep = "prod" if _pick(out["mig"], out["prod"]) is out["prod"] else "mig"
        other = "mig" if keep == "prod" else "prod"
        out[other] = _absent(other)
    out.update(compare_a11y(out["prod"], out["mig"]))
    return out


def _fold(old, new):
    """Two entries of one page -- an old-form key's and today's -- as ONE; the reader (stored_pages) and the
    writer (_update_page) both go through it. A slot only one entry has is kept; a slot both have is decided per
    accessibility side (a11y, a11y_mobile) and per speed form by _pick; urls are today's."""
    out = {**old, **new}
    for k in set(old) & set(new):
        if k == "urls":
            continue
        o, n = old[k], new[k]
        if k in ("a11y", MOBILE_SLOT):
            out[k] = _fold_a11y(o, n)
        elif k == "speed" and isinstance(o, dict) and isinstance(n, dict) \
                and all(f in ("desktop", "mobile") for f in [*o, *n]):
            out[k] = {f: (_pick(o[f], n[f], _speed_settled) if f in o and f in n else n.get(f, o.get(f)))
                      for f in {**o, **n}}
        else:
            out[k] = _pick(o, n)
    return out


def pages(bundle, prod, mig):
    """{page path: {"prod": url, "mig": url}} for every diff or matching capture whose two URLs sit on the run's two
    hosts, each side read from its URL's host (link_lane.side_urls), never from Applitools' arm; first URL pair wins."""
    out = {}
    for s in [*(bundle.get("screenshots") or []), *(bundle.get("matching_captures") or [])]:
        if s.get("capture") not in ("diff", "matching"):
            continue
        u = link_lane.side_urls(s, (prod, mig))
        if u["prod"] and u["mig"]:
            out.setdefault(page_path(u["prod"]), u)
    return out


def viewport(bundle):
    """The run's captured desktop viewport, {width, height}, from the bundle's run.result.environments (each
    {"device": "Desktop", "viewport": "1440x900", ...}): the one size every Desktop environment shares. None -- and the
    plain desktop preset -- when the bundle names no desktop environment, or its desktop environments differ in size
    (one size cannot stand for two), or the size is not WxH. Never guessed."""
    envs = (((bundle or {}).get("run") or {}).get("result") or {}).get("environments")
    sizes = set()
    for env in envs if isinstance(envs, list) else []:
        if not isinstance(env, dict) or str(env.get("device") or "").lower() != "desktop":
            continue
        w, x, h = str(env.get("viewport") or "").partition("x")
        if not (x and w.isdigit() and h.isdigit() and int(w) > 0 and int(h) > 0):
            return None
        sizes.add((int(w), int(h)))
    if len(sizes) != 1:
        return None
    (w, h), = sizes
    return {"width": w, "height": h}


# --- the runner ---------------------------------------------------------------------------------------------------

TIMEOUT = 120
FORM = "mobile"   # Lighthouse's default form factor; recorded from each report, never assumed
A11Y_FORM = "desktop"   # A11Y-DESKTOP-DEFAULT (10-07): mobile accessibility is later work, never the default
PLAYWRIGHT_CACHE = os.path.expanduser("~/Library/Caches/ms-playwright")
_MAC_BIN = os.path.join("chrome-mac-arm64", "Google Chrome for Testing.app", "Contents", "MacOS",
                        "Google Chrome for Testing")


def chrome_path(env=None, cache=PLAYWRIGHT_CACHE):
    """$CHROME_PATH when set, else the newest Playwright Chromium on this machine, else None."""
    env = os.environ if env is None else env
    if env.get("CHROME_PATH"):
        return env["CHROME_PATH"]
    try:
        dirs = [d for d in os.listdir(cache) if d.startswith("chromium-") and d[9:].isdigit()]
    except OSError:
        return None
    for d in sorted(dirs, key=lambda d: int(d[9:]), reverse=True):
        p = os.path.join(cache, d, _MAC_BIN)
        if os.path.exists(p):
            return p
    return None


def _flag(f):
    """One extra Chromium flag as Lighthouse's --chrome-flags reads it (yargs-parser: split on whitespace, quotes
    group): a value with whitespace or a comma is double-quoted. A flag holding a quote, or not starting "--", is
    refused -- quoted wrong it would be silently split or dropped, and a security flag must not silently not apply."""
    if not f.startswith("--") or '"' in f or "'" in f:
        raise ValueError(f"cannot pass Chromium flag {f!r}")
    name, eq, value = f.partition("=")
    if eq and any(c.isspace() or c == "," for c in value):
        return f'{name}="{value}"'
    return f


def command(url, category, out_path, form=FORM, chrome_flags=(), html=False, viewport=None):
    """The pinned Lighthouse CLI for one category of one page, JSON to out_path; desktop is Lighthouse's desktop
    preset, mobile its default. A desktop `viewport` ({width, height}) sets the preset's screen to that size at device
    scale 1 (flag names from Lighthouse 12.8.2's --help; the report's configSettings.screenEmulation read back
    1440x900 on a local probe, 10-07); none keeps the preset's own 1350x940. A viewport with mobile is refused: mobile
    sizes are later work. `chrome_flags` are appended to --chrome-flags after --headless=new. With `html`,
    Lighthouse's own HTML report too -- and then it writes <stem>.report.json + <stem>.report.html, not out_path
    (measured 10-07), which `run_one` moves into place."""
    if viewport is not None and form != "desktop":
        raise ValueError(f"a viewport is only set on desktop, not {form!r}")
    screen = ([] if viewport is None else
              ["--screenEmulation.mobile=false", f"--screenEmulation.width={int(viewport['width'])}",
               f"--screenEmulation.height={int(viewport['height'])}", "--screenEmulation.deviceScaleFactor=1"])
    flags = " ".join(["--headless=new", *(_flag(f) for f in chrome_flags)])
    return ["npx", "-y", f"lighthouse@{VERSION}", url, f"--only-categories={category}", "--output=json",
            *(["--output=html"] if html else []), f"--output-path={out_path}", f"--chrome-flags={flags}", "--quiet",
            *(["--preset=desktop"] if form == "desktop" else []), *screen]


def raw_name(side, path, category, stamp, rep=None, form=FORM):
    slug = path.strip("/").replace("/", "_") or "root"
    return f"{side}-{slug}-{category}-{form}-{stamp}{f'-r{rep}' if rep else ''}.json"


def _stamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


POLL = 0.5
CANCELLED = "cancelled"


def _kill(proc):
    """The whole process group -- npx, node and the Chrome it started -- not only npx."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _not_measured(path, category, reason):
    r = reading(path, 0, category)
    r.update(measured=False, reason=reason, score=None, failing={}, audits={})
    r.pop("metrics", None)
    return r


def _keep_html(out):
    """Lighthouse with two outputs writes <stem>.report.json + <stem>.report.html; move them, unmodified, to
    <stem>.json (what `reading` reads) and <stem>.html -- the evidence a reader opens -- and return the HTML's path
    and SHA-256 (None when Lighthouse wrote none)."""
    stem = os.path.splitext(out)[0]
    for src, dst in ((stem + ".report.json", out), (stem + ".report.html", stem + ".html")):
        if os.path.exists(src):
            os.replace(src, dst)
    html = stem + ".html"
    return {"html": html if os.path.exists(html) else None, "html_sha256": _sha256(html)}


def run_one(url, side, path, category, raw_dir, popen=subprocess.Popen, chrome="auto", stamp=None, rep=None,
            form=FORM, cancel=None, timeout=None, chrome_flags=(), viewport=None):
    """One Lighthouse run of one page on one side, its report kept under raw_dir, read by `reading`. The child runs
    in its own process group; a timeout or a set `cancel` (a threading.Event) kills the group and reads not measured.
    An accessibility run also keeps Lighthouse's HTML report beside the JSON (`_keep_html`); a speed run does not."""
    out = os.path.join(raw_dir, raw_name(side, path, category, stamp or _stamp(), rep, form))
    html = category == "accessibility"
    r = _run_one(url, path, category, raw_dir, popen, chrome, out, form, cancel, timeout, chrome_flags, html, viewport)
    if html:
        r.update(_keep_html(out))
    return r


def _run_one(url, path, category, raw_dir, popen, chrome, out, form, cancel, timeout, chrome_flags, html, viewport):
    timeout = TIMEOUT if timeout is None else timeout
    if chrome == "auto":
        chrome = chrome_path()
    if not chrome:
        return _not_measured(out, category, "no Chromium found (set CHROME_PATH)")
    if cancel is not None and cancel.is_set():
        return _not_measured(out, category, CANCELLED)
    os.makedirs(raw_dir, exist_ok=True)
    try:
        screen = {"viewport": viewport} if viewport else {}   # none: command is called exactly as before
        proc = popen(command(url, category, out, form, chrome_flags, html, **screen), env={**os.environ, "CHROME_PATH": chrome},
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except FileNotFoundError:
        return _not_measured(out, category, "npx not found (Node.js is needed to run Lighthouse)")
    deadline = time.monotonic() + timeout
    while True:
        try:
            code = proc.wait(timeout=POLL)
            break
        except subprocess.TimeoutExpired:
            if cancel is not None and cancel.is_set():
                _kill(proc)
                return _not_measured(out, category, CANCELLED)
            if time.monotonic() >= deadline:
                _kill(proc)
                return _not_measured(out, category, f"Lighthouse timed out after {timeout} s")
    if html:
        _keep_html(out)
    return reading(out, code, category)


# --- the lane -----------------------------------------------------------------------------------------------------

FILE = "a11y-perf.json"
WORKERS = 4


def _load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write(out_dir, doc):
    """The readings file, replaced whole and atomically: a reader never sees half a file. The temp file is this
    writer's own (mkstemp), so two writers never share one."""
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


SPEED_FORM = "desktop"   # SPEED-DESKTOP-DEFAULT; mobile is opt-in
# EVIDENCE LOCATION (controller default 10-07): Lighthouse's reports are evidence, kept unmodified in the evidence store
# beside the run's other evidence (images/, like the Links lane's checks); the readings file stays in out/a11y/<run>/
# and records each report's path and SHA-256, so a digest proves origin.
EVIDENCE_ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "images")


def evidence_dir(run_full_id):
    """images/a11y-<full run id> -- where a run's raw Lighthouse reports are kept (-07, as the Links
    lane keeps images/links-<full run id>; lane-scoped, so it never collides with images/<test name>-<run8>)."""
    return os.path.join(EVIDENCE_ROOT, f"a11y-{run_full_id}")


def _raw_dir(raw_dir, evidence_id, out_dir, run_id):
    """raw_dir if given; else the evidence folder of the full run id -- passed, or recorded in the readings file by an
    earlier build (the server's run_speed passes only the short id) -- else of the short id."""
    if raw_dir:
        return raw_dir
    doc = _load(os.path.join(out_dir, FILE))
    recorded = doc.get("run_full") if doc.get("run") == run_id else None
    return evidence_dir(evidence_id or recorded or run_id)
_WRITE_LOCK = threading.Lock()   # threads of this process; the sidecar flock covers other processes


def _update_page(out_dir, run_id, hosts, path, urls, change, run_full=None):
    """Re-read out_dir/a11y-perf.json, apply `change` to one page, write it back atomically: every other page, and
    every part of this page `change` does not touch, stays exactly as the file had it -- whichever of the build lane
    and the server's Speed toolbar wrote it last. A file of another run is started afresh."""
    os.makedirs(out_dir, exist_ok=True)
    with _WRITE_LOCK, open(os.path.join(out_dir, FILE + ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)   # across processes: the CLI, the build and demo_serve; released on close
        doc = _load(os.path.join(out_dir, FILE))
        if not doc or doc.get("run") != run_id:
            doc = {"lane": "a11y-perf", "lighthouse": VERSION, "run": run_id, "pages": {}}
        doc["hosts"] = {"prod": hosts[0], "mig": hosts[1]}
        if run_full:
            doc["run_full"] = run_full
        kept = doc.setdefault("pages", {})
        for k in legacy_keys(kept, path):   # An old-form entry of this page is carried in, then its key goes
            kept[path] = _fold(kept.pop(k), kept.get(path) or {})
        page = kept.setdefault(path, {})
        page["urls"] = urls
        change(page)
        _write(out_dir, doc)
        return doc


MOBILE_SLOT = "a11y_mobile"   # mobile accessibility SCORES: a score cell only, never issues


def entry_form(e):
    """The form factor an `a11y` entry was measured at, from what its sides' reports recorded (never from `asked`):
    "mobile" or "desktop" when every side that names one agrees, else None."""
    forms = {(e.get(s) or {}).get("form") for s in ("prod", "mig")} if isinstance(e, dict) else set()
    forms.discard(None)
    return forms.pop() if len(forms) == 1 else None


def _put_a11y(page, slot, entry):
    """Write one page's accessibility entry into `slot`. A desktop entry replacing an `a11y` reading taken at phone
    size first keeps that reading as the page's mobile score (MOBILE_SLOT), when the slot is empty -- so a reading
    measured before A11Y-DESKTOP-DEFAULT survives as a score, never as issues."""
    if slot == "a11y" and entry_form(page.get("a11y")) == "mobile" and not page.get(MOBILE_SLOT):
        page[MOBILE_SLOT] = page["a11y"]
    page[slot] = entry


def _cut(runs):
    return any(r.get("reason") == CANCELLED for r in runs)


def run_lane(pages_, out_dir, run_id, hosts, speed=False, workers=WORKERS, runner=None, speed_form=SPEED_FORM,
             cancel=None, chrome_flags=(), raw_dir=None, evidence_id=None, viewport=None, a11y_form=A11Y_FORM, a11y_side="mig"):
    """Accessibility for the selected side (checkpoint by default), `workers` at once, at `a11y_form` (desktop by default,
    A11Y-DESKTOP-DEFAULT) and the run's `viewport` (viewport(bundle); None: the preset's own screen) -- each page's
    entry records what was asked (`asked`: form, width, height) so the reading can refuse a run at another size; with `speed`, then `run_speed` page by
    page in `speed_form`. Writes out_dir/a11y-perf.json after EACH page finishes, so a stopped run keeps the
    pages it finished. A set `cancel` (threading.Event) stops the lane: a page whose runs were cut short is not
    written -- it keeps its earlier readings; a cancelled run is never recorded as not measured. Accessibility
    re-runs keep a page's speed. Returns the file as last written."""
    runner = runner or run_one
    raw = _raw_dir(raw_dir, evidence_id, out_dir, run_id)
    extra = {"chrome_flags": tuple(chrome_flags)} if chrome_flags else {}
    if a11y_form == "mobile":   # mobile scores: Lighthouse's own phone screen (412 px), never the run's desktop size
        viewport = None
    a11y_extra = {**extra, **({"viewport": dict(viewport)} if viewport else {})}   # none: called as before
    asked = {"form": a11y_form, "width": (viewport or {}).get("width"), "height": (viewport or {}).get("height")}
    slot = MOBILE_SLOT if a11y_form == "mobile" else "a11y"
    if a11y_side not in ("prod", "mig"):
        raise ValueError("Accessibility side must be prod or mig")
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(runner, urls[a11y_side], a11y_side, path, "accessibility", raw,
                          form=a11y_form, cancel=cancel, **a11y_extra): path for path, urls in pages_.items()}
        for future in concurrent.futures.as_completed(futs):
            path, result = futs[future], future.result()
            if _cut([result]) or (cancel is not None and cancel.is_set()):
                continue
            def change(page, result=result):
                previous = page.get(slot) or {}
                # A reading at another form never supplies the other side of a comparison.
                previous = {k: v for k, v in previous.items()
                            if k == "asked" or (k in ("prod", "mig") and isinstance(v, dict) and v.get("form") == a11y_form)}
                other = "prod" if a11y_side == "mig" else "mig"
                absent = {"measured": False, "reason": "Base URL not checked" if other == "prod" else "Checkpoint not checked",
                          "score": None, "audits": {}, "failing": {}}
                entry = {other: previous.get(other) or absent, a11y_side: result,
                         "asked": asked if a11y_side == "mig" else previous.get("asked", asked)}
                entry.update(compare_a11y(entry["prod"], entry["mig"]))
                _put_a11y(page, slot, entry)
            _update_page(out_dir, run_id, hosts, path, pages_[path], change, evidence_id)
    if speed:
        for p, urls in pages_.items():
            if run_speed(p, urls, out_dir, run_id, hosts, form=speed_form, runner=runner, cancel=cancel,
                         chrome_flags=chrome_flags, raw_dir=raw, evidence_id=evidence_id) is None:
                break
    return _load(os.path.join(out_dir, FILE))


def run_speed(path, urls, out_dir, run_id, hosts, form=SPEED_FORM, runner=None, cancel=None, chrome_flags=(),
              raw_dir=None, evidence_id=None):
    """Speed only, for ONE page (the server's Speed toolbar; no accessibility pass): 3 performance runs per side in
    `form`, serial, the sides interleaved so drift in the machine or the network falls on both. Writes that page's
    speed[form] atomically, the rest of the file untouched, and returns the page. Cancelled part-way (`cancel` set):
    nothing written, returns None."""
    runner = runner or run_one
    raw = _raw_dir(raw_dir, evidence_id, out_dir, run_id)
    extra = {"chrome_flags": tuple(chrome_flags)} if chrome_flags else {}   # none: the runner is called as before
    runs = {"prod": [], "mig": []}
    for rep in range(1, REPEATS + 1):
        for side in ("prod", "mig"):
            runs[side].append(runner(urls[side], side, path, "performance", raw, rep=rep, form=form, cancel=cancel,
                                     **extra))
    if _cut(runs["prod"] + runs["mig"]):
        return None
    sp = {side: _side_speed(runs[side]) for side in runs}
    entry = {**sp, "delta": speed_delta(sp["prod"], sp["mig"])}
    doc = _update_page(out_dir, run_id, hosts, path, urls,
                       lambda page: page.__setitem__("speed", {**(page.get("speed") or {}), form: entry}),
                       evidence_id)
    return doc["pages"][path]


def main(argv=None):
    ap = argparse.ArgumentParser(description="Accessibility (and, on demand, speed) of each page, production vs "
                                             "migrated, with Lighthouse " + VERSION)
    ap.add_argument("bundle")
    ap.add_argument("--prod", required=True, help="the production host")
    ap.add_argument("--mig", required=True, help="the migrated host")
    ap.add_argument("--pages", type=int, help="only the first N pages (by path)")
    ap.add_argument("--workers", type=int, default=WORKERS)
    ap.add_argument("--speed", action="store_true", help="also measure speed: median of 3 serial runs per side")
    ap.add_argument("--speed-form", choices=("desktop", "mobile"), default=SPEED_FORM)
    ap.add_argument("--a11y-form", choices=("desktop", "mobile"), default=A11Y_FORM,
                    help="desktop (default): at the run's viewport, judged; mobile: scores only, kept in a11y_mobile")
    ap.add_argument("--a11y-side", choices=("mig", "prod"), default="mig",
                    help="mig (default): checkpoint issues; prod: separate base URL check for regression")
    ap.add_argument("--out", help="default out/a11y/<run>")
    a = ap.parse_args(argv)
    bundle = _load(a.bundle)
    full_id = ((bundle.get("run") or {}).get("result") or {}).get("id") or "unknown"
    run_id = full_id[:8]
    prod, mig = a.prod.lower(), a.mig.lower()
    pg = pages(bundle, prod, mig)
    pg = {p: pg[p] for p in sorted(pg)[:a.pages]}
    if not pg:
        print(f"no page of {a.bundle} is compared between {prod} and {mig}", file=sys.stderr)
        return 2
    out = a.out or os.path.join("out", "a11y", run_id)
    doc = run_lane(pg, out, run_id, (prod, mig), speed=a.speed, workers=a.workers, runner=run_one,
                   speed_form=a.speed_form, evidence_id=full_id, viewport=viewport(bundle), a11y_form=a.a11y_form, a11y_side=a.a11y_side)
    slot = MOBILE_SLOT if a.a11y_form == "mobile" else "a11y"
    for p in pg:
        x = doc["pages"][p].get(slot)
        if not x:   # cancelled or cut short: nothing written for the page
            print(f"{p}: accessibility not written")
            continue
        line = (f"{p}: accessibility {x['prod']['score']} -> {x['mig']['score']}, new on migrated {len(x['new'])}"
                if x["compared"] else f"{p}: accessibility not compared ({x['reason']})")
        print(line)
    print(f"wrote {os.path.join(out, FILE)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
