"""File › Open, the server's half (OPEN-B, OPEN-REUSE, FILE-OPEN-NOW).

The page computes nothing: this module lists the run files this computer holds and the account's listed runs, builds
a run file's review page, and writes the one serving process's record. `demo_serve` imports it lazily; a package ships
without it (package_review.SERVER_FILES), so a package has no Open.

A glob is a claim about what it excludes. The inventory globs `run-*-bundle*.json`, not index_page's
`run-*-bundle.json`, which never sees `run-1a2b3c4d-bundle.analyze-2026-09-29.json`, the bundle the go-live page is
built from. A bundle's identity is its FILENAME: one run can have several, and each builds a different page.
"""
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import api  # noqa: E402
import proc_compat  # noqa: E402
import execution_report  # noqa: E402
import fetch_run  # noqa: E402
import flow_page  # noqa: E402
import head_build  # noqa: E402
import integrity  # noqa: E402
import results_list  # noqa: E402
import review_launch  # noqa: E402
import status_style as ss  # noqa: E402
from report import run_id_from  # noqa: E402  OPEN-REUSE: the one parser of a pasted result URL

# The glob and the name rule are results_list's: the terminal menu lists and keys run files by the same rule (MENUFILE).
GLOB = results_list.GLOB
_HOST = re.compile(r"^[A-Za-z0-9.\-:_]{1,253}$")    # a host name, a port at most: never braces (Fable M5)
KEYS = ("APPLITOOLS_API_KEY", "APPLITOOLS_READ_KEY", "APPLITOOLS_WRITE_KEY")
ROW_KEYS = ("bundle", "fetched", "serving", "run_id", "prefix", "name", "started_at", "started_text",
            "vendor_status", "vendor_status_label", "fetched_at", "fetched_text", "unreadable",
            "account", "account_text")     # OPEN-DIALOG, OPEN-RUN-ACCOUNT-LABEL: the account a row came from

# customer-visible sentences (the product owner reads these before they ship: plan §"Customer-visible sentences")
NEED_HOSTS = ("This run does not say which site is production and which is migrated, so its page cannot be built "
              "from here. Open it from the menu in the terminal (python3 src/menu.py), which asks for the two hosts.")
BUSY = "Another run is being opened on this server; wait for it to finish, then try again."
ABSENT = "This copy of the review cannot open other runs: it has no list of runs beside it."
NO_KEY = (f"No Applitools read key is set for this server (APPLITOOLS_API_KEY in Settings ({api.SETTINGS_AT}) or "
          ".env on the computer running this page), so nothing was fetched.")
NO_ACCOUNT = (f"APPLITOOLS_ACCOUNT_ID is not set in Settings ({api.SETTINGS_AT}) or .env on the computer running this page, so the run's screenshots "
              "cannot be fetched; nothing was fetched.")
# The sentence a cancelled Open or fetch ends with; the build went to a temp dir, so it
# is true whenever it is said
CANCELLED = "Cancelled. The page you had is still open."
BUILT_NOT_SERVED = "The review page was built but could not be served; the page you had stays open."
# The dialog's sentences when the list on file is not
# this account's, or the keys changed since it was taken, and when Refresh cannot run
# OPEN-DIALOG: Refresh is an icon (↻); the failed answer's own sentence goes first in the bottom line
OTHER_ACCOUNT = ("The run list on file is for another account ({old}), not {new}: press Refresh to read this "
                 "account's runs.")
STALE = "The keys changed since this list was taken: press Refresh."
# The same two, once Refresh has been tried and failed -- never told to press it as if untried
SETTINGS_WHERE = f"Settings ({api.SETTINGS_AT})"
OTHER_ACCOUNT_FAILED = ("The run list on file is for another account ({old}), not {new}, and Refresh could not "
                        "replace it.")
STALE_FAILED = "The keys changed since this list was taken, and Refresh could not read it again."
# OPEN-DIALOG: what the dialog says of a pasted link that names no run (report.run_id_from refuses it the same way)
NOT_A_RUN = ("This link does not name a run: paste the URL of a result page (it contains /results/ and the run id), "
             "or the run id itself.")
REFRESH_NO_KEY = (f"No read key is set for this server (APPLITOOLS_API_KEY in {SETTINGS_WHERE} or .env), so "
                  "the run list was not refreshed.")
