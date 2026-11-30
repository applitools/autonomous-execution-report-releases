"""Checkpoint accessibility results and optional base URL regression context.
Every recorded checkpoint failure is an issue, independently of base measurement or audit state.
Desktop checks use the run's captured viewport. Mobile readings remain scores only.
Python owns the claims rendered by the review UI and exports; no network access here.
"""

import hashlib
import json
import math
import os
import re

KEYS = ("not_measured", "not_compared", "new", "unsettled", "no_new")   # least settled first
WORDS = {
    "not_measured": "Accessibility: not measured",
    "not_compared": "Accessibility: not compared \u2014 {detail}",
    "new": "Accessibility: {n} new failure{s} on migrated",
    # R-A11Y-UNSETTLED: no new failure, but a check failing on migrated that Lighthouse could not
    # run on production -- whether it is new cannot be said, so the page never reads "no new failures".
    "unsettled": "Accessibility: whether new cannot be said for {n} check{s} failing on migrated",
    "no_new": "Accessibility: no new failures",
}
SIDES = (("prod", "production"), ("mig", "migrated"))

DEFINITIONS = {
    "Accessibility": "Lighthouse's automated accessibility checks (axe-core rules) run on each page, production and "
                     "migrated, on a desktop screen at the run's captured desktop size where it has one. Automated "
                     "checks find some accessibility problems, not all; Lighthouse lists further items to check by "
                     "hand, which this record does not judge.",
    "new failure on migrated": "A check that fails on the migrated page and passed, or did not apply, on the "
                               "production page. It lifts the page, as every check failing on migrated does.",
    "fixed": "A check that fails on production and passes, or does not apply, on migrated.",
    "fails on both": "A check that fails on production and on migrated: not new, but it fails on migrated, so it "
                     "lifts the page.",
    "unsettled": "A check that fails on one side while on the other Lighthouse could not run it (it errored or is "
                 "missing), so whether it is new cannot be said. When the failing side is migrated it lifts the page.",
    "not compared": "One side was measured and the other was not, so no check is compared; the reason is given.",
    "not measured": "Lighthouse did not complete on the page (the page answered an error, timed out, or Lighthouse "
                    "failed), was never run, or what was recorded of the run could not be read. Not measured is "
                    "neither a pass nor a failure. A reading taken at another screen than this run's (for example "
                    "at phone size, when the run was captured on desktop) is not measured either: it is never "
                    "judged, and the page says to measure again.",
    "score": "Lighthouse's accessibility score, 0-100: a weighted share of the automated checks passed. Shown beside "
             "the findings; it decides nothing.",
    "element": "One place on the page a failing check points at (a button, an image, a link).",
    "lifts": "Puts an issue on the page, so the page reads as having differences until someone marks that issue Not a "
             "problem. For accessibility every check that fails on migrated lifts the page, whether it is new, fails "
             "on both or is unsettled: production only labels the failure. A fixed check "
             "fails on production alone, is listed, and never lifts.",
}

_SHORT = (  # (pattern on the engine's reason, short words) -- first match wins
    (r"^Lighthouse timed out", "timed out"),
    (r"ERRORED_DOCUMENT_REQUEST.*\(Status code: (\d+)\)", "page answered {0}"),
    (r"CHROME_INTERSTITIAL_ERROR", "the browser refused the page"),
    (r"^Lighthouse could not measure the page: ([A-Z_]+)", "Lighthouse error {0}"),
    (r"^Lighthouse wrote no report", "no report"),
    (r"^Lighthouse's report could not be read", "report unreadable"),
    (r"^Lighthouse gave no .* score", "no score"),
    (r"^no Chromium found", "no browser"),
    (r"^npx not found", "no Node.js"),
    # demo_serve.SPEED_REFUSED_REASON -- the reason's own "so it was not measured" never sits inside
    # a Could-not-be-measured row
    (r"host resolved to a loopback, private, link-local or unspecified address, or did not resolve",
     "its host was refused (a loopback, private, link-local or unspecified address, or it did not resolve)"),
    (r"^(Lighthouse exited \d+)", "{0}"),
)


EXPECTED_FORM = "desktop"   # A11Y-DESKTOP-DEFAULT; mobile accessibility is later work, by an explicit `expected`
# The reason says what was measured and what counts; the remedy is the Check button's, and the
# page names it only where it shows it (demo_page A11Y_BUTTON_ACT) -- a copy that cannot check names no remedy
PHONE = "measured at phone size; only a desktop reading counts"
OTHER_SIZE = "measured at {form}{size}, not at this run's size"


def _expected(e, expected):
    """The form and size a reading must have been taken at: the caller's `expected` ({form, width, height}) when given,
    else desktop at the size the lane asked for (the entry's `asked`; none asked: any desktop size). The entry's own
    `asked` form never stands in for desktop: a run asked at phone size is still not this record's reading."""
    src = expected if isinstance(expected, dict) else (e.get("asked") if isinstance(e.get("asked"), dict) else {})
    form = (expected or {}).get("form") if isinstance(expected, dict) else None
    return form or EXPECTED_FORM, src.get("width"), src.get("height")


def size_reason(e, expected=None):
    """Why the entry's reading is not this run's -- taken at another form factor, at another screen size than the
    one expected, or at a size its report does not name -- else None. A side with no report (form None, not measured)
    names no size and is read as before."""
    if not isinstance(e, dict):
        return None
    form, w, h = _expected(e, expected)
    out = []
    for s, _ in SIDES:
        side = e.get(s) if isinstance(e.get(s), dict) else {}
        got, vp = side.get("form"), side.get("viewport") if isinstance(side.get("viewport"), dict) else None
        size = f" {vp.get('width')}x{vp.get('height')}" if vp else ""
        if got is None:
            why = "measured at a size not recorded" if side.get("measured") else None
        elif got != form:
            why = PHONE if got == "mobile" and form == "desktop" else OTHER_SIZE.format(form=got, size=size)
        elif w is not None and (not vp or (vp.get("width"), vp.get("height")) != (w, h)):
            why = OTHER_SIZE.format(form=got, size=size)
        else:
            why = None
        if why and why not in out:
            out.append(why)
    return "; ".join(out) or None


MOBILE = "a11y_mobile"   # a page's mobile accessibility reading (a11y_lane.MOBILE_SLOT): scores only


def _mobile_entry(x):
    """The mobile reading of a page of a11y-perf.json (its `a11y_mobile`; else its `a11y` while that is still a reading
    taken at phone size, before a desktop run moves it) -- or `x` itself when it is an entry ({prod, mig})."""
    if not isinstance(x, dict):
        return None
    if "prod" in x or "mig" in x:
        return x
    for k in (MOBILE, "a11y"):
        e = x.get(k)
        if isinstance(e, dict) and isinstance(e.get("prod"), dict) and isinstance(e.get("mig"), dict):
            forms = {e[s].get("form") for s, _ in SIDES} - {None}
            if forms == {"mobile"}:
                return e
    return None


def mobile_scores(page_entry):
    """A page's MOBILE accessibility scores, for a score cell only -- never issues, tallies or "new on migrated"
    (A11Y-DESKTOP-DEFAULT: mobile accessibility issues are later work, per size, never mapped onto desktop ones).
    `page_entry`: a page of a11y-perf.json, or its a11y_mobile entry. {prod, mig: int|None, measured_at: earliest
    measured side's ISO time|None, lighthouse: version|None}. A side not measured or not recorded at mobile has no
    score, nor does any side of a malformed entry: never a desktop score in a mobile cell."""
    out = {"prod": None, "mig": None, "measured_at": None, "lighthouse": None}
    e = _mobile_entry(page_entry)
    if not isinstance(e, dict) or malformed(e):   # an entry not of the engine's shape gives no score at all
        return out
    times, versions = [], []
    for s, _ in SIDES:
        side = e.get(s)
        if not (isinstance(side, dict) and side.get("measured") and side.get("form") == "mobile"
                and _score(side.get("score"))):
            continue
        out[s] = int(round(side["score"]))
        if isinstance(side.get("fetched"), str):
            times.append(side["fetched"])
        if isinstance(side.get("lighthouse"), str):
            versions.append(side["lighthouse"])
    out["measured_at"] = min(times) if times else None
    out["lighthouse"] = ", ".join(sorted(set(versions))) or None
    return out


