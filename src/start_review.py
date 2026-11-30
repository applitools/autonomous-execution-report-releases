"""Start a packaged review on this computer: ask for an Applitools key once, check it can see the run, serve the
page, open the browser. `Start Review.command` / `Start Review.bat` run this with the system python3.

Stdlib only, and it imports nothing but api.py beside it: a package holds only its own files (package_review.py).
The small helpers below are copied from review_launch.py rather than imported from it, for that reason.

The key is asked for with hidden typing and kept in `.env` beside the launchers, mode 600, in the format the
`review` script writes. What Applitools answers to a refused key is never shown: an Applitools error body can carry
the request line, key included, so a refusal is said by its code alone.
"""
import getpass
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import api  # noqa: E402

DEFAULT_PORT = 8765
EYES = "https://eyes.applitools.com"
TRIES = 3


def clean_env(env):
    """The environment the server starts with: no APPLITOOLS_* from the shell, which would shadow .env."""
    return {k: v for k, v in env.items() if not k.startswith("APPLITOOLS_")}


def free_port(start=DEFAULT_PORT):
    for p in range(start, start + 50):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise RuntimeError(f"No free port from {start} to {start + 49}.")


def _wait_up(port, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.3)
    return False


def page_dir(root):
    """The one review-<run> folder in the package."""
    found = sorted(d for d in os.listdir(root)
                   if d.startswith("review-") and os.path.isfile(os.path.join(root, d, "index.html")))
    if len(found) != 1:
        raise RuntimeError("This folder does not hold exactly one review; unzip the package again.")
    return os.path.join(root, found[0])


def first_target(page):
    with open(os.path.join(page, "notes-targets.json")) as fh:
        t = json.load(fh)
    return (t[0]["batch"], t[0]["session"]) if t else None


def write_env(path, account, key, write_key):
    """`.env` as the `review` script writes it, readable by this user alone."""
    body = f"APPLITOOLS_API_KEY={key}\nAPPLITOOLS_ACCOUNT_ID={account}\n"
    if write_key:
        body += f"APPLITOOLS_WRITE_KEY={write_key}\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(body)
    os.chmod(path, 0o600)


_REFUSED = {
    401: "Applitools did not accept this key. Check that you copied the whole key, with nothing added.",
    403: "Applitools accepted this key, but it has no permission to read test results. Use a key with read "
         "and write permission (an execute-only key cannot read).",
    404: "Applitools does not show this run to this key: the key belongs to a team that cannot see the run, "
         "or the account id names another account. Use a key from the team that ran the test, and check "
         "the account id.",
}


def key_status(account, key, batch, session, base=None):
    """The HTTP status Applitools answers when this key reads one of the run's steps (an int), or, when it could not
    be reached, the failure's type name (a str). Never the answer's body; the URL (it carries the key) is never
    returned or logged. The core both check_key and the Settings dialog's Test phrase ."""
    url = (f"{(base or EYES).rstrip('/')}/api/sessions/batches/{urllib.parse.quote(batch)}/"
           f"{urllib.parse.quote(session)}?{urllib.parse.urlencode({'accountId': account, 'apiKey': key})}")
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            r.read()
            return r.status
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code
    except (urllib.error.URLError, OSError) as exc:
        return type(exc).__name__


def check_key(account, key, batch, session, base=None):
    """None when this key can read one of the run's steps, else one plain sentence. Never the answer's body."""
    code = key_status(account, key, batch, session, base)
    if not isinstance(code, int):
        return (f"Applitools could not be reached ({code or 'no answer'}). Check this computer's internet "
                "connection, then start again.")
    if 200 <= code < 300:
        return None
    return _REFUSED.get(code, f"Applitools answered HTTP {code} when asked for this run. "
                              "Try again in a minute.")


def ask_details(input_fn, getpass_fn, say):
    say("\n  The first time, this needs your Applitools account id and API key. They stay on this computer.")
    say("  Account id: the accountId= value in any Applitools address you open for this test.")
    account = input_fn("  Account id: ").strip()
    say("  API key: from Applitools, My API key. Use one with read and write permission.")
    key = getpass_fn("  API key (typing is hidden): ").strip()
    write = getpass_fn("  A separate write key? Press Enter to use the same key: ").strip()
    return account, key, write or key


