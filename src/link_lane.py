"""The Links lane's pure half: every link on each side of a page, read from Applitools' cached DOM capture, paired by
mapped target and named where the migrated page differs (spec the design notes
§1, with §2's Read and Side rule applied to a link check's stored answers). Nothing here touches the network: the
link check itself is `link_probe`, and its answers arrive here as the `checks` mapping ({url: entry}) it stored.

Applitools does not check links. This lane is ours and every issue it makes says so by its source (page links, link
check), never by Applitools' name.

A side is the run's production host (the old site) or its new host, read from a URL's host, never from an Applitools
arm's name: on one run the baseline arm carries the migrated host on 3 of 12 diff records.
"""

import difflib
import json
import re
import unicodedata
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from link_rules import DEFAULTS, apply_rule, usable

NO_TEXT = "(no text)"
LITERAL_SCHEMES = ("mailto:", "tel:")

OLD_SITE = "Link points to the old site"
CHANGED = "Link target changed"
ASSET = "Asset path rewritten by the migration"
ANOTHER = "Link now points to another site"
EXT_CHANGED = "Link to another site changed"
MISSING = "Link missing on migrated"
ADDED = "Link added on migrated"
# LINK-ELEMENT-WORDS (one run): a production link missing on migrated whose address migrated still
# links from another element (a cover image and a LEARN MORE anchor to one PDF, only the anchor kept) names the element
# that lost its link; the issue is kept. ELEMENTS is every element word collect can give a link.
ELEMENTS = ("Image", "Button", "Heading", "Image and text", "Text")
NO_LONGER = "{} no longer a link on migrated (the page still links this address)"
# LINK-EXT-FLAG (10-07): a pair equal only but for a file extension, an issue only with the page's
# "Ignore link extensions" turned off (extOnly); its own words, so it groups apart from Link target changed
EXT_FILE = "Link file extension changed"
# in-page links ("#x", the migration adds footnote links #fn-N "and we have to catch them"); collect
# still drops them, so pairing, counts and the link check are as before, and jumps reads them on their own
JUMP_NOTHING = "Link jumps to nothing on the page"
JUMP_NUMBER = "Footnote link number does not match its reference"
JUMPS_ADDED = "In-page links added on migrated"
JUMPS_MISSING = "In-page links missing on migrated"

BASIS = {1: "paired by target", 2: "paired by target", 3: "paired by link text", 4: "paired by target",
         5: "paired by position"}
CHECKED_LIVE = "Checked live"


def _dp():
    # one visibility rule and one frame list with the text lane (dom_text_units); imported late, so demo_page may
    # import this module without a cycle at load time
    import demo_page
    return demo_page


# --- Collect ------------------------------------------------------------------------------------------------------

def norm_label(s):
    """NFKC, lower case, whitespace folded: a CSS text-transform is not in the capture (191 of 436 pairs on one run
    differ only in case), so case is never compared. Every comparison and key uses this; the page prints the label as
    captured."""
    return " ".join(unicodedata.normalize("NFKC", s or "").split()).lower()


_SCHEME = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.\-]*):")
_SPECIAL = {"http": 80, "https": 443}
# WHATWG forbidden host code points (after percent-decoding), plus the C0 controls and DEL
_FORBIDDEN_HOST = set(" #%/:<>?@[\\]^|\x7f") | {chr(c) for c in range(0x20)}


def _ipv4_part(p):
    if p[:2] in ("0x", "0X"):
        return int(p[2:] or "0", 16) if re.fullmatch(r"[0-9a-fA-F]*", p[2:]) else None
    if len(p) > 1 and p[0] == "0":
        return int(p[1:], 8) if re.fullmatch(r"[0-7]+", p[1:]) else None
    return int(p) if re.fullmatch(r"[0-9]+", p) else None


def _host(host):
    """A WHATWG host, canonical: an IPv6 literal compressed in brackets; an IPv4 address (decimal, octal, hex and
    shorthand all read as a browser reads them: 2130706433, 0x7f.0.0.1, 0177.0.0.1 and 127.1 are 127.0.0.1); else a
    domain percent-decoded, lower-cased, IDNA'd to ASCII, one trailing dot dropped. None when a browser would refuse
    it."""
    import ipaddress
    if host.startswith("["):
        if not host.endswith("]"):
            return None
        try:
            v = int(ipaddress.IPv6Address(host[1:-1]))
        except ValueError:
            return None
        # WHATWG serialisation: eight hextets, the first longest run of two or more zero hextets as "::" -- never
        # Python's dotted tail (::ffff:127.0.0.1 is [::ffff:7f00:1], as a browser prints it)
        h = [(v >> (16 * (7 - i))) & 0xFFFF for i in range(8)]
        best, run = (0, 0), None
        for i, x in enumerate(h + [1]):
            if x == 0 and i < 8:
                run = run if run is not None else i
            elif run is not None:
                if i - run > best[1] - best[0] and i - run > 1:
                    best = (run, i)
                run = None
        hx = [format(x, "x") for x in h]
        if best[1] - best[0] > 1:
            return "[" + ":".join(hx[:best[0]]) + "::" + ":".join(hx[best[1]:]) + "]"
        return "[" + ":".join(hx) + "]"
    host = unquote(host)
    if not host or any(c in _FORBIDDEN_HOST for c in host):
        return None
    try:
        host = host.encode("idna").decode("ascii") if not host.isascii() else host
    except UnicodeError:
        return None
    host = host.lower()
    parts = host.split(".")
    if len(parts) > 1 and parts[-1] == "":
        parts = parts[:-1]
    if parts and (re.fullmatch(r"[0-9]+", parts[-1]) or re.fullmatch(r"0[xX][0-9a-fA-F]*", parts[-1])):
        nums = [_ipv4_part(x) for x in parts]          # the host ends in a number: it is an IPv4 address or nothing
        if len(nums) > 4 or any(n is None for n in nums) or any(n > 255 for n in nums[:-1]) \
                or nums[-1] >= 256 ** (5 - len(nums)):
            return None
        v = nums[-1] + sum(n << (8 * (3 - i)) for i, n in enumerate(nums[:-1]))
        return str(ipaddress.IPv4Address(v))
    host = ".".join(parts)
    return host if host and all(parts) else None


def canonical_url(href, base=None):
    """THE one reading of a link, for the lane and the live check alike (security rider 10-06): (url, fragment) as a
    browser (WHATWG URL) would navigate to it, or None when it is not an http(s) URL a browser would open. Leading and
    trailing C0/space stripped, tab/CR/LF removed anywhere, "\\" read as "/" for http(s), "http:/x" with any number
    of slashes read as host x (unless it is relative to a same-scheme base), scheme and host lower-cased, the host
    canonical (_host), user:password dropped (the host is what follows the last "@"), a default port dropped, a bare
    trailing "#" or "?" dropped, the fragment returned apart. The live check requests exactly the url returned."""
    s = re.sub(r"[\t\n\r]", "", (href or "").strip("".join(chr(c) for c in range(0x21))))
    m = _SCHEME.match(s)
    if m and m.group(1).lower() not in _SPECIAL:
        return None
    if m is None:
        if base is None:
            return None
        b = canonical_url(base)
        if b is None:
            return None
        bscheme = b[0].split(":", 1)[0]
        s = s.replace("\\", "/")
        if s.startswith("//"):
            s = f"{bscheme}:{s}"
        else:
            s = urljoin(b[0], s)
            if not s.startswith(("http://", "https://")):
                return None
    else:
        scheme, rest = m.group(1).lower(), s[m.end():].replace("\\", "/")
        bscheme = (canonical_url(base) or ("",))[0].split(":", 1)[0] if base else ""
        if bscheme == scheme and not rest.startswith("//"):
            s = urljoin(canonical_url(base)[0], rest)
        else:
            s = f"{scheme}://{rest.lstrip('/')}"
    scheme, rest = s.split("://", 1)
    scheme = scheme.lower()
    end = min([i for i in (rest.find("/"), rest.find("?"), rest.find("#")) if i >= 0] or [len(rest)])
    authority, tail = rest[:end], rest[end:]
    authority = authority.rsplit("@", 1)[-1]
    port = None
    mm = re.fullmatch(r"(\[[^\]]*\]|[^:]*)(?::([0-9]*))?", authority)
    if not mm:
        return None
    if mm.group(2):
        port = int(mm.group(2))
        if port > 65535:
            return None
    host = _host(mm.group(1))
    if host is None:
        return None
    frag = ""
    if "#" in tail:
        tail, frag = tail.split("#", 1)
    path, _, query = tail.partition("?")
    netloc = host if port in (None, _SPECIAL[scheme]) else f"{host}:{port}"
    out = f"{scheme}://{netloc}{path or '/'}"
    if query:
        out += "?" + query
    return out, frag


