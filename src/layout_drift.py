"""Layout drift: cut one captured page (a DOM capture, as demo_page.fetch_doms parses it) into page-level blocks.

Pure: no I/O. Spec the design notes. A block is the page header, the
page footer, one section per H1-H3 heading (the heading's own card when it has one, else heading to next heading),
or an untitled run of content no heading owns. Ported from tools/mockups/layout_drift_mock.py components, with
the spec's changes: landmarks by tag or role only (plus page fraction), fixed-position nodes left out, Unicode
keys, one headingless rule, and no invented text in any block.
"""
import difflib
import math
import re
import unicodedata

HEADINGS = ("H1", "H2", "H3")
INVISIBLE = ("SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE", "SVG")
MEDIA = ("IMG", "PICTURE", "VIDEO", "IFRAME", "INPUT", "BUTTON")
CARD_GAP = 60          # px: an untitled run this close under a heading's card is that card's content
CARD_OVERLAP = 0.3     # ... when it overlaps the card horizontally by more than this share of the narrower
COLUMN_BAND = 40       # px floor: a same-column heading this close to the nearest one (or one heading height) wins
SCOPING = ("ARTICLE", "ASIDE", "MAIN", "NAV", "SECTION")  # a HEADER/FOOTER inside one of these is not the page's


def norm(s):
    """A heading's pairing key: Unicode letters, digits and combining marks only, case-folded, spaces collapsed ("" for none)."""
    s = unicodedata.normalize("NFC", s or "")
    kept = "".join(ch if unicodedata.category(ch)[0] in "LNM" else (" " if ch.isspace() else "") for ch in s)
    return " ".join(kept.casefold().split())


def _rect(n):
    r = n.get("rect") if isinstance(n, dict) else None
    if not isinstance(r, dict) or (r.get("width") or 0) < 1 or (r.get("height") or 0) < 1:
        return None
    return r


def _fixed(n):
    st = n.get("style") if isinstance(n, dict) else None
    return isinstance(st, dict) and st.get("position") == "fixed"


def _strip_fixed(n):
    """The tree without any position:fixed node or anything inside one: their DOM top is not where the stitched
    screenshot paints them, so they are left out of every block on both arms."""
    if not isinstance(n, dict) or _fixed(n):
        return None
    out = dict(n)
    out["childNodes"] = [k for k in (_strip_fixed(c) for c in n.get("childNodes") or []) if k is not None]
    return out


def _sized(n):
    return isinstance(n, dict) and (_rect(n) is not None or any(_sized(c) for c in n.get("childNodes") or []))


def fixed_left_out(dom):
    """True when the capture held a position:fixed element that blocks left out, and it, or anything inside
    it, has a non-zero size (a 0x0 fixed wrapper around a visible banner counts; an all-zero one does not)."""
    def walk(n):
        if not isinstance(n, dict):
            return False
        if _fixed(n):
            return _sized(n) or any(walk(c) for c in n.get("childNodes") or [])
        return any(walk(c) for c in n.get("childNodes") or [])
    return walk(dom)


def _text(n, limit=200):
    out = []

    def walk(x):
        if sum(len(t) for t in out) > limit or not isinstance(x, dict) or x.get("tagName") in INVISIBLE:
            return
        if x.get("text"):
            out.append(x["text"].strip())
        for c in x.get("childNodes") or []:
            walk(c)
    walk(n)
    return re.sub(r"\s+", " ", " ".join(t for t in out if t)).strip()


def _role(n):
    a = n.get("attributes")
    return str(a.get("role", "")).strip().lower() if isinstance(a, dict) else ""


