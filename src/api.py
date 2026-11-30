"""Transport for the Applitools Autonomous API.

One HTTP client for both the fetcher and the menu. Nothing in this module prints.

Two properties of this API drive the design:

- Credentials travel ONLY as the `apiKey` query parameter. Header auth (X-Eyes-Api-Key,
  Api-Key, Authorization: Bearer) returns 401 on every route tried, documented and
  undocumented. So the key is in every request line.
- Error bodies interpolate the request line, key included. So every error string must be
  redacted before it reaches a log, a message or a traceback.
"""
import contextlib
import http.client
import os
import json
import socket
import sys
import time
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://autonomous.applitools.com/api"

_MESSAGES = {
    401: "The API key was not accepted. Check APPLITOOLS_API_KEY.",
    403: "The key is valid but lacks permission for this. It is most likely an "
         "execute-only key; reading results needs a key with 'read'.",
    404: "That route or record does not exist.",
}


def explain(code):
    """One sentence per refusal code. Never a traceback, never a bare number."""
    return _MESSAGES.get(code, f"The request failed with HTTP {code}.")


# Where the page's Settings dialog lives, in the words every sentence about a key uses.
# The one spelling: the File | View | ? menus change this line and no sentence.
SETTINGS_AT = "Settings › Applitools keys…"


def key():
    k = os.environ.get("APPLITOOLS_API_KEY")
    if not k:
        sys.exit(f"APPLITOOLS_API_KEY is not set: set it in Settings ({SETTINGS_AT}) on the review page, or put it in "
                 ".env, or export it. It is never written to disk by this script.")
    return k