def normalise_url(url):
    """(the URL every comparison and probe uses, its fragment for display): canonical_url, or the input itself when
    it is not an http(s) URL (a literal)."""
    return canonical_url(url) or (url, "")


def _strip(href):
    return (href or "").strip()


def _dropped(href):
    """href="", "#", a fragment-only "#x" (a jump within the page, out of scope) and javascript: are not links."""
    return href == "" or href.startswith("#") or href.lower().startswith("javascript:")


def _box(r):
    return [r.get("left") or 0, r.get("top") or 0, r.get("width") or 0, r.get("height") or 0] \
        if isinstance(r, dict) else None


def _positive(b):
    return b is not None and b[2] > 0 and b[3] > 0


def _inner(node, dp):
    """The anchor's own words, its first img alt and its inner text's boxes. Text under a hidden descendant is not
    the anchor's visible text."""
    words, alts, boxes = [], [], []

    def walk(n):
        if not isinstance(n, dict):
            return
        tag = n.get("tagName")
        up = tag.upper() if isinstance(tag, str) else None
        if up in dp.FRAME_TAGS or dp._hidden(n.get("style")):
            return
        if tag == "#text":
            t = " ".join(unicodedata.normalize("NFKC", n.get("text") or "").split())
            if t:
                words.append(t)
                for r in n.get("rects") or []:
                    b = _box(r)
                    if _positive(b):
                        boxes.append(b)
            return
        if up == "IMG":
            alt = " ".join(((n.get("attributes") or {}).get("alt") or "").split())
            if alt:
                alts.append(alt)
        for c in n.get("childNodes") or []:
            walk(c)

    for c in node.get("childNodes") or []:
        walk(c)
    return " ".join(words), alts, boxes


_BTN = re.compile(r"(^|[\s_-])(btn|button)($|[\s_-])", re.I)


def _is_button(n):
    a = n.get("attributes") or {}
    return str(n.get("tagName")).upper() == "BUTTON" or (a.get("role") or "").lower() == "button" \
        or bool(_BTN.search(a.get("class") or ""))


def _element(node, dp, words):
    """LINK-ELEMENT-WORDS: what the anchor is on the page, from its own subtree: a Button (the anchor or a
    descendant is a button -- <button>, role=button or a btn/button class), else a Heading (it holds an h1-h6), else
    an Image (an <img> and no words), Image and text (an <img> and words), else Text. "" when it has neither words nor an image."""
    if _is_button(node):
        return "Button"
    state = {"img": False, "button": False, "heading": False}

    def walk(n):
        if not isinstance(n, dict):
            return
        tag = n.get("tagName")
        up = tag.upper() if isinstance(tag, str) else None
        if up in dp.FRAME_TAGS or dp._hidden(n.get("style")):
            return
        state["img"] = state["img"] or up == "IMG"
        state["button"] = state["button"] or _is_button(n)
        state["heading"] = state["heading"] or bool(up and re.fullmatch(r"H[1-6]", up))
        for c in n.get("childNodes") or []:
            walk(c)

    for c in node.get("childNodes") or []:
        walk(c)
    if state["button"]:
        return "Button"
    if state["heading"]:
        return "Heading"
    if state["img"]:
        return "Image and text" if words else "Image"
    return "Text" if words else ""


def _base(dom, side_url, dp):
    """The first <base href> outside a frame, resolved against the side's URL; else the side's URL."""
    found = []

    def walk(n):
        if found or not isinstance(n, dict):
            return
        tag = n.get("tagName")
        up = tag.upper() if isinstance(tag, str) else None
        if up in dp.FRAME_TAGS:
            return
        if up == "BASE" and _strip((n.get("attributes") or {}).get("href")):
            found.append(_strip(n["attributes"]["href"]))
            return
        for c in n.get("childNodes") or []:
            walk(c)

    walk(dom)
    got = canonical_url(found[0], side_url) if found else None
    return got[0] if got else side_url


def collect(dom, side_url, scale=1.0):
    """Every <a> with an href outside IFRAME/FRAME/OBJECT/EMBED subtrees, in DOM order, as
    {i, href, url, frag, literal, label, nl, box, visible}. `side_url` is the diff record's URL on this side's host
    (never page.urls, which has no scheme); a <base href> is honoured. `visible` is exactly the text lane's rule, a
    hidden or position:fixed ancestor making the anchor not visible. `box` is in screenshot pixels (`scale` is the
    capture's pixel ratio); a zero-size anchor borrows its inner text's box, and with none `box` is None (drawn as
    not visible in the screenshot). mailto:/tel: are literal: compared as written, never a URL, never probed."""
    dp = _dp()
    if not isinstance(dom, dict) or not side_url:
        return []
    base = _base(dom, side_url, dp)
    out = []

    def walk(n, hidden):
        if not isinstance(n, dict):
            return
        tag = n.get("tagName")
        up = tag.upper() if isinstance(tag, str) else None
        if up in dp.FRAME_TAGS:
            return
        hidden = hidden or dp._hidden(n.get("style"))
        attrs = n.get("attributes") or {}
        if up == "A" and attrs.get("href") is not None:
            href = _strip(attrs.get("href"))
            if not _dropped(href):
                words, alts, boxes = _inner(n, dp)
                label = words or (alts[0] if alts else "") or " ".join((attrs.get("aria-label") or "").split()) \
                    or NO_TEXT
                got = None if href.lower().startswith(LITERAL_SCHEMES) else canonical_url(href, base)
                literal = got is None
                url, frag = got if got else (href, "")
                b = _box(n.get("rect"))
                if not _positive(b):
                    b = [min(x[0] for x in boxes), min(x[1] for x in boxes),
                         max(x[0] + x[2] for x in boxes) - min(x[0] for x in boxes),
                         max(x[1] + x[3] for x in boxes) - min(x[1] for x in boxes)] if boxes else None
                if b is not None:
                    b = [v * scale for v in b]
                out.append({"i": len(out), "href": href, "url": url, "frag": frag, "literal": literal,
                            "label": label, "nl": norm_label(label) if label != NO_TEXT else "",
                            "box": b, "visible": not hidden, "element": _element(n, dp, words)})
        for c in n.get("childNodes") or []:
            walk(c, hidden)

    walk(dom, False)
    return out


def side_urls(record, hosts):
    """{"prod": url, "mig": url} from a diff record's two URLs, each side the URL on its host -- never by arm."""
    prod, mig = (h.lower() for h in hosts)
    out = {"prod": None, "mig": None}
    for u in (record.get("baseline_url"), record.get("checkpoint_url")):
        h = (urlsplit(u or "").hostname or "").lower()
        if h == prod:
            out["prod"] = u
        elif h == mig:
            out["mig"] = u
    return out


# --- Map ----------------------------------------------------------------------------------------------------------

def _host_of(url):
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _slash(path):
    return path.rstrip("/") or "/"


# a file extension on the last segment: a letter, then up to four letters or digits ("v1.2" is not one)
_EXT = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,4}$")