def blocks(dom, page_w, promote=frozenset()):
    """Cut a page into blocks, in page order: [{"role", "tag", "heading", "x", "y", "w", "h", "card", "after"}].
    `promote` holds norm keys of headings the other arm has; a short line here whose key is in it counts as a
    heading (the other side's H2 written here as bold text or H4+). An empty key never promotes. An H1-H3 whose
    key is empty is not a heading: it ends the block above and starts an untitled one."""
    promote = frozenset(k for k in promote if k)
    root = _strip_fixed(dom) or {}
    rr = _rect(root)
    page_h = rr["height"] if rr else None   # unknown: no landmarks at all (fail closed)
    body = next((c for c in root.get("childNodes") or [] if c.get("tagName") == "BODY"), root)

    def visible(r):
        return bool(r) and r["left"] < page_w and r["left"] + r["width"] > 0 and r["width"] * r["height"] >= 16

    def is_head(n):
        r = _rect(n)
        if not visible(r):
            return False
        if n.get("tagName") in HEADINGS and norm(_text(n)):
            return True
        if promote and n.get("tagName") not in ("BODY", "MAIN", "HTML") and r["height"] < 80:
            t = _text(n, 90)
            return len(t) <= 80 and norm(t) in promote
        return False

    def is_break(n):
        return n.get("tagName") in HEADINGS and visible(_rect(n)) and bool(_text(n)) and not norm(_text(n))

    nheads = {}

    def count(n):
        if not isinstance(n, dict):
            return 0
        k = 1 if is_head(n) else sum(count(c) for c in n.get("childNodes") or [])
        nheads[id(n)] = k
        return k
    count(body)

    card = {}  # id(heading node) -> its own card's rect, when the card holds more than the heading

    def cards(n, holder=None):
        if not isinstance(n, dict):
            return
        if nheads.get(id(n)) == 1 and holder is None and _rect(n) and n.get("tagName") not in ("BODY", "MAIN", "HTML"):
            holder = n
        if is_head(n):
            hr, cr = _rect(n), _rect(holder) if holder is not None and holder is not n else None
            if cr and hr["height"] + 12 < cr["height"] and (page_h is None or cr["height"] < 0.6 * page_h):
                card[id(n)] = cr
            return
        for c in n.get("childNodes") or []:
            cards(c, holder if nheads.get(id(n)) == 1 else None)
    cards(body)

    heads, foots = [], []   # landmark candidates: unscoped, sized, in the page-fraction window

    def scan(n, scoped=False):
        if not isinstance(n, dict) or n.get("tagName") in INVISIBLE:
            return
        tag, r, role = n.get("tagName"), _rect(n), _role(n)
        if r and page_h is not None and not scoped:
            if (role == "banner" or tag == "HEADER") and r["top"] < 0.2 * page_h:
                heads.append(n)
            elif (role == "contentinfo" or tag == "FOOTER") and r["top"] > 0.4 * page_h:
                foots.append(n)
        for c in n.get("childNodes") or []:
            scan(c, scoped or tag in SCOPING)
    scan(body)
    head_n = heads[0] if heads else None                                       # the first header
    foot_n = max(foots, key=lambda n: _rect(n)["height"]) if foots else None  # the tallest footer; others are content
    header = _rect(head_n) if head_n else None
    footer = _rect(foot_n) if foot_n else None
    landmarks = {id(n) for n in (head_n, foot_n) if n is not None}
    units = []  # (kind "h" heading | "b" empty-key heading | "u" content, rect, heading text, id(node))

    def walk(n, scoped=False):
        if not isinstance(n, dict) or n.get("tagName") in INVISIBLE or id(n) in landmarks:
            return
        tag, r = n.get("tagName"), _rect(n)
        if is_head(n):
            units.append(("h", r, _text(n, 80), id(n)))
            return
        if is_break(n):
            units.append(("b", r, "", id(n)))
            return
        own_text = any(isinstance(c, dict) and c.get("tagName") in (None, "#text") and (c.get("text") or "").strip()
                       for c in n.get("childNodes") or [])
        if visible(r) and (own_text or tag in MEDIA):
            units.append(("u", r, "", None))
        for c in n.get("childNodes") or []:
            walk(c, scoped or tag in SCOPING)
    walk(body)

    def block(role, tag, heading, r, is_card=False):
        return {"role": role, "tag": tag, "heading": heading, "x": r["left"], "y": r["top"],
                "w": r["width"], "h": r["height"], "card": is_card, "after": ""}

    def grow(b, r):
        x2, y2 = max(b["x"] + b["w"], r["left"] + r["width"]), max(b["y"] + b["h"], r["top"] + r["height"])
        b["x"], b["y"] = min(b["x"], r["left"]), min(b["y"], r["top"])
        b["w"], b["h"] = x2 - b["x"], y2 - b["y"]

    def overlap(ax, aw, bx, bw):
        return min(ax + aw, bx + bw) - max(ax, bx)

    def nearest_above(cands, top, x, w, key):
        """The candidate starting nearest at or above `top`. A candidate in the same column (overlapping
        horizontally, by its own original box) wins over it only when its top is within one heading height of
        the nearest (floor COLUMN_BAND), so a heading a pixel lower in the next column never takes this column's
        content, and a distant earlier heading in this column never beats a nearer one elsewhere."""
        def ov(c):
            return overlap(c.get("_x", c["x"]), c.get("_w", c["w"]), x, w)

        def rank(c):
            return key(c), ov(c), -c.get("_x", c["x"])
        above = [c for c in cands if key(c) <= top]
        if not above:
            return None
        near = max(above, key=rank)
        band = max(COLUMN_BAND, near.get("_hh", 0))
        same_col = [c for c in above if ov(c) > 0 and key(c) >= key(near) - band]
        return max(same_col or above, key=rank)

    cards_r = list(card.values())

    def in_card(r):
        return any(c["left"] - 1 <= r["left"] and r["left"] + r["width"] <= c["left"] + c["width"] + 1 and
                   c["top"] - 1 <= r["top"] and r["top"] + r["height"] <= c["top"] + c["height"] + 1 for c in cards_r)

    ftop = footer["top"] if footer else float("inf")
    fbot = footer["top"] + footer["height"] if footer else float("inf")
    hbot = header["top"] + header["height"] if header else -1
    # only what lies in the footer's own box is the footer: content starting below its bottom stays a block
    body_units = [u for u in units if not (ftop - 1 <= u[1]["top"] < fbot or u[1]["top"] + u[1]["height"] <= hbot + 1)]

    anchors = []   # one block per heading (its card or its own box) and per empty-key heading
    for kind, r, t, nid in body_units:
        if kind == "h":
            b = block("Section", "SECTION", t, card[nid], True) if nid in card else block("Section", "SECTION", t, r)
        elif kind == "b":
            b = block("Section", "SECTION", "", r)
            b["_break"] = True
        else:
            continue
        b.update(_top=b["y"], _x=b["x"], _w=b["w"], _hh=r["height"])
        anchors.append(b)
    marks = list(anchors)
    if footer:     # the footer ends the block above it the way a heading does
        marks.append(dict(block("Footer", "FOOTER", "", footer), _top=footer["top"], _foot=True))

    runs = {}      # content no heading owns, grouped by the anchor it falls under (None: above every heading)
    for kind, r, _, _ in body_units:
        if kind != "u" or in_card(r):
            continue
        a = nearest_above(marks, r["top"], r["left"], r["width"], key=lambda c: c["_top"])
        if a is not None and not a["card"] and not a.get("_foot"):
            grow(a, r)         # heading to next heading, judged on the page, not in the DOM
            continue
        k = id(a) if a is not None else None
        if k in runs:
            grow(runs[k], r)
        else:
            runs[k] = block("Section", "SECTION", "", r)

    sections = list(anchors)
    for run in sorted(runs.values(), key=lambda b: (b["y"], b["x"])):
        # the one headingless rule: a run straight under a heading's card is that card's content
        hosts = [c for c in anchors if c["card"]
                 and 0 <= run["y"] - (c["y"] + c["h"]) <= CARD_GAP
                 and overlap(c["x"], c["w"], run["x"], run["w"]) > CARD_OVERLAP * min(c["w"], run["w"])]
        if hosts:
            host = min(hosts, key=lambda c: (run["y"] - (c["y"] + c["h"]), c["x"]))
            grow(host, {"left": run["x"], "top": run["y"], "width": run["w"], "height": run["h"]})
        else:
            sections.append(run)

    sections.sort(key=lambda b: (b["y"], b["x"]))
    headed = [b for b in sections if b["heading"]]
    for b in sections:     # any other untitled block is placed after the nearest headed block at or above it
        if not b["heading"]:
            a = nearest_above([h for h in headed if h is not b], b["y"], b["x"], b["w"], key=lambda c: c["y"])
            b["after"] = a["heading"] if a else ""
    for b in sections:
        for k in [k for k in b if k.startswith("_")]:
            del b[k]

    if footer:
        sections.append(block("Footer", "FOOTER", "", footer))
        sections.sort(key=lambda b: (b["y"], b["x"]))
    out = ([block("Header", "HEADER", "", header)] if header else []) + sections
    for b in out:
        x = max(0, b["x"])
        b["x"], b["w"] = x, min(b["w"], page_w - x)
    return out