def short_reason(reason):
    """The engine's reason for a run not measured, in a few words; the full reason stays in the readings file."""
    for pat, words in _SHORT:
        m = re.search(pat, reason or "", re.S)
        if m:
            return words.format(*m.groups())
    return reason or "no reason recorded"


def _plural(n, one, many):
    return one if n == 1 else many


def _others(e):
    """The parenthetical: fixed, fails on both, more on migrated, unsettled -- each only when there is one."""
    both = e.get("both") or []
    more = sum(1 for a in both if a.get("more_on_migrated"))
    parts = []
    if e.get("fixed"):
        parts.append(f"{len(e['fixed'])} fixed")
    if both:
        parts.append(f"{len(both)} {_plural(len(both), 'fails', 'fail')} on both")
    if more:
        parts.append(f"{more} with more on migrated")
    if e.get("unsettled"):
        parts.append(f"{len(e['unsettled'])} unsettled")
    return f" ({', '.join(parts)})" if parts else ""


def _measured(e):
    """Where and when, without the computer's name: form factor and screen, Lighthouse version, the earlier side's
    time (UTC)."""
    runs = [e.get(s) or {} for s, _ in SIDES]
    times = sorted(r["fetched"] for r in runs if r.get("fetched"))
    r = next((r for r in runs if r.get("lighthouse")), {})
    if not times or not r:
        return None
    m = re.match(r"(\d{4}-\d\d-\d\d)T(\d\d:\d\d)", times[0])
    when = f"{m.group(1)} {m.group(2)} UTC" if m else times[0]
    vp = r.get("viewport") if isinstance(r.get("viewport"), dict) else None
    size = f" {vp.get('width')}x{vp.get('height')}" if vp else ""
    return f"{(r.get('form') or 'unknown form').capitalize()}{size}, Lighthouse {r['lighthouse']}, {when}"


def _elements(n):
    return f"{n} element{'' if n == 1 else 's'}"


def _str(x):
    return x is None or isinstance(x, str)


def _score(x):
    """A number Lighthouse could have given: not a bool, not NaN or infinite (review of d0ac2220, M3)."""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


# the side fields the engine writes as text (or None): malformed and checked_side read the same list
SIDE_TEXT = ("raw", "sha256", "html", "html_sha256", "fetched", "lighthouse", "form", "reason")


def _check(a):
    """A check as the engine lists it: an object with a non-blank text id, and no negative element count."""
    if not (isinstance(a, dict) and isinstance(a.get("id"), str) and a["id"].strip()):
        return False
    return not any((_num(a.get(k)) or 0) < 0 for k in ("prod_items", "mig_items"))


def malformed(e):
    """True when an entry is not the shape the engine writes: a side that is not an object, a path,
    digest or time that is not text, a `failing` that is not an object, a measured side with no score, a check list
    that is not a list of checks with ids, a check with a blank id or a negative element count, a score that is NaN
    or infinite, or a check failing on migrated with 0 elements there. With both sides measured (review of d0ac2220,
    C1) the four lists new, both, unsettled and fixed must all be there, and the checks they say fail on migrated (new,
    both, unsettled on migrated) must be exactly migrated's `failing`: a list missing, emptied or short would read
    clean. Such an entry reads not measured -- never a crash, and never clean. None (never run) is not malformed."""
    if e is None:
        return False
    if not isinstance(e, dict):
        return True
    if e.get("asked") is not None and not isinstance(e["asked"], dict):
        return True
    for s, _ in SIDES:
        side = e.get(s)
        if not isinstance(side, dict):
            return True
        if not all(_str(side.get(k)) for k in SIDE_TEXT):
            return True
        if side.get("viewport") is not None and not isinstance(side["viewport"], dict):
            return True
        if side.get("failing") is not None and not isinstance(side["failing"], dict):
            return True
        if side.get("measured") and not _score(side.get("score")):
            return True
    for k in ("new", "both", "fixed", "unsettled"):
        v = e.get(k)
        if v is None:
            continue
        if not isinstance(v, list) or not all(_check(a) for a in v):
            return True
    on_mig = (e.get("new") or []) + (e.get("both") or []) + (e.get("unsettled") or [])
    if any(_num(a.get("mig_items")) == 0 for a in on_mig):
        return True
    if e["prod"].get("measured") and e["mig"].get("measured"):
        if any(not isinstance(e.get(k), list) for k in ("new", "both", "fixed", "unsettled")):
            return True
        listed = {a["id"] for a in e["new"] + e["both"]} | {a["id"] for a in _unsettled_on_mig(e)}
        return listed != set(e["mig"].get("failing") or {})
    return False


def _unsettled_on_mig(e):
    """The unsettled checks failing on migrated (Lighthouse could not run them on production)."""
    return [a for a in e.get("unsettled") or [] if a.get("mig_items") is not None]


# checked_side's reasons a reading of the right shape cannot be used, checked BEFORE its size (not_counted
# follows the same order)
BAD_READING = "reading could not be read"
INCOMPLETE = "audit results are incomplete"
# a11y_lane._absent's markers: the side was never run (Check base alone writes the checkpoint side so) -- Not checked yet,
# never "Could not be measured"
NEVER_RUN = ("Checkpoint not checked", "Base URL not checked")


def checked_side(e, side="mig", expected=None):
    """Validate just this side. Bad or absent base evidence cannot suppress checkpoint failures."""
    if not isinstance(e, dict) or not isinstance(e.get(side), dict):
        return None, "not checked"
    r = e[side]
    if not r.get("measured"):
        return None, short_reason(r.get("reason") or "not checked")
    failing = r.get("failing")
    if not _score(r.get("score")) or not isinstance(failing, dict):
        return None, BAD_READING
    # 10-29 D1/D2: a path, digest or time that is not text is a record that cannot be read (as attach_a11y reads it) --
    # never a crash at _measured's time, never a report linked at a non-text path
    if not all(_str(r.get(k)) for k in SIDE_TEXT):
        return None, BAD_READING
    if any(not isinstance(k, str) or not k.strip() or not isinstance(v, dict)
           or not _str(v.get("title")) or _num(v.get("items")) is None or _num(v.get("items")) < 0
           for k, v in failing.items()):
        return None, BAD_READING
    audits = r.get("audits")
    if not isinstance(audits, dict) or {k for k, v in audits.items() if v == "fail"} != set(failing):
        return None, INCOMPLETE
    probe = {"mig": r, "prod": {}, "asked": e.get("asked")}
    why = size_reason(probe, expected)
    return (None, why) if why else (r, None)


# A page whose checkpoint is not counted carries its state as data -- `kind`,
# the bare `reason` (None when there is none to give), the `row` every surface prints and the state's `key` (the band's
# and the Pages key's count key) -- so the band, the dialog, the tooltips and the Pages key read one field and nothing
# parses Python's English. ONE vocabulary: never run "Not checked yet"; the migrated site answered
# an HTTP error "Couldn't check (HTTP error)" (it contributes no issue); a reading that exists but cannot be counted
# (another screen size, unreadable, incomplete) "Not counted"; a check that gave no reading "Could not be measured".
NOT_COUNTED = {"not_checked": "Not checked yet", "http_error": "Couldn't check (HTTP error)",
               "other_size": "Not counted: {r}", "unreadable": "Not counted: {r}", "incomplete": "Not counted: {r}",
               "failed": "Could not be measured: {r}"}
STATE_KEY = {"not_checked": "not_checked", "http_error": "not_compared", "other_size": "not_counted",
             "unreadable": "not_counted", "incomplete": "not_counted", "failed": "could_not"}
NOT_COUNTED_KEYS = ("not_checked", "not_counted", "could_not")   # the three not-counted count keys, in the band's order
UNREADABLE = "the reading could not be read"
INCOMPLETE_ROW = "its audit results are incomplete"


# each state its own mark on the Pages table (one dash stood for three), named by the key under the table;
# an incomplete reading (judged, but checks could not be evaluated) its own too
STATE_MARK = {"incomplete": "inc", "not_checked": "notyet", "not_counted": "uncounted", "could_not": "nogo",
              "not_compared": "http"}
