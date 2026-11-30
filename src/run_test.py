"""File › Run Test… (spec the design notes): the form a served page draws, built
from the test EXECUTION (its definition id and the values this result ran with), the DEFINITION (names, secrets,
defaults, page templates) and the open bundle (which value each site's URLs used). Pure: no network, no key."""
import collections
import json
import re

import api

_URL = re.compile(r"^https?://([^/?#]+)", re.I)


def run_urls(bundle):
    seen, out = set(), []
    def walk(o):
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, str):
            m = _URL.match(o)
            h = m.group(1).lower() if m else ""
            if m and h != "applitools.com" and not h.endswith(".applitools.com") and o not in seen:
                seen.add(o)
                out.append(o)
    walk(bundle)
    return out


def _names(tpl):
    return re.findall(r"\{(\w+)\}", tpl)


def site_param(templates):
    heads = {re.match(r"^https?://\{(\w+)\}", t).group(1) if re.match(r"^https?://\{(\w+)\}", t) else None
             for t in templates}
    return heads.pop() if len(heads) == 1 and None not in heads else None


def _regex(tpl, site):
    out, pos = "^", 0
    for m in re.finditer(r"\{(\w+)\}", tpl):
        out += re.escape(tpl[pos:m.start()])
        out += f"(?P<{m.group(1)}>[^/]+)" if m.group(1) == site else f"(?P<{m.group(1)}>.*?)"
        pos = m.end()
    return re.compile(out + re.escape(tpl[pos:]) + "$")


def site_values(templates, urls, site):
    counts = collections.defaultdict(lambda: collections.defaultdict(collections.Counter))
    hosts = []
    urls = [u.split("#", 1)[0] for u in urls]
    for tpl in templates:
        names = _names(tpl)
        if site not in names:
            continue
        twice = {n for n in names if names.count(n) > 1}
        try:
            rx = _regex(tpl, site) if not twice else None
        except re.error:
            rx = None
        for u in urls:
            if rx is None:
                m = re.match(r"^https?://([^/]+)", u)
                if m and re.match(r"^https?://\{" + site + r"\}", tpl) and _host_fits(tpl, u):
                    hosts.append(m.group(1))
                continue
            m = rx.match(u)
            if not m:
                continue
            host = m.group(site)
            hosts.append(host)
            for n, v in m.groupdict().items():
                if n != site:
                    counts[host][n][v] += 1
    out = {}
    for h in dict.fromkeys(hosts):
        vals = {}
        for n, c in counts[h].items():
            top = c.most_common(2)
            if len(top) == 1 or top[0][1] > top[1][1]:
                vals[n] = top[0][0]
        out[h] = vals
    return out


def _host_fits(tpl, u):
    """A template the matcher cannot read still names its hosts: the URL's path starts with the template's literal
    path up to its first non-site parameter."""
    lit = re.sub(r"^https?://\{\w+\}", "", tpl).split("{")[0]
    return re.sub(r"^https?://[^/]+", "", u).startswith(lit)


def form(bundle, execution, definition, prod, mig):
    """The form, or api.ApiError when anything the two reads hold is not the shape Applitools documents (the 502 words)."""
    try:
        return _form(bundle, execution, definition, prod, mig)
    except (AttributeError, TypeError, KeyError, ValueError, IndexError) as exc:
        raise api.ApiError(None, f"the test's parameters are malformed ({type(exc).__name__})")


def _form(bundle, execution, definition, prod, mig):
    names = ((((definition.get("resource") or {}).get("data") or {}).get("signature") or {}).get("parameters")) or []
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise TypeError("parameters")
    res, d = definition.get("resource") or {}, (definition.get("resource") or {}).get("data") or {}
    names = list(names)
    defs = {p["resource"]["name"]: p["resource"] for p in res.get("parameter_defs") or [] if p.get("resource")}
    ran = ((execution.get("resource") or {}).get("parameter_values")) or {}
    dflt = ((d.get("defaultRunSettings") or {}).get("parameter_values")) or {}
    secret = {n for n in names if (defs.get(n) or {}).get("is_secret")}
    fields = [{"name": n, "type": (defs.get(n) or {}).get("type", "string"), "secret": n in secret,
               "value": "" if n in secret else str(ran.get(n, dflt.get(n, "")))} for n in names]
    templates = [p.get("page") for p in d.get("pages") or [] if p.get("page")]
    site = site_param(templates)
    options = []
    if site and site not in secret:
        pairs = site_values(templates, run_urls(bundle), site)
        for side, host in (("migrated", mig), ("production", prod)):
            if host:
                options.append({"side": side, "host": host,
                                "values": {k: v for k, v in (pairs.get(host) or {}).items() if k not in secret}})
    return {"exec_id": (execution.get("metadata") or {}).get("id"),
            "def_id": (execution.get("resource") or {}).get("testsuite_def_id"),
            "name": res.get("name") or d.get("name"), "fields": fields, "site": site,
            "options": options, "templates": templates}


def body_for(f, values):
    names = [x["name"] for x in f["fields"]]
    for n in values:
        if n not in names:
            raise ValueError(f"unknown: {n}")
    for n in names:
        if n not in values:
            raise ValueError(f"missing: {n}")
    for n in names:
        if values[n] is None:
            raise ValueError(f"missing: {n}")
        if isinstance(values[n], (list, dict)):
            raise ValueError(f"{n} must be a single value, not a list or an object.")
        if not str(values[n]).strip():                      # a secret is a field like any other: empty means no run
            raise ValueError(f"empty: {n}")
    return {"parameter_values": {n: str(values[n]).strip() for n in names}}


def first_url(f, values):
    if not f.get("templates"):
        return ""
    secret = {x["name"] for x in f["fields"] if x["secret"]}
    return re.sub(r"\{(\w+)\}", lambda m: "•••" if m.group(1) in secret else str(values.get(m.group(1), "")),
                  f["templates"][0])