LANDMARKS = ("Header", "Footer")
SIMILAR = 0.6          # similar-heading floor, scored on the normed heading text only


def _match_in_order(ys_b, ys_c):
    """Order-preserving pairs (index into ys_b, index into ys_c) of min(len) blocks, minimising the total |dy|;
    the surplus on the longer side is left unpaired. Equal lengths pair in page order."""
    m, n = len(ys_b), len(ys_c)
    if m == n:
        return list(zip(range(m), range(n)))
    swap = m > n                  # make the baseline side the shorter one
    a, b = (ys_c, ys_b) if swap else (ys_b, ys_c)
    m, n = len(a), len(b)
    inf = float("inf")
    cost = [[inf] * (n + 1) for _ in range(m + 1)]   # cost[i][j]: first i of a all paired within first j of b
    for j in range(n + 1):
        cost[0][j] = 0
    for i in range(1, m + 1):
        for j in range(i, n + 1):
            cost[i][j] = min(cost[i][j - 1], cost[i - 1][j - 1] + abs(a[i - 1] - b[j - 1]))
    out, i, j = [], m, n
    while i:
        if cost[i][j] == cost[i - 1][j - 1] + abs(a[i - 1] - b[j - 1]):   # prefer pairing the later block
            out.append((i - 1, j - 1))
            i, j = i - 1, j - 1
        else:
            j -= 1
    out.reverse()
    return [(q, p) for p, q in out] if swap else out