# each state's short word, as the Performance tab's accessibility cells print it
STATE_WORD = {"not_checked": "Not checked yet", "not_counted": "Not counted", "could_not": "Could not be measured",
              "not_compared": "Couldn't check (HTTP error)"}


def not_counted(e, expected=None, http_error=False, unreadable=False, side="mig"):
    """The page's not-counted state ({kind, key, reason, row}), or None when its checkpoint reading is counted. `side`
   : "prod" reads the base URL's side the same way (the Performance tab names both sides' states)."""
    def out(kind, reason=None):
        return {"kind": kind, "key": STATE_KEY[kind], "reason": reason,
                "row": NOT_COUNTED[kind].replace("{r}", reason or ""),
                # a reading at another size has a remedy -- the shown checkpoint button (buttons.act)
                **({"act": True} if kind == "other_size" else {})}
    if http_error or (isinstance(e, dict) and isinstance(e.get(side), dict) and e[side].get(HTTP_MARK)):
        return out("http_error")    # A side that answered an HTTP error (with_base_http marks the base URL's)
    if unreadable:
        return out("unreadable", UNREADABLE)
    got, why = checked_side(e, side, expected)
    if got:
        return None
    if isinstance(e, dict) and e.get(side) is not None and not isinstance(e.get(side), dict):
        return out("unreadable", UNREADABLE)     # a side recorded as something else cannot be read
    if not isinstance(e, dict) or not isinstance(e.get(side), dict):
        return out("not_checked")
    mig = e[side]
    if not mig.get("measured"):    # checked_side's order: a side not measured says why, whatever its size
        if not mig.get("reason") or mig.get("reason") in NEVER_RUN:
            return out("not_checked")
        return out("failed", why)
    # checked_side's order -- the reading's shape before its size, so the two never disagree on one entry
    if why == BAD_READING:
        return out("unreadable", UNREADABLE)
    if why == INCOMPLETE:
        return out("incomplete", INCOMPLETE_ROW)
    return out("other_size", why)


def checkpoint_failures(e, expected=None):
    side, _ = checked_side(e, expected=expected)
    return [{"id": k, "title": v.get("title"), "mig_items": v.get("items"), "prod_items": None}
            for k, v in (side.get("failing") or {}).items()] if side else []


# A regression not assessed names the side that stops it by that side's state, in the five
# state words (its not_counted row) -- never "checkpoint not checked" or a bare engine reason
NOT_ASSESSED = "Regression not assessed; {side}: {row}"
NOT_ASSESSED_SIDE = {"mig": "checkpoint", "prod": "base URL"}
# the screen-size case in the same "; side: state" form (both sides counted, at different sizes)
NOT_ASSESSED_SIZES = "Regression not assessed; base URL and checkpoint: measured at different screen sizes"


# A page whose PRODUCTION site answered
# an HTTP error in Applitools' data contributes no accessibility comparison -- its base URL side reads Couldn't check (HTTP
# error) and leaves the regression, the Score distribution, "N of M pages with a score on both sides", the base URL's count
# and "N fixed", as Speed's "not compared (HTTP error)" and ERRPAGE-NO-ISSUES do. The checkpoint keeps its own reading
# (only the checkpoint's own error stops it). ONE source: both the Accessibility tab (demo_page.attach_a11y)
# and the Performance tab (perf_sheet.sheet) read the readings through base_http_pages, so every reader of the base side
# (checked_side, not_counted, regression, summary, facts, row) sees the same marked side.
HTTP_MARK = "httpError"
BASE_HTTP_REASON = "the base URL answered an HTTP error"


def http_code(c):
    """An HTTP status as a number -- THE one parse of a code: demo_page, perf_sheet and
    demo_serve read it, and the page reads the words Python ships (page.httpError, page.httpWords), never parsing a code
    itself. A finite number, written any way, is its whole part: "404", 404.0, "404.0" and "4e2" are 404, 404, 404 and
    400, and a non-integral one truncates however it is written (404.5 and "404.5" are 404; 399.9 and "399.9" are 399,
    no error). Anything else ("n/a", None, "", inf, nan) is no code. The page's legacy-data
    fallback reads a code the same way."""
    try:
        return int(c)
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        f = float(c)
    except (TypeError, ValueError):
        return 0
    return int(f) if math.isfinite(f) else 0


def side_http_codes(page, side):
    """The codes of `side` ("prod" / "mig") Applitools' data shows answered an HTTP error (4xx/5xx), as numbers."""
    h = (page or {}).get("http") if isinstance(page, dict) else None
    return [n for n in (http_code(c) for c in ((h.get(side) or []) if isinstance(h, dict) else [])) if n >= 400]


def side_http_error(page, side):
    """True when Applitools' data shows `side` ("prod" / "mig") of the page answered an HTTP error (4xx/5xx)."""
    return bool(side_http_codes(page, side))


def side_http_words(page, side):
    """ "Production site: 404" -- one side's HTTP error in words (its codes, as numbers, joined by "or")."""
    name = "Production" if side == "prod" else "Migrated"
    return f"{name} site: {' or '.join(str(c) for c in side_http_codes(page, side))}"


def http_error(page):
    """ERROR-PAGES: "Migrated site: 404" when either site answered the page with an HTTP error
    (4xx/5xx), "; "-joined when both did; None when neither did. demo_page ships it on each page (httpError), the page's
    httpErr reads it."""
    return "; ".join(side_http_words(page, s) for s in ("prod", "mig") if side_http_codes(page, s)) or None


def http_words(page):
    """Each site's HTTP status in words, every code as http_code parsed it ("HTTP: production 404, migrated 200", "HTTP
    404 on both sites", "HTTP status not reported"); a value that is no code prints as written. demo_page ships it on each
    page (httpWords), the page's vendor line title reads it ("404", never "404.0", as httpErr prints)."""
    h = (page or {}).get("http") if isinstance(page, dict) else None
    h = h if isinstance(h, dict) else {}
    a, b = ([str(http_code(c) or c) for c in (h.get(s) or [])] for s in ("prod", "mig"))
    if not a and not b:
        return "HTTP status not reported"
    if len(a) == 1 and len(b) == 1 and a[0] == b[0]:
        return f"HTTP {a[0]} on both sites"
    w = lambda c: " or ".join(c) if c else "not reported"   # noqa: E731
    return f"HTTP: production {w(a)}, migrated {w(b)}"


def with_base_http(e, page):
    """When the page's production site answered an HTTP error, its base URL
    side is replaced by a marked side that was not measured (never a reading of an error page); else `e` itself."""
    if not isinstance(e, dict) or not side_http_error(page, "prod"):
        return e
    return {**e, "prod": {"measured": False, "reason": BASE_HTTP_REASON, HTTP_MARK: True}}


def base_http_pages(stored, pages):
    """{path: page entry}: `stored` with every page whose production site answered an HTTP error carrying its marked
    accessibility entry (with_base_http) -- a new dict; the stored pages are never altered. R64
    holds whether or not the page has an accessibility entry -- a page with none yet (a fresh build, before any check)
    gets one whose checkpoint side reads as never run (a11y_lane's own NEVER_RUN marker: Not checked yet) and whose base
    URL side is marked; a record that is not a record keeps it as its checkpoint side (Not counted: the reading could not
    be read) beside the marked base URL side; a page ENTRY that is not one is read as no entry. Every reader of the base side then says Couldn't check (HTTP error)."""
    out = dict(stored or {})
    for p in pages or ():
        path = p.get("path") if isinstance(p, dict) else None
        if path is None or not side_http_error(p, "prod"):
            continue
        v = out.get(path)
        # a page entry that is not one holds no reading -- its checkpoint reads as it does with no
        # HTTP error (as never run: Not checked yet), and its base URL side is marked like any other
        v = v if isinstance(v, dict) else {}
        a = v.get("a11y")
        if not isinstance(a, dict):
            a = {"mig": {"measured": False, "reason": NEVER_RUN[0]}} if a is None else {"mig": a}
        out[path] = {**v, "a11y": with_base_http(a, p)}
    return out


def base_http_marked(e):
    """True when `e` (an accessibility entry) carries base_http_pages' mark on its base URL side."""
    return isinstance(e, dict) and isinstance(e.get("prod"), dict) and bool(e["prod"].get(HTTP_MARK))