def _site_path(path, defaults=DEFAULTS):
    """A path on either of the run's hosts as a site key: a trailing slash, the last segment's file extension and a
    last "index" segment dropped, the root "/" (LINK-BASE-URL: a file extension may be added or removed).
    Each of the three is one of the link rules' default switches (ext, slash, index); with all on this is today's key."""
    p = _slash(path) if defaults["slash"] else path
    head, _, last = p.rpartition("/")
    if defaults["ext"]:
        last = _EXT.sub("", last)
    if defaults["index"] and last == "index":
        return head or "/"
    return f"{head}/{last}" or "/"


def _strict_path(path):
    """LINK-EXT-FLAG: _site_path with the file extension KEPT -- a trailing slash and a bare last "index" segment
    dropped -- so two paths _site_path reads as one and this reads apart differ by an extension (or an index page's
    name, "/x/index.html" against "/x/") alone."""
    head, _, last = _slash(path).rpartition("/")
    return (head if last == "index" else f"{head}/{last}") or "/"


def mapped(url, hosts, side, strict=False, defaults=DEFAULTS):
    """A link's target as the other side should read it. A production target on the run's production host takes the
    new host; on either of the run's hosts the path is _site_path's ("/x.html", "/x/" and "/x/index.html" all read
    "/x"), so a link whose base URL alone changed is the same link (LINK-BASE-URL). Scheme is not part of a site
    key. Any other host is the URL itself; a literal is itself. `strict` keeps the extension (_strict_path), the key
    the page's "Ignore link extensions" turned off reads (LINK-EXT-FLAG): `strict` is the alias for
    defaults["ext"] off. `defaults` are the link rules' four default switches (link_rules.DEFAULTS)."""
    prod, mig = (h.lower() for h in hosts)
    if strict:
        defaults = {**defaults, "ext": False}
    site = lambda path: _site_path(path, defaults)  # noqa: E731
    if url.lower().startswith(LITERAL_SCHEMES) or not url.startswith(("http://", "https://")):
        return ("lit", url)
    sp = urlsplit(url)
    h = (sp.hostname or "").lower()
    path = sp.path or "/"
    if h == prod and side == "prod":
        return ("site", mig, site(path), sp.query)
    if h == mig or (h == prod and side == "mig"):
        return ("site", h, site(path), sp.query)
    return ("url", url)


def _key(link, hosts, side, defaults=DEFAULTS):
    return ("lit", link["url"]) if link["literal"] else mapped(link["url"], hosts, side, defaults=defaults)


# --- Pair ---------------------------------------------------------------------------------------------------------

def _area(b):
    return b[2] * b[3]


def _overlap(b1, b2):
    if not (_positive(b1) and _positive(b2)):
        return False
    w = min(b1[0] + b1[2], b2[0] + b2[2]) - max(b1[0], b2[0])
    h = min(b1[1] + b1[3], b2[1] + b2[3]) - max(b1[1], b2[1])
    return w > 0 and h > 0 and w * h >= 0.5 * min(_area(b1), _area(b2))


_APOS = str.maketrans({"\u2019": "'", "\u2018": "'", "\u02bc": "'", "\u2032": "'", "\u00b4": "'", "`": "'",
                       "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u2033": '"'})
_END = ".,;:!?\u2026\u3002 "


def loose_label(nl):
    """A norm_label as pair matches it once exact labels are paired (LINKPAIR, one run's "Let's find
    a doctor who can help." and "Let's find a doctor who can help" are one link): curly apostrophes and quotes read
    straight, and the punctuation ending the words is dropped. Words, their order and inner punctuation still count, so
    "Find a doctor" never pairs with "Find a doctor near you"; a label of punctuation alone is "" and pairs nothing."""
    return (nl or "").translate(_APOS).rstrip(_END)


def pair(production, migrated, hosts):
    """LINKS-PAIR-TARGET-FIRST: the visible links of the two sides paired in passes, each taking only what
    earlier ones left -- 1 order alignment on mapped target, 2 label + mapped target, 3 label (repeated labels in page
    order; 2 and 3 each take exact labels first, then loose_label), 4 mapped target, 5 boxes overlapping by half the smaller one's area. A URL never pairs with a literal.
    {"pairs": [{prod, mig, pass, basis}], "missing": [...], "added": [...], "visible": (production, migrated)}."""
    P = [l for l in production if l["visible"]]
    M = [l for l in migrated if l["visible"]]
    kp = [_key(l, hosts, "prod") for l in P]
    km = [_key(l, hosts, "mig") for l in M]
    pairs, used_p, used_m = [], set(), set()

    def take(i, j, n):
        pairs.append({"prod": P[i], "mig": M[j], "pass": n, "basis": BASIS[n]})
        used_p.add(i)
        used_m.add(j)

    sm = difflib.SequenceMatcher(None, kp, km, autojunk=False)
    for blk in sm.get_matching_blocks():
        for k in range(blk.size):
            take(blk.a + k, blk.b + k, 1)

    def greedy(n, match):
        for i in range(len(P)):
            if i in used_p:
                continue
            for j in range(len(M)):
                if j not in used_m and P[i]["literal"] == M[j]["literal"] and match(i, j):
                    take(i, j, n)
                    break

    lp, lm = [loose_label(l["nl"]) for l in P], [loose_label(l["nl"]) for l in M]
    greedy(2, lambda i, j: P[i]["nl"] and P[i]["nl"] == M[j]["nl"] and kp[i] == km[j])
    greedy(2, lambda i, j: lp[i] and lp[i] == lm[j] and kp[i] == km[j])
    greedy(3, lambda i, j: P[i]["nl"] and P[i]["nl"] == M[j]["nl"])
    # LINKPAIR: the same words but for an apostrophe's form or the punctuation that ends them, after
    # every exact label has paired
    greedy(3, lambda i, j: lp[i] and lp[i] == lm[j])
    greedy(4, lambda i, j: kp[i] == km[j])
    greedy(5, lambda i, j: _overlap(P[i]["box"], M[j]["box"]))
    # LINK-ELEMENT-WORDS: a pass that paired two links on target alone may have taken the wrong one of two
    # production links to one address (the cover image beside the LEARN MORE anchor); when an unpaired production link
    # to that address has the migrated link's own words, it is the partner and the other is the one left out
    for pr in pairs:
        if pr["pass"] in (1, 4) and pr["mig"]["nl"] and pr["prod"]["nl"] != pr["mig"]["nl"]:
            k = kp[P.index(pr["prod"])]
            for i in range(len(P)):
                if i not in used_p and kp[i] == k and P[i]["literal"] == pr["mig"]["literal"] \
                        and P[i]["nl"] == pr["mig"]["nl"]:
                    used_p.discard(P.index(pr["prod"]))
                    used_p.add(i)
                    pr["prod"] = P[i]
                    break
    pairs.sort(key=lambda p: (p["prod"]["i"], p["mig"]["i"]))
    return {"pairs": pairs,
            "missing": [P[i] for i in range(len(P)) if i not in used_p],
            "added": [M[j] for j in range(len(M)) if j not in used_m],
            "visible": (len(P), len(M))}


# --- Classify -----------------------------------------------------------------------------------------------------

def slug_pdf(segment):
    """A path segment as the migration slugs an asset's name: percent-decoded, lower-cased, every run of characters
    outside a-z0-9 one hyphen, leading and trailing hyphens dropped ("mild%20Patient%20Brochure_ESP.pdf" ->
    "mild-patient-brochure-esp-pdf")."""
    return re.sub(r"[^a-z0-9]+", "-", unquote(segment).lower()).strip("-")


def _asset_rewritten(prod_url, mig_url, hosts):
    pp, mp = urlsplit(prod_url).path, urlsplit(mig_url).path
    if not pp.lower().endswith(".pdf") or _host_of(prod_url) != hosts[0].lower():
        return False
    head, _, last = pp.rpartition("/")
    return mp == f"{head}/{slug_pdf(last)}"


