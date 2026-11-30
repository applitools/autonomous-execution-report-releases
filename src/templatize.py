#!/usr/bin/env python3
"""Turn raw URLs into the `{baseurl}` / `{fileextension}` form Autonomous parameterises over.

    python3 src/templatize.py urls.csv

    https://staging.example.com/us/en/ivs/resources
      ->  https://{baseurl}/us/en/ivs/resources{fileextension}


One page served by a migration exists at two URLs — `www.example.com/x.html` and
`…aem.live/x` — and Autonomous expresses that as ONE row parameterised over two base URLs
and an extension variable. Templatizing is therefore a fan-IN: the count of rows this
produces is smaller than the count of URLs pasted in, and a row that already covers a
pasted URL is reported as covered rather than appended a second time.

Two things this module refuses to guess.

**The trailing slash.** `/us/en/ent/` has no extension and ends in a separator.
Templatizing it naively gives `/us/en/ent/{fileextension}`, which resolves on the `.html`
arm to `/us/en/ent/.html` — almost certainly a 404, and a 404 in a migration run reports as
a migration defect. That is the exact class of false finding this project already corrected
once. The product owner ruled on 2026-09-21: **strip it**. The ruling is applied, and every row it
touched carries a note saying so, because a resolved ambiguity that leaves no trace is
indistinguishable from a guess.

**The extension variable's name.** This repo writes `{fileextension}`; the base-URL dataset
names its column `extension`. Those are different namespaces — a template variable and a CSV
header — but the name Autonomous actually binds lives in the `-defs` API and cannot be
settled from a bundle, because bundles carry resolved URLs. So it is a parameter with a
default, never a constant baked into a string.
"""

import argparse
import sys
import urllib.parse
from dataclasses import dataclass, field

#: The marker the base-URL dataset uses for a host that serves no extension. `?` is
#: correct for the AEM arm and is not a typo — see base-urls.csv.
NO_EXTENSION = "?"

DEFAULT_VARIABLE = "fileextension"

BASEURL_TOKEN = "{baseurl}"


@dataclass
class Row:
    """One template, and every raw URL that folded onto it."""
    template: str
    sources: list = field(default_factory=list)
    note: str = None


@dataclass
class Plan:
    rows: list = field(default_factory=list)
    base_urls: list = field(default_factory=list)
    already_covered: list = field(default_factory=list)


def infer_extension(paths):
    """The extension this host serves, inferred from its own paths.

    A host that serves `.html` anywhere is an `.html` host: a bare path is expressible
    against an `.html` base (the variable simply binds to `.html`), whereas an `.html` path
    is not expressible against a bare one.
    """
    return ".html" if any(p.endswith(".html") for p in paths) else NO_EXTENSION


def template_path(path, extension, variable=DEFAULT_VARIABLE):
    """Strip the host's extension from one path and append the extension variable."""
    if path.endswith(".html"):
        path = path[: -len(".html")]
    elif path.endswith("/") and path != "/":
        # The product owner's ruling. `/us/en/ent/` -> `/us/en/ent{fileextension}`.
        path = path.rstrip("/")
    return f"{path}{{{variable}}}"


def _is_templatized(line):
    return BASEURL_TOKEN in line


def _split(url):
    """-> (host, path), rejecting anything that is not a plain http(s) page URL."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"not an http(s) URL: {url!r}")
    if not parts.netloc:
        raise ValueError(f"no host in URL: {url!r}")
    if parts.query or parts.fragment:
        # Truncating silently would put a URL in the test that is not the URL pasted.
        raise ValueError(f"URL carries a query or fragment, which a template cannot express: {url!r}")
    return parts.netloc, parts.path or "/"


def _lines(source):
    for raw in source:
        line = raw.strip()
        if line and not line.startswith("#"):
            yield line


def plan(urls, variable=DEFAULT_VARIABLE):
    """Fold raw URLs into template rows, plus the base-URL rows the dataset needs."""
    lines = list(_lines(urls))
    templatized = [ln for ln in lines if _is_templatized(ln)]
    raw = [ln for ln in lines if not _is_templatized(ln)]

    parsed = [(url,) + _split(url) for url in raw]          # validates every URL first

    by_host = {}
    for _, host, path in parsed:
        by_host.setdefault(host, []).append(path)
    base_urls = [(host, infer_extension(paths)) for host, paths in by_host.items()]
    extension_of = dict(base_urls)

    out = Plan()
    index = {}
    for line in templatized:                                 # pre-existing rows come first
        row = Row(template=line)
        out.rows.append(row)
        index[line] = row

    for url, host, path in parsed:
        template = f"https://{BASEURL_TOKEN}{template_path(path, extension_of[host], variable)}"
        row = index.get(template)
        if row is None:
            row = Row(template=template)
            out.rows.append(row)
            index[template] = row
        else:
            out.already_covered.append(url)
        row.sources.append(url)
        if path.endswith("/") and path != "/":
            row.note = "trailing slash stripped; ends `/` in the source"

    out.base_urls = base_urls
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("source", help="file of raw URLs, one per line (`-` for stdin)")
    ap.add_argument("--variable", default=DEFAULT_VARIABLE,
                    help=f"extension variable name (default: {DEFAULT_VARIABLE})")
    args = ap.parse_args(argv)

    handle = sys.stdin if args.source == "-" else open(args.source)
    with handle as fh:
        try:
            p = plan(fh, variable=args.variable)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    for host, ext in p.base_urls:
        print(f"base url: {host}, {ext}")
    for row in p.rows:
        print(row.template + (f"    # {row.note}" if row.note else ""))
    for url in p.already_covered:
        print(f"already covered: {url}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
