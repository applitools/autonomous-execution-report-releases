"""The "Speed & accessibility" view: the review sheet, answered per page by
the review page. Python computes every cell and every word (PYTHON-OWNS-CLAIMS); the page lays it out.

The sheet's grid: Performance and Accessibility, each Original (production) and EDS (migrated), each Mobile and
Desktop -- 8 score cells a page. Each cell is held twice, from two sources never merged:

- ours, "Lighthouse (this machine)": performance = the median score of that form's 3 runs on the side
  (speed_reading); accessibility desktop = the JUDGED `a11y` reading's score (a11y_reading, A11Y-DESKTOP-DEFAULT:
  a reading at phone size is never a desktop number); accessibility mobile = the `a11y_mobile` score
  (a11y_reading.mobile_scores -- a score cell only, never issues).
- psi: a measured psi.json entry when there is one ("PSI (fetched <time>)"), else the review sheet
  (review_sheet; "PSI (review sheet, scanned <date>)", R-SHEET-PSI). Every value says which.

A cell with no number holds "none" with a short reason and the full sentence (`why`), never a bare blank
(R-NO-BLANK-SPEED). Change = EDS - Original per metric and form, per source; Worst change is the most negative over the
four pairs of ONE source (T2: never a fallback across sources); a sheet row whose numbers are for another URL is
flagged and left out of Worst change. The CSV copies the sheet's cell format with OUR numbers and never
echoes the sheet's own.

Pure: no network, no clock; reads no file. The engine's `machine` is never carried.
"""

import csv
import io
import math
import re
from urllib.parse import urlsplit

import a11y_lane
import a11y_reading as ar
import psi_lane
import speed_reading as sr

METRICS = ("performance", "accessibility")
SIDES = ("original", "migrated")
FORMS = ("mobile", "desktop")            # the sheet's order: "72 mobile / 97 desktop"
KEY = {"original": "prod", "migrated": "mig"}
OURS = "Lighthouse (this machine)"
OURS_SHORT = "Lighthouse, this machine"
PSI = "PageSpeed Insights"
PSI_SHEET = "PSI (review sheet)"
SIDE_HEAD = {"original": "Original (production)", "migrated": "EDS (migrated)"}
SIDE_CSV = {"original": "Original", "migrated": "EDS"}
METRIC_HEAD = {"performance": "Performance", "accessibility": "Accessibility"}
FORM_HEAD = {"mobile": "Mobile", "desktop": "Desktop"}
# Got worse (the Overview's count and the view's filter): R-ONE-WORSE, speed_reading's one definition (P5b T-1) -- a
# performance drop beyond the 10-point noise floor, any accessibility drop (a deterministic weighting of checks)
WORSE = sr.SCORE_FLOOR
FLOOR_WORDS = f"worse = performance more than {WORSE['performance']} points lower, accessibility any point lower"
NOTE_CHARS = 40          # P5b T-8: a sheet note inline past this many characters ends in an ellipsis
DIFFER_SHORT = "Different machines and throttling: the two sources differ by design."
DIFFER = ("The two sources run on different machines with different throttling, so their numbers differ by design; "
          "neither is corrected to the other.")
NO_PSI = "no PageSpeed Insights reading: Google refused without a key, and no review sheet given"
SHEET_LINK, PSI_LINK = "PSI report \u2197", "Run a new PSI analysis \u2197"
MIXED = "no pair to compare (mixed sources)"     # A fetched PSI number is never paired with the sheet's
PSI_BAD = "PSI file unreadable here"            # A malformed psi.json value is never a number
UNREADABLE = "not readable"
OTHER_URL = "sheet numbers for another URL"


# --- small helpers -------------------------------------------------------------------------------------------------

def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _score(v):
    """A 0-100 score: a finite number in range (P4c I2: 150, -3, 1e400 are not scores)."""
    return _num(v) and 0 <= v <= 100


def _host(url):
    return (urlsplit(url or "").hostname or "").lower()


def _utc(iso):
    m = re.match(r"(\d{4}-\d\d-\d\d)T(\d\d:\d\d)", iso or "")
    return f"{m.group(1)} {m.group(2)} UTC" if m else None


def _plural(n, one, many=None):
    return f"{n} {one if n == 1 else (many or one + 's')}"


BANDS = (("good", 90, "90-100"), ("average", 50, "50-89"), ("poor", 0, "0-49"))   # Lighthouse's own colour bands


def band(v):
    """Lighthouse's band for a 0-100 score: good 90-100, average 50-89, poor 0-49; None for no number or a number out
    of 0-100. Never raises."""
    return sr.score_band(v) if _score(v) else None   # one definition: the Overview's speed badges use the same


def _has(v, bad=None):
    """A cell holding score v; a v that is not a 0-100 score is no number (`bad` is its (short, why))."""
    if not _score(v):
        return _none(*(bad or (UNREADABLE, "The score recorded here is not a 0 to 100 score, so it is not shown.")))
    v = int(round(v))
    return {"value": v, "text": str(v), "short": None, "why": None, "band": band(v)}


def _none(short, why):
    return {"value": None, "text": "none", "short": short, "why": why, "band": None}


_http_error = ar.http_error     # one parse, one sentence, with demo_page.http_error


def _stored(doc, run_id):
    """The readings file's pages when it is this run's (8-character id, and the full id when it records one); else {}.
    A file of another run is never read (as demo_page._speed_pages)."""
    if not isinstance(doc, dict) or not run_id:
        return {}
    if doc.get("run") != run_id[:8] or (doc.get("run_full") and doc.get("run_full") != run_id):
        return {}
    return a11y_lane.stored_pages(doc.get("pages"))   # joined by the one page path (task INDEX-READINGS)


# --- ours ----------------------------------------------------------------------------------------------------------

def _speed_cells(speed, form, urls):
    """{original, migrated} performance cells for one form, from speed_reading; plus the reading itself."""
    r = sr.reading(speed, form, urls=urls if isinstance(urls, dict) else None)
    if r["key"] in ("slower", "faster", "same"):
        return {s: _has(r["sides"][KEY[s]]["score"]) for s in SIDES}, r
    if r["key"] == "not_measured":
        why = f"No Lighthouse speed run of this page on {form} yet."
        return {s: _none("not measured yet", why) for s in SIDES}, r
    if r["key"] == "not_compared":
        return {s: _none("not compared", r["word"].replace("Speed:", f"Speed ({form}):", 1) + ".") for s in SIDES}, r
    # not measured: fewer than 3 runs on a side -- a side WITH 3 measured runs and a whole median keeps its own number,
    # but only when speed_reading would compare that side once the other is whole (P4c I1: never another form's runs,
    # never a side that ends on another host)
    e = sr.form_entry(speed, form) or {}
    off = _never_compared(e, form, urls)
    if off:
        return {s: _none("not compared", f"Speed ({form}): not compared ({off}).") for s in SIDES}, r
    out = {}
    for s in SIDES:
        side = e.get(KEY[s]) if isinstance(e.get(KEY[s]), dict) else {}
        med = side.get("median") if isinstance(side.get("median"), dict) else {}
        n = sr._completed(side)
        if side.get("measured") and n >= sr.REPEATS and _num(med.get("score")) and \
                all(_num(med.get(metric)) for _, metric, *_ in sr.READ):
            out[s] = _has(med["score"])
            continue
        reasons = sorted({sr.reason_word(x["reason"]) for x in sr._runs(side) if not x.get("measured")
                          and x.get("reason")}) or ([sr.reason_word(side["reason"])] if side.get("reason") else [])
        out[s] = _none(sr.NO_SCORE.format(n=min(n, sr.REPEATS), of=sr.REPEATS),
                       f"Lighthouse completed {min(n, sr.REPEATS)} of {sr.REPEATS} runs of the "
                       f"{'production' if s == 'original' else 'migrated'} page on {form}, so it has no median"
                       + (f" ({'; '.join(reasons)})." if reasons else "."))
    return out, r