def page_links_words(p, m, hosts, defaults=DEFAULTS):
    """The kind words for a paired production -> migrated link, or None when it is the same link. `defaults` are the
    link rules' default switches; pairing (pair) never reads them."""
    prod, mig = (h.lower() for h in hosts)
    if p["literal"] or m["literal"]:
        return None if p["url"] == m["url"] else EXT_CHANGED
    mh = _host_of(m["url"])
    if mh == prod:
        return OLD_SITE
    if mh == mig:
        if _key(p, hosts, "prod", defaults) == _key(m, hosts, "mig", defaults):
            return None
        return ASSET if defaults["asset"] and _asset_rewritten(p["url"], m["url"], hosts) else CHANGED
    if _host_of(p["url"]) == prod:
        return ANOTHER
    return None if p["url"] == m["url"] else EXT_CHANGED


def _parts(url, defaults):
    """(raw path, query, site path) of a URL, the site path being _site_path's key under the default switches."""
    sp = urlsplit(url)
    path = sp.path or "/"
    return path, sp.query, _site_path(path, defaults)


def prefill(prod_url, mig_url, hosts, defaults=DEFAULTS):
    """Make this a rule: the rule to offer for a Link target changed pair, computed here and stored on the
    issue. When the two site keys (default switches applied) end in the same last segment the pattern is production's
    path up to it + "/*" and the replacement the migrated path up to it + "/*"; otherwise the exact pair, `single`
    True (one link only). Returns None when a rule could not apply to this pair (production not on the run's
    production host, or the migrated target not on its new host: rules never reach other hosts). A path holding "*"
    cannot be a wildcard and is offered as an escaped regex."""
    if _host_of(prod_url) != hosts[0].lower() or _host_of(mig_url) != hosts[1].lower():
        return None
    pp, pq, pk = _parts(prod_url, defaults)
    mp, mq, mk = _parts(mig_url, defaults)
    if (pq == mq and pk.rpartition("/")[2] == mk.rpartition("/")[2] and pk != "/" and mk != "/"
            and "*" not in pk and "*" not in mk):
        return {"pattern": pk.rpartition("/")[0] + "/*", "replacement": mk.rpartition("/")[0] + "/*",
                "form": "wildcard", "match": "path", "single": False}
    both = pq != mq
    old, new = (pp + "?" + pq if pq else pp) if both else pp, (mp + "?" + mq if mq else mp) if both else mp
    if "*" in old or "*" in new or both:
        return {"pattern": re.escape(old), "replacement": new.replace("\\", "\\\\"), "form": "regex",
                "match": "path+query" if both else "path", "single": True}
    return {"pattern": old, "replacement": new, "form": "wildcard", "match": "path", "single": True}


def _direction(prod_path, has=lambda r: r != "/" and r.endswith("/")):
    """"dropped" when production's path has the feature (so the migrated one lost it), else "added"."""
    return "dropped" if has(prod_path) else "added"


def differs(prod_url, mig_url, hosts, defaults=DEFAULTS):
    """What differs between a Link target changed pair: the two site keys by path segment -- equal segment
    counts list each differing segment, the last named "page name", or "folder" when a path ends in "/"; unequal counts print both paths -- then each
    default rule that made a difference on this pair. {"text", "defaultsUsed"}."""
    pp, pq, pk = _parts(prod_url, defaults)
    mp, mq, mk = _parts(mig_url, defaults)
    ps, ms = pk.strip("/").split("/"), mk.strip("/").split("/")
    if pk == mk:
        text = f"What differs: query {pq} → {mq}" if pq != mq else "What differs: nothing in the path"
    elif len(ps) == len(ms):
        last = "folder" if pp.endswith("/") or mp.endswith("/") else "page name"
        bits = [f"{last if i == len(ps) - 1 else 'path segment'} {x} → {y}"
                for i, (x, y) in enumerate(zip(ps, ms)) if x != y]
        text = "What differs: " + ", ".join(bits)
    else:
        text = f"What differs: path {pk} → {mk}"
    # a default rule is named only where it made the two paths compare equal: the feature is on one side and not
    # the other (a side that keeps .html on both sides, .pdf/.pdf, x/ -> x/ gets no sentence)
    used = []
    if defaults["ext"]:
        pe, me = (_EXT.search(_slash(r).rpartition("/")[2]) for r in (pp, mp))
        pe, me = pe.group(0) if pe else "", me.group(0) if me else ""
        if pe != me:
            used.append(f"{pe} dropped: ignored by default rule File extensions" if pe
                        else f"{me} added: ignored by default rule File extensions")
    if defaults["slash"] and any(r != "/" and r.endswith("/") for r in (pp, mp)) \
            and (pp != "/" and pp.endswith("/")) != (mp != "/" and mp.endswith("/")):
        used.append(f"trailing slash {_direction(pp)}: ignored by default rule Trailing slash")
    if defaults["index"]:
        isidx = lambda r: (_EXT.sub("", _slash(r).rpartition("/")[2]) if defaults["ext"]
                           else _slash(r).rpartition("/")[2]) == "index"
        if isidx(pp) != isidx(mp):
            used.append(f"index page {_direction(pp, isidx)}: ignored by default rule index pages")
    return {"text": text, "defaultsUsed": used}


def rule_credit(p, m, hosts, rules, defaults=DEFAULTS):
    """The id of the first enabled rule that makes a paired link the same link, or None. A rule only ADDS a match
    it is tried alone on the ORIGINAL production path -- no chaining -- and only when the pair
    would otherwise read "Link target changed", the production target is on the run's exact production host, the
    migrated target on its new host and neither is a literal. The rewritten path is keyed as today (mapped, the
    default switches applied) and must equal the migrated key exactly, path and query. It judges addresses only: the
    link check is a separate source and a broken target stays an issue."""
    if not rules or p["literal"] or m["literal"] or page_links_words(p, m, hosts, defaults) != CHANGED:
        return None
    prod, mig = (h.lower() for h in hosts)
    if _host_of(p["url"]) != prod or _host_of(m["url"]) != mig:
        return None
    sp = urlsplit(p["url"])
    want = _key(m, hosts, "mig", defaults)
    for r in rules:
        out = apply_rule(r, sp.path or "/", sp.query)
        if out is None:
            continue
        rebuilt = urlunsplit((sp.scheme, sp.netloc, out[0], out[1], ""))
        if mapped(rebuilt, hosts, "prod", defaults=defaults) == want:
            return r["id"]
    return None


def ext_only_pair(p, m, hosts, defaults=DEFAULTS):
    """LINK-EXT-FLAG: a pair that reads as the same link with the extension switch ON (both on the run's sites,
    one key) whose keys with it OFF differ -- the production and migrated targets differ by a file extension alone.
    The other three switches are read as given; this answers the same whichever way "ext" is set."""
    if p["literal"] or m["literal"] or _host_of(m["url"]) != hosts[1].lower():
        return False
    on, off = {**defaults, "ext": True}, {**defaults, "ext": False}
    return (_key(p, hosts, "prod", on) == _key(m, hosts, "mig", on)
            and _key(p, hosts, "prod", off) != _key(m, hosts, "mig", off))


def same_url(a, b):
    """Equal with host case, scheme and a trailing slash ignored -- the probe's "the final URL is the one asked"."""
    def k(u):
        sp = urlsplit(normalise_url(u)[0])
        return (sp.netloc.lower(), _slash(sp.path or "/"), sp.query)
    return k(a) == k(b)


def _ext_only(a, b, defaults=DEFAULTS):
    """The same host, query and _site_path: the two URLs differ by a file extension (or a trailing slash, an index
    segment) alone. With the extension switch off a bare extension is a difference, so nothing is ext-only for it."""
    def k(u):
        sp = urlsplit(normalise_url(u)[0])
        return (sp.netloc.lower(), _site_path(sp.path or "/", defaults), sp.query)
    return k(a) == k(b)