REFRESH_NO_ACCOUNT = (f"APPLITOOLS_ACCOUNT_ID is not set in {SETTINGS_WHERE} or .env, so the run list was not "
                      "refreshed.")
# Open run integrity: the verdict is read from the written file; these are the sentences
INCOMPLETE = "The run arrived incomplete: {summary}."
LOCKED_FETCH = ("This run is already being fetched on this computer (started {when}). Wait for it to finish, then "
                "open the run file it writes.")
LOCKED_FETCH_NO_TIME = ("This run is already being fetched on this computer. Wait for it to finish, then open the "
                        "run file it writes.")
BUILD_LOCKED = ("This run's review page is already being built on this computer (started {when}). Wait for it to "
                "finish, then open it again.")
BUILD_LOCKED_NO_TIME = ("This run's review page is already being built on this computer. Wait for it to finish, then "
                        "open it again.")
INCOMPLETE_UNREADABLE = ("The run arrived incomplete, but the run file it wrote could not be read, so nothing was "
                         "opened.")
_HTTP = re.compile(r"\bHTTP(?: Error)? (\d{3})\b")


bundle_names = results_list.bundle_names
bundle_key = results_list.bundle_key


def local_time(utc_iso):
    """The server's local clock time of a UTC stamp, "3:31 pm" (OPEN-LOCAL-TIME); "" when it does not parse."""
    from datetime import datetime
    try:
        t = datetime.fromisoformat(str(utc_iso).replace("Z", "+00:00")).astimezone()
    except ValueError:
        return ""
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'am' if t.hour < 12 else 'pm'}"


def _locked_sentence(holder, template, bare):
    when = local_time((holder or {}).get("started_at") or "")
    return template.format(when=when) if when else bare


def incomplete_body(bundle):
    w = fetch_run.completeness_words(bundle.get("fetch"))
    return {"error": INCOMPLETE.format(summary=w["summary"]), "incomplete": w}


def bundle_for_key(out_dir, key):
    return next((n for n in bundle_names(out_dir) if bundle_key(n) == key), None)


def page_dir_for(out_dir, name):
    return os.path.join(out_dir, f"review-{bundle_key(name)}")


# A fetch's new file: never an existing name (two fetches in one second get -2, -3). The rule lives with the writer,
# fetch_run, so report.py's re-read and File › Open name new run files one way.
new_bundle_name = fetch_run.new_bundle_name


def _when(raw):
    """status_style.when_text, with " UTC" when the stamp says Z; "" for no stamp (when_text would say "not reported",
    and a missing fetch stamp reads "not recorded")."""
    if not str(raw or "").strip():
        return ""
    t = ss.when_text(raw)
    return f"{t} UTC" if str(raw).strip().endswith("Z") else t


def _row(**kw):
    r = {"bundle": None, "fetched": False, "serving": False, "run_id": "", "prefix": "", "name": "",
         "started_at": "", "vendor_status": "", "fetched_at": "", "unreadable": False}
    r.update(kw)
    r["account"] = str(r.get("account") or "")
    r["account_text"] = r["account"][:8] or "—"      # "—": a run file fetched before the account was recorded
    r["started_text"] = _when(r["started_at"]) or "not reported"
    r["fetched_text"] = (_when(r["fetched_at"]) or "not recorded") if r["fetched"] else "not fetched"
    r["vendor_status_label"] = ss.label_for(r["vendor_status"])      # verbatim, as every other surface prints it
    return r


def other_account(snapshot, account_id):
    """The account a snapshot was taken for, when it is NOT the account in force; else None. Silent when either side
    is unknown: a snapshot that records no account, or no account in force, makes no claim to compare."""
    listed = str((snapshot or {}).get("account_id") or "")
    return listed if listed and account_id and listed != account_id else None


def dialog_scope(snapshot, refreshable):
    """OPEN-DIALOG: the dialog's bottom line -- results_list.scope_lines' claims, saying "press Refresh" where the
    terminal names its command; with no Refresh on offer (`refreshable` false) it says nothing of Refresh. The terminal
    keeps scope_lines unchanged."""
    if not snapshot:
        head = "This computer has not listed the account, so these are only the runs fetched to it."
        return [head + (" Press Refresh to list the account's runs." if refreshable else "")]
    stamp = ss.when_text(snapshot.get("refreshed_at"))
    listed = len(snapshot.get("items") or [])
    if snapshot.get("complete"):
        head = f"The account was listed {stamp} UTC: {listed} run(s)."
    else:
        head = (f"The account was listed {stamp} UTC and the list did not finish, so this is at least {listed} run(s) "
                f"and may not be all of them ({snapshot.get('reason') or 'the walk stopped short'}).")
    return [head + (" Runs started since then are not here until you press Refresh." if refreshable else "")]