def _never_compared(e, form, urls):
    """speed_reading's step 3 over an entry whatever its run counts: the words it would print when it refuses to
    compare (runs of another form; a side's final URL on another host than its anchor), else None."""
    other = sorted({r["form"] for k in ("prod", "mig") for r in sr._runs(e.get(k)) if r.get("form")
                    and r["form"] != form})
    if other:
        return f"runs measured as {', '.join(other)}, not {form}"
    for k, name in sr.SIDES:
        anchor = sr._host((urls or {}).get(k) if isinstance(urls, dict) else None)
        for run in sr._runs(e.get(k)):
            fin = run.get("final")
            if not fin:
                continue
            home = anchor or sr._host(run.get("requested"))
            if not home or sr._host(fin) != home:
                return f"{name} page redirects to {sr._host(fin) or fin}"
    return None


def _a11y_entry(page):
    """The page's accessibility entry, whatever each side holds: -- a base URL side that is missing or
    is not a record is that side's state (Not checked yet / Not counted), never a reason to drop a counted checkpoint."""
    e = (page or {}).get("a11y")
    return e if isinstance(e, dict) else None


def checkpoint_http_error(page):
    """The checkpoint (the migrated site) answered the page with an HTTP error -- the one HTTP error that stops its
    accessibility check; a11y_reading.side_http_error, the source demo_page reads too."""
    return ar.side_http_error(page, "mig")


def _garbled(entry):
    """The page's accessibility record is there but is not a record ("x", a list, a number) -- both sides
    read Not counted (the reading could not be read), as the Accessibility tab reads it, never Not checked yet."""
    return isinstance(entry, dict) and entry.get("a11y") is not None and not isinstance(entry.get("a11y"), dict)


_http_words = ar.side_http_words


def _unreadable_a11y():
    st = ar.not_counted(None, unreadable=True)
    return {**_none(ar.STATE_WORD[st["key"]], st["row"]), "state": st["key"]}


def _a11y_desktop(e, expected, page=None, checkpoint_http=False):
    """A side with no counted reading names its state in the accessibility words (a11y_reading
    STATE_WORD, the row its pages print as the reason), never "not measured" -- the checkpoint's from the page's own
    state when the build gave it one (p.a11y.reason, as every other surface reads it), the base URL's from its side."""
    out = {}
    own = ((page or {}).get("a11y") or {}).get("reason") if isinstance((page or {}).get("a11y"), dict) else None
    for side in SIDES:
        if side == "migrated" and checkpoint_http:   # only the checkpoint's own HTTP error stops it
            out[side] = {**_none(ar.STATE_WORD["not_compared"], f"Applitools' data shows {_http_words(page, 'mig')}: "
                                                                "accessibility could not be checked."),
                         "state": "not_compared"}
            continue
        result, _ = ar.checked_side(e, KEY[side], expected)
        if result:
            out[side] = _has(result["score"])
            continue
        st = own if side == "migrated" and isinstance(own, dict) and own.get("key") in ar.STATE_WORD else \
            ar.not_counted(e, expected, side=KEY[side])
        if side == "original" and st["key"] == "not_compared":   # the production site's error
            out[side] = {**_none(ar.STATE_WORD["not_compared"], f"Applitools' data shows {_http_words(page, 'prod')}: "
                                                                "the base URL is not compared."), "state": "not_compared"}
            continue
        out[side] = {**_none(ar.STATE_WORD[st["key"]], st["row"]), "state": st["key"]}
    return out


# OUR mobile accessibility score is not shown until mobile accessibility is
# its own lane. Display only: the phone-size reading stays in a11y-perf.json and every page keeps its
# a11yMobile; here each such cell carries no number, so it makes no change, no worse count, no Overview row and no CSV
# part. Google's mobile accessibility (the sheet / PSI) is theirs and unchanged. Flip to True when R-13 lands.
A11Y_MOBILE_SHOWN = False
A11Y_MOBILE_HIDDEN = ("not shown", "Our mobile accessibility score is not shown until mobile accessibility is its own "
                      "lane; a phone-size reading is kept, never shown or compared.")


def _a11y_mobile_hidden():
    return {s: {**_none(*A11Y_MOBILE_HIDDEN), "hidden": True} for s in SIDES}


def _hidden(m, f):
    """True for our accessibility mobile cells while A11Y_MOBILE_SHOWN is off."""
    return m == "accessibility" and f == "mobile" and not A11Y_MOBILE_SHOWN


def _a11y_mobile(page):
    sc = ar.mobile_scores(page or {})
    e = ar._mobile_entry(page or {}) if isinstance(page, dict) else None
    out = {}
    for s in SIDES:
        v = sc[KEY[s]]
        if v is not None:
            out[s] = _has(v)
        elif e is None:
            out[s] = _none("not measured yet", "No Lighthouse accessibility run of this page on mobile yet.")
        else:
            side = e.get(KEY[s]) if isinstance(e.get(KEY[s]), dict) else {}
            reason = side.get("reason")
            out[s] = _none(ar.short_reason(reason) if reason else "not measured",
                           f"Lighthouse did not give a mobile accessibility score for the "
                           f"{'production' if s == 'original' else 'migrated'} page"
                           + (f" ({reason})." if reason else "."))
    return out


def _latest(entry):
    """The latest time any reading of this page was taken (speed runs, judged or mobile accessibility sides)."""
    try:
        return _latest_of(entry)
    except Exception:
        return None


def _latest_of(entry):
    times = []
    for form in sr.FORMS:
        e = sr.form_entry((entry or {}).get("speed"), form) or {}
        for s in ("prod", "mig"):
            times += [r.get("fetched") for r in sr._runs(e.get(s)) if r.get("measured")]
    for k in ("a11y", ar.MOBILE):
        e = (entry or {}).get(k)
        if isinstance(e, dict):
            times += [e[s].get("fetched") for s in ("prod", "mig") if isinstance(e.get(s), dict)
                      and e[s].get("measured")]
    times = sorted(t for t in times if isinstance(t, str))
    return times[-1] if times else None


# --- PSI -----------------------------------------------------------------------------------------------------------

def _sheet_short(c, form):
    t = " ".join(str(c.get("text") or "").split())
    if not t:
        return "sheet: empty"
    if not re.search(r"\d", t):
        head = t.split("(")[0].strip()
        return f"{head} (sheet)" if len(head) > 2 else f"sheet: '{t}'"
    if not re.search(r"mobile|desktop", t, re.I):
        return f"sheet: '{t if len(t) <= 8 else t[:7] + chr(0x2026)}'"
    if "0 to 100" in (c.get("why") or ""):
        return "sheet: not a score"
    if f"no {form} score" in (c.get("why") or ""):
        return f"sheet: no {form} score"
    return f"sheet: '{t}'"


_MISSING = object()