def pair(base, cp):
    """Pair the baseline's blocks with the checkpoint's: [{"b", "c", "basis", "score", "nth", "counts"}], in
    checkpoint page order; an unpaired baseline block follows the item of the nearest preceding paired baseline
    block or the last unpaired baseline block placed, whichever is later, so unpaired ones keep baseline order.

    Basis, strongest first: "landmark" (same role), "heading" (equal norm key, matched before any order so a
    block that moved past a neighbour still pairs), "similar" (SequenceMatcher ratio of the two normed headings
    >= SIMILAR, best first, ties to the nearer place; `score` is the ratio), "position" (headingless blocks with an
    equal non-empty normed `after`). Within one key, equal counts pair in page order; unequal counts pair in order
    by least total vertical distance, the surplus unpaired. When either arm holds the key more than once,
    `counts` is (baseline count, checkpoint count) and `nth` is (k, n): the item's 1-based place within the key
    on the checkpoint arm when it has a checkpoint block, else on the baseline arm. Otherwise both are None, and
    they are None on a "similar" item. An empty key never pairs by key; "size", last, pairs a block with no
    heading and none above it to one such block whose width, height and left edge each agree within TOL, the
    nearest by vertical distance first, ties in page order, one to one (nth and counts None)."""

    def kind(b):
        if b["role"] in LANDMARKS:
            return "landmark", b["role"]
        k = norm(b["heading"])
        if k:
            return "heading", k
        k = norm(b["after"])
        return ("position", k) if k else (None, "")

    kb, kc = [kind(b) for b in base], [kind(c) for c in cp]
    groups = {}    # (basis, key) -> ([baseline indices], [checkpoint indices])
    for side, keys in ((0, kb), (1, kc)):
        for i, bk in enumerate(keys):
            if bk[0]:
                groups.setdefault(bk, ([], []))[side].append(i)
    place = {}     # (side, index) -> ((k, n), counts) for a key held more than once on either arm
    for bi, ci in groups.values():
        counts = (len(bi), len(ci))
        if max(counts) > 1:
            for side, idx in ((0, bi), (1, ci)):
                for k, i in enumerate(idx, 1):
                    place[(side, i)] = ((k, len(idx)), counts)

    match = {}     # checkpoint index -> (baseline index, basis, score)
    taken = set()  # baseline indices paired
    for basis in ("landmark", "heading", "position"):
        for (gb, _), (bi, ci) in groups.items():
            if gb != basis:
                continue
            for p, q in _match_in_order([base[i]["y"] for i in bi], [cp[j]["y"] for j in ci]):
                match[ci[q]] = (bi[p], basis, None)
                taken.add(bi[p])
        if basis == "heading":   # similar headings, among the headed blocks the exact pass left over
            ra = [i for i, (b, _) in enumerate(kb) if b == "heading" and i not in taken]
            rb = [j for j, (b, _) in enumerate(kc) if b == "heading" and j not in match]
            cands = sorted(((difflib.SequenceMatcher(None, kb[i][1], kc[j][1], autojunk=False).ratio(),
                             abs(base[i]["y"] - cp[j]["y"]), i, j) for i in ra for j in rb),
                           key=lambda t: (-t[0], t[1], t[2], t[3]))
            for s, _, i, j in cands:
                if s >= SIMILAR and i not in taken and j not in match:
                    match[j] = (i, "similar", s)
                    taken.add(i)
    # "size", last: a block with no heading and none above it pairs with one such block on the other
    # arm whose width, height and left edge each agree within TOL; the nearest by |dy| first, ties in page order
    ra = [i for i, k in enumerate(kb) if k == (None, "") and i not in taken]
    rb = [j for j, k in enumerate(kc) if k == (None, "") and j not in match]
    cands = sorted((abs(base[i]["y"] - cp[j]["y"]), i, j) for i in ra for j in rb
                   if all(abs(base[i][d] - cp[j][d]) <= TOL for d in ("w", "h", "x")))
    for _, i, j in cands:
        if i not in taken and j not in match:
            match[j] = (i, "size", None)
            taken.add(i)

    def item(i, j, basis=None, score=None):
        nth, counts = (None, None) if basis == "similar" else place.get((1, j) if j is not None else (0, i),
                                                                        (None, None))
        return {"b": base[i] if i is not None else None, "c": cp[j] if j is not None else None,
                "basis": basis, "score": score, "nth": nth, "counts": counts}

    out, holder = [], {}   # holder: paired baseline index -> its item
    for j in range(len(cp)):
        i, basis, score = match.get(j, (None, None, None))
        out.append(item(i, j, basis, score))
        if i is not None:
            holder[i] = out[-1]
    def after(x):
        return next(n for n, y in enumerate(out) if y is x) + 1 if x is not None else 0
    last, prev = None, None   # last: the last unpaired baseline item placed; prev: the nearest paired one above
    for i in range(len(base)):
        if i in taken:
            prev = holder[i]
            continue
        at = max(after(prev), after(last))   # never ahead of an earlier unpaired baseline block
        out.insert(at, item(i, None))
        last = out[at]
    return out