def load_env(path, environ=None):
    """Load APPLITOOLS_* variables from a KEY=VALUE file, the file WINNING over the environment for every variable
    it holds. Returns the NAMES loaded, never values.

    One rule for every caller (ENV-WINS, 10-05): ~/.zshrc exporting an old team's keys must not decide which
    account a fetch reads or which key a note write uses (ENVWIN found the second: a stale shell
    APPLITOOLS_WRITE_KEY 403'd every note write while .env held the right one). Only `APPLITOOLS_*` names are taken:
    the file is a credential store, not a place to inject `PYTHONPATH` into three subprocesses.
    Empty values are skipped, because an empty key is not a key and `api.redact` treats it
    as none. Quotes are removed only as a matched pair.
    """
    environ = os.environ if environ is None else environ
    loaded = []
    if not os.path.exists(path):
        return loaded
    # utf-8-sig: Windows Notepad may save .env with a byte-order mark, which would hide the first name.
    with open(path, encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip().removeprefix("export ").strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if not key.startswith("APPLITOOLS_") or not value:
                continue
            environ[key] = value
            loaded.append(key)
    return loaded


SETTINGS_FILE = ".env.settings"
#: the only names read from .env.settings : a hand-added APPLITOOLS_SERVER_URL there would
#: redirect every call while the dialog showed nothing
SETTINGS_NAMES = ("APPLITOOLS_API_KEY", "APPLITOOLS_WRITE_KEY", "APPLITOOLS_ACCOUNT_ID")
SETTINGS_KEYS = ("APPLITOOLS_API_KEY", "APPLITOOLS_WRITE_KEY")
MIN_KEY = 8                       # package_review.MIN_SECRET; repeated here so a package's server needs no import
_SETTINGS_LOCK = threading.Lock()


def _settings_values(env_dir):
    """{name: value} of the three dialog names in .env.settings; any other line is ignored."""
    got = {}
    load_env(os.path.join(env_dir, SETTINGS_FILE), got)
    return {k: v for k, v in got.items() if k in SETTINGS_NAMES}


def resolve_env(env_dir, environ=None):
    """Apply `.env` then `.env.settings` (three names only) onto `environ`, so per variable Settings > .env > what
    `environ` held. Returns {name: "Settings" | ".env" | "the shell"} for every APPLITOOLS_* name it now holds --
    names and sources only, never a value. Every reader applies both files in this order, so Settings always wins
    without a carried-down marker."""
    environ = os.environ if environ is None else environ
    src = {k: "the shell" for k, v in environ.items() if k.startswith("APPLITOOLS_") and v}
    for k in load_env(os.path.join(env_dir, ".env"), environ):
        src[k] = ".env"
    for k, v in _settings_values(env_dir).items():
        environ[k] = v
        src[k] = "Settings"
    return src


def write_settings(env_dir, set=None, clear=()):  # noqa: A002 -- the spec's own word
    """Change .env.settings: `set` {name: value}, `clear` [names]. Written whole through a 0600 temp file and
    os.replace, under one lock. Refusals raise ValueError naming the variable, never the value."""
    set = dict(set or {})
    path = os.path.join(env_dir, SETTINGS_FILE)
    clean = {}
    for name in list(set) + list(clear):
        if name not in SETTINGS_NAMES:
            raise ValueError(f"{name} cannot be set in Settings.")
    for name, value in set.items():
        if not isinstance(value, str):   # Fable F-m3: never stringified (a number, a list, null), refused by name
            raise ValueError(f"{name} is not text; paste the key or account id as it is.")
        value = value.strip()
        if "\n" in value or "\r" in value:
            raise ValueError(f"{name} holds a line break; paste it on one line.")
        if not value:
            raise ValueError(f"{name} is empty; use Clear to remove it.")
        if name in SETTINGS_KEYS and len(value) < MIN_KEY:
            raise ValueError(f"{name} is too short to be an Applitools key.")
        clean[name] = value
    with _SETTINGS_LOCK:
        if os.path.islink(path):
            raise ValueError(f"{SETTINGS_FILE} is a link; Settings will not write through it.")
        now = _settings_values(env_dir)
        for name in clear:
            now.pop(name, None)
        now.update(clean)
        fd, tmp = tempfile.mkstemp(dir=env_dir, prefix=SETTINGS_FILE + ".", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as fh:
                for name in SETTINGS_NAMES:
                    if name in now:
                        fh.write(f"{name}={now[name]}\n")
            os.replace(tmp, path)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
    return sorted(now)


_LIVE_KEYS = set()


def register_key(key_value):
    """Tell redact about a key that will never appear in the environment.

    The console holds a second key, prompted for with getpass so that it is never
    written to disk -- and therefore never in os.environ. redact discovered its key
    from the environment alone, so that second key passed through untouched. Since
    /api/accounts and 404 bodies echo the request line back and call puts the key in
    the URL, an error string carries it by the ordinary path, not an exotic one.

    Registration lasts the process lifetime and nothing here is persisted.
    """
    if key_value:
        _LIVE_KEYS.add(key_value)


def forget_key(key_value):
    """Stop masking a key that was refused and will never be sent again.

    Registration lasting the process lifetime is a liability for a value that came from a
    prompt: a stray keystroke registers "y", and redact then mangles unrelated output.
    Only a caller that has established the key is dead may call this, and only after the
    error string carrying it has already been built.
    """
    _LIVE_KEYS.discard(key_value)


def redact(text):
    """Mask every live key (registered, or the API, read or write key in the environment) in both the raw and
    percent-encoded forms.

    call puts the key through urlencode, so a key containing + / or = arrives
    percent-encoded; matching only the raw form would let the encoded one through, and an
    encoded key is trivially decodable. An empty key is treated as no key, because
    str.replace("", ...) matches every character boundary.
    """
    text = str(text)
    forms = set()
    for k in _LIVE_KEYS | {os.environ.get(v) for v in ("APPLITOOLS_API_KEY", "APPLITOOLS_READ_KEY",
                                                       "APPLITOOLS_WRITE_KEY")}:
        if k:
            forms |= {k, urllib.parse.quote_plus(k), urllib.parse.quote(k)}
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, "<APIKEY>")
    return text


RETRYABLE_HTTP = frozenset({408, 429, 500, 502, 503, 504})
RETRIES = {"attempted": 0, "recovered": 0}
_sleep = time.sleep
on_attempt = None       # Callable[[], None] | None: called before EVERY attempt (the fetch's lock heartbeat)
_WHAT = []


def reset_retries():
    RETRIES.update(attempted=0, recovered=0)


@contextlib.contextmanager
def doing(what):
    _WHAT.append(what)
    try:
        yield
    finally:
        _WHAT.pop()


def _kind(exc):
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timeout"
    if isinstance(exc, (urllib.error.URLError, ConnectionError, http.client.RemoteDisconnected,
                        http.client.IncompleteRead, ValueError)):
        return "connection"
    return None


def reason_of(exc):
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return f"http_{code}"
    return getattr(exc, "kind", None) or _kind(exc) or "connection"


def _retryable(exc):
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code in RETRYABLE_HTTP
    return _kind(exc) is not None


def _wait(exc, default):
    hdrs = getattr(exc, "headers", None)
    if getattr(exc, "code", None) in (429, 503) and hdrs is not None:
        try:
            return min(30, max(0, int(hdrs.get("Retry-After"))))
        except (TypeError, ValueError):
            pass
    return default


def retrying(do, attempts=3, waits=(2, 8)):
    for i in range(1, attempts + 1):
        if on_attempt is not None:
            on_attempt()
        try:
            out = do()
        except Exception as exc:
            if i == attempts or not _retryable(exc):
                raise
            RETRIES["attempted"] += 1
            what = _WHAT[-1] if _WHAT else "a request"
            print(redact(f"  retrying ({i + 1} of {attempts}): {what} \u2014 {reason_of(exc)}"), file=sys.stderr)
            _sleep(_wait(exc, waits[min(i - 1, len(waits) - 1)]))
            continue
        if i > 1:
            RETRIES["recovered"] += 1
        return out


class ApiError(Exception):
    def __init__(self, code, detail="", kind=None):
        self.code = code
        self.kind = kind
        self.detail = redact(detail)
        super().__init__(explain(code) if code else redact(detail))


def call(path, params=None, method="GET", timeout=60, key_value=None, json_body=None):
    """`key_value`, not `key` -- `key` is the module function above and a parameter of
    that name would shadow it. Omitted, the key comes from the environment exactly as
    before; supplied, it is the one that reaches the URL, which is what lets a caller
    route a read and an execute to different keys."""
    q = dict(params or {})
    q["apiKey"] = key_value or key()
    url = f"{BASE}/{path}?{urllib.parse.urlencode(q)}"

    def once():
        data = None if json_body is None else json.dumps(json_body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data is not None else {})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            ctype = r.headers.get("Content-Type", "")
        return json.loads(body.decode("utf-8")) if "json" in ctype else body
    try:
        return retrying(once, attempts=3 if method == "GET" else 1)     # a POST (execute) is never retried
    except urllib.error.HTTPError as exc:
        raise ApiError(exc.code, str(exc)) from None
    except Exception as exc:
        raise ApiError(None, f"{type(exc).__name__}: {exc}", kind=_kind(exc)) from None


def paginate(path, params=None, limit=50, max_pages=10, key_value=None, state=None):
    """Yield items across pages.

    The live endpoint pages by an OPAQUE CURSOR. A page answers `{"items": [...],
    "page_num": N, "next": {"cursor_dir": "next", "cursor_val": "<base64>"}}`, and the
    next page is asked for by sending `cursor_val` AND `cursor_dir` back. `next` carries
    no `page_num`, and a `page_num` REQUEST parameter is IGNORED -- the server answers
    page one again. Verified against the live account 2026-09-22 over three pages (15
    distinct runs, strictly descending `started_at`) and under three parameter variants
    (bare, with order/order_by, with page_num in the request): `next` never once carried
    a `page_num`.

    This reverses the 2026-09-20 move to `next.page_num`, which was made on a report of a
    cursor loop that never advanced. A cursor loop that sends `cursor_val` without
    `cursor_dir` does replay page one forever -- the defect was the missing parameter,
    not the cursor. That replay is guarded directly below: a cursor this walk has already
    sent ends it, because a page served twice is duplicate rows presented as more runs.

    max_pages is a guard, not a preference: this account already has more than 50 runs and
    an unbounded follow is a hang with no feedback.

    `state`, when a dict is given, is filled as the walk proceeds with `pages`, `complete`
    and `reason`. It is how a caller learns the walk stopped short, and it is not
    decoration: a truncated read that reads as a complete one is how a list comes to
    claim an account it never finished reading. Being a generator, `state` is only
    meaningful once the caller has consumed the items.

    `key_value` threads through to `call` unchanged. It is not a new decision:
    ruled that a caller may route a read and an execute to different keys and gave
    `call` the parameter to do it; this wrapper simply did not pass it on, so every
    paged read fell back to the environment regardless of what the caller routed.
    """
    q = dict(params or {})
    q["limit"] = limit
    if state is None:
        state = {}
    state.update({"pages": 0, "complete": False, "reason": None, "last_items": 0})
    sent = set()
    for _ in range(max_pages):
        page = call(path, q, key_value=key_value)
        state["pages"] += 1
        state["last_items"] = len(page.get("items", []))
        for item in page.get("items", []):
            yield item
        nxt = page.get("next")
        if not isinstance(nxt, dict):
            # No `next` at all is the last page, and the only way this walk is complete.
            state["complete"] = True
            return
        cursor = nxt.get("cursor_val")
        if cursor is None:
            state["reason"] = ("a page's `next` carried no cursor_val, so the walk could "
                               "not be continued")
            return
        if cursor in sent:
            state["reason"] = ("the server returned a cursor this walk had already sent, "
                               "so the next page would repeat one already read")
            return
        sent.add(cursor)
        q["cursor_val"] = cursor
        q["cursor_dir"] = nxt.get("cursor_dir") or "next"
    state["reason"] = f"the walk stopped at the max_pages guard ({max_pages})"


REVIEWER_STAMPS = ("lastUpdatedBy", "lastUpdatedAt", "createdAt")
# The nine arrays Applitools keeps under a step's `annotations` (fetch_run.ANNOTATION_GROUPS, demo_serve.GROUPS).
ANNOTATION_GROUPS = ("ignore", "layout", "strict", "content", "dynamic",
                     "remarks", "floating", "mismatching", "accessibility")


def _holds_a_region(anns):
    return isinstance(anns, dict) and any(isinstance(v, list) and v for v in anns.values())


def staged_entry(sess, index):
    """The step's appOutputResolution entry when a reviewer has staged one, else None.

    Staged means TOUCHED, not "holds annotations": measured read-only on one run's raw step-executions
    (2026-10-09), a step nobody staged has no entry at all, every entry present carries lastUpdatedBy and
    createdAt, and an entry a reviewer emptied holds nine EMPTY groups (isChanged true). So an entry
    counts when it holds a region, or carries a reviewer stamp AND an `annotations` dict; an unstamped
    empty one does not. A stamp with no annotations dict is an unmeasured shape: it must
    over-report (show the baseline), never under-report, so it does not count. Nor does a stamp over an
    annotations dict holding none of the nine groups: a reviewer's emptied set holds the nine
    groups, empty; a dict with no group key is unmeasured, and over-reports."""
    outs = (sess or {}).get("appOutputResolution") or []
    aor = outs[index] if index < len(outs) else None
    anns = aor.get("annotations") if isinstance(aor, dict) else None
    if isinstance(anns, dict) and (_holds_a_region(anns) or (any(aor.get(k) for k in REVIEWER_STAMPS)
                                                             and any(g in anns for g in ANNOTATION_GROUPS))):
        return aor
    return None


def removed_ids(sess, index):
    """The ids the step's appOutputResolution entry names in removedAnnotations (whether or not it counts as staged):
    a baseline note so named was withdrawn by a reviewer and is never live."""
    outs = (sess or {}).get("appOutputResolution") or []
    aor = outs[index] if index < len(outs) else None
    removed = aor.get("removedAnnotations") if isinstance(aor, dict) else None
    return {a.get("id") for g in (removed.values() if isinstance(removed, dict) else ()) if isinstance(g, list)
            for a in g if isinstance(a, dict) and a.get("id")}


def step_annotations(sess, index):
    """The step's notes and regions: the reviewer's staged set (appOutputResolution) when one is staged
    -- even an emptied one, so a delete reads back as a delete -- else the baseline's own
    (expectedAppOutput), where an unresolved step's bugs live until someone stages a change (
    one run), less any note the entry's removedAnnotations names (a new dict; the session is never
    altered). The ONE rule: the fetcher (annotations_from) and the review server (demo_serve
    read_step, so Refresh AND the write/read-back) both call it. It lives here, not in fetch_run,
    because a packaged review ships api.py and not fetch_run.py."""
    aor = staged_entry(sess, index)
    if aor is not None:
        anns = aor.get("annotations")
        return anns if isinstance(anns, dict) else {}
    outs = (sess or {}).get("expectedAppOutput") or []
    base = outs[index] if index < len(outs) else None
    anns = base.get("annotations") if isinstance(base, dict) else None
    if not isinstance(anns, dict):
        return {}
    gone = removed_ids(sess, index)       # The page and the fetcher both drop a withdrawn baseline note
    if not gone:
        return anns
    return {g: ([a for a in v if not (isinstance(a, dict) and a.get("id") in gone)] if isinstance(v, list) else v)
            for g, v in anns.items()}