def _dig(d, *keys):
    """d[k1][k2]...: None when a key is absent; _MISSING when a step that is present is not a record."""
    for k in keys:
        if d is None:
            return None
        if not isinstance(d, dict):
            return _MISSING
        d = d.get(k)
    return d


def _psi_entry(psi_pages, path, form, s):
    """(entry or None, malformed): psi.json's entry for one page, form and side. A present step that is not a record
    (a page that is a string, a form that is a list) is malformed, never a crash."""
    e = _dig(psi_pages, path, "psi", form, KEY[s])
    if e is _MISSING or (e is not None and not isinstance(e, dict)):
        return None, True
    return e, False


def _psi_bad(m):
    return dict(_none(PSI_BAD, f"psi.json holds a {m} value here that is not a 0 to 100 score, or is not a reading at "
                               "all; it is not shown and the sheet is not put in its place."), src=None)


def _kind(src):
    """A PSI cell's source kind: fetched (psi.json) or the sheet; None for no source."""
    return None if not src else "fetched" if src.startswith("PSI (fetched") else "sheet"


def _psi_cells(path, http, psi_pages, review):
    """{metric: {side: {form: cell}}}, {side: link}, flags, notes."""
    page = (review or {}).get(path)
    out = {m: {s: {} for s in SIDES} for m in METRICS}
    for m in METRICS:
        for s in SIDES:
            for f in FORMS:
                if http:
                    out[m][s][f] = dict(_none("HTTP error", f"Applitools' data shows {http}: not compared."), src=None)
                    continue
                e, bad = _psi_entry(psi_pages, path, f, s)
                if bad or (e and e.get("status") == "measured" and e.get(m) is not None and not _score(e.get(m))):
                    out[m][s][f] = _psi_bad(m)
                    continue
                if e and e.get("status") == "measured" and _score(e.get(m)):
                    c = _has(e[m])
                    fetched = e.get("fetched_at") if isinstance(e.get("fetched_at"), str) else None
                    c["src"] = f"PSI (fetched {_utc(fetched) or 'time not recorded'})"
                    href = e.get("analysis_url")
                    c["link"] = {"href": href, "text": PSI_LINK} if isinstance(href, str) and href else None
                    out[m][s][f] = c
                    continue
                if page is None:
                    c = _none("not on sheet", "The review sheet has no row for this page, and PageSpeed "
                                              "Insights gave no reading.") if review is not None else \
                        _none("no PSI reading", NO_PSI)
                    if e and isinstance(e.get("reason"), str) and e.get("reason") and review is None:
                        c["why"] = f"{e['reason']}; no review sheet given."
                    out[m][s][f] = dict(c, src=None)
                    continue
                sc = page[s][m]
                if sc.get(f) is not None:
                    c = _has(sc[f])
                else:
                    c = _none(_sheet_short(sc, f), sc.get("why") or "the sheet gives no number here")
                c["src"] = page.get("source")
                link = page[s].get("link")
                c["link"] = {"href": link, "text": SHEET_LINK} if link and (page[s].get("link_form") in (None, f)) \
                    else None
                if sc.get("note"):
                    c["note"] = f'sheet: "{sc["note"]}"'
                    n = " ".join(str(sc["note"]).split())
                    c["noteShort"] = f'sheet: "{n if len(n) <= NOTE_CHARS else n[:NOTE_CHARS - 1].rstrip() + chr(0x2026)}"'
                out[m][s][f] = c
    return out, page


# --- change and worst --------------------------------------------------------------------------------------------

def _mixed(cells, m, f):
    """True when both sides of a PSI pair have a number from different sources (one fetched, one the sheet's)."""
    o, g = cells[m]["original"][f], cells[m]["migrated"][f]
    return o["value"] is not None and g["value"] is not None and _kind(o.get("src")) != _kind(g.get("src"))


def _change(cells, psi=False):
    """EDS - Original per metric and form; None without both numbers, and for PSI when the two numbers come from
    different sources (P4c C1: a fetched number is never paired with the sheet's)."""
    return {m: {f: (cells[m]["migrated"][f]["value"] - cells[m]["original"][f]["value"]
                    if cells[m]["migrated"][f]["value"] is not None and cells[m]["original"][f]["value"] is not None
                    and not (psi and _mixed(cells, m, f)) else None) for f in FORMS} for m in METRICS}


def _chips(change):
    """R-ONE-WORSE's chip per metric and form (speed_reading.score_change), None without a change."""
    return {m: {f: sr.score_change(m, change[m][f]) for f in FORMS} for m in METRICS}


def _worst(change):
    """The most negative change, a WORSE one (R-ONE-WORSE) before any inside the floor; its chip decides the colour."""
    best = None
    for m in METRICS:
        for f in FORMS:
            v = change[m][f]
            if v is None:
                continue
            rank = (sr.score_change(m, v)["key"] != "worse", v)
            if best is None or rank < best["rank"]:
                best = {"value": v, "metric": m, "form": f, "rank": rank}
    if best is None:
        return None
    v = best.pop("rank")[1]
    chip = best["chip"] = sr.score_change(best["metric"], v)
    within = f" ({sr.WITHIN})" if chip["key"] == "same" else ""
    best["key"] = chip["key"]
    # the view's Worst change sort (ascending): a change that got worse first, most negative first, then the rest
    best["rank"] = v - 1000 if chip["key"] == "worse" else v
    best["text"] = f"{chip['arrow']}{abs(v)} {best['form']} {best['metric']}{within}" if v < 0 else "no drop"
    return best


def _worse(change):
    return {m: {f: change[m][f] is not None and sr.score_change(m, change[m][f])["key"] == "worse" for f in FORMS}
            for m in METRICS}


# --- the row ----------------------------------------------------------------------------------------------------------

def _speed_part(r):
    word = r["word"].replace("Speed:", f"Speed ({r['form']}):", 1)
    if r["key"] == "not_measured_runs":   # P5b T-10: one wording, "no score: 2 of 3 runs"; the sentence under it
        d = r.get("detail") or ""
        return {"word": f"Speed ({r['form']}): {r['short']}", "line": r["line"],
                "decided": (d[:1].upper() + d[1:] + ".") if d else None, "sides": None}
    sides = None
    if r.get("sides"):
        sides = {s: {k: r["sides"][s][k] for k in ("score", "lcp_s", "cls", "tbt_ms")} | {"bands": r["sides"][s]["bands"]}
                 for s in ("prod", "mig")}
    return {"word": word, "line": r["line"], "decided": r.get("decided"), "sides": sides}


def _a11y_new(page, e, expected, http, unreadable=False):
    """`http`: the checkpoint answered an HTTP error; a production-only error leaves the base URL side
    Couldn't check (HTTP error) through the entry itself, so it is not
    assessed; `unreadable`: the record is not one. The not-assessed words are the five state words."""
    f = page.get("a11y") or ar.facts(e, http_error=bool(http), expected=expected)
    reg = {"available": False, "word": ar.not_assessed(e, expected, http_error=True), "cases": {}} if http else \
        {"available": False, "word": ar.not_assessed(None, unreadable=True), "cases": {}} if unreadable else \
        ar.regression(e, expected)
    names = [ar.plain(k) for k, v in reg["cases"].items() if v == "new"]
    key = "not_compared" if http or not reg["available"] else "new" if names else \
          "unsettled" if "unsettled" in reg["cases"].values() else "no_new"
    short = {"new": f"{len(names)} new", "no_new": "none new", "unsettled": "unsettled"}.get(key, "regression not assessed")
    rep = f.get("report") or {}
    reports = {k: {"file": v.get("file") or v.get("path", "").rsplit("/", 1)[-1], "sha256": v["sha256"]}
               for k, v in rep.items()}
    return {"count": len(names), "names": names, "key": key, "text": reg["word"], "short": short, "reports": reports}


