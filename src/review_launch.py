"""From a fetched run to an open review page, with nothing typed.

The menu calls `launch`. It reads the two hosts out of the run, builds the review page with
`demo_page.py`, starts `demo_serve.py` detached, and opens the browser. It adds no logic of its
own about what the page says; it only types the commands the quickstart used to ask a person to
type.

Orientation is read from the run, never guessed: on a diff capture the baseline address is
production and the checkpoint address is migrated. When the run cannot say (no diff captures and
two hosts) the person is asked, because a wrong guess labels production as migrated on every page.
"""
import collections
import json
import os
import socket
import subprocess
import sys
import time
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from results_list import bundle_key  # noqa: E402  one name rule for the menu and File › Open
import head_build  # noqa: E402  SERVE-FROM-HEAD: a page is built from the last commit, never a working tree mid-edit
import layout_drift  # noqa: E402  the Layout drift threshold's floor
import proc_compat  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
DEFAULT_PORT = 8765


class LaunchError(RuntimeError):
    """The review page could not be built or served; the message says which and why."""


def _host(url):
    return (urlparse(url or "").hostname or "").lower()


def infer_hosts(bundle):
    """(production, migrated) from the run, or None when it cannot say.

    Diff captures vote: baseline_url host is production, checkpoint_url host is migrated, so a few
    captures Eyes stored the wrong way round do not flip the answer. A run with one host reads
    (host, host). With no diff captures and two or more hosts it is ambiguous and returns None.
    """
    shots = bundle.get("screenshots") or []
    votes = collections.Counter()
    # a comparison Applitools passed votes too (PASSED-PAGES-FETCHED): a run that passed every page has no diff
    for s in shots + (bundle.get("matching_captures") or []):
        if s.get("capture") in ("diff", "matching"):
            b, c = _host(s.get("baseline_url")), _host(s.get("checkpoint_url"))
            if b and c:
                votes[(b, c)] += 1
    if votes:
        return votes.most_common(1)[0][0]
    hosts = {_host(s.get(k)) for s in shots for k in ("url", "page_url", "baseline_url", "checkpoint_url")}
    hosts |= {_host(s.get("page_url") or s.get("url")) for s in bundle.get("step_statuses") or []}
    hosts.discard("")
    if len(hosts) == 1:
        h = next(iter(hosts))
        return (h, h)
    return None


def clean_env(env):
    """The environment the server starts with: no APPLITOOLS_* from the shell.

    A key exported in the shell shadows .env and writes are then refused with 403, so the server
    must read its keys from .env alone."""
    return {k: v for k, v in env.items() if not k.startswith("APPLITOOLS_")}


def free_port(start=DEFAULT_PORT):
    for p in range(start, start + 50):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise LaunchError(f"No free port from {start} to {start + 49}.")


def build_cmd(bundle, prod, mig, out, check_links=True, offline=False, layout_threshold=None, kept_threshold=None):
    """The menu's build. `check_links` (File › Open and fetch) checks the run's links live once, when never checked
    (LINKS-PROBE-ON-OPEN); Finalize passes False: it embeds what the reviewer saw, never a new check.
    `offline` is the Make screen's "Read the run from Applitools: No", applied to the review page.
    `layout_threshold` is passed on as --layout-threshold when given (it beats the threshold
    stored in Settings); `kept_threshold`, the page's own threshold carried across a rebuild, as --layout-threshold-kept
   ."""
    return ([sys.executable, os.path.join("src", "demo_page.py"), bundle,
             "--production", prod, "--migrated", mig, "-o", out, "--fetch-clean"]
            + (["--check-links"] if check_links else []) + (["--offline"] if offline else [])
            + (["--layout-threshold", str(layout_threshold)] if layout_threshold is not None else [])
            + (["--layout-threshold-kept", str(kept_threshold)]
               if kept_threshold is not None and layout_threshold is None else []))