def not_assessed(e, expected=None, side="mig", http_error=False, unreadable=False):
    """The not-assessed sentence for `side` (the side with no counted reading; `http_error`: the checkpoint answered one;
    `unreadable`: the page's record is not a record at all, m2)."""
    st = not_counted(e, expected, http_error=http_error, unreadable=unreadable, side=side) or \
        {"row": NOT_COUNTED["not_checked"]}
    return NOT_ASSESSED.format(side=NOT_ASSESSED_SIDE[side], row=st["row"])


def regression(e, expected=None):
    """Optional comparison, derived afresh from independently recorded sides at the same viewport."""
    mig, _ = checked_side(e, expected=expected)
    prod, _ = checked_side(e, "prod", expected)
    if not mig:
        return {"available": False, "word": not_assessed(e, expected), "cases": {}}
    if not prod:
        return {"available": False, "word": not_assessed(e, expected, side="prod"), "cases": {}}
    if mig.get("form") != prod.get("form") or mig.get("viewport") != prod.get("viewport"):
        return {"available": False, "word": NOT_ASSESSED_SIZES, "cases": {}}
    cases = {}
    for a in checkpoint_failures(e, expected):
        state = prod["audits"].get(a["id"])
        cases[a["id"]] = ("new" if state in ("pass", "na") else
                           "both" if state == "fail" else "unsettled")
    fixed = sum(1 for k in prod["failing"] if mig["audits"].get(k) in ("pass", "na"))
    n = {k: sum(v == k for v in cases.values()) for k in ("new", "both", "unsettled")}
    # 10-29 D3: "more on migrated" -- a check failing on both with more failing elements on migrated than on production
    more = sum(1 for k, v in cases.items() if v == "both"
                    and (_num(mig["failing"][k].get("items")) or 0) > (_num(prod["failing"].get(k, {}).get("items")) or 0))
    word = (f"Regression comparison: {n['new']} newly failing checks, {n['both']} fail on both, "
            f"{n['unsettled']} inconclusive, {fixed} fixed. Base URL checked {prod.get('fetched') or 'at an unrecorded time'}; "
            f"checkpoint checked {mig.get('fetched') or 'at an unrecorded time'}.")
    return {"available": True, "word": word, "cases": cases, "fixed": fixed, "more": more, "counts": n}


def reading(e, expected=None):
    side, why = checked_side(e, expected=expected)
    out = {"key": "not_measured", "word": "Accessibility: checkpoint not measured" + (f" ({why})" if why else ""),
           "lifts": False, "measured": None, "size": why}
    if side:
        n = len(side["failing"])
        errors = sum(v == "error" for v in side["audits"].values())
        key = "failed" if n else "incomplete" if errors else "clear"
        word = f"{n} failing checkpoint check{'s' if n != 1 else ''}" if n else "no automated checkpoint failures found"
        if errors:
            word += f"; {errors} {_plural(errors, 'check', 'checks')} could not be evaluated"
        out.update(key=key, word="Accessibility: " + word, lifts=bool(n), size=None,
                   measured=_measured({"mig": side, "prod": {}}))
    out["line"] = out["word"] + "."
    return out


def row(path, e, http_error=False, expected=None):
    r = reading(e, expected)
    if http_error:
        r.update(key="not_compared", lifts=False, word="Accessibility: checkpoint not checked (HTTP error)")
    side, _ = checked_side(e, expected=expected)
    base, _ = checked_side(e, "prod", expected)
    reg = regression(e, expected) if not http_error else {"available": False}
    return {"path": path, "accessibility": r["word"], "lifts": "yes" if r["lifts"] else "no",
            "failed": len(side["failing"]) if side and not http_error else "",
            "new": reg.get("counts", {}).get("new", ""), "fixed": reg.get("fixed", ""),
            "fails_on_both": reg.get("counts", {}).get("both", ""),
            "more_on_migrated": reg.get("more", ""), "unsettled": reg.get("counts", {}).get("unsettled", ""),
            "production_score": base["score"] if base and not http_error else "",
            "migrated_score": side["score"] if side and not http_error else "",
            "new_on_migrated": "; ".join(k for k, v in reg.get("cases", {}).items() if v == "new")}


def summary(pages, shown, expected=None, under=None, http_error=(), states=None, base_states=None):
    """The run's checkpoint tally. `under`: the label of a setting other than the default, said in the
    line as the rules Lighthouse runs under it; the caller decides what is the default.
    `http_error`: the shown paths whose checkpoint (the migrated site) answered an HTTP error -- the caller's
    checkpoint_http_error set: their migrated side is not checked (as facts reads them); their base side still counts
    toward base URL coverage. One unreadable entry reads not measured, never a lost band.

    Also the run's coverage -- the migrated site measured on n of N,
    the base URL on n of N, at the one screen size this run is judged at -- and every failure on the migrated site (a
    check failing on a page) split new vs base URL / also on base URL / base URL not measured, in that order; `band` is
    the two lines the Accessibility page prints, coverage first. A page whose checkpoint is not counted is counted under
    its state: not checked yet, not counted, could not be measured -- `states` {path: state key} when the
    caller has the page's own not_counted (the review page's p.a11y.reason.key), else not_counted here.
    P6-m2: a page whose base URL is not counted carries that side's state too (`baseKey`; `base_states` the review page's
    p.a11y.baseReason.key), so the band breaks the base URL's uncounted pages down as it does the checkpoint's."""
    facts, audits = [], {}
    for path in shown:
        e = (pages.get(path) or {}).get("a11y")
        try:
            b_ok = checked_side(e, "prod", expected)[0] is not None
            if path in http_error:
                key, found = "not_compared", []
            else:
                key, fails = reading(e, expected)["key"], checkpoint_failures(e, expected)
                reg = regression(e, expected) if fails else {"available": False}
                found = [(a, _num(a["mig_items"]) or 0,
                          reg["cases"][a["id"]] if reg["available"] else
                          "base_not_measured" if not b_ok else "not_comparable") for a in fails]
        except Exception:   # an entry not the shape the engine writes: not counted, as attach_a11y reads it (a
            # count stored as text is not such a shape: here, facts and row all read it through _num n2)
            b_ok, key, found = False, "not_counted", []
        bkey = None
        if not b_ok:
            try:
                bkey = (base_states or {}).get(path) or not_counted(e, expected, side="prod")["key"]
            except Exception:
                bkey = "not_counted"
        if key == "not_measured":
            try:
                key = (states or {}).get(path) or not_counted(e, expected)["key"]
            except Exception:
                key = "not_counted"
        # ALTB-CONSISTENT: each page classified once; the band of any set of pages is the sum of their facts
        facts.append({"path": path, "key": key, "base": bool(b_ok), "baseKey": bkey,
                      "fails": [[a["id"], n, case] for a, n, case in found]})
        for a, n, case in found:
            item = audits.setdefault(a["id"], {"id": a["id"], "title": a["title"], "pages": 0, "elements": 0})
            item["pages"] += 1
            item["elements"] += n
    counts, coverage, split = band_tally(facts)
    coverage["size"] = _size_words(expected)
    head = f"Checkpoint accessibility with the {under} rules Lighthouse runs:" if under else "Checkpoint accessibility:"   # R34
    return {"counts": counts, "line": f"{head} {counts['failed']} pages with failures; "
            f"{counts['clear']} with no automated failures found; {counts['incomplete']} incomplete; "
            f"{counts['not_checked']} not checked yet; {counts['not_counted']} not counted; "
            f"{counts['could_not']} could not be measured.",
            "failed_audits": sorted(audits.values(), key=lambda a: (-a["pages"], a["id"])),
            "coverage": coverage, "split": split, "band": _band(counts, coverage, split, under), "pages": facts}


def _size_words(expected):
    """ "desktop at 1440x900": the one form and size this run's readings are judged at (A11Y-DESKTOP-DEFAULT)."""
    form, w, h = _expected({}, expected)
    return f"{form} at {w}x{h}" if w and h else f"{form} (Lighthouse's own {form} screen)"