def _ours(entry, expected, ours, speed, page=None):
    stored_urls = (entry or {}).get("urls")
    for f in FORMS:
        cells, r = _speed_cells((entry or {}).get("speed"), f, stored_urls)
        for s in SIDES:
            ours["performance"][s][f] = cells[s]
        speed[f] = _speed_part(r)
    e = _a11y_entry(entry)
    desk = {s: _unreadable_a11y() for s in SIDES} if _garbled(entry) else \
        _a11y_desktop(e, expected, page, checkpoint_http_error(page))
    mob = _a11y_mobile(entry) if A11Y_MOBILE_SHOWN else _a11y_mobile_hidden()
    for s in SIDES:
        ours["accessibility"][s]["desktop"] = desk[s]
        ours["accessibility"][s]["mobile"] = mob[s]


def _where(url):
    """(host, page path) of a URL, with or without its scheme (the build keeps host + path, the sheet a full URL)."""
    u = url if "://" in (url or "") else "https://" + (url or "")
    return _host(u), a11y_lane.page_path(u)


def _bundle_urls(page, entry, psi_pages):
    """{prod, mig}: each side's URL as the bundle has it (scheme and all), from the readings file (a11y_lane.pages
    over the bundle), else psi.json's (the same), else the build's own (host + path)."""
    out = {}
    psi_urls = _dig(psi_pages, page["path"], "urls")
    for k in ("prod", "mig"):
        cands = [((entry or {}).get("urls") or {}) if isinstance((entry or {}).get("urls"), dict) else {},
                 psi_urls if isinstance(psi_urls, dict) else {},
                 page.get("urls") if isinstance(page.get("urls"), dict) else {}]
        out[k] = next((c[k] for c in cands if isinstance(c.get(k), str) and c[k]), None)
    return out


def _row(page, entry, psi_pages, review, expected, hosts):
    path, http = page["path"], _http_error(page)
    urls = page.get("urls") or {}
    ours = {m: {s: {} for s in SIDES} for m in METRICS}
    speed = {}
    if http:
        cell = _none("HTTP error", f"Applitools' data shows {http}: not compared.")
        for m in METRICS:
            for s in SIDES:
                for f in FORMS:
                    ours[m][s][f] = dict(cell)
        # accessibility reads each side as demo_page does -- the checkpoint is Couldn't check (HTTP
        # error) only when the migrated site answered one (checkpoint_http_error); a production-only error stops nothing
        try:
            desk = {s: _unreadable_a11y() for s in SIDES} if _garbled(entry) and not checkpoint_http_error(page) else \
                _a11y_desktop(_a11y_entry(entry), expected, page, checkpoint_http_error(page))
        except Exception:   # a malformed readings entry is not readable (as below), never a crash
            desk = {s: _unreadable_a11y() for s in SIDES}
        for s in SIDES:
            ours["accessibility"][s]["desktop"] = desk[s]
        for f in sr.FORMS:
            speed[f] = {"word": sr.WORDS["not_compared"].format(detail="HTTP error").replace(
                "Speed:", f"Speed ({f}):", 1), "line": None, "decided": None, "sides": None}
    else:
        try:
            _ours(entry, expected, ours, speed, page)
        except Exception:   # a malformed readings entry is not readable, never a crash and never a number (as M2)
            entry = None
            for m in METRICS:
                for s in SIDES:
                    for f in FORMS:
                        ours[m][s][f] = _none("not readable", "The reading recorded for this page could not be read.")
            for s in SIDES:   # accessibility in its own words -- unreadable is Not counted
                ours["accessibility"][s]["desktop"] = _unreadable_a11y()
            for f in sr.FORMS:
                speed[f] = _speed_part(sr.reading(None, f))
    psi, sheet_page = _psi_cells(path, http, psi_pages, review)

    run_urls = _bundle_urls(page, entry, psi_pages)
    flags = []
    if sheet_page and not http:
        for s, host in (("original", hosts[0] if hosts else None), ("migrated", hosts[1] if hosts else None)):
            url = sheet_page[s].get("url")
            if not url:
                continue
            # The sheet's URL against the run's own URL for that side, path AND host; and, as before, the
            # run's host for the side and the sheet's own path_why -- any of them flags (a flag only withholds numbers)
            run_url = run_urls[KEY[s]]
            other = bool((run_url and _where(url) != _where(run_url))
                         or (s == "migrated" and sheet_page.get("path_why"))
                         or (host and _host(url) and _host(url) != host.lower()))
            if other:
                flags.append(f"{'EDS' if s == 'migrated' else 'Original'}: sheet numbers are for {url}")

    change = {"ours": _change(ours), "psi": _change(psi, psi=True)}
    change_why = {"ours": {m: {f: None for f in FORMS} for m in METRICS},
                  "psi": {m: {f: MIXED if _mixed(psi, m, f) else None for f in FORMS} for m in METRICS}}
    worst = {"ours": None if http else _worst(change["ours"]),
             "psi": None if http or flags else _worst(change["psi"])}
    if flags:
        change["psi"] = {m: {f: None for f in FORMS} for m in METRICS}
        change_why["psi"] = {m: {f: OTHER_URL for f in FORMS} for m in METRICS}
    worse = {"ours": _worse(change["ours"]), "psi": _worse(change["psi"])}
    chips = {src: _chips(change[src]) for src in ("ours", "psi")}
    mixed_any = any(change_why["psi"][m][f] == MIXED for m in METRICS for f in FORMS)
    worst_text = {src: (worst[src]["text"] if worst[src] else "HTTP error" if http else
                        OTHER_URL if src == "psi" and flags else
                        MIXED if src == "psi" and mixed_any else "no pair to compare")
                  for src in ("ours", "psi")}
    e = _a11y_entry(entry)
    return {
        "id": page.get("id"), "path": path, "name": (sheet_page or {}).get("name"),
        "urls": {"prod": urls.get("prod"), "mig": urls.get("mig")}, "bundleUrls": run_urls, "http": http,
        "cells": {"ours": ours, "psi": psi}, "change": change, "changeWhy": change_why, "worst": worst, "worstText": worst_text, "worse": worse,
        "chips": chips,
        "flags": {"psi": flags}, "flagShort": OTHER_URL if flags else None, "speed": speed,
        "a11yNew": _a11y_new(page, None if checkpoint_http_error(page) else e, expected, checkpoint_http_error(page),
                             unreadable=_garbled(entry)),
        "sheetNote": (sheet_page or {}).get("note"),
        "sheetSource": (sheet_page or {}).get("source"),
        "measured": None if http else _utc(_latest(entry)),
        "measuredIso": None if http else _latest(entry),
    }


# --- the sheet --------------------------------------------------------------------------------------------------------

