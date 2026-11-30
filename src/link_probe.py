"""The Links lane's live check: the only part of this tool that requests the customer's own sites (spec
the design notes). Applitools does not check links; this is ours.

Each unique http(s) target, without its fragment, is asked once: HEAD, and any HEAD that does not answer 2xx is
confirmed with GET (body abandoned after the headers), whose code is the one recorded. A 5xx GET is retried once; a
429 waits for Retry-After (capped at 30 s) and is retried once. Up to 5 redirects are followed and the final URL
recorded; a sixth is "too many redirects". 8 at once, 10 s each. No cookies, no credentials, never the Applitools key.
Loopback, private, link-local and unspecified addresses -- and the review server's own port -- are refused, judged on
the address the name resolves to, on every hop of a redirect; the request then goes to that same checked address,
never to a fresh lookup.

The answers are stored as images/<run>/link-checks.json; `link_lane.reading` reads them. The fetcher and the
resolver are injectable, so every test passes fakes and nothing in the tests touches the network.
"""

import concurrent.futures
import datetime
import email.utils
import http.client
import ipaddress
import json
import os
import socket
import ssl
import time
from urllib.parse import urlsplit

import link_lane

FILE = "link-checks.json"
MAX_REDIRECTS = 5
RETRY_AFTER_CAP = 30
WORKERS = 8
TIMEOUT = 10
REDIRECTS = (301, 302, 303, 307, 308)
USER_AGENT = "autonomous-execution-report link check"


class FetchError(Exception):
    """A request that got no HTTP answer: kind is "timeout", "dns", "tls" or "refused"."""

    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


class _Stop(Exception):
    """A target this check will not request further: "refused address", "too many redirects", "not http"."""

    def __init__(self, error):
        super().__init__(error)
        self.error = error


# --- addresses ----------------------------------------------------------------------------------------------------

def refused_address(ip):
    """Loopback, private, link-local or unspecified -- an IPv4-mapped IPv6 address judged as its IPv4 address."""
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return True
    if getattr(a, "ipv4_mapped", None):
        a = a.ipv4_mapped
    return a.is_loopback or a.is_private or a.is_link_local or a.is_unspecified