def reading(entry, url, prod_host, defaults=DEFAULTS):
    """§2 Read: one target's stored link-check answer as {state, code, words, key_words, final}. state is "answered",
    "issue", "not settled" or "not probed"; the code is always printed, never the word OK."""
    if not entry:
        return {"state": "not probed", "code": None, "words": "not probed", "key_words": None, "final": None}
    code, final, err = entry.get("status"), entry.get("final") or url, entry.get("error")
    if err or code is None:
        # a locked copy or a file has no Check links again item, so the remedy says where it is
        return {"state": "not settled", "code": None,
                "words": "not settled: not reached — check links again (File › Check links again, on the served review)",
                "key_words": None, "final": None}
    if 200 <= code < 300:
        if same_url(final, url):
            return {"state": "answered", "code": code, "words": f"answered {code}", "key_words": None, "final": final}
        if _ext_only(final, url, defaults):
            # LINK-REDIRECT-EXT: a redirect that only adds or drops a file extension on the same host is fine
            # LINK-EXT-FLAG: and with "Ignore link extensions" off it is a redirect issue (classify's extIssues)
            return {"state": "answered", "code": code, "words": f"answered {code} after a redirect to {final}",
                    "key_words": None, "final": final, "extOnly": True}
        if _host_of(final) == prod_host.lower():
            w = "Link points to the old site (through a redirect)"
            return {"state": "issue", "code": code, "words": w, "key_words": w, "final": final, "kind": "old"}
        w = f"Link redirects to {final}"
        return {"state": "issue", "code": code, "words": w, "key_words": w, "final": final, "kind": "redirect"}
    if code in (404, 410):
        return {"state": "issue", "code": code, "words": f"Link broken (answered {code})", "key_words": "Link broken",
                "final": final, "kind": "broken"}
    if 500 <= code < 600:
        return {"state": "issue", "code": code, "words": f"Link answered a server error ({code})",
                "key_words": "Link answered a server error", "final": final, "kind": "server"}
    if code in (401, 403, 429):
        return {"state": "not settled", "code": code,
                "words": f"not settled: answered {code} — ask your IT team to allow the check", "key_words": None,
                "final": final}
    # §2 Read lists no other answer: a 3xx left over or another 4xx said nothing usable about the link
    return {"state": "not settled", "code": code, "words": f"not settled: answered {code}", "key_words": None,
            "final": final}


def _both(r):
    """The both-pages words when the production and the migrated target failed the same way."""
    k = r.get("kind")
    if k == "broken":
        return f"Link broken on both pages (answered {r['code']})", "Link broken on both pages"
    if k == "server":
        return f"Link answered a server error on both pages ({r['code']})", "Link answered a server error on both pages"
    if k == "redirect":
        w = f"Link redirects on both pages to {r['final']}"
        return w, w
    return None


def _same_failure(rp, rm):
    if rp["state"] != "issue" or rm["state"] != "issue" or rp.get("kind") != rm.get("kind"):
        return False
    if rm.get("kind") == "redirect":
        return same_url(rp["final"], rm["final"])
    return rm.get("kind") in ("broken", "server")


def _outside_redirect(pu, mu, rm, hosts):
    """OUTSIDE-REDIRECT-FINE: production and migrated link the same target (same_url), on a host that is
    neither the run's production host nor its migrated host, and the two sides' redirect ends at the same final
    address (_same_failure, checked by the caller) on another site too. A redirect on the run's own hosts, or
    ending on one, stays an issue."""
    own = {h.lower() for h in hosts}
    return (rm.get("kind") == "redirect" and same_url(pu, mu) and _host_of(mu) not in own
            and _host_of(rm["final"]) not in own)


def _http(link):
    return not link["literal"]


def probe_targets(production, migrated):
    """Every http(s) target of either side, hidden or not, without its fragment, once, in page order."""
    return list(dict.fromkeys(l["url"] for l in [*production, *migrated] if _http(l)))