def _psi_entries(psi_pages):
    """Every entry of psi.json that is a record; a malformed step is skipped, never a crash."""
    out = []
    for pg in psi_pages.values():
        forms = pg.get("psi") if isinstance(pg, dict) else None
        for sides in (forms.values() if isinstance(forms, dict) else ()):
            out += [e for e in (sides.values() if isinstance(sides, dict) else ()) if isinstance(e, dict)]
    return out


def _any(row, src):
    return any(row["cells"][src][m][s][f]["value"] is not None for m in METRICS for s in SIDES for f in FORMS)


def _versions(stored, paths):
    v = set()
    for p in paths:
        try:
            v |= _versions_of(stored.get(p) if isinstance(stored.get(p), dict) else {})
        except Exception:
            continue
    return sorted(v)


def _versions_of(entry):
    v = set()
    for form in sr.FORMS:
        e = sr.form_entry(entry.get("speed"), form) or {}
        for s in ("prod", "mig"):
            v |= {r["lighthouse"] for r in sr._runs(e.get(s)) if r.get("measured") and r.get("lighthouse")}
    for k in ("a11y", ar.MOBILE):
        e = entry.get(k)
        if isinstance(e, dict):
            v |= {e[s]["lighthouse"] for s in ("prod", "mig") if isinstance(e.get(s), dict)
                  and e[s].get("measured") and e[s].get("lighthouse")}
    return v


def _forms_measured(rows):
    forms = [f for f in ("desktop", "mobile") if any(r["cells"]["ours"][m][s][f]["value"] is not None
                                                    for r in rows for m in METRICS for s in SIDES)]
    return " + ".join(forms) or "no form"


def _scan_dates(review):
    return sorted({p.get("scan_date") for p in (review or {}).values() if p.get("scan_date")})


# RULED -9b (10-08): the first column reads "Worse / lower" and an accessibility row's count there "N lower" (row["show"]),
# never "worse": a lower accessibility score is Lighthouse's weighting of its checks, not a new failure (SCORE_LOWER)
OV_COLS = ["Worse / lower", "About the same", "Better"]
# final look F2: ONE split of a page whose score pair cannot be compared, used by both Overview cards (this
# table and demo_page.SPEED_OV's): an HTTP-error page is "Not compared (HTTP error)", a reading speed_reading refused to
# compare (a redirect to another host, runs of another form) "Not compared", anything else missing "Not measured". A
# column zero on every row is left out, in both cards
OV_GAPS = [["not_compared_http", "Not compared (HTTP error)"], ["not_compared", "Not compared"],
           ["not_measured", "Not measured"]]
# an accessibility row's missing pair is split by the state of the side that has no counted reading
# (the checkpoint's first), in the accessibility words -- never Performance's "Not measured"
# One cause, one column -- an HTTP-error page is "Not compared (HTTP error)" on every
# row, the accessibility row too (the table counts comparisons, not one side's state); the side cells keep Couldn't check
A11Y_GAPS = [["a11y_" + k, ar.STATE_WORD[k]] for k in ("not_checked", "not_counted", "could_not")]
ALL_GAPS = OV_GAPS + A11Y_GAPS
# below 700px the table scrolls inside its card (PI-1); this says so where a column is off-screen
OV_SCROLL_CUE = "Scroll the table sideways for every column."


def ov_gap(row, m, f, src="ours"):
    """The OV_GAPS key of a row's metric and form that has no pair to compare."""
    cells = row["cells"][src][m]
    if m == "accessibility" and f == "desktop" and src == "ours":
        # each side's own state, the checkpoint's first; a side that answered an
        # HTTP error (Couldn't check (HTTP error), on either side) puts the pair under Not compared (HTTP error)
        sts = [cells[s][f].get("state") for s in ("migrated", "original") if cells[s][f]["value"] is None
               and cells[s][f].get("state")]
        if "not_compared" in sts:
            return OV_GAPS[0][0]
        return "a11y_" + (sts[0] if sts else "not_counted")
    if row.get("http"):
        return "not_compared_http"
    return "not_compared" if any(cells[s][f]["short"] == "not compared" for s in SIDES) else "not_measured"


def _ov_table(rows):
    """The Overview's small table over ours (Lighthouse, this machine): per metric and form, how many pages got worse,
    stayed about the same, got better (beyond the Got worse thresholds, mirrored), or have no pair to compare, split
    by OV_GAPS (a gap column zero on every row left out)."""
    out = []
    for m in METRICS:
        for f in FORMS:
            if _hidden(m, f):
                continue
            ch = [r["change"]["ours"][m][f] for r in rows]
            keys = [sr.score_change(m, c)["key"] for c in ch if c is not None]
            worse, better = keys.count("worse"), keys.count("better")
            gaps = [ov_gap(r, m, f) for r, c in zip(rows, ch) if c is None]
            # each page's column, in rows' order, so the page recounts the table over
            # the pages kept in review ("worse" / "same" / "better" / an ALL_GAPS key)
            at = [ov_gap(r, m, f) if c is None else {"worse": "worse", "better": "better"}.get(
                sr.score_change(m, c)["key"], "same") for r, c in zip(rows, ch)]
            out.append({"metric": m, "form": f, "label": f"{METRIC_HEAD[m]} {f}",
                        "cells": [worse, len(ch) - worse - better - len(gaps), better],
                        "gaps": [gaps.count(k) for k, _ in ALL_GAPS], "at": at})
    keep = [i for i in range(len(ALL_GAPS)) if any(r["gaps"][i] for r in out)]
    for r in out:
        g = r.pop("gaps")
        # a gap column of the other kind does not apply to the row -- Performance's on an accessibility
        # row, the accessibility states on a Performance row -- so it holds no count (None) and prints blank, never 0
        own = A11Y_GAPS + OV_GAPS[:1] if r["metric"] == "accessibility" else OV_GAPS   # The HTTP column is both kinds
        r["cells"] += [g[i] if ALL_GAPS[i] in own else None for i in keep]
        r["own"] = [k for k, _ in own]
        # what each cell prints: the count, and an accessibility row's first count says "lower" (the ruled -9b word)
        r["show"] = ["" if n is None else f"{n} lower" if i == 0 and r["metric"] == "accessibility" else str(n)
                     for i, n in enumerate(r["cells"])]
    return {"cols": OV_COLS + [ALL_GAPS[i][1] for i in keep], "rows": out, "source": OURS, "floor": FLOOR_WORDS,
            "scrollCue": OV_SCROLL_CUE, "gapCols": [list(g) for g in ALL_GAPS]}


# final look F3: the line counts accessibility too, so it leads with "Scores", and a lower accessibility score
# reads "score lower", never "worse": a score is Lighthouse's weighting of its checks, not a new failure (the
# Accessibility card says which checks newly fail, desktop only)
SCORE_LOWER = "score lower"
LINE_FLOOR = (f"worse = performance more than {WORSE['performance']} points lower; {SCORE_LOWER} = accessibility any "
              f"point lower")


BOTH = {"performance": "measured on both sides", "accessibility": "with a score on both sides"}


