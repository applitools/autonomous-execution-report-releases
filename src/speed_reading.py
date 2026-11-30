"""The speed reading (spec the design notes): from one page's speed entry in
the engine's out/a11y/<run>/a11y-perf.json, the word the review page prints, its line, what decided
it, and where and when it was measured. Pure: no file, no network, no clock.

SPEED-WORDS-NOISE-GATED overrides the engine's "numbers only" at this layer: a gap is a difference only when it
exceeds both the larger side's spread over its runs and a floor (score 10, LCP 0.5 s and 20 % of production's,
CLS 0.05, TBT 100 ms). The least settled word wins, and slower beats faster: the record never reads better than it is.

The engine records the measuring computer's host name (`machine`); nothing this module returns carries it.
"""

import datetime
import math
import re
from urllib.parse import urlsplit

import a11y_lane

REPEATS = a11y_lane.REPEATS
FORMS = ("desktop", "mobile")   # desktop first (SPEED-DESKTOP-DEFAULT)

KEYS = ("not_measured", "not_measured_runs", "not_compared", "slower", "faster", "same")   # least settled first
WORDS = {
    "not_measured": "Speed: not measured",
    "not_measured_runs": "Speed: no score ({detail})",     # P5b T-10: one wording, "no score", wherever it prints
    "not_compared": "Speed: not compared ({detail})",
    "slower": "Speed: slower on migrated",
    "faster": "Speed: faster on migrated",
    "same": "Speed: about the same",
}
SIDES = (("prod", "production"), ("mig", "migrated"))
# P4b (tables, short labels, small visuals): the word a table cell prints for each key; not_measured_runs
# and not_compared carry their detail in `short` itself (reading)
SHORT = {"not_measured": "not measured", "not_compared": "not compared", "slower": "slower", "faster": "faster",
         "same": "about the same"}
NO_SCORE = "no score: {n} of {of} runs"
SCORE_BANDS = (("good", 90), ("average", 50), ("poor", 0))   # Lighthouse's own colour bands for a 0-100 score

LCP, CLS, TBT = "largest-contentful-paint", "cumulative-layout-shift", "total-blocking-time"
FCP, SI = "first-contentful-paint", "speed-index"   # shown in the panel's details only, never read
# details' figures: (key, engine metric or "score", divisor) -- ms -> s for the times; a figure the data lacks is None
DETAIL = (("score", "score", 1), ("lcp_s", LCP, 1000), ("cls", CLS, 1), ("tbt_ms", TBT, 1), ("fcp_s", FCP, 1000),
          ("si_s", SI, 1000))
READ = (  # (short key, engine metric, words, term, Good upper bound, Needs-improvement upper bound)
    ("lcp", LCP, "main content shown", "Main content shown (LCP)", 2500, 4000),
    ("cls", CLS, "layout shift", "Layout shift (CLS)", 0.1, 0.25),
    ("tbt", TBT, "blocking time", "Blocking time (TBT)", 200, 600),
)
BANDS = ("Good", "Needs improvement", "Poor")
FLOOR = {"score": 10, LCP: 500, CLS: 0.05, TBT: 100}
LCP_FLOOR_SHARE = 0.20
PRESET = {"desktop": "desktop (Lighthouse's desktop preset)", "mobile": "mobile (Lighthouse's default mobile emulation)"}
# Lighthouse's benchmarkIndex, named and defined once (the Overview's column, its "?", the words card)
BENCH = "Machine benchmark"
BENCH_DEF = ("Lighthouse's own measure of how fast the computer that ran it is (its benchmarkIndex), recorded with every "
             "run: higher means a faster machine. It matters because scores depend on it: the same page measured on a "
             "slower or busier machine reads lower, so compare scores only between runs whose benchmarks are close.")
LAB = ("Lab numbers: another computer, network or hour gives other numbers; compare only within this file.")
# R-ONE-WORSE (P5b T-1, ruled -9b): ONE definition of worse / about the same / better for a SCORE, used by the Overview's
# Performance card and its line, the Performance grid's chips, "Only pages that got worse", Worst change and #ovspeed's
# counts table. Performance: EDS - Original beyond a noise floor of 10 points (lab scores move 5-10 points between runs on
# one computer); accessibility (a deterministic weighting of checks): any change. A drop inside the floor still prints
# its number, neutral: "\u25bc6 (within \u00b110)". It is a different claim from the metric word below (LCP/CLS/TBT).
SCORE_FLOOR = {"performance": FLOOR["score"], "accessibility": 0}
FLOOR_WORDS = f"worse = more than {FLOOR['score']} points lower"
WITHIN = f"within \u00b1{FLOOR['score']}"
SCORE_KEYS = ("worse", "same", "better")