# where the base URL has no counted reading, split by that side's state (the band's {gaps});
# I-N3: the split counts PAGES (a page failing two checks is one page), as the coverage clause counts its states
BASE_SPLIT = tuple("base_" + k for k in NOT_COUNTED_KEYS + ("not_compared",))


def band_tally(facts):
    """ALTB-CONSISTENT: the band's counts over a set of pages -- the sum of summary["pages"] facts. The review page
    sums the selected pages' facts the same way (a11yBandTally), so the band always counts the pages the grid counts."""
    counts = {k: 0 for k in ("failed", "clear", "incomplete", "not_compared") + NOT_COUNTED_KEYS}
    split = {k: 0 for k in ("checks", "pages", "failures", "new", "both", "base_not_measured", "unsettled",
                            "not_comparable") + BASE_SPLIT}
    ids, base = set(), 0
    bstates = {k: 0 for k in NOT_COUNTED_KEYS + ("not_compared",)}
    for f in facts:
        counts[f["key"]] += 1
        base += bool(f["base"])
        if not f["base"]:   # P6-m2: the base URL's uncounted pages by state (a page with no fact is not checked yet)
            bstates[f.get("baseKey") or "not_checked"] += 1
        if f["fails"]:
            split["pages"] += 1
        for cid, _n, case in f["fails"]:
            ids.add(cid)
            split["failures"] += 1
            split[case] += 1
        # the page, once, by the base URL side's state (no fact: not checked yet)
        if any(case == "base_not_measured" for _c, _n, case in f["fails"]):
            split["base_" + (f.get("baseKey") or "not_checked")] += 1
    split["checks"] = len(ids)
    return counts, {"pages": len(facts), "mig": sum(counts[k] for k in COMPARED), "base": base, "baseStates": bstates}, split


# ALTB-CONSISTENT (PYTHON-OWNS-CLAIMS): every word of the band, as templates the review page fills over the selected
# pages. "{x}" is a count or a filled piece; "{x|noun}" is the noun pair BAND_NOUNS[noun], singular when x is 1. {rules}
# and {size} are filled once, at build (band_words).
BAND_NOUNS = {"page": ["page", "pages"], "checkFails": ["check fails", "checks fail"]}
# the coverage clause, one source for the band's first line and a partial run's About row
COVER = "the migrated site (checkpoint) on {m} of {n} {n|page}{gaps}, the base URL on {base} of {n}{baseGaps}"
BAND_T = {
    "line1": "Counted on {size}: " + COVER + "; other screen sizes are not judged.",
    # the About row says what the counts are, as the band's "Counted on ...:" does
    "about": "{about}; counted: " + COVER + ".",
    "gaps": " ({list})", "gapSep": "; ",
    # the band's line-2 bracket counts the PAGES its failures are on, and says so
    "pageGaps": " (on {p} {p|page}: {list})",
    # each page not counted is named by its state, in the one vocabulary (NOT_COUNTED), in this order
    "gapParts": [["not_checked", "{k} not checked yet"], ["not_counted", "{k} not counted"],
                 ["could_not", "{k} could not be measured"], ["not_compared", "{k} couldn't check (HTTP error)"]],
    "empty": "No page is selected, so nothing is counted.",
    "none": "No page of the migrated site is counted, so no failure is known yet.",
    "allClear": "No automated failures found{rules} on the {m} counted {m|page}.",
    "noneKnown": "No counted page is known to be free of automated failures{rules}.",
    "incOnly": ("Checks could not be evaluated{rules} on {inc} {inc|page}; no counted page is known to be free of "
                "automated failures."),
    "someClear": "No automated failures found{rules} on {clear} of the {m} counted {m|page}{tail}",
    "incTail": "; checks could not be evaluated on {inc} {inc|page}.", "stop": ".",
    "fails": ("{c} {c|checkFails}{rules} on the migrated site, {where}. Failures (a check failing on a page): {f} \u2014 "
              "{parts}."),
    # counted, the word the coverage clause and the states use; never "on all 2"
    "whereOne": "on the {m} counted page", "whereAll": "on each of the {m} counted pages",
    "whereSome": "on {p} of the {m} counted pages",
    "partSep": ", ",
    # [split key, words, always said]: the first three always, in this order; the last two when not 0
    # The third part (always said) names the base URL's uncounted pages by their state words,
    # as the coverage clause does; "no result" keeps its one meaning. {gaps} is pageGaps -- the number
    # before it counts failures, the bracket counts the pages they are on ("on 2 pages: 1 not counted; 1 ...")
    "parts": [["new", "{k} new vs base URL", True], ["both", "{k} also on base URL", True],
              ["base_not_measured", "{k} where the base URL has no counted reading{gaps}", True],
              ["unsettled", "{k} inconclusive (the base URL could not run the check)", False],
              ["not_comparable", "{k} not comparable (different screen sizes)", False]],
    "restClear": "No automated failures found on {k} {k|page}", "restInc": "checks could not be evaluated on {k} {k|page}",
    "restIncFirst": "Checks could not be evaluated on {k} {k|page}", "restSep": "; ",
}


def band_words(under, size):
    """The band's templates for the WCAG setting in force (`under`: its label, None for the default) at this run's size."""
    # "with the <label> rules Lighthouse runs" -- never "under" a level, which reads as a conformance claim
    rules = f" with the {under} rules Lighthouse runs" if under else ""
    sub = lambda v: v.replace("{rules}", rules).replace("{size}", size)   # noqa: E731
    t = {k: ([[sub(y) if isinstance(y, str) else y for y in x] for x in v] if isinstance(v, list) else sub(v))
         for k, v in BAND_T.items()}
    return {"t": t, "nouns": BAND_NOUNS}


def band_fill(words, template, **v):
    """Fill one template; the page's a11yBandFill does the same."""
    nouns = words["nouns"]
    return re.sub(r"\{(\w+)(?:\|(\w+))?\}",
                  lambda m: nouns[m[2]][0 if v[m[1]] == 1 else 1] if m[2] else str(v[m[1]]), template)


def _listed(words, c, key="gaps"):
    """ " (1 not checked yet; 2 could not be measured)": each state counted in `c`, in gapParts' order; "" when none.
    key="pageGaps": " (on 2 pages: 1 not counted; 1 could not be measured)" -- says what it counts."""
    t = words["t"]
    g = [band_fill(words, w, k=c.get(k, 0)) for k, w in t["gapParts"] if c.get(k)]
    p = sum(c.get(k, 0) for k, _w in t["gapParts"])
    return band_fill(words, t[key], list=t["gapSep"].join(g), p=p) if g else ""


def _cover(counts, coverage, words):
    return {"m": coverage["mig"], "n": coverage["pages"], "base": coverage["base"], "gaps": _listed(words, counts),
            "baseGaps": _listed(words, coverage.get("baseStates") or {})}


def about_line(about, counts, coverage, words):
    """About's Accessibility row -- on a partial run (a page whose checkpoint or base URL has no counted
    reading) it names the coverage and each state as the band's first line does (one source, COVER); a run counted on
    every page on both sides keeps its row as it was."""
    n = coverage["pages"]
    if not n or (coverage["mig"] == n and coverage["base"] == n):
        return about
    return band_fill(words, words["t"]["about"], about=about, **_cover(counts, coverage, words))


def band_lines(counts, coverage, split, words):
    """The status band's two lines: what is measured first, then what fails on what is measured. A page
    not measured is never "no automated failures found"; every count says what it is out of. Mobile scores exist on
    some runs but are never judged, so the line says other sizes are not judged (never "not measured"). The page's
    a11yBandLines is this function, line for line, over the selected pages."""
    t = words["t"]
    f = lambda key, **v: band_fill(words, t[key], **v)   # noqa: E731
    n, m = coverage["pages"], coverage["mig"]
    if not n:
        return [t["empty"]]
    line1 = f("line1", **_cover(counts, coverage, words))
    clear, inc = counts["clear"], counts["incomplete"]
    if not m:
        return [line1, t["none"]]
    if not split["checks"]:
        # Only a clear page reads "no automated failures found"; an incomplete one is said apart
        if clear == m:
            return [line1, f("allClear", m=m)]
        if not clear:   # No page is clear -- never open with the all-clear words over zero pages
            return [line1, t["noneKnown"] if not inc else f("incOnly", inc=inc)]   # never "on 0 pages"
        return [line1, f("someClear", clear=clear, m=m, tail=f("incTail", inc=inc) if inc else t["stop"])]
    c, p = split["checks"], split["pages"]
    where = f("whereOne", m=m) if m == 1 else f("whereAll", m=m) if p == m else f("whereSome", p=p, m=m)   # never "1 of the 1"
    bg = _listed(words, {g: split.get("base_" + g, 0) for g, _ in t["gapParts"]}, "pageGaps")   # pages, said so
    parts = [band_fill(words, w, k=split[k], gaps=bg)
             for k, w, always in t["parts"] if always or split[k]]
    line2 = f("fails", c=c, where=where, f=split["failures"], parts=t["partSep"].join(parts))
    rest = ([f("restClear", k=clear)] if clear else []) + \
           ([f("restInc" if clear else "restIncFirst", k=inc)] if inc else [])
    if rest:   # one whole sentence, capitalised, every count with its noun
        line2 += " " + t["restSep"].join(rest) + t["stop"]
    return [line1, line2]