def _overview(rows):
    """The Overview's headline, one clause per shown metric and form, each naming its coverage: "no page worse" is
    said only over the pages measured on both sides, with how many of the run's pages that is and why the rest have no
    pair (OV_GAPS' words, as the table's columns); a form with no page measured on both sides claims nothing for it,
    and a run with none anywhere says so and claims nothing at all (design review on one run, 10-11: the line read
    "no page worse" over 14 of 14 pages Not measured)."""
    n = len(rows)
    parts, compared_any = [], False
    for m in METRICS:
        for f in FORMS:
            if _hidden(m, f):
                continue
            ch = [r["change"]["ours"][m][f] for r in rows]
            k = sum(1 for c in ch if c is not None)
            worse = sum(1 for r in rows if r["worse"]["ours"][m][f])
            gaps = [ov_gap(r, m, f) for r, c in zip(rows, ch) if c is None]
            gap_words = ", ".join(f"{gaps.count(key)} {label[0].lower()}{label[1:]}" for key, label in ALL_GAPS
                                  if gaps.count(key))
            name = f"{f} {'performance' if m == 'performance' else 'accessibility'}"
            both = BOTH[m]    # accessibility is scored, its gaps are states (never "not measured")
            if not k:
                parts.append(f"no page {both} for {name} ({gap_words})")
                continue
            compared_any = True
            cover = f"{k} of {_plural(n, 'page')} {both}" + (f"; {gap_words}" if gap_words else "")
            if m == "performance":
                claim = f"{_plural(worse, 'page')} worse on {name}" if worse else f"no page worse on {name}"
            else:
                claim = (f"{_plural(worse, 'page')} with {name} {SCORE_LOWER}" if worse else
                         f"no {name} {SCORE_LOWER}")
            parts.append(f"{claim} ({cover})")
    if not compared_any:
        # each score says why it has no pair in its own words -- Performance's "not measured", the
        # accessibility states (never "measured on both sides" over pages not checked yet)
        return (f"Scores ({OURS_SHORT}): nothing is compared and no change is claimed: " + _or(parts) + ".")
    return f"Scores ({OURS_SHORT}): " + ", ".join(parts) + f" ({LINE_FLOOR})."


def _overview_kit(rows):
    """leave-out-pages T5 (PAGES-OUT-ABSOLUTE): _overview's words with each page's place in every clause, in rows'
    order ("worse" / "same" / an ALL_GAPS key), so the page re-says the headline over the pages kept in review. The
    page joins these exactly as _overview does; tests/test_demo_pages_out_perf_line.py pins the two equal."""
    clauses = []
    for m in METRICS:
        for f in FORMS:
            if _hidden(m, f):
                continue
            at = [("worse" if r["worse"]["ours"][m][f] else "same") if r["change"]["ours"][m][f] is not None
                  else ov_gap(r, m, f) for r in rows]
            clauses.append({"perf": m == "performance", "both": BOTH[m],
                            "name": f"{f} {'performance' if m == 'performance' else 'accessibility'}", "at": at})
    return {"clauses": clauses, "gaps": [[k, f"{label[0].lower()}{label[1:]}"] for k, label in ALL_GAPS],
            "head": f"Scores ({OURS_SHORT}): ", "none": "nothing is compared and no change is claimed: ",
            "floor": LINE_FLOOR, "lower": SCORE_LOWER}


def _or(parts):
    return parts[0] if len(parts) == 1 else "; ".join(parts[:-1]) + "; and " + parts[-1]


def _csv_cell(c, f):
    """One form's part of a sheet cell: "72 mobile" with a number, else the short reason the page shows, form in
    parentheses ("not measured yet (mobile)") -- never a bare "none"."""
    return f"{c['text']} {f}" if c["value"] is not None else f"{c['short'] or c['text']} ({f})"


def _csv_psi(c, f):
    if (c.get("src") or "").startswith("PSI (fetched"):
        return _csv_cell(c, f)
    if c["value"] is None and not c.get("src"):
        return _csv_cell(c, f)                  # HTTP error, not on sheet, PSI file unreadable here: as the page
    return f"not fetched ({f})"                 # the page shows the sheet's number here; this column is Google's only


def _csv(rows, psi_fetched):
    """The review sheet's layout: per side Link | Performance | Accessibility, so the six columns after the two
    URLs paste straight into the sheet's Original and EDS groups; the Link is that side's "Run a new PSI analysis"
    (mobile), the URLs as the bundle has them. The header still names the source of every number."""
    out = io.StringIO()
    w = csv.writer(out)
    head = ["Page", "Original URL", "Migrated URL"]
    for s in SIDES:
        head.append(f"{SIDE_CSV[s]} Link (Run a new PSI analysis, mobile)")
        head += [f"{SIDE_CSV[s]} {METRIC_HEAD[m]} ({OURS_SHORT})" for m in METRICS]
    blocks = [(s, m) for s in SIDES for m in METRICS]
    head += [f"{SIDE_CSV[s]} {METRIC_HEAD[m]} why" for s, m in blocks]
    if psi_fetched:
        head += [f"{SIDE_CSV[s]} {METRIC_HEAD[m]} (PageSpeed Insights, fetched)" for s, m in blocks]
    head += [f"Worst change ({OURS_SHORT})", "New accessibility failures (desktop)", "Lighthouse measured (UTC)",
             "HTTP error"]
    w.writerow(head)
    for r in rows:
        ours = r["cells"]["ours"]
        bu = r.get("bundleUrls") or r["urls"]
        line = [r["name"] or r["path"], bu["prod"] or "", bu["mig"] or ""]
        for s in SIDES:
            u = bu[KEY[s]]
            line.append(psi_lane.analysis_url(u, "mobile") if u else "")
            line += [" / ".join(_csv_cell(ours[m][s][f], f) for f in FORMS if not _hidden(m, f)) for m in METRICS]
        line += ["; ".join(f"{f}: {ours[m][s][f]['why']}" for f in FORMS
                           if ours[m][s][f]["value"] is None and not _hidden(m, f))
                 for s, m in blocks]
        if psi_fetched:
            psi = r["cells"]["psi"]
            line += [" / ".join(_csv_psi(psi[m][s][f], f) for f in FORMS) for s, m in blocks]
        line += [r["worstText"]["ours"], r["a11yNew"]["text"], r["measured"] or "not measured yet", r["http"] or ""]
        w.writerow(line)
    return out.getvalue()