# --- Wording the rows ---------------------------------------------------------------------------------
# Every word here is Derived from the captured page structure; the verbatim strings are the plan's Global
# Constraints. Never print: "unchanged", "appeared", "gone", "because", "Only on", "nothing inside changed",
# "first change is".

TOL = 2                # px, everywhere: Same place, Moved with above, Resized, the split, repeat spread
MIN_THRESHOLD = 3      # the Layout drift threshold's floor (the 2px tolerance is not a threshold)
REPEAT_MIN = 3         # rows that must agree before they read as one repeat
LIMIT_WORDS = {"partial": "page structure is partial", "fixed": "a fixed element was left out"}
MWA_WORDS = "Moved by as much as the block directly above it grew or moved (within {tol}px)."
SAME_WORDS = "Same position and size in the page structure."


def _ordinal(k):
    return f"{k}{'th' if 10 <= k % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(k % 10, 'th')}"


def _r(v):
    """Whole pixels, halves rounded up in size (2.5 -> 3, -2.5 -> -3)."""
    return int(math.copysign(math.floor(abs(v) + 0.5), v))


def _px(v):
    return abs(_r(v))


def _q(s):
    return f"“{s}”"


def _heading(b):
    """The block's heading text when it has a pairing key, else "" (an empty-key heading is untitled)."""
    return b["heading"] if b and norm(b["heading"]) else ""