def classify(paired, hosts, checks=None, production=(), migrated=(), defaults=DEFAULTS, rules=()):
    """A page's Links issues, one per key (an occurrence: its boxes on each side listed), as
    {"issues": [...], "extIssues": [...], "counts": {not_probed, not_settled, production_broken,
    production_broken_urls}, "readings"}. extIssues (LINK-EXT-FLAG) are the issues only "Ignore link extensions"
    turned off shows, each extOnly: a pair equal but for a file extension (EXT_FILE) and an extension-only redirect.

    `paired` is pair's result, or None when the page's links were not compared (a capture incomplete): the
    old-site check still runs on every migrated anchor in `migrated`, and the link check on every anchor of both
    sides, neither needing a partner. "Asset path rewritten by the migration" is an issue of its own kind, keyed on
    its own words so it groups apart from "Link target changed" (LINKS-ASSET-ISSUE, 10-06). Keys carry no
    breakpoint; production_broken_urls lets a page count each production-broken URL once over its breakpoints."""
    checks = checks or {}
    prod, mig = (h.lower() for h in hosts)
    found, ext, hits = {}, {}, {}
    # a stored rule never crashes a build: only rules that pass the shape, guard and timeout checks over this run's
    # production paths are used; the rest are named in ruleErrors and credit nothing
    sites = {(sp.path or "/", sp.query) for sp in (urlsplit(l["url"]) for l in production
                                                   if not l["literal"] and _host_of(l["url"]) == prod)}
    rules, rule_errors = usable(rules, sorted(sites)) if rules else ([], {})

    def add(source, words, key, p, m, label, basis, into=None):
        into = found if into is None else into
        e = into.get(key)
        if e is None:
            e = into[key] = {"kind": "Links", "source": source, "text": words, "key": key,
                              "prod": p["url"] if p else "", "mig": m["url"] if m else "",
                              "frag": {"prod": p["frag"] if p else "", "mig": m["frag"] if m else ""},
                              "label": (m or p)["label"], "basis": basis, "boxes": {"prod": [], "mig": []},
                              "hidden": True}
        for side, l in (("prod", p), ("mig", m)):
            if l is not None and l["i"] not in [x["i"] for x in e["boxes"][side]]:
                e["boxes"][side].append({"i": l["i"], "box": l["box"], "visible": l["visible"]})
                e["hidden"] = e["hidden"] and not l["visible"]

    def page_key(words, pt, mt, nl):
        return json.dumps(["Links", words, pt, mt, nl])

    # old site: every migrated anchor on the production host, paired or not, visible or not -- one target one issue
    olds = set()
    for m in migrated:
        if not m["literal"] and _host_of(m["url"]) == prod:
            olds.add(m["i"])
            add("page links", OLD_SITE, page_key(OLD_SITE, "", m["url"], ""), None, m, "", None)
    if paired is not None:
        for pr in paired["pairs"]:
            p, m = pr["prod"], pr["mig"]
            if m["i"] in olds:
                continue
            w = page_links_words(p, m, hosts, defaults)
            rid = rule_credit(p, m, hosts, rules, defaults) if w == CHANGED else None
            if rid is not None:
                # a rule matched: the same link, not an issue (the link check below still reads its target)
                one = {"prod": p["url"], "mig": m["url"]}
                if one not in hits.setdefault(rid, []):
                    hits[rid].append(one)
                continue
            if w == CHANGED and not defaults["ext"] and ext_only_pair(p, m, hosts, defaults):
                w = EXT_FILE     # the extension switch off: what the flag view showed is an ordinary issue
            if w:
                key = page_key(w, p["url"], m["url"], m["nl"])
                add("page links", w, key, p, m, m["nl"], pr["basis"])
                if w == CHANGED:     # Make this a rule / What differs, computed here
                    found[key]["prefill"] = prefill(p["url"], m["url"], hosts, defaults)
                    found[key]["differs"] = differs(p["url"], m["url"], hosts, defaults)
            elif ext_only_pair(p, m, hosts, defaults):
                add("page links", EXT_FILE, page_key(EXT_FILE, p["url"], m["url"], m["nl"]), p, m, m["nl"],
                    pr["basis"], into=ext)
        # the addresses migrated links, as either side reads them: a production link lost from its element but kept by
        # another is named by its element (LINK-ELEMENT-WORDS); one whose address migrated no longer links is not
        still = {_key(m, hosts, "mig", defaults) for m in migrated}
        for p in paired["missing"]:
            w = MISSING
            if p.get("element") and (_key(p, hosts, "prod", defaults) in still or _key(p, hosts, "mig", defaults) in still):
                w = NO_LONGER.format(p["element"])
            # the key (so the issue's stable id, and any mark a reader stored on it) stays the one MISSING made: renaming
            # the words must not orphan a reviewed run's marks
            add("page links", w, page_key(MISSING, p["url"], "", p["nl"]), p, None, p["nl"], None)
        for m in paired["added"]:
            if m["i"] not in olds:
                add("page links", ADDED, page_key(ADDED, "", m["url"], m["nl"]), None, m, m["nl"], None)

    # the link check (§2 Read, Side rule)
    # each migrated target's paired production anchors, by target URL (one target, one issue)
    partners = {}
    if paired is not None:
        for pr in paired["pairs"]:
            if _http(pr["prod"]) and _http(pr["mig"]):
                partners.setdefault(pr["mig"]["url"], []).append(pr["prod"])
    reads = {u: reading(checks.get(u), u, prod, defaults) for u in probe_targets(production, migrated)}
    both_prod, fine = set(), set()
    for m in migrated:
        if not _http(m):
            continue
        rm = reads[m["url"]]
        if rm.get("extOnly"):
            w = f"Link redirects to {rm['final']}"
            add("link check", w, json.dumps(["Links", w, m["url"]]), None, m, m["nl"], CHECKED_LIVE, into=ext)
        if rm["state"] != "issue":
            continue
        same = [p for p in partners.get(m["url"], []) if _same_failure(reads[p["url"]], rm)]
        if same and _outside_redirect(same[0]["url"], m["url"], rm, hosts):
            # OUTSIDE-REDIRECT-FINE: both pages link the same address on another site and both answer through
            # a redirect to the same final address -- how that site answers, not an issue (broken/server stay)
            both_prod.update(p["url"] for p in same)
            fine.add(m["url"])
            continue
        if same:
            both_prod.update(p["url"] for p in same)
            words, kw = _both(rm)
        else:
            words, kw = rm["words"], rm["key_words"]
        # an "on both pages" issue names production's link beside the migrated one, so neither side reads "none"
        add("link check", words, json.dumps(["Links", kw, m["url"]]), same[0] if same else None, m, m["nl"],
            CHECKED_LIVE)
        for p in same[1:]:
            add("link check", words, json.dumps(["Links", kw, m["url"]]), p, None, m["nl"], CHECKED_LIVE)
    # a target dropped above reads as what it is: answered after a redirect
    for u in fine:
        r = reads[u]
        reads[u] = {"state": "answered", "code": r["code"], "words": f"answered {r['code']} after a redirect to "
                    f"{r['final']}", "key_words": None, "final": r["final"]}
    mig_urls = {m["url"] for m in migrated if _http(m)}
    prod_broken = {p["url"] for p in production if _http(p) and reads[p["url"]]["state"] == "issue"
                   and p["url"] not in both_prod and p["url"] not in mig_urls}
    for e in ext.values():
        e["extOnly"] = True
    return {"issues": list(found.values()),
            # link rules: {rule id: [{"prod", "mig"}, ...]} the links each rule matched on this page (not issues)
            "ruleHits": hits,
            # link rules skipped because they could not run: {rule id or position: refusal sentence}
            "ruleErrors": rule_errors,
            # LINK-EXT-FLAG: what "Ignore link extensions" turned off adds, each tagged extOnly
            "extIssues": list(ext.values()),
            "counts": {"not_probed": sum(1 for r in reads.values() if r["state"] == "not probed"),
                       "not_settled": sum(1 for r in reads.values() if r["state"] == "not settled"),
                       "production_broken": len(prod_broken), "production_broken_urls": sorted(prod_broken)},
            "readings": reads}


def seen_boxes(result, prod_url, mig_url):
    """Verify links: the boxes a seen link-check issue keeps on this shot, in classify's `boxes` shape --
    every migrated anchor of `result["migrated"]` whose url is `mig_url`, and, when the issue named a production link
    (`prod_url`), every production anchor paired with one of them whose url is `prod_url`. Minted from the current
    pairing with the seen fields, so each box's bid is the one the issue had when it was open and a mark finds it."""
    out = {"prod": [], "mig": []}

    def put(side, l):
        if l["i"] not in [b["i"] for b in out[side]]:
            out[side].append({"i": l["i"], "box": l["box"], "visible": l["visible"]})
    for m in result.get("migrated") or []:
        if _http(m) and m["url"] == mig_url:
            put("mig", m)
    if prod_url:
        for pr in (result.get("paired") or {}).get("pairs") or []:
            if _http(pr["prod"]) and pr["mig"]["url"] == mig_url and pr["prod"]["url"] == prod_url:
                put("prod", pr["prod"])
    return out