def words(psi_label):
    """The words card's entries for every word the view prints."""
    floor = WORSE["performance"]
    return [
        {"term": "Speed & accessibility", "def": "One row per page answering the review sheet: "
         "Performance and Accessibility scores, Original and EDS, Mobile and Desktop, from one source at a time."},
        {"term": "review sheet", "def": "A spreadsheet given to the build of this file: one row per page with its "
         "Original and Migrated URLs and PageSpeed Insights scores typed by hand, as of its scan date. The build "
         "records the file it was given, not who keeps it. When none was given, no number here comes from one."},
        {"term": OURS, "def": "Lighthouse run by the computer that built this file: Performance is the median score "
         "of 3 runs of that form factor; Accessibility desktop is the judged reading at this run's desktop size; "
         "Accessibility mobile is a score at Lighthouse's phone screen, never judged for issues. Never Google's "
         "numbers."},
        {"term": "PageSpeed Insights (PSI)", "def": "Google's own Lighthouse service (pagespeed.web.dev), run on "
         "Google's servers with its own throttling. A PSI number is never ours; each says where it came from."},
        {"term": PSI_SHEET, "def": "PageSpeed Insights scores typed by hand into the review sheet, as "
         "of the sheet's scan date. Only a number written with mobile or desktop beside it is read; anything else "
         "reads none, quoting the sheet. Its \u201cPSI report \u2197\u201d link opens the stored PSI report behind "
         "the number."},
        {"term": "Run a new PSI analysis \u2197", "def": "Opens pagespeed.web.dev to run a fresh analysis of that "
         "page now; it is not the report behind the number shown."},
        {"term": "Original (production)", "def": "The page on the production site. The sheet calls it Original."},
        {"term": "EDS (migrated)", "def": "The page on the migrated site. The sheet calls it EDS; this page calls it "
         "migrated: the same thing, two names."},
        {"term": "Mobile, Desktop", "def": "The form factor Lighthouse measured as: a phone screen with a slowed "
         "network and processor, or a desktop screen. Scores of one are never compared with the other's."},
        {"term": "Worst change", "def": "EDS minus Original for the four pairs (performance and accessibility, "
         "mobile and desktop) of the source shown: a change that got worse first, then the most negative; \u25bc is "
         "a drop, \u25b2 a rise. A pair with a number missing on either side is not counted, and nothing is taken "
         f"from the other source. A drop inside the floor reads \u201c({sr.WITHIN})\u201d and is not coloured."},
        {"term": "Got worse", "def": f"A page whose EDS score is lower than its Original: performance by more than "
         f"{floor} points (lab scores move 5 to 10 points between runs on one computer), accessibility by any "
         f"point ({FLOOR_WORDS}). One definition: the Overview's Performance card and its line, the grid's chip "
         f"colours, \u201cOnly pages that got worse\u201d, Worst change and the Overview's speed table count these."},
        {"term": SCORE_LOWER, "def": "The Overview's Performance card: a page whose EDS accessibility score is lower "
         "than its Original by any point, Lighthouse (this machine). The score is Lighthouse's weighting of its checks, "
         "so a lower one is not a new failure; the Accessibility card and each page's block name the checks that "
         "newly fail on EDS (desktop only)."},
        # D3 E: the one definition of "within ±10" (the speed words' entry is gone): the Performance view and the speed
        # reading both print it
        {"term": sr.WITHIN, "def": f"A performance change of at most {floor} points either way (lab scores move 5 to "
         f"10 points between runs on one computer): printed with its number, neutral "
         f"(\u201c\u25bc6 ({sr.WITHIN})\u201d), never counted as worse or better."},
        # The accessibility term in the accessibility vocabulary (checkpoint / base URL)
        {"term": "New accessibility failures (desktop)", "def": "Lighthouse checks that fail on the checkpoint (the "
         "migrated page) and passed or did not apply on the base URL, at this run's desktop size; their plain names are "
         "listed."},
        {"term": MIXED, "def": "The PageSpeed Insights pair has one number fetched from Google and the other from "
         "the review sheet (the fetch was refused for one side): two readings taken at different times are never "
         "compared, so this pair is left out of Worst change and Got worse."},
        {"term": PSI_BAD, "def": "The PageSpeed Insights file holds something here that is not a 0 to 100 score (or "
         "not a reading at all): no number is shown, and the sheet's number is not put in its place."},
        {"term": UNREADABLE, "def": "The Lighthouse reading recorded here could not be read, or holds a score outside "
         "0 to 100: no number is shown."},
        {"term": "no pair to compare", "def": "Worst change has nothing to compare for this page: no metric and form "
         "has a number on both Original and EDS in the source shown."},
        {"term": "Have a number (N of M)", "def": "Under each column: of the M pages, how many have a number in that "
         "column for the source shown."},
        {"term": "Score bands", "def": "Lighthouse's own colours for a 0-100 score: 90-100 good (green), 50-89 "
         "average (orange), 0-49 poor (red). The number is always printed in the badge; the colour only repeats it."},
        # the heading names every column the table can print, the accessibility states too
        {"term": ", ".join(["Worse / lower", "N lower", "About the same", "Better"] + [w for _, w in ALL_GAPS]),
         "def": f"The Overview's Performance card's table, Lighthouse (this machine) only: per score, how many pages' EDS "
         f"score is lower than the Original (performance by more than {floor} points, counted worse; accessibility by "
         f"any point, counted \u201cN lower\u201d, never worse: see {SCORE_LOWER}), within that, "
         f"higher by as much; or, with no pair to compare, an HTTP-error page (Not compared (HTTP error)), a reading "
         f"refused for a redirect to another host or runs of another form (Not compared), or a number missing on "
         f"either side (Not measured). A page where either site answered an HTTP error is Not compared (HTTP error) on "
         f"every row, the accessibility row too (the page's own accessibility cells say Couldn't check (HTTP error) "
         f"for the side that answered it). An accessibility row splits any other missing score by the state of the "
         f"side without one, the checkpoint's first, in the accessibility words: Not checked yet, Not counted, Could "
         f"not be measured. The Page speed card splits its pages the same way. A column zero on every row is left "
         f"out, and a column of the other kind is blank on a row (Not compared and Not measured on the accessibility "
         f"row, the accessibility states on a Performance row)."},
        {"term": "Different machines and throttling", "def": DIFFER},
        {"term": "sheet numbers are for", "def": "The sheet's row for this page gives the address it measured, and that "
         "address is not this run's page (another path, or another host): its numbers are shown with this flag "
         "and are left out of Worst change."},
        {"term": "not on sheet", "def": "The review sheet has no row for this page."},
        {"term": "not measured yet", "def": "No Lighthouse run of this page in that form factor yet."},
        {"term": "no score: n of 3 runs", "def": "Lighthouse completed fewer than 3 speed runs of that side, so it has "
         "no median and no number."},
        {"term": "HTTP error", "def": "Applitools' data shows a site answered the page with an HTTP error; no score "
         "of either source is compared."},
        {"term": "sheet: '\u2026'", "def": "The sheet's own words in a cell that holds no score with mobile or "
         "desktop beside it, quoted as the sheet has them (the full words and why on hover and in the row's detail)."},
        {"term": "sheet: empty", "def": "The sheet leaves that cell empty."},
        {"term": "sheet numbers for another URL", "def": "The sheet's row gives an address that is not this run's "
         "page (another path or host); the row's detail names it. Those numbers are left out of Worst change."},
        {"term": "Lighthouse readings as of", "def": "The time of the latest Lighthouse reading this page holds, and "
         "how many pages have any number. A reading taken after this page was built is not in it until the page "
         "is rebuilt."},
    ]


def _psi_stamp(psi_fetched, review, n, fetched, psi_have, dates, sheet_have):
    """The PSI source's status line: which source, as of when, how many pages have a number (P5b T-7)."""
    parts = []
    if psi_fetched:
        parts.append(f"{PSI}, fetched {_utc(fetched[-1]) if fetched else 'time not recorded'}: {psi_have} of {n} pages")
    if review is not None:
        parts.append(f"{PSI_SHEET} as of {', '.join(dates) or 'date not given'}: {sheet_have} of {n} pages")
    return "; ".join(parts) or f"{PSI}: no reading (Google refused without a key, and no review sheet given)"


