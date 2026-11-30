#!/usr/bin/env python3
"""Derive the production → migrated URL pairing from both sitemaps.

    python3 src/pair_urls.py \
        --production https://www.example.com/sitemap.xml \
        --migrated   https://staging.example.com/sitemap.xml \
        -o url-pairs.csv

Spec: the design notes, and
review finding R11.

Why this module exists at all: the "49 migrated / 57 not" headline was produced last
session by an ad-hoc crawl that left no script behind and **capped sub-sitemaps at 20**.
Both numbers were therefore lower bounds, and a lower bound is the wrong thing to say to
a customer — a page the crawl never looked at is indistinguishable, in the output, from a
page that genuinely was not migrated. The crawl here is deliberately uncapped, and the
pairing rule is a pure function so it can be re-derived and tested without the network.

The pairing rule, verified against both sitemaps: *the migrated path is the production
path with `.html` removed*, and `/x/index.html` maps to `/x`. The migration changes the
path, not only the host, so a `{baseurl}` substitution cannot express it.
"""

import argparse
import csv
import gzip
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


def _localname(tag):
    """Sitemaps carry a default namespace; compare on the local name only."""
    return tag.rsplit("}", 1)[-1]


def _safe_xml(payload):
    """Refuse a sitemap that declares a DTD, before any parser sees it.

    XXE and billion-laughs both need a DTD, and a sitemap has no legitimate use for one.
    The crawl reads XML from hosts we do not control, so this is refused deliberately
    rather than left to `ElementTree`, which happens to raise on an undefined entity but
    does not promise to. Cheaper and tighter than taking a `defusedxml` dependency for
    one call site.
    """
    if isinstance(payload, bytes) and payload[:2] == b"\x1f\x8b":
        payload = gzip.decompress(payload)     # some sites serve sitemapN.xml.gz
    text = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else payload
    if "<!DOCTYPE" in text[:4096]:        # XML spells DOCTYPE in caps; no folding needed
        raise ValueError("sitemap declares a DOCTYPE; refusing to parse it")
    return text


def _http_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "pair-urls/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def sitemap_urls(url, fetch=None):
    """Every page URL reachable from `url`, following sitemapindex nesting.

    There is **no cap** on how many sub-sitemaps are followed. That is the whole point:
    a capped crawl shortens the production side silently, and every page past the cap is
    then reported as having no migrated equivalent — inventing migration findings.
    """
    fetch = fetch or _http_get
    return _walk(url, fetch, set())


def _walk(url, fetch, seen):
    if url in seen:                       # a malformed index may cycle
        return []
    seen.add(url)

    root = ET.fromstring(_safe_xml(fetch(url)))
    kind = _localname(root.tag)
    out = []

    for entry in root:
        for child in entry:
            if _localname(child.tag) != "loc" or not (child.text or "").strip():
                continue
            loc = child.text.strip()
            if kind == "sitemapindex":
                out += _walk(loc, fetch, seen)
            elif kind == "urlset":
                out.append(loc)

    return out


def migrated_path(path):
    """The production path as it appears on the migrated host."""
    if path.endswith("/index.html"):
        return path[: -len("/index.html")] or "/"
    if path.endswith(".html"):
        return path[: -len(".html")]
    return path


def in_scope(paths, prefixes):
    """The paths under any of `prefixes`, matched on path segments, not characters.

    The scope is the denominator of every count this module produces, so it is an
    explicit input. One production sitemap measured carries 334,554 URLs, overwhelmingly
    generated surgeon-locator pages: unscoped, "no migrated equivalent" reads 334,504
    and means nothing. Segment matching keeps `/us/enterprise` out of `/us/en`.
    """
    return [p for p in paths
            if any(p == pre or p.startswith(pre.rstrip("/") + "/") for pre in prefixes)]


def pair_paths(production, migrated):
    """Split the production side into paired and unpaired, and name the leftovers.

    `migrated_only` is reported rather than discarded: a page present only on the
    migrated host may be a *rename* of a production page, which would make the
    corresponding production page a false 'not migrated'. See
    """
    available = set(migrated)
    pairs, production_only, claimed = [], [], set()

    for path in production:
        target = migrated_path(path)
        if target in available:
            pairs.append({"page_path": path,
                          "production_path": path,
                          "migrated_path": target})
            claimed.add(target)
        else:
            production_only.append(path)

    return {
        "pairs": pairs,
        "production_only": production_only,
        "migrated_only": [m for m in migrated if m not in claimed],
    }


# --- the I/O shell ---------------------------------------------------------------

def _paths_of(urls):
    return [urllib.parse.urlsplit(u).path or "/" for u in urls]


def _origin(url):
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--production", required=True, help="production sitemap.xml URL")
    ap.add_argument("--migrated", required=True, help="migrated sitemap.xml URL")
    ap.add_argument("-o", "--output", default="url-pairs.csv")
    ap.add_argument("--scope", action="append", metavar="PREFIX", required=True,
                    help="path prefix to compare within, repeatable (e.g. --scope /us/en). "
                         "Required: it is the denominator of every count printed here.")
    ap.add_argument("--unmatched", metavar="CSV",
                    help="also write the in-scope production pages that have no "
                         "migrated equivalent")
    args = ap.parse_args()

    prod_origin, migr_origin = _origin(args.production), _origin(args.migrated)

    prod_all = _paths_of(sitemap_urls(args.production))
    migr_all = _paths_of(sitemap_urls(args.migrated))
    prod = in_scope(prod_all, args.scope)
    migr = in_scope(migr_all, args.scope)
    print(f"scope: {' '.join(args.scope)}", file=sys.stderr)
    print(f"production sitemap: {len(prod)} in scope of {len(prod_all)} total",
          file=sys.stderr)
    print(f"migrated sitemap:   {len(migr)} in scope of {len(migr_all)} total",
          file=sys.stderr)

    result = pair_paths(prod, migr)

    with open(args.output, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["production_url", "migrated_url", "page_path"])
        for p in result["pairs"]:
            w.writerow([prod_origin + p["production_path"],
                        migr_origin + p["migrated_path"],
                        p["page_path"]])

    if args.unmatched:
        with open(args.unmatched, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["production_url", "page_path"])
            for path in result["production_only"]:
                w.writerow([prod_origin + path, path])

    print(f"paired:          {len(result['pairs'])}", file=sys.stderr)
    print(f"production only: {len(result['production_only'])}", file=sys.stderr)
    print(f"migrated only:   {len(result['migrated_only'])}"
          f"{' ' + ', '.join(result['migrated_only']) if result['migrated_only'] else ''}",
          file=sys.stderr)
    print(f"wrote {args.output}", file=sys.stderr)


if __name__ == "__main__":
    main()