def jumps(dom, scale=1.0):
    """The page's in-page links and the targets they can reach, as (links, targets). links: every <a href="#x"> (x not
    empty) outside IFRAME/FRAME/OBJECT/EMBED, in DOM order, as {i, target, label, nl, box, visible, units, count} by
    collect's rules; targets: {id or <a name>: place}, place being an <li>'s number in its <ol> (its start honoured),
    else None.

    Every link is checked for where it jumps (jump_issues); only a link with `count` True enters the added/missing
    match, by its `units` (_units). Not counted: a _control (INPAGE-FIX3, review a5cd98ac C1: a toggle to a panel
    the page lacks still jumps to nothing). A link inside another counted in-page link that jumps to the outer's own
    target is not listed at all (I1: one run's migrated <a href="#fn-2"><sup><a href="#fn-2">2</a></sup></a>, 64 on
    four pages -- one link, the outer); one that jumps to another target counts as its own link (INPAGE-FIX4, review
    fabc140c C2: a dropped inner footnote read clean). An inner link takes no part in ranges or marker joins.

    Two counted numbered links with only a dash between them, "<a>2</a>-<a>8</a>", are one range, its numbers on the
    first link and none on the second; a chain "[1]-[3]-[5]" is one range end to end. Both links must sit in
    one block (the nearest P, DIV, LI, TD, heading... ancestor) with no other link between them.

    A marker is a unit of its own, never dropped (INPAGE-FIX4, review fabc140c C1): one link "4*" is units [4, *]; a
    marker-only link right after a numbered link in the same block -- no visible text and no <br> between, inline
    tags such as </sup><sup> allowed -- joins it: label "4*", units [4, *] on the numbered link, none on the
    marker link, which is still listed and checked for where it jumps. So production "4*" matches migrated 4 + *,
    and a dropped, added or swapped marker reads missing or added.

    A link with no words, no img alt, no aria-label, no aria-labelledby naming words and no title, whose own box AND
    every descendant element's box have zero width or height, is no link a reader can see or click: it reads not
    visible (OQ2: one run's one-tab widgets' empty "tab-link" anchors, width 0). A zero-size anchor around a sized
    image or icon is seen, and drawn where that image is."""
    dp = _dp()
    if not isinstance(dom, dict):
        return [], {}
    links, targets, ids, named = [], {}, {}, []
    gap = {"text": [], "last": None}       # the words outside every in-page link since the last counted one began
    blocks = [0]

    def walk(n, hidden, outer, block):
        if not isinstance(n, dict):
            return
        tag = n.get("tagName")
        up = tag.upper() if isinstance(tag, str) else None
        if up in dp.FRAME_TAGS:
            return
        if tag == "#text":
            if outer is None:
                gap["text"].append(n.get("text") or "")
            return
        hidden = hidden or dp._hidden(n.get("style"))
        attrs = n.get("attributes") or {}
        if up == "BR" and outer is None:
            gap["text"].append("\x01")       # a line break: no marker join across it; ranges ignore it
        if up in _BLOCK:
            blocks[0] += 1
            block = blocks[0]
        for k in (attrs.get("id"), attrs.get("name") if up == "A" else None):
            if isinstance(k, str) and k and k not in targets:
                targets[k] = None
        k = attrs.get("id")
        if isinstance(k, str) and k:
            ids.setdefault(k, n)
        if up == "OL":
            items = [c for c in n.get("childNodes") or []
                     if isinstance(c, dict) and isinstance(c.get("tagName"), str) and c["tagName"].upper() == "LI"]
            step = -1 if "reversed" in attrs else 1
            place = _int(attrs.get("start"), len(items) if step < 0 else 1)
            for c in items:
                ca = c.get("attributes") or {}
                place = _int(ca.get("value"), place)      # <li value> sets its own number and the ones after it
                k = ca.get("id")
                if isinstance(k, str) and k:
                    targets.setdefault(k, place)
                place += step
        href = _strip(attrs.get("href")) if up == "A" else ""
        inpage = href.startswith("#") and len(href) > 1 and not (outer is not None and href[1:] == outer)
        count = inpage and not _control(attrs)
        top = count and outer is None             # an outermost counted link: the only kind in ranges and joins
        if up == "A" and "href" in attrs and not count and outer is None:
            gap["text"].append("\x00")       # another link between two numbered links: no range
        if inpage:
            words, alts, boxes = _inner(n, dp)
            label = words or (alts[0] if alts else "") or " ".join((attrs.get("aria-label") or "").split()) or NO_TEXT
            b = _box(n.get("rect"))
            seen = _positive(b) or bool(boxes)
            if not seen:
                sized = _sized(n, dp)
                if sized:
                    seen, boxes = True, sized
            if not _positive(b):
                b = [min(x[0] for x in boxes), min(x[1] for x in boxes),
                     max(x[0] + x[2] for x in boxes) - min(x[0] for x in boxes),
                     max(x[1] + x[3] for x in boxes) - min(x[1] for x in boxes)] if boxes else None
            nl = norm_label(label) if label != NO_TEXT else ""
            link = {"i": len(links), "target": href[1:], "label": label, "nl": nl,
                    "box": [v * scale for v in b] if b is not None else None, "units": _units(nl), "count": count,
                    "_hidden": hidden, "_unseen": label == NO_TEXT and not str(attrs.get("title") or "").strip()
                    and not seen, "_block": block, "after": (gap["last"], "".join(gap["text"])) if top else None}
            links.append(link)
            if label == NO_TEXT and str(attrs.get("aria-labelledby") or "").strip():
                named.append((link, str(attrs["aria-labelledby"]).split()))
            if top:
                gap["last"], gap["text"] = link["i"], []
        for c in n.get("childNodes") or []:
            walk(c, hidden, href[1:] if count else outer, block)

    walk(dom, False, None, 0)
    for link, refs in named:               # aria-labelledby: the words of the elements it names, wherever they sit
        words = " ".join(w for w in (_inner(ids[r], dp)[0] for r in refs if r in ids) if w)
        if words:
            link["label"], link["nl"], link["_unseen"] = words, norm_label(words), False
            link["units"] = _units(link["nl"])
    for x in links:
        x["visible"] = not x.pop("_hidden") and not x.pop("_unseen")
    for x in links:
        if x["after"] is None:
            continue
        p, between = x["after"]
        if p is None or not re.fullmatch(_RANGE_GAP, between.replace("\x01", "")):
            continue
        y = links[p]
        if not (x["visible"] and y["visible"]) or x["_block"] != y["_block"]:
            continue
        head = links[y["_head"]] if "_head" in y else y          # "[1]-[3]-[5]": extend [1]'s range
        ends = [_end(x)] + (list(head["_span"]) if "_span" in head else [_end(y)])
        if None in ends:
            continue
        lo, hi = min(ends), max(ends)
        if hi - lo + 1 <= RANGE_CAP:            # each end keeps its own marker ("[2]-[8]*")
            head["units"] = [str(k) for k in range(lo, hi + 1)] + [u for u in head["units"] if _is_mark(u)]
            head["_span"], x["units"], x["_head"] = (lo, hi), [u for u in x["units"] if _is_mark(u)], head["i"]
    for x in links:                       # "<a>4</a><a>*</a>" is "4*"
        if x["after"] is None or x["after"][0] is None or not x["nl"] or x["nl"].strip(_JOIN_MARKS + " ") \
                or x["after"][1].strip():          # whitespace only between: no words, no link (\x00), no <br> (\x01)
            continue
        y = links[x["after"][0]]
        base = links[y["_joined"]] if "_joined" in y else y        # "4" "*" "*" is "4**"
        if not (x["visible"] and y["visible"] and x["_block"] == y["_block"]) or \
                ("_joined" not in y and not re.fullmatch(_LIST, _unmarked(y["nl"]))):
            continue
        mark = x["nl"].replace(" ", "")
        base["label"] = base["label"] + x["label"]
        base["nl"] = norm_label(base["label"])
        if base["units"] and _is_mark(base["units"][-1]):
            base["units"][-1] += mark                 # "4*" + "*" is the one marker "**", as one link "4**" reads
        else:
            base["units"].append(mark)
        x["units"], x["_joined"] = [], base["i"]
    for x in links:
        for k in ("after", "_block", "_head", "_span", "_joined"):
            x.pop(k, None)
    return links, targets


_BLOCK = {"HTML", "BODY", "P", "DIV", "LI", "UL", "OL", "DL", "DT", "DD", "TABLE", "TBODY", "THEAD", "TFOOT", "TR",
          "TD", "TH", "CAPTION", "SECTION", "ARTICLE", "ASIDE", "NAV", "HEADER", "FOOTER", "MAIN", "H1", "H2", "H3", "H4",
          "H5", "H6", "BLOCKQUOTE", "FIGURE", "FIGCAPTION", "FORM", "FIELDSET", "PRE", "ADDRESS", "DETAILS", "SUMMARY",
          "HR"}


def _end(link):
    """One end of a two-link range: the link's one ASCII number (a marker beside it aside), else None."""
    u = [k for k in link["units"] if not _is_mark(k)]
    return int(u[0]) if len(u) == 1 and u[0].isdigit() and u[0].isascii() else None


def _sized(node, dp):
    """The boxes of the elements under an anchor that have both a width and a height, hidden subtrees left out: an
    image or icon a zero-size inline <a> wraps."""
    out = []

    def walk(n):
        if not isinstance(n, dict):
            return
        tag = n.get("tagName")
        up = tag.upper() if isinstance(tag, str) else None
        if tag == "#text" or up in dp.FRAME_TAGS or dp._hidden(n.get("style")):
            return
        b = _box(n.get("rect"))
        if _positive(b):
            out.append(b)
        for c in n.get("childNodes") or []:
            walk(c)

    for c in node.get("childNodes") or []:
        walk(c)
    return out