def sheet(pages, readings_doc, psi_doc, run_id, review=None, expected=None, hosts=None):
    """{about, columns, rows, counts, csv, ...}: the view's data. `pages` the build's pages (path, id, urls, http, and
    the a11y facts build attached); `readings_doc` a11y-perf.json; `psi_doc` psi.json; `review` review_sheet.read
    (or None); `expected` a11y_expected(bundle); `hosts` (prod, mig) of the run."""
    # a page whose production site answered an HTTP error has no base URL reading to compare --
    # the one source the Accessibility tab reads too (demo_page.attach_a11y)
    stored = ar.base_http_pages(_stored(readings_doc, run_id), pages)
    psi_pages = _stored(psi_doc, run_id) if isinstance(psi_doc, dict) else {}
    sheet_pages = (review or {}).get("pages") if review is not None else None
    rows = [_row(p, stored.get(p["path"]) if isinstance(stored.get(p["path"]), dict) else None, psi_pages,
                 sheet_pages, expected, hosts) for p in pages]
    n = len(rows)
    psi_fetched = any((c.get("src") or "").startswith("PSI (fetched") for r in rows for m in METRICS for s in SIDES
                      for f in FORMS for c in [r["cells"]["psi"][m][s][f]])
    psi_label = PSI if psi_fetched or review is None else PSI_SHEET

    cols = {src: {m: {s: {} for s in SIDES} for m in METRICS} for src in ("ours", "psi")}
    for src in cols:
        for m in METRICS:
            for s in SIDES:
                for f in FORMS:
                    have = sum(1 for r in rows if r["cells"][src][m][s][f]["value"] is not None)
                    cols[src][m][s][f] = {"have": have, "of": n, "text": f"{have} of {n}"}
    counts = {"pages": n, "columns": cols}
    for src in ("ours", "psi"):
        counts[src] = {"have": sum(1 for r in rows if _any(r, src)),
                       "worse": {m: {f: sum(1 for r in rows if r["worse"][src][m][f]) for f in FORMS} for m in METRICS},
                       "worsePages": sum(1 for r in rows if any(r["worse"][src][m][f] for m in METRICS for f in FORMS))}
    for r in rows:
        r["worseAny"] = {src: any(r["worse"][src][m][f] for m in METRICS for f in FORMS) for src in ("ours", "psi")}

    paths = [p["path"] for p in pages]
    latest = sorted(r["measuredIso"] for r in rows if r["measuredIso"])
    when = _utc(latest[-1]) if latest else None
    versions = _versions(stored, paths)
    have = counts["ours"]["have"]
    ours_about = (f"Lighthouse {', '.join(versions) or 'version not recorded'} on this machine, {_forms_measured(rows)}"
                  f", {when}: {have} of {n} pages have a number" if when else
                  f"Lighthouse (this machine): no reading yet: 0 of {n} pages have a number")
    if psi_fetched:
        entries = _psi_entries(psi_pages)
        fetched = sorted(e["fetched_at"] for e in entries if e.get("status") == "measured"
                         and isinstance(e.get("fetched_at"), str))
        refused = sorted({e["reason"] for e in entries if e.get("status") != "measured"
                          and isinstance(e.get("reason"), str) and e["reason"]})
        psi_have = sum(1 for r in rows if any((c.get("src") or "").startswith("PSI (fetched") and c["value"] is not None
                                              for m in METRICS for s in SIDES for f in FORMS
                                              for c in [r["cells"]["psi"][m][s][f]]))
        psi_about = (f"PageSpeed Insights (Google's servers), fetched {_utc(fetched[-1]) if fetched else 'time not recorded'}"
                     f": {psi_have} of {n} pages" + (f"; refused: {'; '.join(refused)}" if refused else ""))
        psi_lines = [psi_about]
    else:
        psi_lines = []
    if review is not None:
        dates = _scan_dates(sheet_pages)
        sheet_have = sum(1 for r in rows if any(r["cells"]["psi"][m][s][f]["value"] is not None
                                                and (r["cells"]["psi"][m][s][f].get("src") or "").startswith("PSI (review sheet")
                                                for m in METRICS for s in SIDES for f in FORMS))
        psi_lines.append(f"The review sheet (PageSpeed Insights scores typed by hand, scanned "
                         f"{', '.join(dates) or 'date not given'}): {sheet_have} of {n} pages have a number")
    if not psi_lines:
        psi_lines = ["PageSpeed Insights: no reading. Google refused without a key, and no review sheet given."]

    strip = [{"source": OURS, "measured": when or "not yet", "pages": f"{have} of {n}",
              "detail": f"{', '.join(versions) or 'version not recorded'}, {_forms_measured(rows)}"}]
    if psi_fetched:
        strip.append({"source": PSI, "measured": f"fetched {_utc(fetched[-1])}" if fetched else "fetched",
                      "pages": f"{psi_have} of {n}", "detail": "Google's servers" + ("; some refused" if refused else "")})
    if review is not None:
        strip.append({"source": PSI_SHEET, "measured": f"scanned {', '.join(dates) or 'date not given'}",
                      "pages": f"{sheet_have} of {n}", "detail": "typed by hand"})
    if len(strip) == 1:
        strip.append({"source": PSI, "measured": "none", "pages": f"0 of {n}", "detail": "refused without a key"})
    unmatched = None
    if review is not None:
        import review_sheet as rs
        mt = rs.match(sheet_pages, paths)
        unmatched = {"run_only": mt["run_only"], "sheet_only": mt["sheet_only"],
                     "skipped": [f"row {s['row']}: {s['why']}" for s in review.get("skipped") or []]}

    return {
        "about": {"ours": ours_about, "psi": "; ".join(psi_lines) if len(psi_lines) > 1 else psi_lines[0],
                  "psiLines": psi_lines, "differ": DIFFER, "differShort": DIFFER_SHORT, "strip": strip,
                  "stripCols": ["Source", "Measured", "Pages with a number", "How"]},
        "stamp": f"Lighthouse readings as of {when}: {have} of {n} pages" if when else
                 f"No Lighthouse reading yet: 0 of {n} pages",
        # P5b T-7: with the PSI toggle pressed the status line names its source
        "stamps": {"ours": f"Lighthouse readings as of {when}: {have} of {n} pages" if when else
                   f"No Lighthouse reading yet: 0 of {n} pages", "psi": _psi_stamp(psi_fetched, review, n,
                   fetched if psi_fetched else [], psi_have if psi_fetched else 0,
                   dates if review is not None else [], sheet_have if review is not None else 0)},
        "floor": FLOOR_WORDS,
        "asOf": latest[-1] if latest else None,
        "psiLabel": psi_label, "oursLabel": OURS,
        "columns": {"page": "Page", "metrics": [[m, METRIC_HEAD[m]] for m in METRICS],
                    "sides": [[s, SIDE_HEAD[s]] for s in SIDES], "forms": [[f, FORM_HEAD[f]] for f in FORMS],
                    "worst": "Worst change", "new": "New accessibility failures (desktop)", "footer": "Have a number"},
        # The table's caption, every word Python's -- the source, how many pages, how many have a number (the
        # strip's own count); with "Only pages that got worse" on, how many of them got worse
        "caption": {src: f"{OURS if src == 'ours' else psi_label} · {n} pages · {counts[src]['have']} with a number"
                    for src in ("ours", "psi")},
        "captionWorse": {src: f"{OURS if src == 'ours' else psi_label} · {counts[src]['worsePages']} of {n} pages got worse"
                         for src in ("ours", "psi")},
        "rows": rows, "counts": counts, "unmatched": unmatched,
        "overview": {"line": _overview(rows), "kit": _overview_kit(rows), "worse": counts["ours"]["worsePages"], "table": _ov_table(rows)},
        "csv": _csv(rows, psi_fetched), "words": words(psi_label),
        "a11yMobileShown": A11Y_MOBILE_SHOWN,
    }