# OPEN-DIALOG: an unreadable run file is not a test, so it is never grouped
# under its file name; every such file sits in this one group, last
UNREADABLE_GROUP = "Files that could not be read"


def _ts(raw):
    """A stamp as a time to compare: "...17.978Z" is later than "...17Z", and "22:00+05:00" is
    17:00 UTC; text order gets both wrong. No stamp, or one that does not parse, sorts oldest."""
    from datetime import datetime, timezone
    try:
        t = datetime.fromisoformat(str(raw or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _grouped(rows):
    """OPEN-DIALOG ("Group by test"): one group per test name (kind "test"), the group with the
    newest run first (ties by name), then one group of the unreadable files (kind "unreadable"), last. The rows come
    back in group order, each group's newest run first, then newest fetch first; each row's `group` is its group's
    index, so the page never groups by name itself."""
    tests, bad, ids = {}, [], {}
    for r in rows:
        if r["unreadable"]:
            bad.append(r)
            continue
        g = tests.setdefault(r["name"], {"name": r["name"], "kind": "test", "runs": 0, "newest_started_at": ""})
        # 5e510db6 review I1: a test's heading counts RUNS -- one run's several run files are one run (each
        # is still a row); a row with no run id counts once. The unreadable group's count is its files
        seen = ids.setdefault(r["name"], set())
        if not r["run_id"] or r["run_id"] not in seen:
            g["runs"] += 1
            seen.add(r["run_id"])
        if _ts(r["started_at"]) > _ts(g["newest_started_at"]) or not g["newest_started_at"]:
            g["newest_started_at"] = r["started_at"]
    order = sorted(tests.values(), key=lambda g: g["name"])
    order.sort(key=lambda g: _ts(g["newest_started_at"]), reverse=True)
    at = {g["name"]: i for i, g in enumerate(order)}
    if bad:
        order.append({"name": UNREADABLE_GROUP, "kind": "unreadable", "runs": len(bad), "newest_started_at": ""})
    newest = lambda r: (_ts(r["started_at"]), _ts(r["fetched_at"]))     # noqa: E731
    out = sorted((r for r in rows if not r["unreadable"]), key=newest, reverse=True)
    out.sort(key=lambda r: at[r["name"]])          # stable: newest first inside each group
    for r in out:
        r["group"] = at[r["name"]]
    for r in sorted(bad, key=lambda r: r["bundle"] or ""):
        r["group"] = len(order) - 1
        out.append(r)
    return order, out


def inventory(out_dir, serving=None, account_id=None, stale=False, refreshable=False, refresh_failed=False):
    """One row per run file (wide glob), then one per run the account listed that has no file here, joined by the
    FULL run id the file holds (results_list.rows joins by 8-character prefix through index_page's narrow glob,
    so it would call a run fetched only into a timestamped file 'not fetched').

    A snapshot taken for another account than `account_id` (the one in force) is not shown as
    this account's list -- its not-fetched rows are left out and the scope says so with both ids; the run files stay,
    they are this machine's. `stale` (the keys changed since the list was taken) puts STALE first. `refreshable` says
    the caller offers POST /api/runs/refresh (the served page; never a file). `refresh_failed`: the answer to a
    Refresh list that failed, so the sentence that would say "Refresh list" says it was tried instead."""
    rows, have = [], set()
    snapshot = results_list.read_snapshot(out_dir)
    for name in bundle_names(out_dir):
        prefix = bundle_key(name).split("--")[0]
        try:
            with open(os.path.join(out_dir, name)) as fh:
                b = json.load(fh)
            res = (b.get("run") or {}).get("result") or {}
        except (OSError, ValueError, AttributeError):
            rows.append(_row(bundle=name, fetched=True, serving=name == serving, prefix=prefix, run_id=prefix,
                             name=name, unreadable=True))
            continue
        rid = str(res.get("id") or "")
        have.add(rid)
        fb = b.get("fetch")
        acct = (fb.get("account_id") or "") if isinstance(fb, dict) else ""
        rows.append(_row(bundle=name, fetched=True, serving=name == serving, prefix=prefix, run_id=rid or prefix,
                         name=res.get("name") or "(unnamed run)", started_at=res.get("started_at") or "",
                         vendor_status=res.get("status") or "",
                         fetched_at=(b.get("report") or {}).get("fetched_at") or "", account=acct))
    listed = other_account(snapshot, account_id)
    listed_acct = str((snapshot or {}).get("account_id") or "")
    for item in ([] if listed else (snapshot or {}).get("items", [])):
        if item.get("run_id") in have:
            continue
        rows.append(_row(run_id=item.get("run_id") or "", prefix=item.get("prefix") or "",
                         name=item.get("name") or "(unnamed run)", started_at=item.get("started_at") or "",
                         vendor_status=item.get("vendor_status") or "", account=listed_acct))
    rows.sort(key=lambda r: (_ts(r["started_at"]), r["run_id"], _ts(r["fetched_at"])), reverse=True)
    groups, rows = _grouped(rows)
    if listed:
        scope = [(OTHER_ACCOUNT_FAILED if refresh_failed else OTHER_ACCOUNT).format(old=listed, new=account_id)]
    else:
        scope = ([STALE_FAILED if refresh_failed else STALE] if stale else []) + dialog_scope(snapshot, refreshable)
    return {"rows": rows, "groups": groups, "vendor_status_header": ss.VENDOR_STATUS_HEADER, "scope": scope,
            "account": account_id or "", "listed_account": listed_acct,
            "other_account": bool(listed), "stale": bool(stale) and not listed, "refreshable": bool(refreshable),
            "show_account": len({r["account"] for r in rows if r["account"]}) > 1, "not_a_run": NOT_A_RUN}


def _not_refreshed(code, source):
    tail = "so the run list was not refreshed."
    if code == 401:
        return (f"Applitools did not accept the read key in force (from {source}), {tail} Check the read key in "
                f"{SETTINGS_WHERE}.")
    if code == 403:
        return (f"The read key in force (from {source}) cannot read results (it may be an execute-only key), {tail} "
                f"Set a read key in {SETTINGS_WHERE}.")
    if code is None:
        return f"Applitools could not be reached, {tail}"
    return f"Applitools answered HTTP {code}, {tail}"


def refresh_list(out_dir, environ, key_from):
    """POST /api/runs/refresh's work: list the account in force with the read key in force (`environ`, the server's
    resolved env -- never the shell) and write the snapshot ONLY on success. Returns (ok, sentence); every sentence
    is phrased from a status code or a variable NAME, never a key."""
    key = (environ.get("APPLITOOLS_API_KEY") or "").strip()
    account = (environ.get("APPLITOOLS_ACCOUNT_ID") or "").strip()
    if not key:
        return False, REFRESH_NO_KEY
    if not account:
        return False, REFRESH_NO_ACCOUNT
    api.register_key(key)
    try:
        snapshot = results_list.refresh(account, key_value=key)
    except api.ApiError as exc:
        return False, _not_refreshed(exc.code, key_from.get("APPLITOOLS_API_KEY") or "the environment")
    except Exception as exc:                      # a malformed answer: said, redacted, and nothing written
        return False, api.redact(f"The run list could not be read ({type(exc).__name__}), so it was not refreshed.")
    try:
        results_list.write_snapshot(snapshot, out_dir)
    except OSError as exc:
        return False, api.redact(f"The run list was read but could not be saved ({exc.strerror or exc}).")
    n = len(snapshot.get("items") or [])
    more = "" if snapshot.get("complete") else " (the list did not finish; there may be more)"
    return True, f"Listed account {account}: {n} run(s){more}."


def child_env(env_path):
    """The environment a build or fetch child runs with: no APPLITOOLS_* from the shell that started the server
    (review_launch.clean_env), then the CURRENT .env -- fetch_run reads no .env itself. Every key is registered
    with api.redact before any child line is read."""
    env = review_launch.clean_env(os.environ)
    if env_path:                                   # .env, then .env.settings over it: a Settings key wins
        api.resolve_env(os.path.dirname(os.path.abspath(env_path)), env)
    env["PYTHONUNBUFFERED"] = "1"
    for k in KEYS:
        api.register_key(env.get(k))
    return env


class Job:
    """One Open or fetch this server is running, so POST /api/cancel can stop it (LOADING-DIALOG).

    `emit` receives each progress object; a reader who went away (emit raises OSError) stops receiving, and the work
    goes on. A child is started through `start`, in its own process group (start_new_session), so `cancel` reaches
    everything it started; a cancel that lands before the child starts stops it from starting."""

    def __init__(self, emit=None):
        self._emit, self.proc, self.cancelled = emit, None, False
        self.lock, self.done = threading.Lock(), threading.Event()

    def say(self, obj):
        if self._emit is None:
            return
        try:
            self._emit(obj)
        except OSError:                          # BrokenPipeError, ConnectionResetError: the reader left
            self._emit = None

    def start(self, argv, **kw):
        with self.lock:
            if self.cancelled:
                return None
            self.proc = subprocess.Popen(argv, **proc_compat.group_kwargs(), **kw)
            return self.proc

    def cancel(self):
        with self.lock:
            self.cancelled, p = True, self.proc
        if p is not None and p.poll() is None:
            _kill_group(p)


def _kill_group(p, grace=3.0):
    """SIGTERM to the child's whole process group, SIGKILL to what is left after `grace` seconds (Windows: taskkill
    the tree; proc_compat.stop_tree)."""
    proc_compat.stop_tree(p, grace)


# The Job of the open_bundle running on this thread. build_page's signature stays (bundle, prod, mig, page_dir, env):
# the tests replace it with five-argument fakes, so the Job travels beside the call, not in it.
_running = threading.local()


def _progress_line(line):
    """A `PROGRESS {...}` line from demo_page.py --progress as the object File › Open streams, else None."""
    if not line.startswith("PROGRESS "):
        return None
    try:
        o = json.loads(line[len("PROGRESS "):])
    except ValueError:
        return None
    if not isinstance(o, dict) or not isinstance(o.get("step"), str):
        return None
    return {k: o[k] for k in ("step", "done", "total") if k in o and (k == "step" or isinstance(o[k], int))}


OFFLINE = "--offline"       # an `extra` passed on to demo_page: use the screenshots on this computer, fetch nothing (Apply)
NO_PROBE = "--no-probe"     # an `extra` that builds with neither --check-links nor --check-links-again (Apply link rules)


def build_page(bundle_path, prod, mig, page_dir, env, extra=()):
    """demo_page.py into page_dir, as the menu builds it (review_launch.build_cmd), from the code and template of the
    last commit (SERVE-FROM-HEAD: never a working tree mid-edit). Returns (exit code, redacted output). A page already
    in page_dir keeps the Layout drift threshold it was built at, unless Settings holds one for the pair;
    When the build goes elsewhere (an Open's temp dir, _build_locked), _running.kept_from names that page.

    `extra` is appended to the command. demo_page's --check-links and --check-links-again are mutually exclusive, so
    an `extra` holding --check-links-again builds WITHOUT --check-links.
    An `extra` holding NO_PROBE (Apply link rules) builds with neither flag, so the stored check is read and nothing
    is probed even for a run never checked; NO_PROBE itself is not passed on.

    Run for a Job (an Open on the server), the build is asked for --progress, runs in its own process group so a cancel
    stops all of it, and each PROGRESS line goes to the Job as an object; every other line is the builder's output."""
    cmd = review_launch.build_cmd(os.path.abspath(bundle_path), prod, mig, page_dir,
                                  check_links=not ({"--check-links-again", NO_PROBE} & set(extra)),
                                  kept_threshold=review_launch.page_layout_threshold(getattr(_running, "kept_from", None) or page_dir)) + \
        [x for x in extra if x != NO_PROBE]
    job = getattr(_running, "job", None)
    if job is None:
        p = head_build.run(cmd, review_launch.ROOT, env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return p.returncode, api.redact((p.stdout or "") + (p.stderr or ""))
    cmd, env = head_build.pinned(cmd + ["--progress"], review_launch.ROOT, env)
    p = job.start(cmd, cwd=review_launch.ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                  stderr=subprocess.STDOUT, text=True, bufsize=1)
    if p is None:
        return -signal.SIGTERM, CANCELLED
    kept = []
    for raw in p.stdout:
        line = raw.rstrip("\n")
        o = _progress_line(line)
        if o is not None:
            job.say(o)
            held = getattr(_running, "lock", None)
            if held is not None:
                held.touch()
        elif line.strip():
            kept = (kept + [line])[-40:]
    return p.wait(), api.redact("\n".join(kept))


def _build_into(path, prod, mig, page_dir, env, more):
    """(exit code, redacted output) of one build into page_dir: a flow (no hosts) in-process by flow_page, anything
    else by demo_page through build_page."""
    if prod is None and mig is None:
        try:
            flow_page.build_flow_page(path, page_dir)
        except Exception as exc:                  # any failure is the same could-not-be-built answer
            return 1, api.redact(f"{type(exc).__name__}: {exc}")
        return 0, ""
    return build_page(path, prod, mig, page_dir, env, **more)


def _building_dir(page_dir):
    """Where an Open builds: a hidden dir beside the page dir, this process's own, swapped in only on success."""
    return os.path.join(os.path.dirname(page_dir), f".{os.path.basename(page_dir)}.building-{os.getpid()}")


def _targets_readable(page_dir):
    try:
        with open(os.path.join(page_dir, "notes-targets.json")) as fh:
            return isinstance(json.load(fh), list)
    except (OSError, ValueError):
        return False


def _swap_in(tmp, page_dir):
    """Put the built `tmp` where `page_dir` is. A file the old page dir holds and the build did not write (the kept
    notes reads, notes-kept.json) moves across, as it stayed when the build wrote in place. On any failure the old
    page dir is put back."""
    if not os.path.isdir(page_dir):
        os.rename(tmp, page_dir)
        return
    for n in os.listdir(page_dir):
        if not os.path.lexists(os.path.join(tmp, n)):
            os.rename(os.path.join(page_dir, n), os.path.join(tmp, n))
    old = os.path.join(os.path.dirname(page_dir), f".{os.path.basename(page_dir)}.old-{os.getpid()}")
    shutil.rmtree(old, ignore_errors=True)
    os.rename(page_dir, old)
    try:
        os.rename(tmp, page_dir)
    except OSError:
        os.rename(old, page_dir)
        raise
    shutil.rmtree(old, ignore_errors=True)


def _tail(text):
    """The builder's last words, one line, at most 600 characters."""
    return " ".join(line.strip() for line in str(text).splitlines() if line.strip())[-600:]


def prepare(out_dir, name, prod=None, mig=None, allow_incomplete=False):
    """(None, (bundle path, prod, mig, page dir)) for a run file whose page can be built, else (HTTP code, body): the
    refusals POST /api/open answers before any build starts, so they stay a plain JSON status when it streams."""
    if not isinstance(name, str) or name not in bundle_names(out_dir):
        return 404, {"error": f"There is no run file named {name!r} in this tool's out folder; "
                              "close and reopen File › Open to see the list as it is now."}
    if (prod or mig) and not (isinstance(prod, str) and isinstance(mig, str)
                              and _HOST.match(prod) and _HOST.match(mig)):
        return 400, {"error": "A production and a migrated host are each a host name, such as www.example.com."}
    path = os.path.join(out_dir, name)
    try:
        with open(path) as fh:
            b = json.load(fh)
    except (OSError, ValueError):
        return 422, {"error": f"{name} could not be read as a run file."}
    if fetch_run.fetch_state(b) == "partial" and not allow_incomplete:      # enforced here, for every caller
        return 409, incomplete_body(b)
    if execution_report.is_custom_flow(b):    # a flow has no host pair; its page is the flow page
        return None, (path, None, None, page_dir_for(out_dir, name))
    if not (prod and mig):
        hosts = review_launch.infer_hosts(b)
        if hosts is None:
            return 409, {"error": NEED_HOSTS, "need": "hosts"}
        prod, mig = hosts
    return None, (path, prod, mig, page_dir_for(out_dir, name))


def build(prepared, env_path=None, job=None, extra=()):
    """(HTTP code, body) for a prepared run file: its page built. With a Job (every Open the server runs) the build
    goes into a temp dir beside the page dir and is swapped in only on success, so a cancelled or failed build leaves
    the page dir, and a page served from it, untouched; a cancel ends with CANCELLED and "cancelled": True.
    `extra` goes to build_page's command (POST /api/links/check passes --check-links-again)."""
    path, prod, mig, page_dir = prepared
    more = {"extra": tuple(extra)} if extra else {}      # an Open passes none: build_page's callers stay as they were
    if job is None:
        code, out = _build_into(path, prod, mig, page_dir, child_env(env_path), more)
        if code != 0 or not os.path.exists(os.path.join(page_dir, "notes-targets.json")):
            return 500, {"error": "The review page could not be built; the page you had stays open. "
                                  f"The builder said: {api.redact(_tail(out))}"}
        return 200, {"page_dir": page_dir}
    if job.cancelled:
        return 409, {"error": CANCELLED, "cancelled": True}
    try:
        held = build_lock(page_dir)
    except integrity.Locked as exc:
        return 409, {"error": _locked_sentence(exc.holder, BUILD_LOCKED, BUILD_LOCKED_NO_TIME)}
    with held:
        return _build_locked(held, path, prod, mig, page_dir, env_path, job, more)


def build_lock(page_dir):
    """The page's build lock: two builds of one page never overlap, and the sweep leaves a page whose lock
    is held alone. Touched per page by the build, so it never reads stale mid-build."""
    key = os.path.basename(page_dir)[len("review-"):]
    return integrity.lock(os.path.join(os.path.dirname(page_dir), ".locks", f"build-{key}.lock"), "build", key,
                          stale_after=integrity.BUILD_STALE)


def _build_locked(held, path, prod, mig, page_dir, env_path, job, more):
    tmp = _building_dir(page_dir)
    shutil.rmtree(tmp, ignore_errors=True)
    _running.job = job
    _running.lock = held
    _running.kept_from = page_dir          # the page whose own threshold the build keeps, not the empty temp dir
    try:
        code, out = _build_into(path, prod, mig, tmp, child_env(env_path), more)
        if job.cancelled:
            return 409, {"error": CANCELLED, "cancelled": True}
        if code != 0 or not os.path.exists(os.path.join(tmp, "notes-targets.json")):
            return 500, {"error": "The review page could not be built; the page you had stays open. "
                                  f"The builder said: {api.redact(_tail(out))}"}
        if not _targets_readable(tmp):
            return 500, {"error": BUILT_NOT_SERVED + " Its notes-targets.json could not be read."}
        try:
            _swap_in(tmp, page_dir)
        except OSError as exc:
            return 500, {"error": f"{BUILT_NOT_SERVED} {api.redact(str(exc))}"}
        return 200, {"page_dir": page_dir}
    finally:
        _running.job = _running.lock = _running.kept_from = None
        shutil.rmtree(tmp, ignore_errors=True)


def open_bundle(out_dir, name, prod=None, mig=None, env_path=None, job=None, allow_incomplete=False):
    """(HTTP code, body) for POST /api/open. Builds ONE listed run file's page; never prompts, never starts a server."""
    code, got = prepare(out_dir, name, prod, mig, allow_incomplete)
    if code is not None:
        return code, got
    return build(got, env_path, job)


def write_record(out_dir, name, page_dir, port, pid=None):
    """The serving process's record, keyed by the file it serves ("keyed by bundle filename"): remove every
    record naming THIS process, write .review-<key>.json. For a plain run-<p>-bundle.json the key is <p>, the
    name review_launch and the menu already use, so they agree without change."""
    pid = os.getpid() if pid is None else pid
    for p in glob.glob(os.path.join(out_dir, ".review-*.json")):
        try:
            with open(p) as fh:
                if json.load(fh).get("pid") == pid:
                    os.remove(p)
        except (OSError, ValueError, AttributeError):
            continue
    path = os.path.join(out_dir, f".review-{bundle_key(name)}.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump({"pid": pid, "port": port, "page": page_dir, "bundle": name}, fh)
    os.replace(tmp, path)
    return path


# --- File › Open's fetch (A5): a result URL or run id -> a NEW run file, then opened as Open opens one ---------------

def run_id_of(target):
    return run_id_from(target)


def fetch_precondition(env):
    """The refusal sentence when the child could not fetch a run with its screens, else None. `env` is child_env's:
    fetch_run reads no .env itself, so the key and account id must already be in it."""
    if not env.get("APPLITOOLS_API_KEY"):
        return NO_KEY
    if not env.get("APPLITOOLS_ACCOUNT_ID"):
        return NO_ACCOUNT
    return None


def fetch_argv(run_id, out_path):
    return [sys.executable, os.path.join(HERE, "fetch_run.py"), "--run", run_id, "--images", "--new-only",
            "-o", out_path]


def fetch_failure(text, run_id):
    """(HTTP status or None, sentence). 401/403 read as a key problem, never as "no such run" (API-NOTES: the
    execute-only key's 403 looks like 404); 404 reads as the account (the run is asked for in it)."""
    codes = _HTTP.findall(str(text))
    code = int(codes[-1]) if codes else None
    if code == 401:
        s = (f"Applitools did not accept the key (HTTP 401). Check APPLITOOLS_API_KEY in Settings ({api.SETTINGS_AT}), "
             "or in .env on the computer running this page.")
    elif code == 403:
        s = ("This key cannot read results (HTTP 403): it may be an execute-only key. Reading a run needs a key "
             "with read permission.")
    elif code == 404:
        s = (f"This key cannot see run {run_id} in the account APPLITOOLS_ACCOUNT_ID names (HTTP 404): the run may "
             "belong to another account, or the id is wrong.")
    elif code:
        s = f"Applitools answered HTTP {code}, so nothing was fetched."
    else:
        last = [line.strip() for line in str(text).splitlines() if line.strip()]
        s = "The fetch stopped before it finished, so nothing was opened." + (f" Its last line: {last[-1]}" if last else "")
    return code, api.redact(s)


def fetch(out_dir, run_id, name, env, emit, job=None):
    """Run fetch_run into out_dir/name (never over a file: --new-only), passing each redacted line to
    emit({"line": ...}). A reader who goes away (emit raises) does not stop the fetch: the child's lines are still
    drained, so it never blocks on a full pipe, writes its file and exits. Returns (ok, HTTP status|None, sentence|None, fetch block|None): exit 3 is read from the written file."""
    out_path = os.path.join(out_dir, name)
    for k in KEYS:                                  # every key the child holds is masked before its first line is read
        api.register_key(env.get(k))
    kw = dict(cwd=review_launch.ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
              stderr=subprocess.STDOUT, text=True, bufsize=1)
    # with a Job (LOADING-DIALOG) the child runs in its own process group, so Cancel stops it
    p = job.start(fetch_argv(run_id, out_path), **kw) if job is not None else \
        subprocess.Popen(fetch_argv(run_id, out_path), **kw)
    if p is None:
        return False, None, CANCELLED, None
    kept, gone = [], False
    try:
        for raw in p.stdout:
            line = api.redact(raw.rstrip("\n"))
            if not line.strip() or line.startswith("next: "):   # fetch_run's advice to a terminal user, not progress
                continue
            kept = (kept + [line])[-20:]
            if not gone:
                try:
                    emit({"line": line})
                except OSError:                             # BrokenPipeError, ConnectionResetError: the reader left
                    gone = True
        code = p.wait()
    finally:
        if p.poll() is None:                    # OOS-1: an unreaped child reads as alive; end and reap it on any exit
            _kill_group(p)
    if (job is not None and job.cancelled) or code in (128 + signal.SIGTERM, -signal.SIGTERM):
        try:                                    # a new name, never an existing file (--new-only): a half one goes
            os.remove(out_path)
        except OSError:
            pass
        return False, None, CANCELLED, None
    if code == fetch_run.EXIT_LOCKED:
        return False, 409, _locked_sentence(integrity.holder(fetch_run.lock_path(out_dir, run_id)),
                                            LOCKED_FETCH, LOCKED_FETCH_NO_TIME), None
    if code == fetch_run.EXIT_PARTIAL:
        b = {}
        try:
            if not os.path.exists(out_path):
                raise OSError
            with open(out_path) as fh:          # the file is the single source of truth
                b = json.load(fh)
        except (OSError, ValueError):
            b = {}
        if fetch_run.fetch_state(b) == "partial":
            return False, 409, incomplete_body(b)["error"], b["fetch"]
        if not b:
            return False, 409, INCOMPLETE_UNREADABLE, None
    if code == 0 and os.path.exists(out_path):
        return True, None, None, None
    status, sentence = fetch_failure("\n".join(kept), run_id)
    return False, status, sentence, None