def _band(counts, coverage, split, under):
    return band_lines(counts, coverage, split, band_words(under, coverage["size"]))

PLAIN = {  # audit id -> plain name; Lighthouse's own title stays in the hover and the words card
    "color-contrast": "Text too faint to read (low contrast)",
    "button-name": "Button with no name",
    "image-alt": "Image with no text alternative",
    "link-name": "Link with no name",
    "aria-input-field-name": "Input field with no name",
    "heading-order": "Headings out of order",
    "label": "Form field with no label",
    "select-name": "Drop-down with no name",
    "document-title": "Page with no title",
    "html-has-lang": "Page language not set",
    "html-lang-valid": "Page language not valid",
    "list": "List built wrongly",
    "listitem": "List item outside a list",
    "frame-title": "Frame with no title",
    "meta-viewport": "Zooming blocked",
    "link-in-text-block": "Link told apart by colour only",
    "target-size": "Tap target too small or too close",
    "duplicate-id-aria": "Duplicate id used by assistive technology",
    "aria-allowed-attr": "ARIA attribute not allowed here",
    "aria-required-attr": "ARIA attribute missing",
    "aria-valid-attr-value": "ARIA attribute with a wrong value",
    "aria-hidden-focus": "Hidden element still takes keyboard focus",
    "tabindex": "Keyboard order forced (tabindex above 0)",
    "landmark-one-main": "Page with no main area",
    "skip-link": "Skip link that goes nowhere",
    "image-redundant-alt": "Image text repeats nearby text",
    "label-content-name-mismatch": "Visible label differs from its accessible name",
}
LH_TITLES = {  # Lighthouse 12.8.2's failing titles, for the words card when a run's entry does not carry one
    "color-contrast": "Background and foreground colors do not have a sufficient contrast ratio.",
    "button-name": "Buttons do not have an accessible name",
    "image-alt": "Image elements do not have `[alt]` attributes",
    "link-name": "Links do not have a discernible name",
    "aria-input-field-name": "ARIA input fields do not have accessible names",
    "heading-order": "Heading elements are not in a sequentially-descending order",
}
# A11Y-ELEMENT-VALUES ("need textual values and description of the issue"): each check's description
# in our words (what fails, who it stops, what fixes it), printed beside Lighthouse's own sentence and link (about)
ABOUT = {
    "color-contrast": "The text's colour is too close to its background's. People with low vision or colour blindness, "
                      "and anyone reading in bright light, cannot read it. WCAG 1.4.3 asks for a contrast ratio of at "
                      "least 4.5:1 for normal text and 3:1 for large text (18pt, or 14pt bold).",
    "button-name": "A button has no name a screen reader can say, so a blind user hears only “button” and "
                   "cannot tell what it does. Give it visible text or an aria-label.",
    "image-alt": "An image has no text alternative (alt), so a screen reader skips it or reads its file name. Give it "
                 "alt text that says what it shows, or alt=\"\" when it is decoration only.",
    "link-name": "A link has no name a screen reader can say, so a blind user cannot tell where it goes. Give it "
                 "visible text or an aria-label.",
    "aria-input-field-name": "An input field built with ARIA has no name, so a screen reader cannot say what to enter. "
                             "Give it an aria-label or aria-labelledby.",
    "heading-order": "Headings skip a level (for example h2 straight to h4). Screen reader users move through a page "
                     "by its headings, and a skipped level reads as a missing section.",
    "label": "A form field has no label, so a screen reader cannot say what to enter in it. Tie a visible <label> to "
             "it, or give it an aria-label.",
    "select-name": "A drop-down has no label, so a screen reader cannot say what it chooses. Tie a visible <label> to "
                   "it, or give it an aria-label.",
    "document-title": "The page has no <title>, so a screen reader announces nothing when it opens and the browser "
                      "tab has no name.",
    "html-has-lang": "The page does not say its language (lang on <html>), so a screen reader may read it with the "
                     "wrong pronunciation.",
    "html-lang-valid": "The page's language code (lang on <html>) is not a valid one, so a screen reader may read it "
                       "with the wrong pronunciation.",
    "list": "A list holds something other than list items, so a screen reader miscounts or misreads it.",
    "listitem": "A list item sits outside a list, so a screen reader does not announce it as part of one.",
    "frame-title": "A frame (iframe) has no title, so a screen reader cannot say what it holds.",
    "meta-viewport": "The page blocks zooming (user-scalable=no or a low maximum-scale), so people with low vision "
                     "cannot enlarge it on a phone.",
    "link-in-text-block": "A link inside a sentence is told apart from the text around it by colour alone, so people "
                          "who cannot see the colour difference cannot find it. Underline it, or raise its contrast "
                          "with the text to 3:1.",
    "target-size": "A button or link is too small or too close to another to tap reliably, which stops people with "
                   "limited hand control. WCAG 2.5.8 asks for at least 24 by 24 CSS pixels, or that much spacing.",
    "duplicate-id-aria": "Two elements share an id that ARIA or a label points at, so assistive technology may read "
                         "the wrong one.",
    "aria-allowed-attr": "An element carries an ARIA attribute its role does not allow, so assistive technology may "
                         "ignore it or misreport the element.",
    "aria-required-attr": "An element with an ARIA role lacks an attribute that role needs, so assistive technology "
                          "cannot report its state.",
    "aria-valid-attr-value": "An ARIA attribute has a value it does not accept, so assistive technology may ignore it "
                             "or misreport the element.",
    "aria-hidden-focus": "An element hidden from screen readers (aria-hidden) can still take keyboard focus, so a "
                         "keyboard user lands on something a screen reader says nothing about.",
    "tabindex": "An element forces its place in the keyboard order (tabindex above 0), so keyboard users jump around "
                "the page out of reading order.",
    "landmark-one-main": "The page has no main landmark (<main>), so screen reader users cannot jump straight to its "
                         "content.",
    "skip-link": "A “skip to content” link points at nothing that can take focus, so it does not skip "
                 "anything for keyboard users.",
    "image-redundant-alt": "An image's alt text repeats the text next to it, so a screen reader says the same thing "
                           "twice.",
    "label-content-name-mismatch": "A control's visible label is not part of its accessible name, so a voice-control "
                                   "user who says the words they see cannot activate it.",
}
_CONTRAST = re.compile(r"insufficient color contrast of ([\d.]+) \(foreground color: (#[0-9a-fA-F]{3,8}), "
                       r"background color: (#[0-9a-fA-F]{3,8}), font size: ([^,]+), font weight: ([^)]+)\)\. "
                       r"Expected contrast ratio of ([\d.]+):1")
_FIX = re.compile(r"^Fix (any|all) of the following:\s*$")
_LEARN = re.compile(r"\s*\[([^\]]*)\]\((https?://[^)\s]+)\)\.?\s*$")
_ANY_LINK = re.compile(r"\s*\[[^\]]*\]\([^)]*\)\.?\s*$")