def score_change(metric, d):
    """R-ONE-WORSE: the chip for a score change d (EDS - Original) of `metric` (performance or accessibility):
    {value, key (worse | same | better), arrow, word (down | up | None), text, full}; None when d is not a number.
    `text` is the number after the arrow, with "(within \u00b110)" when a performance change is inside the floor."""
    if not _num(d):
        return None
    d = int(round(d))
    floor = SCORE_FLOOR[metric]
    key = "worse" if d < -floor else "better" if d > floor else "same"
    arrow = "\u25bc" if d < 0 else "\u25b2" if d > 0 else "="
    text = str(abs(d)) + (f" ({WITHIN})" if key == "same" and d else "")
    return {"value": d, "key": key, "arrow": arrow, "word": "down" if d < 0 else "up" if d > 0 else None,
            "text": text, "full": arrow + text}


# P5b T-2: the metric word (LCP / CLS / TBT beyond the noise of the runs and the floors) is a different claim from the
# score's; on a table it is a short neutral tag, never the coloured headline beside a score chip
METRICS_SAME = "Metrics: about the same"


# The engine's reason for a run it did not measure, in words the words card defines. A reason this
# module does not know is printed as given under one defined term, never as if it were one of these words.
OWN_REASON = "Lighthouse's own reason"
CHECKED_ADDRESS = "did not load at the checked address"   # demo_serve.SPEED_PIN_MISSED
STARTUP = "Lighthouse could not start on the computer that built this file"
REASON_TERMS = (
    ("the page answered with an error", "Lighthouse loaded the page and the site answered with an HTTP error (such as "
     "404 not found) instead of the page, so there was nothing to measure."),
    ("Lighthouse timed out after N s", "Lighthouse had not finished the page after that many seconds and was stopped."),
    ("Lighthouse stopped with an error", "Lighthouse ended without finishing the run."),
    ("Lighthouse wrote no report", "Lighthouse ended without writing its report, so the run has no figures."),
    ("Lighthouse's report could not be read", "Lighthouse wrote a report that could not be read, so the run has no "
     "figures."),
    ("Lighthouse gave no score", "Lighthouse finished the run but gave no performance score."),
    (STARTUP, "Lighthouse or the browser it drives was not available where this file was built, so nothing was "
     "measured; it says nothing about the page."),
    ("the run was cancelled", "Someone cancelled the speed check before this run finished."),
    ("not run", "No speed run of this side was made."),
    (CHECKED_ADDRESS, "The site's host was fixed to the address checked before the run, and the page did not load "
     "there; the reason after it is the run's own."),
    (OWN_REASON, "A reason Lighthouse gave that this file has no word for, printed as Lighthouse gave it."),
)


def reason_word(raw):
    """One engine reason string in the words REASON_TERMS defines."""
    raw = str(raw or "").strip()
    if raw.startswith(CHECKED_ADDRESS):
        inner = raw[len(CHECKED_ADDRESS):].strip()
        if inner.startswith("(") and inner.endswith(")"):
            return f"{CHECKED_ADDRESS} ({reason_word(inner[1:-1])})"
        return CHECKED_ADDRESS
    m = re.fullmatch(r"Lighthouse timed out after (\d+(?:\.\d+)?) s", raw)
    if m:
        return f"Lighthouse timed out after {m.group(1)} s"
    if raw.startswith("Lighthouse could not measure the page: ERRORED_DOCUMENT_REQUEST"):
        return "the page answered with an error"
    if re.fullmatch(r"Lighthouse exited -?\d+", raw):
        return "Lighthouse stopped with an error"
    if raw in ("Lighthouse wrote no report", "Lighthouse's report could not be read", "not run") or \
            re.fullmatch(r"\d+ of \d+ runs completed", raw):
        return raw
    if re.fullmatch(r"Lighthouse gave no \w+ score", raw):
        return "Lighthouse gave no score"
    if raw.startswith("no Chromium found") or raw.startswith("npx not found"):
        return STARTUP
    if raw == "cancelled":
        return "the run was cancelled"
    if raw.startswith("Lighthouse could not measure the page: "):
        raw = raw[len("Lighthouse could not measure the page: "):]
    return f"{OWN_REASON}: {raw}"