def serve(page, env):
    """Run this package's server on the page until it stops (Ctrl-C, or the window closes). Returns its exit code."""
    port = free_port()
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "demo_serve.py"), page, "--port", str(port)], env=env)
    try:
        if not _wait_up(port):
            print("\n  The review could not be started; the lines above say why.")
            p.terminate()
            return 1
        url = f"http://127.0.0.1:{port}/"
        print(f"\n  The review is open in your browser: {url}\n  Keep this window open while you work; "
              "close it (or press Ctrl-C) to stop.")
        webbrowser.open(url)
        return p.wait()
    except KeyboardInterrupt:
        p.terminate()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
        return 0


def main(root=None, input_fn=input, getpass_fn=getpass.getpass, say=print, serve=serve, base=None):
    root = os.path.abspath(root or os.path.dirname(HERE))
    env_path = os.path.join(root, ".env")
    try:
        page = page_dir(root)
        target = first_target(page)
    except (RuntimeError, OSError, ValueError, KeyError) as exc:
        say(f"\n  {exc}" if isinstance(exc, RuntimeError) else
            "\n  This review's files are incomplete; unzip the package again.")
        return 1
    for _ in range(TRIES):
        # Settings > .env, never the shell : resolved into a copy, so the server, which
        # resolves its own keys from the same two files, is started from the shell-free environment as before
        env = clean_env(os.environ)
        src = api.resolve_env(root, env)
        if not os.path.exists(env_path) and not (env.get("APPLITOOLS_API_KEY") and env.get("APPLITOOLS_ACCOUNT_ID")):
            try:
                account, key, write = ask_details(input_fn, getpass_fn, say)
            except (EOFError, KeyboardInterrupt):
                say("\n  Stopped.")
                return 1
            if not account or not key:
                say("\n  Both the account id and the key are needed.")
                continue
            write_env(env_path, account, key, write)
            env = clean_env(os.environ)
            src = api.resolve_env(root, env)
        for k in ("APPLITOOLS_API_KEY", "APPLITOOLS_WRITE_KEY"):
            api.register_key(env.get(k))
        if not env.get("APPLITOOLS_API_KEY") or not env.get("APPLITOOLS_ACCOUNT_ID"):
            msg = "The saved details are incomplete."
        elif target is None:
            msg = None                       # a run with no Applitools step to read: nothing to check against
        else:
            msg = check_key(env["APPLITOOLS_ACCOUNT_ID"], env["APPLITOOLS_API_KEY"], *target,
                            base=base or env.get("APPLITOOLS_SERVER_URL"))
        if msg is None:
            say("\n  Your key can see this run. Starting the review …")
            return serve(page, clean_env(os.environ))
        if "could not be reached" in msg:
            say(f"\n  {api.redact(msg)}")
            return 1                         # the key may be fine; do not throw it away
        if src.get("APPLITOOLS_API_KEY") == "Settings" and env.get("APPLITOOLS_ACCOUNT_ID"):
            # §6: a refused Settings key never locks the reader out, and never costs them .env
            say(f"\n  The key set in Settings was refused by Applitools: {api.redact(msg)}")
            try:
                clear = input_fn("\n  Clear the key set in Settings and check again? (y/N) ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                clear = ""
            if clear.startswith("y"):
                api.write_settings(root, clear=["APPLITOOLS_API_KEY"])
                continue
            say(f"\n  Starting the review anyway. Notes cannot be read from Applitools until the key is fixed in "
                f"Settings ({api.SETTINGS_AT}).")
            return serve(page, clean_env(os.environ))
        say(f"\n  {api.redact(msg)}")
        if os.path.exists(env_path):
            os.remove(env_path)              # a refused .env key is not kept
        try:
            input_fn("\n  Press Enter to type your account id and key again (or close this window to stop). ")
        except (EOFError, KeyboardInterrupt):
            return 1
    say("\n  Stopped after three tries. Check the key with whoever sent you this review.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