def explain(audit_id, explanation):
    """One failing element's values from Lighthouse's node.explanation: {"values", "text"}. color-contrast's measured
    sentence gives ratio, need, fg, bg, size, weight and a line of words; any other explanation reads as its own lines,
    its "Fix any/all of the following:" headers turned into words. None when there is nothing to read."""
    if not isinstance(explanation, str) or not explanation.strip():
        return None
    m = _CONTRAST.search(explanation) if audit_id == "color-contrast" else None
    if m:
        v = dict(zip(("ratio", "fg", "bg", "size", "weight", "need"), (g.strip() for g in m.groups())))
        v = {k: v[k] for k in ("ratio", "need", "fg", "bg", "size", "weight")}
        return {"values": v, "text": f"contrast {v['ratio']}:1, needs at least {v['need']}:1 · text {v['fg']} "
                                     f"on background {v['bg']} · {v['size']}, {v['weight']}"}
    groups = []
    for line in explanation.splitlines():
        line = line.strip()
        if not line:
            continue
        h = _FIX.match(line)
        if h:
            groups.append([h.group(1), []])
        elif groups:
            groups[-1][1].append(line)
        else:
            groups.append([None, [line]])
    groups = [g for g in groups if g[1]]
    if not groups:
        return None
    parts = []
    for n, (mode, lines) in enumerate(groups):
        lead = "and any one of: " if n and mode == "any" and len(lines) > 1 else "and " if n else ""
        parts.append(lead + "; ".join(lines))
    return {"values": None, "text": "; ".join(parts)}


def about(audit_id, description):
    """The check's description: {"plain": our words (ABOUT) or None, "lighthouse": Lighthouse's sentence without its
    trailing link, "url": that link when it is http(s), else None}."""
    lh, url = None, None
    if isinstance(description, str) and description.strip():
        m = _LEARN.search(description)
        if m:
            url = m.group(2)
        lh = _ANY_LINK.sub("", description).strip() or None
    return {"plain": ABOUT.get(audit_id), "lighthouse": lh, "url": url}


HEAD = "Accessibility (checked on desktop, not on these screenshots):"
# a page whose checkpoint is not counted heads its line with no claim of a desktop check -- its
# state follows (Not checked yet, Not counted: ..., Could not be measured: ..., Couldn't check (HTTP error))
HEAD_UNCOUNTED = "Accessibility:"
# P5b T-3: where an element of a check new on this page is boxed on the migrated capture, the old words are false
HEAD_BOXED = "Accessibility (checked on desktop; boxed on the migrated screenshot, positions from Lighthouse):"


def boxed(f):
    """facts `f` with its head (and the head its line opens with) saying the elements are boxed on the migrated
    screenshot (P5b T-3) -- for a page where at least one element is drawn."""
    if f.get("head") == HEAD and f.get("boxedLine"):
        f["head"], f["line"] = HEAD_BOXED, f["boxedLine"]
    return f


def unboxed(f):
    """boxed undone: the copy with accessibility's boxes taken away (demo_page.without) prints the old head again."""
    if isinstance(f, dict) and f.get("head") == HEAD_BOXED:
        f["head"] = HEAD
        if isinstance(f.get("line"), str) and f["line"].startswith(HEAD_BOXED):
            f["line"] = HEAD + f["line"][len(HEAD_BOXED):]
    return f


def grain(k):
    """P5b T-4: a check new on this page, at the page's grain -- and, when production fails it on k other pages of the
    run, that, in one phrase (never the side-by-side "new on migrated" + "also fails on production ...")."""
    return "new on this page" + (f"; production fails it on {k} other page{'' if k == 1 else 's'}" if k else "")
COMPARED = ("failed", "clear", "incomplete")  # measured checkpoint states; no base dependency
TALLY = {
    "head": "Accessibility (desktop):", "order": (("failed", "{n} with checkpoint failures"),
        ("clear", "{n} with no automated failures found"), ("incomplete", "{n} with incomplete checks"),
        ("not_checked", "{n} not checked yet"), ("not_counted", "{n} not counted"),
        ("could_not", "{n} could not be measured"), ("not_compared", "{n} couldn't check (HTTP error)")),
    "compared": COMPARED,
    "none": "Not checked yet", "title": "Checkpoint accessibility",
    "caption": "Checkpoint pages by accessibility result", "formCol": "Form",
    "forms": {"desktop": "Desktop", "mobile": "Mobile"},
    "cols": (("failed", "Failing checks"), ("clear", "No automated failures found"),
             ("incomplete", "Incomplete checks"), ("not_checked", "Not checked yet"), ("not_counted", "Not counted"),
             ("could_not", "Could not be measured"), ("not_compared", "Couldn't check (HTTP error)")),
    "judged": COMPARED, "scoreOnly": "score only, not judged", "scoresCol": "Checkpoint scores",
    "scoresCell": "{n} of {m} pages", "kvCaption": "Where and when",
}
MARK = {"failed": "fail", "clear": "ok"}
_NAMES = 5


def plain(audit_id, title=None):
    """The check's plain name; Lighthouse's own title when this record has no plainer one (never the bare id)."""
    return PLAIN.get(audit_id) or title or LH_TITLES.get(audit_id) or audit_id


def _repo_path(p):
    return p if os.path.isabs(p) else os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", p)


def element_names(side, ids, n=_NAMES):
    """{audit id: {names: first n element names, total}} from the side's raw Lighthouse report, read only when its
    SHA-256 matches the one recorded (a digest proves origin). Names are Lighthouse's node labels, else selectors.
    Unreadable, missing or altered report: {} (the block then counts elements without naming them)."""
    raw, want = (side or {}).get("raw"), (side or {}).get("sha256")
    if not raw or not want:
        return {}
    try:
        with open(_repo_path(raw), "rb") as f:
            b = f.read()
        if hashlib.sha256(b).hexdigest() != want:
            return {}
        doc = json.loads(b)
    except (OSError, ValueError):
        return {}
    audits = doc.get("audits") if isinstance(doc, dict) else None
    if not isinstance(audits, dict):    # the digest proves origin, not shape
        return {}
    d = lambda x: x if isinstance(x, dict) else {}  # noqa: E731
    out = {}
    for i in ids:
        items = d(d(audits.get(i)).get("details")).get("items")
        items = items if isinstance(items, list) else []
        names = [d(it).get("node") for it in items]
        names = [d(nd).get("nodeLabel") or d(nd).get("selector") for nd in names]
        names = [x.strip() for x in names if isinstance(x, str) and x.strip()]
        out[i] = {"names": names[:n], "total": len(items)}
    return out


def prod_failing(pages, http_error=(), expected=None):
    """How many measured production pages of the run fail each check (A11Y-PROD-LIFTS' "N of M pages
    measured"). A page whose production side was not measured, that answered an HTTP error, or whose reading is not
    at this run's size (size_reason), is not counted."""
    by, m = {}, 0
    for path, v in pages.items():
        e = v.get("a11y") if isinstance(v, dict) else None
        if not isinstance(e, dict) or malformed(e) or size_reason(e, expected):   # never a crash
            continue
        prod = e.get("prod") or {}
        if path in http_error or not prod.get("measured"):
            continue
        m += 1
        for i in prod.get("failing") or {}:
            by[i] = by.get(i, 0) + 1
    return {"measured": m, "by_audit": by}


def _num(x):
    try:
        return int(x)
    except (TypeError, ValueError):
        return None


def _names(nm):
    """The first names the raw report gave, then how many it left out: "a, b, c, d, e, and 7 more"; "" when none."""
    if not (nm and nm["names"]):
        return ""
    more = nm["total"] - len(nm["names"])
    return ", ".join(nm["names"]) + (f", and {more} more" if more > 0 else "")


def _named(n, nm):
    """ "12 elements", or "12 elements: a, b, c, d, e, and 7 more" when the raw report named them."""
    listed = _names(nm)
    return _elements(n) + (f": {listed}" if listed else "")


def _item(a, text):
    return {"id": a["id"], "plain": plain(a["id"], a.get("title")), "title": a.get("title") or "",
            "text": plain(a["id"], a.get("title")) + (f" ({text})" if text else "")}


def _new_item(a, names, prod):
    """P5b T-4: the banner's item is the rule's name and its count; the page-grain phrase (grain) and the elements'
    names sit under the fold (`fold`)."""
    n = _num(a.get("mig_items"))
    k = (prod or {}).get("by_audit", {}).get(a["id"], 0)
    it = _item(a, _elements(n) if n is not None else "")
    listed = _names(names.get(a["id"]))
    it["fold"] = grain(k) + (f" \u00b7 {_named(n, names.get(a['id']))}" if n is not None and listed else "")
    return it