def page_layout_threshold(page_dir):
    """The Layout drift threshold the review page in `page_dir` was built at (its data's layout.threshold), so a rebuild
    into the same directory keeps it; None when no page is there or it says none."""
    try:
        with open(os.path.join(page_dir, "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        a, z = "/*__DATA__*/", "/*__END__*/"
        data = json.loads(html[html.index(a) + len(a):html.index(z)])
    except (OSError, ValueError):
        return None
    return stored_layout_threshold(data)


def stored_layout_threshold(data):
    """The Layout drift threshold page data `data` holds, when the build would take it (a whole number, at least
    layout_drift.MIN_THRESHOLD); else None, and a rebuild takes the build's default."""
    lay = data.get("layout") if isinstance(data, dict) else None
    n = lay.get("threshold") if isinstance(lay, dict) else None
    return n if isinstance(n, int) and not isinstance(n, bool) and n >= layout_drift.MIN_THRESHOLD else None


def serve_cmd(page_dir, port):
    return [sys.executable, os.path.join("src", "demo_serve.py"), page_dir, "--port", str(port)]


def _run(cmd, env=None):
    """The build, from HEAD's src/ when this is a git checkout (SERVE-FROM-HEAD), else from the files shipped."""
    return head_build.run(cmd, ROOT, env, check=False).returncode


def _spawn(cmd, env, log):
    with open(log, "ab") as fh:
        p = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=fh, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, **proc_compat.group_kwargs())
    return p.pid


def _wait_up(port, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.3)
    return False


def _open_url(url):
    proc_compat.open_path(url)


def _state_path(out_dir, prefix):
    return os.path.join(out_dir, f".review-{prefix}.json")


def running(out_dir, prefix):
    """The URL of this run's review page if its server is still up, else None."""
    try:
        st = json.load(open(_state_path(out_dir, prefix)))
    except (OSError, ValueError):
        return None
    # The port alone is not proof: a dead server's record outlives it, and another run's
    # server can take the port (one run opened another run's page).
    try:
        if proc_compat.windows():             # os.kill(pid, 0) on Windows is TerminateProcess, not a probe
            if not proc_compat.pid_alive_windows(st["pid"]):
                raise ProcessLookupError(st["pid"])
        else:
            os.kill(st["pid"], 0)
    except ProcessLookupError:
        _forget(out_dir, prefix)
        return None
    except (PermissionError, KeyError, TypeError):
        pass
    with socket.socket() as s:
        s.settimeout(0.5)
        return f"http://127.0.0.1:{st['port']}/" if s.connect_ex(("127.0.0.1", st["port"])) == 0 else None


def stop(out_dir, prefix):
    """Stop this run's server. True if one was running."""
    try:
        st = json.load(open(_state_path(out_dir, prefix)))
    except (OSError, ValueError):
        return False
    try:
        proc_compat.kill_pid(st["pid"])
    except (OSError, KeyError, TypeError):
        return False
    finally:
        _forget(out_dir, prefix)
    return True


def _forget(out_dir, prefix):
    try:
        os.remove(_state_path(out_dir, prefix))
    except OSError:
        pass


def stop_others(out_dir, keep_prefix):
    """Stop every other run's server, so the one review page is always at the one address.

    A second run opened on a second port in a second tab, and the tab he was
    looking at still showed the first run. One page at a time, at one address, is the fix."""
    stopped = []
    for name in sorted(os.listdir(out_dir)):
        if name.startswith(".review-") and name.endswith(".json"):
            prefix = name[len(".review-"):-len(".json")]
            if prefix != keep_prefix and stop(out_dir, prefix):
                stopped.append(prefix)
    return stopped


def _who(key):
    """A serving record's key in the reader's words: `run 1a2b3c4d`, or `run 1a2b3c4d (file analyze-2026-09-29)`."""
    prefix, _, suffix = key.partition("--")
    return f"run {prefix} (file {suffix})" if suffix else f"run {prefix}"


def launch(bundle_path, out_dir, ask=None, say=print, offline=False, layout_threshold=None):
    """Build the review page for this bundle, serve it, open it. Returns its URL. The build is at `layout_threshold`
    when given, else at the threshold the page already there was built at, else the build's default.

    `ask(question, default)` returns the person's answer ("" or the default accepts it)."""
    ask = ask or (lambda q, d: (input(f"  {q} [{d}] ").strip() or d))
    # Keyed by the FILE, never the run's 8 characters : one run can have several files, each
    # builds a different page, and a server for one of them is never reused for another. A plain
    # run-<p>-bundle.json keys as <p>, the name every record before MENUFILE used.
    name = os.path.basename(bundle_path)
    key = bundle_key(name)
    up = running(out_dir, key)
    if up:
        say(f"  Already serving {name}: {up}")
        _open_url(up)
        return up
    with open(bundle_path) as fh:
        bundle = json.load(fh)
    hosts = infer_hosts(bundle)
    if hosts is None:
        say("  This run does not say which site is which, so please tell me.")
        prod = ask("Production (the baseline) host, e.g. www.example.com:", "")
        mig = ask("Migrated (the checkpoint) host, e.g. staging.example.com:", "")
        if not prod or not mig:
            raise LaunchError("Both hosts are needed to build the review page.")
    else:
        prod, mig = hosts
        say(f"  Production: {prod}\n  Migrated:   {mig}" if prod != mig
            else f"  One site in this run: {prod} (Baseline against Checkpoint)")
        if ask("Press Enter to accept these, or type e to change them:", "") == "e":
            prod = ask("Production host:", prod) or prod
            mig = ask("Migrated host:", mig) or mig
    page = os.path.join(out_dir, f"review-{key}")
    for other in stop_others(out_dir, key):
        say(f"  Stopped the review page for {_who(other)}; this one takes its place.")
    say(f"\n  Building the review page from {name} …\n")
    was = page_layout_threshold(page)
    kept = was if layout_threshold is None else None   # Yields to the stored one
    if _run(build_cmd(bundle_path, prod, mig, page, offline=offline, layout_threshold=layout_threshold, kept_threshold=kept)) != 0:
        raise LaunchError("The review page could not be built; the lines above say why.")
    try:
        import link_seen
    except ImportError:
        link_seen = None
    if link_seen is not None:
        try:
            link_seen.promote(page, os.path.join(ROOT, "images"))
        except (OSError, ValueError) as exc:     # a fault is a message (tui.py handles LaunchError), never a traceback
            raise LaunchError(f"The review page was built but its link-issues record could not be stored: {exc}")
    import demo_serve   # the rebuild says when it changed the threshold, as the page's rebuilds do
    said = demo_serve.layout_threshold_changed(was, page_layout_threshold(page))
    if said:
        say(f"  {said}")
    # A server stopped a moment ago can hold the port for a few seconds; wait for the one
    # address rather than drift to the next port, so the page is always where it was.
    end = time.time() + 6
    while (port := free_port()) != DEFAULT_PORT and time.time() < end:
        time.sleep(0.3)
    log = os.path.join(out_dir, f".review-{key}.log")
    pid = _spawn(serve_cmd(page, port), clean_env(os.environ), log)
    if not _wait_up(port):
        raise LaunchError(f"The server did not start; see {log}.")
    json.dump({"pid": pid, "port": port, "page": page, "bundle": name}, open(_state_path(out_dir, key), "w"))
    url = f"http://127.0.0.1:{port}/"
    say(f"\n  Review page is up: {url}\n  Press File › Save locked copy… in the page when reviewers are done.")
    _open_url(url)
    return url