def _control(attrs):
    """An <a href="#x"> that declares itself a panel control opens that panel by script; it is no footnote or jump the
    other page must also link, so it is left out of the added/missing match (LINKWORDS-INPAGE: one run's 22 accordion
    toggles, whose questions migrated shows as <button>s, read as "In-page links missing on migrated"). It is still
    checked for where it jumps: one to a panel the page lacks jumps to nothing (INPAGE-FIX3, review a5cd98ac C1). Declared means a data-toggle / data-bs-toggle of "collapse" or "tab", or an
    aria-expanded / aria-controls attribute. A role="button"/"tab" alone declares no panel -- a skip link written so
    is still a jump and still "jumps to nothing" when its target is absent -- and a tooltip or popover footnote link
    is still read (INPAGE-FIX2, review I2)."""
    for k in ("data-toggle", "data-bs-toggle"):
        if str(attrs.get(k) or "").strip().lower() in ("collapse", "tab"):
            return True
    return "aria-expanded" in attrs or "aria-controls" in attrs


_DASH = "-\u2010\u2011\u2012\u2013\u2014\u2212"
_UNIT = rf"[0-9]+(?:\s*[{_DASH}]\s*[0-9]+)?"
RANGE_CAP = 50      # a range naming more numbers than this is no footnote list: a typo must not mint hundreds
_LIST = rf"{_UNIT}(?:\s*,\s*{_UNIT})*"
_RANGE_GAP = rf"[\s\[\]()]*[{_DASH}][\s\[\]()]*"     # "-", " – ", "]-[" between two numbered links
_MARKS = "*\u2020\u2021\u00a7\u00b6\u2016\u204e\u2051\u2217\u203b#"   # * † ‡ § ¶ ‖ ⁎ ⁑ ∗ ※ #


_JOIN_MARKS = "*\u2020\u2021\u00a7\u00b6"      # * † ‡ § ¶: a link of only these joins the numbered link before it


def _unmarked(nl):
    """A footnote number as the reader reads it: the marker characters after it dropped -- "4*" reads 4, "2,3†" reads
    disc-decompression's "4*", which migrated links as <a>4</a><a>*</a>). Only when what is left is a
    number list; letters are never markers ("4a" stays "4a")."""
    s = nl.rstrip(_MARKS + " ")
    return s if s != nl and re.fullmatch(_LIST, s) else nl


def _mark(nl):
    """The marker after a footnote number list, spaces dropped ("4*" -> "*", "2,3 †" -> "†"), else None."""
    s = nl.rstrip(_MARKS + " ")
    return nl[len(s):].replace(" ", "") if s != nl and re.fullmatch(_LIST, s) else None


def _is_mark(u):
    return bool(u) and not u.strip(_MARKS)


def _units(nl):
    """The match units of a link's words: its numbers, then its marker as one unit of its own (INPAGE-FIX4, review
    fabc140c C1: "4*" is [4, *], so a dropped or swapped marker reads)."""
    m = _mark(nl)
    return _numbers(_unmarked(nl)) + ([m] if m else [])


def _numbers(nl):
    """A link's words as the units the added/missing match counts: "1,2", "2-8" and "1,3-5" (production's one link
    naming several footnotes) are every number they name, one unit each, as migrated links each number -- a range
    inclusive in either order, joined by a hyphen, en dash, em dash or minus (INPAGE-FIX2, review I1: "2-8" is
    2..8, never its two ends). A range naming more than RANGE_CAP numbers, and anything else, is one unit."""
    if not re.fullmatch(_LIST, nl) or not re.search(rf"[,{_DASH}]", nl):
        return [nl]
    out = []
    for part in re.split(r"\s*,\s*", nl):
        ends = [int(x) for x in re.findall(r"[0-9]+", part)]
        lo, hi = min(ends), max(ends)
        if hi - lo + 1 > RANGE_CAP:
            return [nl]
        out.extend(str(k) for k in range(lo, hi + 1))
    return out


def _int(v, default):
    try:
        return int(str(v).strip()) if v is not None else default
    except ValueError:
        return default


def _reaches(t, targets):
    """A browser's fragment rule: the target as written, else percent-decoded; "top" (any case) with no such element
    is the top of the page."""
    return t in targets or unquote(t) in targets or unquote(t).lower() == "top"


def jump_issues(production, migrated, compared):
    """A page's in-page link issues, in classify's entry shape (source "page links"): each migrated target the page
    does not hold (JUMP_NOTHING, hidden links too, compared or not), each numbered link to a list item at another
    place (JUMP_NUMBER), both for every link jumps lists, and -- only when the page was compared -- every visible
    counted migrated link whose words production's visible counted in-page links do not have, as ONE issue keyed with no target or page (JUMPS_ADDED), so the run's footnote
    links are one issue over its pages, each link boxed; production's visible in-page links migrated does not have are
    the mirror issue, JUMPS_MISSING, boxed on production. `production`/`migrated` are jumps results."""
    found = {}

    def add(words, key_target, m, label=None, side="mig"):
        key = json.dumps(["Links", words, "", key_target, label or ""])
        e = found.get(key)
        if e is None:
            e = found[key] = {"kind": "Links", "source": "page links", "text": words, "key": key, "prod": "",
                              "mig": key_target, "frag": {"prod": "", "mig": ""}, "label": label or m["label"],
                              "basis": None, "boxes": {"prod": [], "mig": []}, "hidden": True}
        e["boxes"][side].append({"i": m["i"], "box": m["box"], "visible": m["visible"], "target": m["target"]})
        e["hidden"] = e["hidden"] and not m["visible"]

    links, targets = migrated
    for m in links:
        t = m["target"]
        if not _reaches(t, targets):
            add(JUMP_NOTHING, "#" + t, m)
            continue
        place = targets.get(t, targets.get(unquote(t)))
        # ASCII digits only: "፩" or "⓵" is a digit to isdigit but no number int reads (review minor)
        n = _unmarked(m["nl"])
        if place is not None and re.fullmatch(r"[0-9]+", n) and int(n) != place:
            add(JUMP_NUMBER, "#" + t, m, m["nl"])
    if compared:
        # matched by words, as many times as each side has them; one fixed label on both issues: every box of a
        # run-wide issue is drawn with it, never one link's number
        P = [p for p in production[0] if p["visible"] and p["count"]]
        M = [m for m in links if m["visible"] and m["count"]]
        for words, mine, theirs, side in ((JUMPS_ADDED, M, P, "mig"), (JUMPS_MISSING, P, M, "prod")):
            have = {}
            for x in theirs:
                for u in x["units"]:
                    have[u] = have.get(u, 0) + 1
            for x in mine:
                lacks = False
                for u in x["units"]:
                    if have.get(u):
                        have[u] -= 1
                    else:
                        lacks = True
                if lacks:
                    add(words, "", x, "in-page link", side)
    return list(found.values())


def page_links(prod_dom, prod_url, mig_dom, mig_url, hosts, complete=(False, False), checks=None, scale=(1.0, 1.0),
               defaults=DEFAULTS, rules=()):
    """One page x breakpoint: "compared" when both captures pass capture_complete (pairing and boxes), "not compared"
    when a capture exists but one is incomplete, "not checked" when neither side has a capture. `compared` is
    (visible links paired, visible links on the two pages taken as comparisons: pairs + missing + added)."""
    pl = collect(prod_dom, prod_url, scale[0]) if prod_dom else []
    ml = collect(mig_dom, mig_url, scale[1]) if mig_dom else []
    if not prod_dom and not mig_dom:
        return {"links": "not checked", "compared": None, **classify(None, hosts, checks, [], [], defaults, rules),
                "production": [], "migrated": []}
    paired = pair(pl, ml, hosts) if prod_dom and mig_dom and all(complete) else None
    res = classify(paired, hosts, checks, pl, ml, defaults, rules)
    if mig_dom and mig_url:
        res["issues"] = res["issues"] + jump_issues(jumps(prod_dom, scale[0]), jumps(mig_dom, scale[1]),
                                                    paired is not None)
    n = None
    if paired is not None:
        n = (len(paired["pairs"]), len(paired["pairs"]) + len(paired["missing"]) + len(paired["added"]))
    return {"links": "compared" if paired is not None else "not compared", "compared": n, **res,
            "production": pl, "migrated": ml, "paired": paired}