def _both_item(a, names):
    p, m = _num(a.get("prod_items")), _num(a.get("mig_items"))
    if p is None or m is None:
        return _item(a, "")
    more = ", more on migrated" if a.get("more_on_migrated") else ""
    listed = _names(names.get(a["id"]))   # migrated's names, and the text says so
    return _item(a, f"production {p}, migrated {_elements(m)}{more}"
                    + (f"; named on migrated: {listed}" if listed else ""))


def _fixed_item(a):
    p = _num(a.get("prod_items"))
    return _item(a, f"production {_elements(p)}" if p is not None else "")


def _unsettled_item(a, names):
    p, m = _num(a.get("prod_items")), _num(a.get("mig_items"))
    if m is not None:
        return _item(a, f"migrated {_named(m, names.get(a['id']))}; Lighthouse could not run it on production")
    if p is not None:
        return _item(a, f"production {_elements(p)}; Lighthouse could not run it on migrated")
    return _item(a, "")


def failing_ids(e):
    return list(((e or {}).get("mig") or {}).get("failing") or {})


def facts(e, prod=None, names=None, http_error=False, expected=None):
    names = names or {}
    r = reading(e, expected)
    key, report = r["key"], {}
    reg = regression(e, expected)
    if http_error:
        key = "not_compared"
        segs = [{"label": "checkpoint not checked (HTTP error)", "items": []}]
        tail = ""
    else:
        failures = checkpoint_failures(e, expected)
        items = [{"id": a["id"], "plain": plain(a["id"], a.get("title")), "title": a.get("title") or "",
                  "text": plain(a["id"], a.get("title")) + ": " + _named(_num(a["mig_items"]) or 0, names.get(a["id"]) or {})}
                 for a in failures]
        segs = [{"label": r["word"].split(": ", 1)[1], "items": items}]
        side, _ = checked_side(e, expected=expected)
        tail = f"checkpoint score: {side['score']}" if side else ""
        for k, label in SIDES:
            side, _ = checked_side(e, k, expected)
            if side and side.get("html") and side.get("html_sha256"):
                report[label] = {"path": side["html"], "sha256": side["html_sha256"]}
    body = " · ".join(seg["label"] + (": " + "; ".join(i["text"] for i in seg["items"]) if seg["items"] else "") for seg in segs)
    line = HEAD + " " + body + (" · " + tail if tail else "")
    checkpoint, _ = checked_side(e, expected=expected)
    base, _ = checked_side(e, "prod", expected)
    # -m2/P6-m3: the base URL side's state when it is not counted (the band's breakdown, the grid's Other
    # Couldn't check (HTTP error) where the production site answered one (with_base_http)
    try:
        base_reason = None if base else not_counted(e, expected, side="prod")
    except Exception:
        base_reason = not_counted(None, unreadable=True, side="prod")
    return {"key": key, "mark": MARK.get(key, "none"), "head": HEAD, "segs": segs, "tail": tail, "baseReason": base_reason,
            "line": line, "report": report, "measured": r["measured"],
            "auditResults": dict(checkpoint["audits"]) if checkpoint and not http_error else {},
            "baseAuditResults": dict(base["audits"]) if base else {},
            "counts": {"checks": len(checkpoint_failures(e, expected)), "elements": sum(_num(a["mig_items"]) or 0 for a in checkpoint_failures(e, expected))} if key in COMPARED else None,
            "regression": reg["word"] if not http_error else not_assessed(e, expected, http_error=True),
            **({"boxedHead": HEAD_BOXED, "boxedLine": HEAD_BOXED + " " + body + (" · " + tail if tail else "")}
               if key in COMPARED else {})}


WORDS_CARD = {
    "Accessibility": DEFINITIONS["Accessibility"],
    "checked on desktop": "Lighthouse checks each live page on a desktop screen at the size Applitools captured "
                          "this run (About names it, for example 1440x900; a run captured at no single desktop size "
                          "is checked at Lighthouse's own desktop screen, 1350x940), not on these screenshots. A "
                          "reading taken at another size, such as phone size, is not judged: it reads Not counted. Only "
                          "a page whose reading is counted says it was checked on desktop.",
    # D3 C: "Accessibility (the Show button)" is the template's own <dt> (demo_page.html), as Links' is: the button is
    # drawn on a run with no readings too, where these words are not in the card
    "new on migrated": DEFINITIONS["new failure on migrated"],
    "also fails on production": "The same check fails on the production side of other pages in this run: N of M "
                                "production pages measured. The failure is still new on this migrated page.",
    "new on this page; production fails it on N other pages": "On a page: the check fails on this migrated page and "
                                "not on its production page (new on this page), while production fails it on N other "
                                "pages of the run. Both halves are facts about this run, said once.",
    "boxed on the migrated screenshot (positions from Lighthouse)": "A page's accessibility line when at least one "
                                "failing element is drawn: each is boxed on the migrated screenshot where Lighthouse's "
                                "own load of the live page placed it, not where this screenshot shows it.",
    "fails on both": "A check that fails on production and on migrated: not new on migrated, but it fails there, so "
                     "it is listed with its elements and lifts the page. The element names after it (named on "
                     "migrated) are the migrated page's.",
    "no new failures": "Lighthouse completed on both pages and no check fails on migrated that passed, did not "
                       "apply, or could not be run on production. Checks failing on both, fixed or unsettled on "
                       "production are still listed.",
    "whether new cannot be said": "No check is new on migrated, but at least one check failing on migrated is "
                                  "unsettled: Lighthouse could not run it on production, so whether the failure is "
                                  "new cannot be said. The page does not read clean, and the failure lifts the page. "
                                  "The Overview counts such pages as \u201cwith unsettled failures on migrated\u201d.",
    "fixed": DEFINITIONS["fixed"],
    "unsettled": DEFINITIONS["unsettled"],
    "not compared": DEFINITIONS["not compared"] + " A page that answered an HTTP error is not compared.",
    "not measured": DEFINITIONS["not measured"],
    "measured N of M pages": "Of the M pages shown, the N where Lighthouse completed on both production and "
                             "migrated: with new failures, with unsettled failures on migrated, or with no new "
                             "failures. A page not measured is never counted as clean.",
    "Accessibility score": DEFINITIONS["score"],
    "element": DEFINITIONS["element"],
    "lifts": DEFINITIONS["lifts"],
    "Lighthouse report": "Lighthouse's own HTML report for one side, kept beside this review with its SHA-256. It "
                         "opens from the served review page only; a finalized file carries the digest and the "
                         "failing checks, not the report.",
}


def words(ids, titles=None):
    """The words card's accessibility entries: every word the block, mark and tally print, and each check's plain
    name shown (its definition quotes Lighthouse's title). `ids`: the checks the run's pages name."""
    titles = titles or {}
    out = [{"term": t, "def": d} for t, d in WORDS_CARD.items()]
    seen = set()
    for i in ids:
        title = titles.get(i) or LH_TITLES.get(i) or ""
        term = plain(i, title)
        if term in seen:
            continue
        seen.add(term)
        d = (f"Lighthouse's check {i}" + (f", which Lighthouse words “{title}”." if title and term != title
                                           else ". This record has no plainer name for it."))
        out.append({"term": term, "def": d})
    return out


# the words a counted page's head prints, defined in the card of a build that has one
HEAD_TERMS = ("checked on desktop", "boxed on the migrated screenshot (positions from Lighthouse)")


def head_words():
    return [{"term": t, "def": WORDS_CARD[t]} for t in HEAD_TERMS]


def checkpoint_words(ids=(), titles=None):
    titles = titles or {}
    items = [
        # "Accessibility" is defined in every build with the tab's other words (demo_page.A11Y_TAB_TERMS, PF6)
        {"term": "No automated failures found", "def": "No automated checkpoint check failed in this measurement. This does not establish full accessibility or complete manual review."},
    ]
    items.extend({"term": plain(k, titles.get(k)), "def": f"Lighthouse check {k}: {titles.get(k) or LH_TITLES.get(k, k)}"} for k in ids)
    return items