def resolve(host, port):
    """Every address the name resolves to now."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        raise FetchError("dns")
    return list(dict.fromkeys(i[4][0] for i in infos))


# --- the real request ---------------------------------------------------------------------------------------------

def _canonical(url, base=None):
    """The one reading of a URL the lane uses too (link_lane.canonical_url), without its fragment; None when it is
    not an http(s) URL a browser would open. The check judges and requests exactly this string."""
    got = link_lane.canonical_url(url, base)
    return got[0] if got else None


def _ip_literal(host):
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return None


def request_headers(url):
    """The only headers a check sends: no Cookie, no Authorization, no Applitools key."""
    # the Host header is the canonical host (and port), the one that was judged -- never a raw netloc's reading
    host = urlsplit(_canonical(url) or "").netloc
    if not host:
        raise _Stop("not http")
    return {"Host": host, "User-Agent": USER_AGENT, "Accept": "*/*"}


class _Conn(http.client.HTTPConnection):
    def __init__(self, host, address, port, timeout):
        super().__init__(host, port, timeout=timeout)
        self._address = address

    def connect(self):
        self.sock = socket.create_connection((self._address, self.port), self.timeout)


class _TLSConn(http.client.HTTPSConnection):
    def __init__(self, host, address, port, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._address = address

    def connect(self):
        sock = socket.create_connection((self._address, self.port), self.timeout)
        # the certificate is checked against the name, while the socket goes to the checked address
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def http_fetch(method, url, address, timeout):
    """One request to `address` (already checked) for `url`, redirects not followed: (status, headers lower-cased).
    The body is never read."""
    url = _canonical(url)
    if url is None:
        raise _Stop("not http")
    sp = urlsplit(url)
    https = sp.scheme == "https"
    port = sp.port or (443 if https else 80)
    conn = (_TLSConn if https else _Conn)(sp.hostname, address, port, timeout)
    path = sp.path or "/"
    if sp.query:
        path += "?" + sp.query
    try:
        conn.request(method, path, headers=request_headers(url))
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}
    except (socket.timeout, TimeoutError):
        raise FetchError("timeout")
    except ssl.SSLError:
        raise FetchError("tls")
    except socket.gaierror:
        raise FetchError("dns")
    except (OSError, http.client.HTTPException):
        raise FetchError("refused")
    finally:
        conn.close()


# --- one target ---------------------------------------------------------------------------------------------------

def _retry_after(value, now):
    try:
        s = float(value)
    except (TypeError, ValueError):
        try:
            when = email.utils.parsedate_to_datetime(value)
            s = (when - now()).total_seconds()
        except (TypeError, ValueError, IndexError):
            s = 0
    return max(0, min(RETRY_AFTER_CAP, s))


def _chain(method, url, fetch, resolve_, timeout, serve_port):
    """(status, headers, final URL) after following up to MAX_REDIRECTS redirects; every hop's host resolved and its
    addresses judged before it is requested."""
    cur, hops = url, 0
    while True:
        sp = urlsplit(cur)
        if sp.scheme not in ("http", "https") or not sp.hostname:
            raise _Stop("not http")
        port = sp.port or (443 if sp.scheme == "https" else 80)
        name = sp.hostname.lower()
        if (serve_port and port == serve_port) or name == "localhost" or name.endswith(".localhost"):
            raise _Stop("refused address")
        literal = _ip_literal(name)
        # an IP literal is its own address: judged on itself, never on what a resolver says about it
        addrs = [literal] if literal else resolve_(name, port)
        if not addrs or any(refused_address(a) for a in addrs):
            raise _Stop("refused address")
        status, headers = fetch(method, cur, addrs[0], timeout)
        loc = (headers or {}).get("location")
        if status in REDIRECTS and loc:
            hops += 1
            if hops > MAX_REDIRECTS:
                raise _Stop("too many redirects")
            cur = _canonical(loc, cur)
            if cur is None:
                raise _Stop("not http")
            continue
        return status, headers or {}, cur


def _one(url, fetch, resolve_, sleep, now, timeout, serve_port):
    def go(method):
        try:
            return _chain(method, url, fetch, resolve_, timeout, serve_port), None
        except FetchError as e:
            return None, e.kind
        except _Stop as e:
            return None, e.error

    got, err = go("HEAD")
    if got and 200 <= got[0] < 300:
        status, final = got[0], got[2]
    elif err == "refused address":
        status, final = None, None
    else:
        got, err = go("GET")
        if got and 500 <= got[0] < 600:
            got, err = go("GET")
        elif got and got[0] == 429:
            sleep(_retry_after(got[1].get("retry-after"), now))
            got, err = go("GET")
        status, final = (got[0], got[2]) if got else (None, None)
    return {"status": status, "final": final, "error": None if got else err, "checked_at": now().isoformat()}


# --- the check ----------------------------------------------------------------------------------------------------

def _now():
    return datetime.datetime.now().astimezone().replace(microsecond=0)


def _http_targets(urls):
    return list(dict.fromkeys(c for c in (_canonical(u) for u in urls) if c))


def targets(page_result):
    """The targets one page_links result asks the check for: every http(s) anchor of both sides, once."""
    return link_lane.probe_targets(page_result.get("production") or [], page_result.get("migrated") or [])


def check(urls, fetch=None, resolve=None, sleep=time.sleep, now=None, serve_port=None, workers=WORKERS,
          timeout=TIMEOUT):
    """{url: {"status", "final", "error", "checked_at"}} for each unique http(s) URL in `urls` (fragment dropped,
    mailto/tel never asked), `workers` at once. `fetch(method, url, address, timeout) -> (status, headers)` and
    `resolve(host, port) -> [address]` default to the real network."""
    fetch = fetch or http_fetch
    resolve_ = resolve or globals()["resolve"]
    now = now or _now
    todo = _http_targets(urls)
    out = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {u: pool.submit(_one, u, fetch, resolve_, sleep, now, timeout, serve_port) for u in todo}
        for u in todo:
            out[u] = futs[u].result()
    return out


def _offset(dt):
    s = dt.strftime("%z")
    return f"{s[:3]}:{s[3:]}" if s else "+00:00"


EARLIER_CAP = 6   # answers kept per link beyond the current one: the oldest, then the newest EARLIER_CAP - 1


def merged(doc, results, checked_from):
    """The stored doc with `results` merged in. Each asked URL takes the new answer and its previous current answer
    joins `earlier` (over the cap: index 0 stays, then the newest EARLIER_CAP - 1). With `checked_from` this is a
    run-wide check: the file-level `checked_from`/`utc_offset` are set and every entry's `later` is cleared. With None
    it is a Verify: the stored `checked_from` stays and each written entry is marked `later: True`. URLs not in
    `results` stay as stored."""
    doc = doc or {}
    out = {k: v for k, v in doc.items() if k != "results"}
    old = {u: dict(e) for u, e in (doc.get("results") or {}).items()}
    if checked_from is not None:
        out["checked_from"] = checked_from.isoformat()
        out["utc_offset"] = _offset(checked_from)
        for e in old.values():
            e.pop("later", None)
    for u, new in results.items():
        e = {k: v for k, v in new.items() if k not in ("earlier", "later")}
        prev = old.get(u)
        earlier = list(prev.get("earlier") or []) if prev else []
        if prev:
            earlier.append({k: v for k, v in prev.items() if k not in ("earlier", "later")})
        if len(earlier) > EARLIER_CAP:
            earlier = earlier[:1] + earlier[-(EARLIER_CAP - 1):]
        if earlier:
            e["earlier"] = earlier
        if checked_from is None:
            e["later"] = True
        old[u] = e
    out["results"] = old
    return out


def store(run_dir, results, checked_from=None):
    """Write images/<run>/link-checks.json atomically: the stored doc merged with `results` (see `merged`); the path."""
    os.makedirs(run_dir, exist_ok=True)
    path = os.path.join(run_dir, FILE)
    doc = merged(load(run_dir), results, checked_from)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)
    return path


def run_check(urls, run_dir, fetch=None, **kw):
    """Check `urls` and store the answers in `run_dir` through the merge; the path written."""
    now = kw.get("now") or _now
    start = now()
    return store(run_dir, check(urls, fetch, **kw), start)


def load(run_dir):
    """The stored check, or None when this run was never checked (every target then reads "not probed")."""
    path = os.path.join(run_dir, FILE)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)