def _after(b):
    return b["after"] if b and norm(b["after"]) else ""


def name(b):
    """The words a block is called by in a row, an issue and its box: its landmark, else its heading, else
    "Untitled block" (after the heading above it, when there is one)."""
    if b["role"] in LANDMARKS:
        return b["role"]
    if _heading(b):
        return _heading(b)
    return f"Untitled block after heading {_q(_after(b))}" if _after(b) else "Untitled block"


def _place(nth, counts, arm):
    """', 2nd of 3' when both arms hold the key equally often, else the place on `arm` with the other arm's
    count; never '1st of 1'."""
    if not nth or not counts:
        return ""
    k, n = nth
    other = counts[0] if arm == "checkpoint" else counts[1]
    other_arm = "baseline" if arm == "checkpoint" else "checkpoint"
    if counts[0] == counts[1]:
        return f", {_ordinal(k)} of {n}"
    mine = f"the only one on the {arm}" if n == 1 else f"{_ordinal(k)} of {n} on the {arm}"
    return f", {mine} ({other} on the {other_arm})"


def _basis(item):
    b, c, basis = item["b"], item["c"], item["basis"]
    if b is not None and c is not None:
        if basis == "landmark":
            return "same landmark" + _place(item["nth"], item["counts"], "checkpoint")
        if basis == "heading":
            return "same heading" + _place(item["nth"], item["counts"], "checkpoint")
        if basis == "similar":
            return (f"similar heading ({item['score']:.0%}), {_q(b['heading'])} on the baseline and "
                    f"{_q(c['heading'])} on the checkpoint")
        if basis == "position":
            return f"position after heading {_q(_after(c))}" + _place(item["nth"], item["counts"], "checkpoint")
        if basis == "size":
            return "same size and left edge"
        return ""
    # unpaired: a surplus duplicate is worded from its own arm's place and both counts, never as a pairing
    own = b if b is not None else c
    arm, other_arm = ("baseline", "checkpoint") if b is not None else ("checkpoint", "baseline")
    if not item["nth"] or not item["counts"]:
        return ""
    if own["role"] in LANDMARKS:
        what = f"blocks with the {own['role'].lower()} landmark"
    elif _heading(own):
        what = f"blocks headed {_q(_heading(own))}"
    elif _after(own):
        what = f"untitled blocks after heading {_q(_after(own))}"
    else:
        return ""
    k, n = item["nth"]
    other = item["counts"][1] if b is not None else item["counts"][0]
    mine = f"the only one of the {what}" if n == 1 else f"{_ordinal(k)} of {n} {what}"
    return f"{mine} on the {arm} ({other} on the {other_arm})"


def _box(b):
    return {"x": b["x"], "y": b["y"], "w": b["w"], "h": b["h"]} if b is not None else None


def _directly_above(pairs, i, tol):
    """The checkpoint block directly above item i's checkpoint block in its own column (overlapping by at least
    30% of the narrower), paired or not: the one whose bottom is lowest at or above i's top (within tol)."""
    c = pairs[i]["c"]
    best = None
    for j, it in enumerate(pairs):
        cj = it["c"]
        if j == i or cj is None:
            continue
        ov = min(c["x"] + c["w"], cj["x"] + cj["w"]) - max(c["x"], cj["x"])
        if ov < 0.3 * min(c["w"], cj["w"]) or cj["y"] + cj["h"] > c["y"] + tol or cj["y"] >= c["y"]:
            continue
        if best is None or cj["y"] + cj["h"] > pairs[best]["c"]["y"] + pairs[best]["c"]["h"]:
            best = j
    return best


