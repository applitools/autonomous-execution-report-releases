"""Triage panel reach (spec the design notes). Python owns the
facts the panel counts (PYTHON-OWNS-CLAIMS): a content id on every text, link and accessibility box (by
content, never position: stripHidden, without, the error-page strip and _place_a11y all filter those lists), the
page-grain reach of each issue, and each Applitools area's inferred counterparts. Pure functions over built data.

A box id is unique only together with its issue ref; `regions`
entries carry no bid -- their id is the page's blockKey `${session}-${arm}:${n}`, stable because regions are never
filtered."""
import collections
import math

AREAS = ("textAreas", "linkAreas", "a11yAreas")


def rnd(v):
    """PLAN-ROUND: half-up, so no reader computes an id another way (Python round is half-even)."""
    return int(math.floor(v + 0.5))


def _arms(data):
    for pid, p in enumerate(data["pages"]):
        for bp, s in (p.get("shots") or {}).items():
            for side in ("prod", "mig"):
                a = (s or {}).get(side)
                if a:
                    yield pid, p, bp, side, a


def _bid(L, g, p, bp, side, issues):
    r = ",".join(str(rnd(v)) for v in g["r"])
    if L == "textAreas":
        return f"t:{side}:{bp}:{r}"
    if L == "linkAreas":   # PLAN-LINKHREF: a link box carries no href; the issue holds it per side
        x = issues[g["issues"][0]] if g.get("issues") else {}
        return f"l:{side}:{bp}:{x.get(side) or ''}:{r}"
    # k (the box's index within its issue on that page) measured stable under every WCAG rebuild
    return f"a:{p['path']}:{bp}:{g.get('k')}"


def area_ids(data):
    """Stamp `bid` on every textAreas / linkAreas / a11yAreas entry with a place (mutates). A box with no place on the
    screenshot (`r` None: a hidden link with no box, fetch-clean on one run) gets none, and a stale one is removed: the
    page never draws it (linkFate/a11yFate "no place") and occAll skips a null bid, so no reader counts it as a box."""
    for _, p, bp, side, a in _arms(data):
        for L in AREAS:
            for g in a.get(L) or []:
                if g.get("r") is None:
                    g.pop("bid", None)
                    continue
                g["bid"] = _bid(L, g, p, bp, side, data["issues"])


def reach(data):
    """Spec §6: per issue, per page, per size, [migrated, production] counts of distinct boxes (PLAN-DUPBID: regions by
    slot, the other lists by bid). Link boxes count only for an issue that is not extension-only (JS linkBoxes). Page
    grain only -- no run-wide occurrence index (+5.08 MB on one run). A pure recompute that overwrites `reach`: it
    reads only the capture lists, never a previous `reach`, so a refresh re-annotating the data gets the same answer."""
    per = collections.defaultdict(lambda: collections.defaultdict(dict))
    for pid, p, bp, side, a in _arms(data):
        ids = collections.defaultdict(set)
        for n, g in enumerate(a.get("regions") or []):
            for i in g.get("issues") or []:
                ids[i].add(f"rg:{n}")
        for L in AREAS:
            for g in a.get(L) or []:
                for i in g.get("issues") or []:
                    if L == "linkAreas" and data["issues"][i].get("extOnly") or "bid" not in g:
                        continue   # a box with no place has no bid (area_ids) and is no box of the reach
                    ids[i].add(g["bid"])
        for i, s in ids.items():
            row = per[i][pid].setdefault(bp, [0, 0])
            row[0 if side == "mig" else 1] = len(s)
    for x in data["issues"]:
        x["reach"] = {str(q): dict(per[x["id"]].get(q, {})) for q in x["pages"]}


def counterparts(data):
    """PLAN-CP: crossCandidates' rule (exact issue list, else a shared issue, at most 6, in slot order) over every
    region of the other arm at the same size -- from data, never from what is drawn. Overwrites `cp`; omitted when
    there is none."""
    for _, p, bp, side, a in _arms(data):
        o = p["shots"][bp].get("prod" if side == "mig" else "mig")
        O = (o or {}).get("regions") or []
        for g in a.get("regions") or []:
            g.pop("cp", None)
            want = g.get("issues") or []
            if not want or not O:
                continue
            exact = [n for n, r in enumerate(O) if r.get("issues") == want]
            cand = exact or [n for n, r in enumerate(O) if set(r.get("issues") or []) & set(want)]
            if 0 < len(cand) <= 6:
                g["cp"] = cand


def annotate(data):
    """Called by demo_page.write after stable_ids, so refs and ids are final, and again by
    measurement_refresh.refresh over data that already carries all three: each step recomputes and overwrites."""
    area_ids(data)
    reach(data)
    counterparts(data)