# --- the one place the engine's shape is read ------------------------------------------------------------------------

def form_entry(speed, form):
    """The {prod, mig, delta} entry for one form factor from a page's `speed` value, or None when never run.

    The engine's accepted shape keys speed by form factor: {"desktop": {...}, "mobile": {...}}.
    a11y_lane keys it so since e4d8acba; a file written before stores one unkeyed {prod, mig, delta}, which is
    offered for every form its runs name (a11y_lane.FORM when none names one). `reading` then refuses an entry whose
    runs name another form (`_other_forms`), so two form factors are never compared."""
    if not isinstance(speed, dict) or not speed:
        return None
    if form in speed and isinstance(speed[form], dict):
        return speed[form]
    if "prod" in speed or "mig" in speed:
        forms = [r.get("form") for s in ("prod", "mig") for r in _runs(speed.get(s)) if r.get("form")]
        return speed if form in (set(forms) or {a11y_lane.FORM}) else None
    return None


def _runs(side):
    """A side's runs that are records; anything else in a malformed file is not a run."""
    runs = side.get("runs") if isinstance(side, dict) else None
    return [r for r in runs if isinstance(r, dict)] if isinstance(runs, list) else []


# --- helpers ---------------------------------------------------------------------------------------------------------

def _value(run, metric):
    return run.get("score") if metric == "score" else (run.get("metrics") or {}).get(metric)


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _other_forms(e, form):
    return sorted({r["form"] for s, _ in SIDES for r in ((e.get(s) or {}).get("runs") or [])
                   if r.get("form") and r["form"] != form})


def _spread(side, metric):
    vals = [_value(r, metric) for r in side.get("runs") or [] if r.get("measured")]
    vals = [v for v in vals if _num(v)]
    return (max(vals) - min(vals)) if vals else 0


def score_band(v):
    """Lighthouse's band for a 0-100 score: good 90-100, average 50-89, poor 0-49; None for no number."""
    if not _num(v) or not 0 <= v <= 100:     # Never raises; a number out of 0-100 has no band
        return None
    return next(name for name, low in SCORE_BANDS if v >= low)


def _score_cell(v):
    v = int(round(v))
    return {"value": v, "text": str(v), "band": score_band(v)}


def _band(metric_row, v):
    _, _, _, _, good, ni = metric_row
    return 0 if v <= good else 1 if v <= ni else 2


def _host(url):
    return (urlsplit(url or "").hostname or "").lower()


def _completed(side):
    return sum(1 for r in side.get("runs") or [] if r.get("measured"))


def _fmt(key, v):
    if key == "score":
        return f"{v:g}"
    if key == "lcp":
        return f"{v / 1000:.1f} s"
    if key == "cls":
        return f"{v:.2f}"
    return f"{round(v)} ms"


def _parse(iso):
    try:
        return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _when(t, tz):
    """P4c L2 (controller 10-08: speed printed "(UTC-06:00)" beside accessibility's UTC): every time prints in UTC,
    whatever zone the building computer or a caller (`tz`) is in -- one format across the record."""
    return t.astimezone(datetime.timezone.utc)