def _inside(r, box):
    """Centre-point rule: the rectangle's centre lies in the box, left/top edges in, right/bottom edges out, so a
    centre on the edge two stacked blocks share counts for one of them only."""
    cx, cy = r[0] + r[2] / 2, r[1] + r[3] / 2
    return box["x"] <= cx < box["x"] + box["w"] and box["y"] <= cy < box["y"] + box["h"]


def _areas(n):
    return f"{n} area" if n == 1 else f"{n} areas"


def rows(pairs, regions=None, limits=(), tol=TOL):
    """Word pair's items: {"rows", "cascades", "repeats", "between", "limits"}. See the module notes above and
    the plan's for the contract. `regions` holds each arm's own Applitools rectangles ([x, y, w, h], that
    arm's DOM pixels): "prod" on the baseline, "mig" on the checkpoint. `limits` is a subset of {"partial",
    "fixed"}; with "partial" no Same place row is emitted and an unpaired block is not an issue."""
    bad = set(limits) - set(LIMIT_WORDS)
    if bad:
        raise ValueError(f"unknown Layout drift limit(s): {sorted(bad)}")
    partial = "partial" in limits
    out, between = [], {"prod": 0, "mig": 0}

    # flagged areas: each rectangle counts once, for the smallest block on its arm holding its centre point
    flag = {}
    if regions is not None:
        for arm, key in (("prod", "b"), ("mig", "c")):
            for r in regions.get(arm) or []:
                hits = [i for i, it in enumerate(pairs) if it[key] is not None and _inside(r, it[key])]
                if not hits:
                    between[arm] += 1
                    continue
                i = min(hits, key=lambda i: (pairs[i][key]["w"] * pairs[i][key]["h"], i))
                flag.setdefault(i, [0, 0])[0 if arm == "prod" else 1] += 1

    for i, it in enumerate(pairs):
        b, c = it["b"], it["c"]
        row = {"i": i, "name": name(c if c is not None else b), "basis": _basis(it), "words": [],
               "delta": {"dx": None, "dy": None, "dw": None, "dh": None, "own": None}, "split": None,
               "flagged": None, "cascade": None, "b": _box(b), "c": _box(c), "side": None, "partial": partial}
        if regions is not None:
            n, m = flag.get(i, (0, 0))
            row["flagged"] = (n if b is not None else None, m if c is not None else None)
        if b is None or c is None:
            row["status"] = "unpaired"
            row["side"] = "prod" if b is not None else "mig"
            arm = "checkpoint" if b is not None else "baseline"
            row["words"].append(f"No matching block found on the {arm}.")
            n = (row["flagged"] or (None, None))[0 if b is not None else 1]
            if n:
                row["words"].append(f"Applitools flagged {_areas(n)} here on the {'baseline' if b is not None else 'checkpoint'} "
                                    f"(matched to this block by position).")
            out.append(row)
            continue
        # every change is rounded once (half away from zero) and the rounded number is the one compared and printed
        dx, dy, dw, dh = (_r(c[k] - b[k]) for k in ("x", "y", "w", "h"))
        a = _directly_above(pairs, i, tol)
        above_paired = a is not None and pairs[a]["b"] is not None
        carried = (_r((pairs[a]["c"]["y"] + pairs[a]["c"]["h"]) - (pairs[a]["b"]["y"] + pairs[a]["b"]["h"]))
                   if above_paired else 0)
        own = dy - carried
        row["delta"] = {"dx": dx, "dy": dy, "dw": dw, "dh": dh, "own": own}
        moved_v, moved_h = abs(dy) > tol, abs(dx) > tol
        sized = abs(dh) > tol or abs(dw) > tol
        if not (moved_v or moved_h or sized):
            # a partial capture cannot prove Same place: the row stays (its box is drawn, its flagged areas count
            # on it, a cascade breaks across it) but says nothing
            row["status"] = "same"
            if not partial:
                row["words"].append(SAME_WORDS)
        elif moved_v and not moved_h and not sized and abs(own) <= tol:
            row["status"] = "moved_with_above"
            row["words"].append(MWA_WORDS.format(tol=tol))
        else:
            row["status"] = "resized" if sized else "moved"
            w = row["words"]
            if moved_v:
                w.append(f"Starts {_px(dy)} px {'lower' if dy > 0 else 'higher'} than on the baseline (page structure).")
            if moved_h:
                w.append(f"{_px(dx)} px to the {'right' if dx > 0 else 'left'} of where it is on the baseline "
                         f"(page structure).")
            if abs(dh) > tol:
                w.append(f"{_px(dh)} px {'taller' if dh > 0 else 'shorter'} (page structure).")
            if abs(dw) > tol:
                w.append(f"{_px(dw)} px {'wider' if dw > 0 else 'narrower'} (page structure).")
            # the cause split: the block directly above is paired, both parts beyond tolerance and pulling the
            # same way as the move, and they sum to it
            if (moved_v and above_paired and abs(carried) > tol and abs(own) > tol
                    and (carried > 0) == (own > 0) == (dy > 0)
                    and carried + own == dy):
                row["split"] = (carried, own)
                w.append(f"about {_px(carried)} from the block above, about {_px(own)} not explained by it")
        if row["flagged"] and sum(row["flagged"]) and row["words"]:
            n, m = row["flagged"]
            row["words"].append(f"Applitools flagged {_areas(n)} here on the baseline, {m} on the checkpoint "
                                f"(matched to this block by position).")
        out.append(row)

    # cascades: runs of two or more consecutive Moved-with-above rows (a kept Same row breaks a run), named after
    # the block directly above the run's first row, by the same geometry the row's own carried change used
    cascades, run_ = [], []
    for k in range(len(out) + 1):
        if k < len(out) and out[k]["status"] == "moved_with_above":
            run_.append(k)
            continue
        a = _directly_above(pairs, out[run_[0]]["i"], tol) if run_ else None
        if len(run_) >= 2 and a is not None:
            cid = len(cascades)
            top = pairs[a]["c"]
            head = name(top)
            said = _q(head) if _heading(top) else head
            for x in run_:
                out[x]["cascade"] = cid
            cascades.append({"id": cid, "rows": [out[x]["i"] for x in run_], "heading": head,
                             "words": f"{len(run_)} blocks below {said} moved by about the same amount as the "
                                      f"block above them (within {tol}px)"})
        run_ = []

    # repeats: rows whose own printed change agrees within tol of each other (a chain whose whole spread is
    # within tol), quoted min to max; a chain spread wider than tol does not collapse at all
    repeats = []
    for dim, more, less in (("dh", "taller", "shorter"), ("dw", "wider", "narrower")):
        vals = sorted((r["delta"][dim], r["i"]) for r in out
                      if r["status"] in ("moved", "resized") and abs(r["delta"][dim]) > tol)
        chains, cur = [], []
        for v, i in vals:
            if cur and v - cur[-1][0] > tol:
                chains.append(cur)
                cur = []
            cur.append((v, i))
        if cur:
            chains.append(cur)
        for ch in chains:
            lo, hi = ch[0][0], ch[-1][0]
            if len(ch) < REPEAT_MIN or hi - lo > tol:
                continue
            a, z = sorted((abs(lo), abs(hi)))
            span = f"{a}px" if a == z else f"{a} to {z}px"
            repeats.append({"dim": dim, "rows": sorted(i for _, i in ch), "min": a, "max": z,
                            "words": f"{len(ch)} blocks similar: {span} {more if lo > 0 else less}"})

    return {"rows": out, "cascades": cascades, "repeats": repeats, "between": between,
            "limits": [LIMIT_WORDS[k] for k in ("partial", "fixed") if k in limits]}


def is_issue(row, threshold):
    """A row is a Layout issue when its block is unpaired (unless the page structure is partial), or when it is
    neither Same place nor Moved with above and its own change (left edge, width, height, or the move not carried
    from the block directly above) is beyond `threshold` px. The threshold never changes a row's words."""
    if threshold < MIN_THRESHOLD:
        raise ValueError(f"Layout drift threshold must be at least {MIN_THRESHOLD}px, got {threshold}")
    if row["status"] == "unpaired":
        return not row.get("partial")
    if row["status"] in ("moved_with_above", "same"):
        return False
    d = row["delta"]
    return any(abs(d[k]) > threshold for k in ("dx", "dw", "dh", "own"))