def _offset(t):
    off = t.utcoffset() or datetime.timedelta(0)
    mins = int(off.total_seconds() // 60)
    sign = "+" if mins >= 0 else "-"
    return f"UTC{sign}{abs(mins) // 60:02d}:{abs(mins) % 60:02d}"


def _chromium(ua):
    m = re.search(r"(?:HeadlessChrome|Chrome)/([\d.]+)", ua or "")
    return m.group(1) if m else None


def where_when_cells(e, form, tz):
    """The where/when sentence's pieces, for a key-value table: {when, lighthouse, chromium, machine} and the
    earliest and latest times; None when no run holds a time. The sentence (_where_when) is built from these, so the
    two never differ. Never the host name."""
    runs = [r for s, _ in SIDES for r in ((e.get(s) or {}).get("runs") or [])]
    raw = [t for t in (_parse(r.get("fetched")) for r in runs) if t]
    if not raw:
        return None
    if any(t.tzinfo is None for t in raw):
        # a time recorded without its zone is never shifted: every time prints as recorded, the zone named unknown
        times = sorted(t.replace(tzinfo=None) for t in raw)
        zone = "time zone not recorded"
    else:
        times = sorted(_when(t, tz) for t in raw)
        zone = "UTC"
    a, b = times[0], times[-1]
    span = (f"{a:%Y-%m-%d %H:%M}" if a == b else f"{a:%Y-%m-%d %H:%M}–{b:%H:%M}" if a.date() == b.date()
            else f"{a:%Y-%m-%d %H:%M}–{b:%Y-%m-%d %H:%M}")
    when = f"{span} UTC" if zone == "UTC" else f"{span} ({zone})"
    lh = ", ".join(sorted({r["lighthouse"] for r in runs if r.get("lighthouse")})) or "version not recorded"
    chrome = ", ".join(sorted({c for c in (_chromium(r.get("user_agent")) for r in runs) if c})) or "not recorded"
    bench = sorted(r["benchmark"] for r in runs if isinstance(r.get("benchmark"), (int, float)))
    speed = (f"{bench[0]:g}" if bench[0] == bench[-1] else f"{bench[0]:g}–{bench[-1]:g}") if bench else "not recorded"
    return {"when": when, "lighthouse": lh, "chromium": chrome, "machine": speed,
            "from": a.isoformat(), "to": b.isoformat()}


def _where_when(e, form, tz):
    """The where/when sentence over every run of both sides, and the earliest and latest times; never the host name."""
    c = where_when_cells(e, form, tz)
    if c is None:
        return None, None, None
    text = (f"Measured {c['when']} by the computer that built this file, not by Applitools: Lighthouse "
            f"{c['lighthouse']}, Chromium {c['chromium']}, {PRESET.get(form, form)}, machine benchmark "
            f"{c['machine']} (Lighthouse's own; higher is a faster machine), first visit with no cookies. {LAB}")
    return text, c["from"], c["to"]


def _base(form, key, word, tz, e):
    text, t0, t1 = _where_when(e, form, tz) if e else (None, None, None)
    return {"form": form, "key": key, "word": word, "short": SHORT.get(key), "scores": None, "line": None,
            "ovKey": "not_measured" if key.startswith("not_measured") else key, "metrics": None,
            "decided": None, "redirects": [], "sides": None, "reasons": {}, "runs": None, "measured": text,
            "measured_from": t0, "measured_to": t1, "details": None}


def _figure(v, div):
    return (v if div == 1 else v / div) if _num(v) else None


def _details_side(side):
    """R-DETAILS: what the panel's details disclose for one side -- FCP and Speed Index medians, the spreads (max - min
    over measured runs, None when no measured run holds the metric), and every stored run in order (a run not measured
    with its reason and no figures). Never the run's `machine`."""
    med = side.get("median") or {}
    runs, spread = _runs(side), {}
    for k, metric, div in DETAIL:
        vals = [v for v in (_value(r, metric) for r in runs if r.get("measured")) if _num(v)]
        spread[k] = _figure(max(vals) - min(vals), div) if vals else None
    listed = []
    for r in runs:
        ok = bool(r.get("measured"))
        row = {"fetched": r.get("fetched"), "measured": ok}
        row.update({k: _figure(_value(r, metric), div) if ok else None for k, metric, div in DETAIL})
        row["reason"] = None if ok else (reason_word(r["reason"]) if r.get("reason") else None)
        listed.append(row)
    return {"fcp_s": _figure(med.get(FCP), 1000), "si_s": _figure(med.get(SI), 1000), "spread": spread, "runs": listed}


def _with_form(word, form):
    return word.replace("Speed:", f"Speed ({form}):", 1)


# --- the reading -----------------------------------------------------------------------------------------------------

def _is_faster(score_better, worse, fell_any, slower_by):
    """Faster's own condition, excluding every slower condition by itself (SPEED-NO-FASTER-IF-WORSE), never by
    the order the branches are tried in: the score better beyond noise, nothing slower, no read metric worse beyond its
    noise, and no band fallen even inside the noise."""
    return bool(score_better) and not slower_by and not worse and not fell_any


def reading(speed, form="desktop", tz=None, urls=None):
    """One page's speed reading for one form factor. `speed` is the page's `speed` value from
    a11y-perf.json; `tz` is the zone the where/when prints in (the building computer's own when None); `urls` is the
    page's {prod, mig} URLs, the host each side's final URL is held to (else each run's requested URL)."""
    e = form_entry(speed, form)
    if e is None:
        r = _base(form, "not_measured", WORDS["not_measured"], tz, None)
        r["line"] = _with_form(r["word"], form) + "."
        return r

    # 2. fewer than 3 measured runs on a side, or a median missing a read figure: no number for either side
    short, reasons, fewest = [], {}, None
    for s, name in SIDES:
        side = e.get(s) or {}
        n = _completed(side)
        med = side.get("median") or {}
        missing = [w for _, m, w, *_ in READ if not _num(med.get(m))]
        if not _num(med.get("score")):
            missing.insert(0, "score")
        why = sorted({reason_word(r["reason"]) for r in side.get("runs") or []
                      if not r.get("measured") and r.get("reason")})
        if not side.get("measured") or n < REPEATS:
            short.append(f"{name}: {min(n, REPEATS)} of {REPEATS} runs completed")
            fewest = min(n, REPEATS) if fewest is None else min(fewest, n)
            reasons[s] = why or ([reason_word(side["reason"])] if side.get("reason") else [])
        elif missing:
            short.append(f"{name}: {REPEATS} of {REPEATS} runs completed, no {', '.join(missing)} in their median")
            reasons[s] = why
    if short:
        r = _base(form, "not_measured_runs", WORDS["not_measured_runs"].format(detail="; ".join(short)), tz, e)
        r["reasons"] = reasons
        r["detail"] = "; ".join(short)
        r["short"] = NO_SCORE.format(n=fewest, of=REPEATS) if fewest is not None else "no score: median incomplete"
        r["line"] = _with_form(r["word"], form) + "."
        return r

    # 3. runs of another form factor, or a side's final URL on another host (or on no host it can be held to):
    #    never a number from that entry
    def not_compared(detail):
        r = _base(form, "not_compared", WORDS["not_compared"].format(detail=detail), tz, e)
        r["line"] = _with_form(r["word"], form) + "."
        return r

    other = _other_forms(e, form)
    if other:
        return not_compared(f"runs measured as {', '.join(other)}, not {form}")
    redirects = []
    for s, name in SIDES:
        anchor = _host((urls or {}).get(s))
        for run in (e.get(s) or {}).get("runs") or []:
            req, fin = run.get("requested"), run.get("final")
            if not fin:
                continue
            home = anchor or _host(req)
            if not home or _host(fin) != home:
                return not_compared(f"{name} page redirects to {_host(fin) or fin}")
            said = f"{name} redirects to {fin} first; that time is counted"
            if req and fin != req and said not in redirects:
                redirects.append(said)

    # 4-6. noise-gated comparison
    p, m = e["prod"], e["mig"]
    pm, mm = p["median"], m["median"]

    def beyond(metric):
        gap = abs(mm[metric] - pm[metric])
        floor = FLOOR[metric]
        if metric == LCP:
            floor = max(floor, LCP_FLOOR_SHARE * pm[metric])
        return gap > max(_spread(p, metric), _spread(m, metric)) and gap > floor

    score_beyond = beyond("score")
    slower_by, worse, fell_in_noise = [], [], []   # worse: a read metric worse beyond noise that is not slower
    if score_beyond and mm["score"] < pm["score"]:
        slower_by.append("score")
    for row in READ:
        metric, words = row[1], row[2]
        fell = _band(row, mm[metric]) > _band(row, pm[metric])
        if mm[metric] > pm[metric] and beyond(metric):
            # SPEED-NO-FASTER-IF-WORSE: a band fallen, or worse inside Poor, is slower; else it blocks faster
            (slower_by if fell or _band(row, mm[metric]) == 2 else worse).append(words)
        elif fell:
            fell_in_noise.append(words)
    if slower_by:
        key, decided = "slower", f"Decided by: {', '.join(slower_by)}."
    elif _is_faster(score_beyond and mm["score"] > pm["score"], worse, fell_in_noise, slower_by):
        key, decided = "faster", "Decided by: score."
    else:
        key = "same"
        held = []
        if worse:
            held.append(f"{', '.join(worse)} worse beyond the noise of these runs")
        if fell_in_noise:
            held.append(f"{', '.join(fell_in_noise)} fell a band inside the noise of these runs")
        if held:
            decided = f"{'; '.join(held)}; not read as faster or slower."
            decided = decided[0].upper() + decided[1:]
        else:
            decided = (f"The gaps are inside the noise of these runs (largest spread: score "
                       f"{max(_spread(p, 'score'), _spread(m, 'score')):g} points).")

    sides = {}
    for s, side in (("prod", p), ("mig", m)):
        med = side["median"]
        sides[s] = {"score": med["score"], "lcp_s": med[LCP] / 1000, "cls": med[CLS], "tbt_ms": med[TBT],
                    "bands": {k: BANDS[_band(row, med[row[1]])] for row in READ for k in [row[0]]},
                    "spread": {"score": _spread(side, "score"), **{row[0]: _spread(side, row[1]) for row in READ}},
                    "values": {"score": [_value(r, "score") for r in side["runs"] if r.get("measured")],
                               **{row[0]: [_value(r, row[1]) for r in side["runs"] if r.get("measured")]
                                  for row in READ}},
                    "completed": _completed(side)}
    parts = [f"{_with_form(WORDS[key], form)}.",
             f"Score: production {_fmt('score', pm['score'])}, migrated {_fmt('score', mm['score'])}."]
    for row in READ:
        k, metric, _, term = row[:4]
        parts.append(f"{term}: production {_fmt(k, pm[metric])} {BANDS[_band(row, pm[metric])]}, "
                     f"migrated {_fmt(k, mm[metric])} {BANDS[_band(row, mm[metric])]}.")
    parts.append(f"Median of {REPEATS} runs each side.")
    for said in redirects:
        parts.append(said[0].upper() + said[1:] + ".")
    r = _base(form, key, WORDS[key], tz, e)
    # P5b T-2 (supersedes P4b's "slower (score)"): the table cell's word is the metrics tag, neutral; the score's own
    # claim is its chip (R-ONE-WORSE); the full "Decided by" sentence stays in details
    abbr = {row[2]: row[0].upper() for row in READ}
    m_worse = [abbr[w] for w in [x for x in slower_by if x != "score"] + worse]
    m_better = [row[0].upper() for row in READ if mm[row[1]] < pm[row[1]] and beyond(row[1])]
    tag = ", ".join(x for x in (f"{', '.join(m_worse)} worse" if m_worse else "",
                                f"{', '.join(m_better)} better" if m_better else "") if x)
    r["short"] = f"Metrics: {tag}" if tag else METRICS_SAME
    r["metrics"] = {"worse": m_worse, "better": m_better}
    sc = {"prod": _score_cell(pm["score"]), "mig": _score_cell(mm["score"])}
    sc["change"] = sc["mig"]["value"] - sc["prod"]["value"]
    sc["chip"] = score_change("performance", sc["change"])
    r["ovKey"] = sc["chip"]["key"]
    r.update(line=" ".join(parts), decided=decided, redirects=redirects, sides=sides, scores=sc,
             runs=f"{sides['prod']['completed']}/{REPEATS}, {sides['mig']['completed']}/{REPEATS}",
             details={"prod": _details_side(p), "mig": _details_side(m)})
    return r


def page_readings(speed, tz=None):
    """{form: reading} for both form factors, desktop first."""
    return {f: reading(speed, f, tz) for f in FORMS}


def summary(readings, shown):
    """Counts per word key over the pages the view shows (Notes scope), per form factor, desktop first. `readings` is
    {page path: {form: reading}}; a shown page with no reading, or a key this module does not know, for a form counts
    as not measured; a page the view
    hides is never counted."""
    out = {f: {k: 0 for k in KEYS} for f in FORMS}
    for path in shown:
        per = readings.get(path) or {}
        for f in FORMS:
            key = (per.get(f) or {}).get("key")
            out[f][key if key in out[f] else "not_measured"] += 1
    return out
