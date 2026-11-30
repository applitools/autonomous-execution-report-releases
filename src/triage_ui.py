"""A local triage surface: see every difference a run found, and mark the ones that are fine.

Why this exists. Applitools' match levels are set BEFORE a run and are blunt: Strict keeps
every difference, Layout throws away every text difference including the ones that matter.
Neither can say "that font rename is the rebrand, stop showing it to me" -- a judgement
nobody can make until they have seen the run once. This page carries that judgement, and
carries it forward to the next run of the same test.

It is stdlib-only on purpose. Every dependency added here becomes a line item on a
customer's IT ticket later, and the question that prompted this work was literally "what
specifically do we need to request to be installed on our computers".

Python computes and the browser renders -- the split this project already keeps between a
CLI and the page it writes. The difference is that a browser has a form channel, so this
surface can take a decision back, which a terminal never could.

    .venv/bin/python3 src/triage_ui.py            # then open the printed URL
"""

import argparse
import html
import json
import os
import re
import sys
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import triage  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "out")
# Bundles are derived and live in the disposable `out/`; the judgements ABOUT them
# are the one thing here that cannot be re-fetched, so they never share it.
STORE = triage.default_store()
IMAGES = os.path.join(ROOT, "images")

# `Expected` is green, but it is NOT the same green as `Accepted`, and it never carries a
# tick. `Accepted` already means "accepted into the Applitools baseline by a reviewer";
# marking something here changes nothing in Applitools. A reader must be able to tell
# "someone updated the baseline" from "someone said this is fine" at a glance.
CSS = """
*{box-sizing:border-box}
body{margin:0;font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif;
 color:#16191d;background:#f6f7f9}
header{background:#fff;border-bottom:1px solid #dfe3e8;padding:18px 26px}
header h1{margin:0;font-size:1.22rem}
header .sub{color:#5b6472;font-size:.9rem;margin-top:3px}
main{max-width:1120px;margin:0 auto;padding:22px 26px 70px}
a{color:#0b63ce}
.stats{display:flex;gap:10px;flex-wrap:wrap;margin:0 0 22px}
.stat{background:#fff;border:1px solid #dfe3e8;border-radius:9px;padding:11px 15px;min-width:132px}
.stat b{display:block;font-size:1.5rem;line-height:1.15}
.stat span{color:#5b6472;font-size:.8rem}
.stat.good b{color:#1a7f4b}
.stat.open b{color:#a8500b}
.bar{height:9px;border-radius:5px;background:#e4e7eb;overflow:hidden;display:flex;margin:-8px 0 22px}
.bar i{display:block;height:100%}
.bar .e{background:#39a06a}
.bar .u{background:#e0a353}
table{width:100%;border-collapse:collapse;background:#fff;border:1px solid #dfe3e8;border-radius:9px;
 overflow:hidden}
th,td{text-align:left;padding:10px 13px;border-bottom:1px solid #eceff2;vertical-align:top}
select.scope{font-size:.72rem;margin-right:.35rem;max-width:11rem}
th{background:#fafbfc;font-size:.78rem;letter-spacing:.03em;text-transform:uppercase;color:#5b6472}
tr:last-child td{border-bottom:0}
tr.expected{background:#f2faf5}
td.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.val{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.82rem;color:#3d4550;
 word-break:break-word}
.val .to{color:#8a939f;margin:0 5px}
.badge{display:inline-block;padding:.1em .6em;border-radius:999px;font-size:.78rem;white-space:nowrap}
.b-expected{color:#1a7f4b;border:1.5px solid #39a06a;background:#fff}
.b-unreviewed{color:#7a5312;border:1.5px solid #e0a353;background:#fff}
button{font:inherit;padding:.32em .85em;border-radius:7px;border:1px solid #c3cad3;background:#fff;
 cursor:pointer;white-space:nowrap}
button.mark:hover{border-color:#39a06a;color:#1a7f4b}
button.unmark:hover{border-color:#c2410c;color:#9a3412}
.note{color:#5b6472;font-size:.88rem;max-width:74ch}
.warn{background:#fff8ed;border:1px solid #f0d5a8;border-radius:9px;padding:12px 15px;margin:20px 0;
 font-size:.9rem;color:#6b4a13}
figure{margin:0 0 20px;background:#fff;border:1px solid #dfe3e8;border-radius:9px;padding:13px}
figure img{max-width:100%;display:block;border:1px solid #e4e7eb;border-radius:5px}
figcaption{font-size:.84rem;color:#5b6472;margin-top:9px}
.back{display:inline-block;margin-bottom:15px;font-size:.9rem}
"""


def esc(value):
    return html.escape(str(value if value is not None else ""))


def page(title, body, subtitle=""):
    return ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{esc(title)}</title><style>{CSS}</style></head><body>"
            f"<header><h1>{esc(title)}</h1>"
            + (f"<div class='sub'>{esc(subtitle)}</div>" if subtitle else "")
            + f"</header><main>{body}</main></body></html>").encode("utf-8")


def bundles():
    """Every run bundle on disk, newest run first."""
    found = []
    for name in sorted(os.listdir(OUT)) if os.path.isdir(OUT) else []:
        m = re.match(r"^run-([0-9a-f]{8})-bundle\.json$", name)
        if not m:
            continue
        path = os.path.join(OUT, name)
        try:
            result = json.load(open(path))["run"]["result"]
        except (OSError, ValueError, KeyError):
            continue
        found.append({"id": m.group(1), "path": path, "result": result,
                      "name": result.get("name") or m.group(1),
                      "status": result.get("status") or "unknown",
                      "started": str(result.get("started_at") or "")[:19].replace("T", " ")})
    found.sort(key=lambda b: b["started"], reverse=True)
    return found


def load_run(run_id):
    for b in bundles():
        if b["id"] == run_id:
            b["screens"] = json.load(open(b["path"]))["screenshots"]
            return b
    return None


def scope_view(run, screens):
    """The rules in force for one run, resolved at the grain each caller needs.

    Verdicts are resolved PER SCREEN, because a filter filed against one test must not
    colour a sibling test's regions. The unioned set is for display only -- deciding what
    a row's button should say, and whose note to show beside it.
    """
    result = run.get("result") or {}
    names = sorted({str(s.get("test_name") or "") for s in (screens or [])})
    base_rules, base_meta = triage.load_scoped(STORE, triage.scopes_for(result))
    base_active = triage.active_rules(base_rules, base_meta)
    g_rules, g_meta = triage.load_rules(triage.scope_path(STORE, triage.GLOBAL))
    base_global = triage.active_rules(g_rules, g_meta)

    per_test, union_rules, union_meta = {}, set(base_active), dict(base_meta)
    for name in names:
        rules, meta = triage.load_scoped(STORE, triage.scopes_for(result, name))
        per_test[name] = triage.active_rules(rules, meta)
        union_rules |= per_test[name]
        union_meta.update(meta)

    def resolve(screen):
        return per_test.get(str(screen.get("test_name") or ""), base_active)

    return resolve, union_rules, union_meta, base_global


def view_index():
    rows = []
    for b in bundles():
        screens = json.load(open(b["path"]))["screenshots"]
        resolve, _, _, _ = scope_view(b, screens)
        s = triage.summarise(screens, resolve)
        t = s["totals"]
        rows.append(
            f"<tr><td><a href='/run/{esc(b['id'])}'>{esc(b['name'])}</a>"
            f"<div class='note'>{esc(b['started'])} &middot; {esc(b['id'])}</div></td>"
            f"<td>{esc(str(b['status']).title())}</td>"
            f"<td class='num'>{t['regions']}</td>"
            f"<td class='num'>{t['expected']}</td>"
            f"<td class='num'>{t['unreviewed']}</td></tr>")
    return page("Runs", (
        "<p class='note'>Every run bundle on this machine. Open one to see what it found "
        "and to mark the differences you have already judged.</p>"
        "<p class='note'><a href='/rules'>Rule registry &rarr;</a> — every judgement "
        "already filed, at every tier, including ones no run here shows.</p>"
        "<table><tr><th>Run</th><th>Applitools status</th><th class='num'>Differences</th>"
        "<th class='num'>Expected</th><th class='num'>Unreviewed</th></tr>"
        + "".join(rows) + "</table>"), "Applitools Autonomous — triage")


def judgement_info(meta, sig):
    """What the reviewer said, found in EITHER arm direction.

    `meta` is keyed on the signature as FILED. A row drawn from a run that records the
    same change with the arms swapped matched through `reverse`, so looking up only the
    run's own signature returned nothing and the row rendered green with no note, no
    reviewer and no date -- on precisely the carry-forward case the widening exists for.
    """
    return (meta or {}).get(sig) or (meta or {}).get(triage.reverse(sig)) or {}


def is_markable(group):
    """A change nobody can judge must not offer a button that judges it.

    Applitools records `ContentTextLong` with both arms blank: long text changed, and it
    declines to say from what to what. That signature occurs 3401 times across the
    bundles here, and marking it once would sweep 995 of 10461 regions into Expected on
    the strength of a sentinel. It is a limit of the evidence, not a decision available
    to a reviewer.
    """
    return bool((group.get("baseline") or "").strip() or (group.get("checkpoint") or "").strip())


def stale_signatures(rules, wide, present):
    """Rules filed against THIS plan that match nothing in this run.

    Global rules are excluded: spanning plans is what they are for, so matching nothing
    here is their ordinary state, not a discrepancy. Listing them fired the warning on
    almost every run -- including runs with no differences at all -- and a warning that
    always fires is one nobody reads on the day it means something.
    """
    return [sig for sig in sorted(set(rules) - set(wide))
            if sig not in present and triage.reverse(sig) not in present]


def scope_picker(group):
    """Where this judgement should be filed.

    The plan is the default because it is the answer that removes the manual copy: filed
    there, the judgement is already in force the next time the plan runs. `This test
    only` narrows it to the tests the change was actually seen in, named here so the
    reviewer can see what they are about to bind.
    """
    tests = "".join("<input type='hidden' name='test' value='%s'>" % esc(t)
                    for t in group.get("test_names") or [])
    one = (group.get("test_names") or [""])[0]
    named = esc(' named "%s"' % one) if len(group.get("test_names") or []) == 1 else ""
    return (tests + "<select name='scope' class='scope'>"
            "<option value='plan' selected>This plan, every run</option>"
            "<option value='test'>Every test%s in this plan</option></select>" % named)


def view_run(run_id):
    run = load_run(run_id)
    if not run:
        return None
    resolve, rules, meta, wide = scope_view(run, run["screens"])
    s = triage.summarise(run["screens"], resolve)
    t = s["totals"]

    pct = (lambda n: (100.0 * n / t["regions"]) if t["regions"] else 0)
    bar = (f"<div class='bar'><i class='e' style='width:{pct(t['expected']):.2f}%'></i>"
           f"<i class='u' style='width:{pct(t['unreviewed']):.2f}%'></i></div>")
    stats = (
        f"<div class='stats'>"
        f"<div class='stat'><b>{t['regions']}</b><span>differing regions</span></div>"
        f"<div class='stat good'><b>{t['expected']}</b><span>marked Expected</span></div>"
        f"<div class='stat open'><b>{t['unreviewed']}</b><span>still unreviewed</span></div>"
        f"<div class='stat'><b>{len(s['groups'])}</b><span>distinct changes</span></div>"
        f"</div>{bar}")

    rows = []
    for i, g in enumerate(s["groups"]):
        expected = g["verdict"] == triage.EXPECTED
        sig = (g["category"], g["baseline"], g["checkpoint"])
        info = judgement_info(meta, sig)
        badge = ("<span class='badge b-expected'>Expected</span>" if expected
                 else "<span class='badge b-unreviewed'>Unreviewed</span>")
        action = "unmark" if expected else "mark"
        label = "Unmark" if expected else "Mark Expected"
        bits = []
        if info.get("note"):
            bits.append(esc(info["note"]))
        if expected and info.get("match_reversed"):
            bits.append("Matched in both directions.")
        if expected and g["settled"] < g["count"]:
            bits.append("Settles %d of %d region(s) \u2014 the rest carry another change "
                        "nobody has judged yet." % (g["settled"], g["count"]))
        if not is_markable(g):
            bits.append("Applitools did not record what this changed from or to, so no "
                        "rule can describe it. It stays Unreviewed.")
        note = f"<div class='note'>{' '.join(bits)}</div>" if bits else ""
        if is_markable(g):
            decide_cell = (
                f"<td class='num'><form method='post' action='/run/{esc(run_id)}/mark'>"
                f"<input type='hidden' name='action' value='{action}'>"
                f"<input type='hidden' name='category' value='{esc(g['category'])}'>"
                f"<input type='hidden' name='baseline' value='{esc(g['baseline'])}'>"
                f"<input type='hidden' name='checkpoint' value='{esc(g['checkpoint'])}'>"
                + ("" if expected else scope_picker(g))
                + f"<button class='{action}' type='submit'>{label}</button></form></td>")
        else:
            decide_cell = "<td class='num'>&mdash;</td>"
        rows.append(
            f"<tr class='{'expected' if expected else ''}'>"
            f"<td>{badge}{note}</td>"
            f"<td><b>{esc(g['category'])}</b><div class='val'>{esc(g['baseline'])}"
            f"<span class='to'>&rarr;</span>{esc(g['checkpoint'])}</div></td>"
            f"<td class='num'>{g['count']}</td><td class='num'>{g['screens']}</td>"
            f"<td class='num'><a href='/run/{esc(run_id)}/group/{i}'>evidence</a></td>"
            + decide_cell + "</tr>")

    present = {(g["category"], g["baseline"], g["checkpoint"]) for g in s["groups"]}
    stale = stale_signatures(rules, wide, present)
    stale_html = ""
    if stale:
        items = "".join(
            f"<li class='val'><b>{esc(sig[0])}</b> {esc(sig[1])}"
            f"<span class='to'>&rarr;</span>{esc(sig[2])}</li>" for sig in stale)
        stale_html = (f"<div class='warn'><b>{len(stale)} judgement(s) filed against this plan "
                      "match nothing in this run.</b> Either the change is gone, or this "
                      "run differs in a way the earlier judgement does not describe. "
                      "Neither is assumed \u2014 they are listed so you can tell which."
                      f"<ul>{items}</ul></div>")

    warn = ""
    if t["undescribed"]:
        warn = (f"<div class='warn'><b>{t['undescribed']} of {t['regions']} regions carry no "
                "description of what changed.</b> Applitools reported that these areas differ "
                "but not how, so no rule below can reach them and they stay unreviewed however "
                "much you mark. They need to be looked at as pictures.</div>")

    body = (f"<a class='back' href='/'>&larr; All runs</a>{stats}"
            "<p class='note'>Grouped by what changed, widest reach first. That is reach, "
            "<strong>not importance</strong> — a change on a single page can matter more "
            "than one on all of them, and only someone who knows the site can say which. "
            "Marking a change <em>Expected</em> records that you have seen it and it is fine. "
            "It does not touch the Applitools baseline.</p>"
            f"{stale_html}{warn}<table><tr><th>Verdict</th><th>What changed</th><th class='num'>Regions</th>"
            "<th class='num'>Screens</th><th></th><th></th></tr>"
            + "".join(rows) + "</table>")
    return page(run["name"], body,
                f"{run['started']} · Applitools status: {str(run['status']).title()}")


def view_group(run_id, index):
    run = load_run(run_id)
    if not run:
        return None
    resolve, rules, meta, _ = scope_view(run, run["screens"])
    groups = triage.summarise(run["screens"], resolve)["groups"]
    if not 0 <= index < len(groups):
        return None
    g = groups[index]
    sig = (g["category"], g["baseline"], g["checkpoint"])

    figures = []
    for screen in run["screens"]:
        hits = [r for r in (screen.get("regions") or [])
                if any(triage.signature(d) == sig for d in (r.get("descriptions") or []))]
        if not hits:
            continue
        src = "/img/" + urllib.parse.quote((screen.get("path") or "").replace("images/", "", 1))
        figures.append(
            f"<figure><img src='{esc(src)}' alt='Screen showing this change' loading='lazy'>"
            f"<figcaption><b>{len(hits)} region(s)</b> on this screen show "
            f"{esc(g['category'])} changing from <span class='val'>{esc(g['baseline'])}</span> "
            f"to <span class='val'>{esc(g['checkpoint'])}</span>. The picture is the whole "
            f"captured screen, not a crop to those regions."
            f"</figcaption></figure>")
        if len(figures) >= 6:
            break

    body = (f"<a class='back' href='/run/{esc(run_id)}'>&larr; Back to {esc(run['name'])}</a>"
            f"<h2>{esc(g['category'])}</h2>"
            f"<p class='val'>{esc(g['baseline'])}<span class='to'>&rarr;</span>"
            f"{esc(g['checkpoint'])}</p>"
            f"<p class='note'>Found in {g['count']} region(s) across {g['screens']} screen(s)."
            + (" Showing the first 6." if g["screens"] > 6 else "") + "</p>"
            + ("".join(figures) or "<p class='note'>No screen image is on disk for this "
                                   "change.</p>"))
    return page(g["category"], body, run["name"])


def mark(run_id, fields):
    """Record or withdraw one judgement AT A SCOPE.

    Marking files the judgement against the plan by default, not against this run, which
    is what makes the next run of the same plan inherit it with nothing copied by hand.

    Withdrawing clears the signature from EVERY scope in force for this run. Removing it
    from only the selected tier would leave a wider rule still holding the row green, and
    the button would appear not to have worked.
    """
    run = load_run(run_id)
    if not run:
        return False
    result = run.get("result") or {}
    names = sorted({str(sc.get("test_name") or "") for sc in (run["screens"] or []) if sc.get("test_name")})
    sig = (fields.get("category", [""])[0], fields.get("baseline", [""])[0],
           fields.get("checkpoint", [""])[0])

    if fields.get("action", [""])[0] == "unmark":
        targets = [triage.GLOBAL, triage.plan_scope(result)]
        targets += [triage.test_scope(result, n) for n in names]
        triage.withdraw(STORE, targets, sig)
        return True

    choice = fields.get("scope", ["plan"])[0]
    if choice == "global":
        targets = [triage.GLOBAL]
    elif choice == "test":
        wanted = [t for t in fields.get("test", []) if t] or names
        targets = [triage.test_scope(result, t) for t in wanted] or [triage.plan_scope(result)]
    else:
        targets = [triage.plan_scope(result)]

    info = {"note": fields.get("note", [""])[0],
            "match_reversed": fields.get("reversed", ["1"])[0] == "1",
            "marked_by": os.environ.get("USER", ""),
            "marked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    for scope in targets:
        rules, meta = triage.load_rules(triage.scope_path(STORE, scope))
        rules.add(sig)
        meta[sig] = dict(info)
        triage.save_scoped(STORE, scope, rules, meta)
    return True


def scope_label(scope):
    """How a tier is named on the page.

    A file that never recorded its scope is said to be unrecorded. The tempting repair --
    reading the tier back off the filename slug -- prints a confident name that the file
    cannot support, and the slug is lossy besides.

    Defensive about SHAPE, as `report.scope_label` already was. `widen` now refuses to
    write a malformed scope, but `triage/` is tracked, so a file written before that
    check -- or by hand -- can already be on disk, and this function bricked the whole
    page on it with `IndexError: tuple index out of range`. A tier whose file does not
    carry enough segments to name it is said to be incomplete, never guessed at.
    """
    if scope is None:
        return "Scope not recorded"
    scope = tuple(scope)
    if not scope:
        return "Scope not recorded"
    if scope == triage.GLOBAL:
        return "Global — every plan"
    if scope[0] == "plan":
        return ("Plan: %s" % (scope[2] or "(unnamed)") if len(scope) > 2
                else "Plan: (scope incomplete — this file does not name one)")
    if scope[0] == "test":
        return ("Test: %s" % (scope[3] or "(unnamed)") if len(scope) > 3
                else "Test: (scope incomplete — this file does not name one)")
    return " / ".join(str(p) for p in scope)


def scope_application(scope):
    """The application a plan or test tier belongs to, or "" for global/unrecorded.

    Printed beside the plan because `plan_scope` keys on application AND name for a
    reason: nothing stops two applications naming a plan the same thing, and at ten plans
    a bare name is an ambiguous thing to click Widen on.
    """
    if not scope:
        return ""
    scope = tuple(scope)
    if scope[0] in ("plan", "test") and len(scope) > 1:
        return scope[1]
    return ""


def runs_on_disk():
    """Every bundle this machine can see, as `reach` wants them.

    Deliberately the only source: the registry measures a rule against what is HERE, and
    the page says so, because `out/` is disposable and holds whichever runs happened to be
    fetched. It is a sample, never the plan's full history.
    """
    out = []
    for b in bundles():
        try:
            out.append((b["result"], json.load(open(b["path"]))["screenshots"]))
        except (OSError, ValueError, KeyError):
            continue
    return out


def _sig_from(fields):
    return (fields.get("category", [""])[0], fields.get("baseline", [""])[0],
            fields.get("checkpoint", [""])[0])


def widening_offers(rows):
    """One offer per (difference, plan it does not reach) -- never per rule row.

    Two tiers holding the same difference are each honestly missing the same third plan,
    and `reach` reports it on both rows. Drawing a Widen button on each would offer the
    same regions twice and a reviewer clicking both would find the second gained nothing:
    session y's defect, one grain out. The offer is therefore keyed on what it CHANGES --
    the difference and the plan -- not on the row that happened to notice.

    The tier it is copied from is the first in the registry's own order (widest first),
    and it is named on the line, because the note and the reviewer travel with it.
    """
    offers = {}
    for row in rows:
        if row["scope"] is None:
            continue
        for plan in row["uncovered_plans"]:
            key = (row["signature"], tuple(plan["scope"]))
            if key in offers:
                offers[key]["also_held_at"].append(tuple(row["scope"]))
                continue
            offers[key] = {"signature": row["signature"], "target": tuple(plan["scope"]),
                           "regions": plan["regions"], "would_settle": plan["would_settle"],
                           "already_expected": plan["already_expected"],
                           "screens": plan["screens"],
                           "screens_settled": plan["screens_settled"],
                           "source": tuple(row["scope"]), "note": row["note"],
                           "also_held_at": []}
    return sorted(offers.values(),
                  key=lambda o: (-o["would_settle"], -o["regions"], o["target"]))


def offer_rows(offers):
    """The widening table. The settle count leads; what the rule touches is subordinate.

    The offer reads the REGION gain and the SCREEN gain. Measured on
    the real store, widening the rebrand rule into `Migration URLs - 6 templates`
    settles 563 regions and ZERO of the 12 screens -- every one of them carries a second,
    unjudged difference. A reviewer choosing on 563 alone expects their screen list to
    shorten, and none of it does. The screen is the unit this product shows a reviewer:
    the run page counts every group "across N screen(s)" and draws one figure per screen.

    A GLOBAL offer, if one is ever built, may show NO single number here (claim review, ruled
    2026-09-22): global's denominator is unobtainable in principle -- it reaches runs
    nobody has fetched -- so a floor quoted as a gain would be illegitimate, which is not
    true of the capped, named-plan crawl these rows are measured over.
    """
    trs = []
    for o in offers:
        sig, target = o["signature"], o["target"]
        # Three ways a touched region is not a gain, and they are not the same fact: it
        # carries a second difference nobody has judged, or it is ALREADY Expected under
        # a sibling tier that matches it through the other arm. Folding the second into
        # the first said "carries a second, unjudged difference" about a region that is
        # Expected today and carries nothing of the sort.
        settled_already = o.get("already_expected") or 0
        rest = o["regions"] - o["would_settle"] - settled_already
        why = []
        if rest:
            why.append("the other %d carry a second, unjudged difference and would stay "
                       "Unreviewed" % rest)
        if settled_already:
            why.append("%d are already Expected under another tier and would not move"
                       % settled_already)
        gain = ("<b>%d</b> region(s) would turn Expected"
                "<div class='note'><b>%d of %d screens would fully settle</b> &mdash; a "
                "screen settles only when every region on it is Expected.</div>"
                "<div class='note'>of %d region(s) touched there%s</div>"
                % (o["would_settle"], o["screens_settled"], o["screens"], o["regions"],
                   ("; " + " and ".join(why)) if why else ""))
        also = ("<div class='note'>Also held at %d other tier(s), which this does not "
                "change</div>" % len(o["also_held_at"])) if o["also_held_at"] else ""
        trs.append(
            "<tr><td><b>%s</b><div class='val'>%s<span class='to'>&rarr;</span>%s</div></td>"
            "<td><b>%s</b><div class='note'>Application: %s &middot; no tier holding this "
            "difference covers it</div></td>"
            "<td class='num'>%s</td>"
            "<td>%s%s</td>"
            "<td><form method='post' action='/rules/widen'>"
            "<input type='hidden' name='source' value='%s'>"
            "<input type='hidden' name='target' value='%s'>"
            "<input type='hidden' name='category' value='%s'>"
            "<input type='hidden' name='baseline' value='%s'>"
            "<input type='hidden' name='checkpoint' value='%s'>"
            "<button class='mark' type='submit'>Widen to this plan</button></form></td></tr>"
            % (esc(sig[0]), esc(sig[1]), esc(sig[2]),
               esc(target[2] if len(target) > 2 else "(unnamed)"),
               esc(scope_application(target) or "not recorded"),
               gain,
               esc(scope_label(o["source"])), also,
               esc(json.dumps(list(o["source"]))), esc(json.dumps(list(target))),
               esc(sig[0]), esc(sig[1]), esc(sig[2])))
    return "".join(trs)


def widen_banner(focus, target, reason):
    """What the widening ITSELF answered, in the widening's own words.

    This used to be drawn from `held_by(STORE, focus)`, which is non-empty whenever the
    SOURCE holds the signature -- that is, always -- so every refusal rendered
    "Widened. ... now filed at <the source's plan>": a confirmation of an act that did not
    happen, naming a tier that was not touched. The refusals are not rare and not exotic:
    a double-submit, a stale tab, and re-widening something somebody withdrew all land
    here, and the last of those is the one the withdrawal rulings exist for.

    A refusal is INFORMATION, not an error page. Each reason gets its own true sentence
    saying what was not filed, where, and why -- and every one of them names the TARGET,
    because the target is the only thing the reader chose.
    """
    where = scope_label(target) if target else "the plan named on that button"
    tail = (" It is a separate rule at each tier: withdrawing it at one leaves the others "
            "in force.")
    others = [h for h in triage.held_by(STORE, focus) if tuple(h) != tuple(target or ())]
    already = ((" It was already in force at %s, which this act neither filed nor changed."
                % ", ".join(scope_label(h) for h in others)) if others else "")

    if reason == "":
        # Verified against the store, not assumed from the return value: between the POST
        # and this render somebody may have withdrawn it in another tab, and a banner
        # that outlived its own truth is the defect one layer up.
        if target and tuple(target) in [tuple(h) for h in triage.held_by(STORE, focus)]:
            return ("<div class='warn'><b>Widened.</b> This difference is now filed at %s, "
                    "and will be marked Expected on every future run of that plan.%s%s</div>"
                    % (esc(where), tail, esc(already)))
        return ("<div class='warn'><b>Widened, then withdrawn.</b> The widening was "
                "recorded at %s, but the rule is no longer there — it has been withdrawn "
                "since. Nothing at that tier will mark this difference Expected.%s</div>"
                % (esc(where), esc(already)))

    why = {
        "withdrawn-at-target":
            "This difference was withdrawn at %s. Filing it again from another tier would "
            "undo that withdrawal, so nothing was written and no future run of that plan "
            "is affected. To mark it Expected there again, mark it on a run of that plan."
            % esc(where),
        "already-held-at-target":
            "This difference was already filed at %s before this click, so nothing "
            "changed and nothing was lost. It stays in force there." % esc(where),
        "not-held-at-source":
            "The tier this would have been copied from no longer holds this difference, so "
            "there was nothing to copy to %s, and no future run of that plan is affected."
            % esc(where),
        "same-scope":
            "%s is the same tier the judgement is already held at. A judgement cannot be "
            "widened onto itself, so nothing was written." % esc(where),
        "tier-not-widenable":
            "%s is not a plan. Only a plan tier can be widened onto, so nothing was "
            "written and no future run is affected." % esc(where),
        "bad-target-scope":
            "The tier named for this was not a well-formed plan — a plan is named by its "
            "application and its plan name, and this named neither — so nothing was "
            "written and no future run is affected.",
        "target-file-unreadable":
            "The rule file for %s exists and could not be read. Writing to it would "
            "discard whatever it holds, including any withdrawal recorded there, so it "
            "was refused and no future run is affected. Repair or remove that file and "
            "try again." % esc(where),
    }.get(reason,
          "The widening was refused and this page has not been told why, so it will not "
          "say what happened. Nothing was written.")
    # Where the difference IS filed, on every refusal. A reader who clicked Widen wants
    # to know what is in force now, and the one thing a refusal must never leave them
    # guessing at is whether the click moved anything: it did not, including here.
    held = triage.held_by(STORE, focus)
    now = ((" This difference is currently filed at %s; none of that changed."
            % esc(", ".join(scope_label(h) for h in held))) if held else
           " This difference is not filed at any tier.")
    return "<div class='warn'><b>Nothing was filed.</b> %s%s</div>" % (why, now)


def view_rules(focus=None, did="withdraw", target=None, reason=None):
    """Every judgement in force, at every tier.

    A run page can only show the differences THAT run found, so a rule suppressing regions
    in a plan nobody opened today is indistinguishable there from a rule suppressing
    nothing. This is the only surface that can answer "what are we currently hiding, who
    decided that, and what is it still not reaching".
    """
    rows = triage.reach(triage.registry(STORE), runs_on_disk())

    banner = ""
    if focus and did == "widen" and reason is not None:
        banner = widen_banner(focus, target, reason)
    elif focus and did == "widen":
        # An old link, or one typed by hand: it carries a signature and no outcome. The
        # page can still say truthfully where the difference is filed; it may not say a
        # widening happened, because nothing here knows that one did.
        held = triage.held_by(STORE, focus)
        banner = ("<div class='warn'>This difference is currently filed at %s. This link "
                  "does not record what the last act was, so nothing here says one "
                  "happened.</div>" % esc(", ".join(scope_label(h) for h in held))) if held else (
            "<div class='warn'>That difference is not filed at any tier, so no future run "
            "is affected.</div>")
    elif focus:
        held = triage.held_by(STORE, focus)
        if held:
            banner = ("<div class='warn'><b>Withdrawn at that tier — but still in force.</b> "
                      "This difference is also filed at %s, so it will still be marked "
                      "Expected on the next run. Withdraw it there too to stop suppressing it."
                      % esc(", ".join(scope_label(h) for h in held)) + "</div>")
        else:
            banner = ("<div class='warn'>Withdrawn. This difference is no longer filed at any "
                      "tier and will show as Unreviewed on the next run.</div>")

    if not rows:
        body = ("<p class='note'>No judgement has been filed yet. Mark a difference on a run "
                "page and it will appear here, with the tier it was filed at.</p>")
        return page("Rule registry", banner + body, "Applitools Autonomous — triage")

    scanned_runs = rows[0]["scanned_runs"]
    scanned_regions = rows[0]["scanned_regions"]
    # Read once, here, because two paragraphs depend on whether any offer exists. The
    # no-sum sentence used to promise unconditionally that each gap is "stated once in
    # the widening table below"; after one widening that table says every plan is
    # reached, and the sentence pointed at a statement that no longer existed.
    offers = widening_offers(rows)
    tiers = len({None if r["scope"] is None else tuple(r["scope"]) for r in rows})

    trs = []
    for row in rows:
        sig = row["signature"]
        # Provenance. Blank is "not recorded", never "reviewer": the file cannot show who
        # chose the SCOPE, and an adopted rule's scope was chosen by a migration.
        # `Derived` is the rung of the evidence ladder the whole record is built on
        # (Reported > Attributed > Derived > Observed; else Not reported). `Adopted` and
        # `Widened` were two more words for the same rung on one surface while the console
        # said `Derived` for both -- one evidence class, three names. The badge now carries
        # the ladder's word and the note says which act derived it.
        if row["scope_source"] == "widened":
            prov = ("<span class='badge b-unreviewed'>Derived</span>"
                    "<div class='note'>Widened: nobody reviewed this difference in this "
                    "plan. The judgement was copied from %s%s%s</div>"
                    % (esc(scope_label(row["widened_from"])),
                       " by %s" % esc(row["widened_by"]) if row["widened_by"] else "",
                       " on %s" % esc(row["widened_at"]) if row["widened_at"] else ""))
        elif row["scope_source"] == "adopted":
            prov = ("<span class='badge b-unreviewed'>Derived</span>"
                    "<div class='note'>Adopted: Scope chosen by a migration, not by the "
                    "reviewer"
                    + (" · from run %s" % esc(row["filed_from_run"]) if row["filed_from_run"] else "")
                    + "</div>")
        else:
            prov = ("<div class='note'>Filed at this tier"
                    + (" · from run %s" % esc(row["filed_from_run"]) if row["filed_from_run"]
                       else " · originating run not recorded") + "</div>")

        if row["covered"] is None:
            reach_cell = "<td class='num'>&mdash;<div class='note'>not measurable</div></td>"
        else:
            # TWO GRAINS, both named. The column used to print only `covered` -- the
            # TOUCHED count -- so a widening whose offer honestly read "563 would turn
            # Expected, of 2551 touched" was recorded afterwards as 2551 and the 563
            # appeared nowhere. An auditor read 2551 suppressed where 563 are. The same
            # column printed 1100 and 322 for the pre-existing tiers while the console
            # printed `Marked Expected: 139` for one of those rules on one of those runs,
            # and nothing on either surface said the two were different measures.
            unsettled = row["covered"] - row["covered_settled"]
            grain = ("<div class='note'><b>%d Marked Expected</b>%s. "
                     "&ldquo;Touched&rdquo; counts regions this rule describes; "
                     "&ldquo;Marked Expected&rdquo; counts regions where every "
                     "description is judged, which is the measure the console prints.</div>"
                     % (row["covered_settled"],
                        (" &mdash; the other %d carry a second, unjudged difference and "
                         "stay Unreviewed" % unsettled) if unsettled else ""))
            # One line per plan, and NO total across them. The settle count leads: it
            # is what widening would MOVE, and the touched count is the larger, so
            # quoting that to someone deciding overstates the gain by the regions that
            # carry a second, never-judged difference. The row's aggregate is
            # deliberately not printed -- it is the gain from reaching every plan at
            # once, and that is one act per plan, not one act.
            lines = []
            for p in row["uncovered_plans"][:3]:
                settled_already = p.get("already_expected") or 0
                rest = p["regions"] - p["would_settle"] - settled_already
                why = ""
                if rest:
                    why += (" The other %d carry a second, unjudged difference and would "
                            "stay Unreviewed." % rest)
                if settled_already:
                    why += (" %d are already Expected under another tier and would not "
                            "move." % settled_already)
                lines.append("<div class='note'><b>%d</b> more would turn Expected if this "
                             "rule reached %s — of %d touched there.%s</div>"
                             % (p["would_settle"], esc(p["plan"] or "(unnamed)"),
                                p["regions"], why))
            if len(row["uncovered_plans"]) > 3:
                lines.append("<div class='note'>&hellip; and %d more plan(s), each with its "
                             "own number in the widening table below.</div>"
                             % (len(row["uncovered_plans"]) - 3))
            reach_cell = ("<td class='num'><b>%d</b> touched%s%s</td>"
                          % (row["covered"], grain, "".join(lines)))

        # M10. A widened rule's file was written at 06:00:25Z and carried the ORIGINAL
        # mark's 03:18:31Z with no label, so an auditor saw a rule at a tier dated before
        # the file holding it existed. Two acts, two stamps, each saying which it is.
        stamps = []
        if row["marked_at"]:
            stamps.append("judged " + esc(row["marked_at"]))
        if row["widened_at"]:
            stamps.append("filed at this tier " + esc(row["widened_at"])
                          + (" by " + esc(row["widened_by"]) if row["widened_by"] else ""))

        trs.append(
            "<tr><td>%s%s</td>"
            "<td><b>%s</b><div class='val'>%s<span class='to'>&rarr;</span>%s</div>%s</td>"
            "<td>%s<div class='note'>%s%s</div></td>"
            "<td>%s</td>"
            "%s"
            "<td><form method='post' action='/rules/withdraw'>"
            "<input type='hidden' name='scope' value='%s'>"
            "<input type='hidden' name='category' value='%s'>"
            "<input type='hidden' name='baseline' value='%s'>"
            "<input type='hidden' name='checkpoint' value='%s'>"
            "<button class='unmark' type='submit'%s>Withdraw</button></form></td></tr>"
            % (esc(scope_label(row["scope"])),
               ("<div class='note'>Application: %s</div>"
                % esc(scope_application(row["scope"]))) if scope_application(row["scope"]) else "",
               esc(sig[0]), esc(sig[1]), esc(sig[2]),
               ("<div class='note'>Also matched with the arms swapped</div>"
                if row["match_reversed"] else ""),
               esc(row["note"] or "—"),
               esc(row["marked_by"] or "unknown"),
               (" · " + " · ".join(stamps)) if stamps else "",
               prov,
               reach_cell,
               esc(json.dumps(list(row["scope"])) if row["scope"] else ""),
               esc(sig[0]), esc(sig[1]), esc(sig[2]),
               "" if row["scope"] else " disabled"))

    body = (banner
            + "<a class='back' href='/'>&larr; Runs</a>"
            + "<p class='note'>%d rule(s) across %d tier(s), read from <code>%s</code>. "
              "A rule filed here is in force for every future run of the tier it names — "
              "including runs nobody has fetched yet.</p>"
              % (len(rows), tiers, esc(STORE))
            + "<p class='note'><b>Reach is measured against the %d run bundle(s) on this "
              "machine (%d regions).</b> Other runs of these plans are not on disk and are "
              "not counted, so these numbers size a rule against a sample, not against the "
              "plan's history. The <b>touched</b> and <b>Marked Expected</b> counts are a "
              "tier's own regions in the runs it reaches. <b>They are not disjoint between "
              "rows</b>: a run that two tiers both cover — a plan and a test inside it — "
              "has its regions counted on both of their rows, and the same rule filed at "
              "both tiers is one rule, not two. <b>The per-plan gap notes under "
              "them are not</b> disjoint either: a plan that NO tier reaches is reported "
              "on every row holding that difference. <b>No column on this page may be "
              "added up.</b>%s</p>"
              % (scanned_runs, scanned_regions,
                 " Each such gap is stated once in the widening table below, which is "
                 "what a decision is made from." if offers else "")
            + "<p class='note'>&ldquo;Filed by&rdquo; is the local account name the mark was "
              "made under. It is asserted locally and unverified — it identifies a machine "
              "login, not a person who can be held to it.</p>"
            + "<table><tr><th>Tier</th><th>Difference</th><th>Note &amp; who</th>"
              "<th>How it got this tier</th>"
              "<th class='num'>Regions this rule reaches</th><th></th></tr>"
            + "".join(trs) + "</table>"
            + widening_section(offers, scanned_runs))
    return page("Rule registry", body, "Every judgement in force, at every tier")


def widening_section(offers, scanned_runs):
    """The offer: name one more plan a judgement should reach, and what that moves.

    Widening is a recorded, withdrawable act over a plan somebody has named. It is
    deliberately not a global switch: the gain that justifies it was measured plan by
    plan, and a rule that reached every run would be claiming over runs nobody has seen.
    Widening to every plan listed here is still N named plans, not global, and the note
    says so rather than leaving a reader to infer it from the absence of a control.
    """
    if not offers:
        if not scanned_runs:
            return ("<h2>Not yet reached</h2><p class='note'>No run bundle is on this "
                    "machine, so there is nothing to measure a rule against and no "
                    "widening can be offered.</p>")
        # NOT "every plan is already reached", which read as completion. A plan just
        # widened into still carries every region nobody has judged -- 1988 of them for
        # the rebrand signature on the real store. Reached is a statement about where
        # rules are filed; it is not a statement about what has been reviewed.
        return ("<h2>Nothing left to widen</h2><p class='note'>No plan on this machine is "
                "missing a tier that holds one of these differences, so there is nothing "
                "to widen. <b>Reached is not reviewed</b>: the plans named above still "
                "carry regions nobody has judged, including regions of these very "
                "signatures that sit beside a second, unjudged difference. Their run "
                "pages are where that is counted.</p>"
                "<p class='note'>This is a statement about the bundles in "
                "<code>out/</code>, not about the account: a plan nobody has fetched is "
                "not counted here and is not reached.</p>")
    return ("<h2>Not yet reached</h2>"
            + "<p class='note'>Each line names one plan that no tier holding this "
              "difference covers, and what filing the judgement there would move. "
              "<b>One line is one act</b>: the numbers are not added up, because no "
              "single decision delivers their total, and widening to one plan changes "
              "nothing in another. No region appears on two lines.</p>"
            + "<p class='note'>Widening names a plan. Doing it for every plan listed here "
              "reaches exactly those plans — a run in <b>a plan nobody has named here</b> "
              "will still show the difference Unreviewed, because nothing in this store "
              "claims over runs it has not seen.</p>"
            + "<table><tr><th>Difference</th><th>Plan it does not reach</th>"
              "<th class='num'>If widened</th><th>Copied from</th><th></th></tr>"
            + offer_rows(offers) + "</table>")


class Handler(BaseHTTPRequestHandler):
    server_version = "AutonomousTriage"

    def log_message(self, *args):
        pass  # The console stays readable; the browser is the surface.

    def _send(self, body, status=200, ctype="text/html; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _not_found(self):
        self._send(page("Not found", "<p class='note'>No such run or change. "
                                     "<a href='/'>Start again</a>.</p>"), 404)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/":
            return self._send(view_index())

        if path.rstrip("/") == "/rules":
            # Blank values KEPT: `reason` is empty exactly when the widening succeeded,
            # and dropping it made the one outcome that may confirm anything
            # indistinguishable from a link that carries no outcome at all.
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query,
                                      keep_blank_values=True)
            focus = _sig_from(q) if q.get("category", [""])[0] else None
            target = None
            if q.get("target"):
                try:
                    raw = json.loads(q["target"][0])
                except ValueError:
                    raw = None
                if isinstance(raw, list) and all(isinstance(p, str) for p in raw):
                    target = tuple(raw)
            return self._send(view_rules(focus, (q.get("did") or ["withdraw"])[0],
                                         target=target,
                                         reason=q["reason"][0] if q.get("reason") else None))

        m = re.match(r"^/run/([0-9a-f]{8})/group/(\d+)/?$", path)
        if m:
            body = view_group(m.group(1), int(m.group(2)))
            return self._send(body) if body else self._not_found()

        m = re.match(r"^/run/([0-9a-f]{8})/?$", path)
        if m:
            body = view_run(m.group(1))
            return self._send(body) if body else self._not_found()

        if path.startswith("/img/"):
            return self._serve_image(urllib.parse.unquote(path[len("/img/"):]))

        return self._not_found()

    def _serve_image(self, rel):
        """Serve a captured screen from `images/`, and nothing outside it.

        The path arrives from a URL, so it is resolved and then checked to still be inside
        the images directory -- a name like `../../.env` resolves out of it and is refused.
        """
        target = os.path.realpath(os.path.join(IMAGES, rel))
        if not target.startswith(os.path.realpath(IMAGES) + os.sep):
            return self._send(b"Forbidden", 403, "text/plain")
        if not os.path.isfile(target):
            return self._send(b"Not found", 404, "text/plain")
        ext = os.path.splitext(target)[1].lower()
        ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(ext)
        if not ctype:
            return self._send(b"Unsupported", 415, "text/plain")
        with open(target, "rb") as fh:
            self._send(fh.read(), 200, ctype)

    def _scope_field(self, fields, name):
        try:
            scope = tuple(json.loads(fields.get(name, [""])[0]))
        except (ValueError, TypeError):
            return None
        return scope if scope and all(isinstance(p, str) for p in scope) else None

    def do_POST(self):
        post_path = urllib.parse.urlparse(self.path).path
        if post_path.rstrip("/") == "/rules/widen":
            length = int(self.headers.get("Content-Length") or 0)
            fields = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"),
                                           keep_blank_values=True)
            sig = _sig_from(fields)
            source = self._scope_field(fields, "source")
            target = self._scope_field(fields, "target")
            if not source or not target:
                return self._not_found()
            out = triage.widen(STORE, source, sig, target,
                               by=os.environ.get("USER", ""),
                               at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
            # The redirect carries the ACT's own answer -- which target, and what widen
            # said about it -- because the store cannot be asked afterwards what this
            # click did: it holds the same rules whether the widening was refused or the
            # source simply already held the signature, which is always. It still carries
            # no rendered claim: the page re-reads the store and, on success, checks the
            # target is still holding before it confirms anything.
            self.send_response(303)
            self.send_header("Location", "/rules?" + urllib.parse.urlencode(
                {"category": sig[0], "baseline": sig[1], "checkpoint": sig[2],
                 "did": "widen", "target": json.dumps(list(target)),
                 "reason": out["reason"]}))
            return self.end_headers()

        if post_path.rstrip("/") == "/rules/withdraw":
            length = int(self.headers.get("Content-Length") or 0)
            fields = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"),
                                           keep_blank_values=True)
            sig = _sig_from(fields)
            try:
                scope = tuple(json.loads(fields.get("scope", [""])[0]))
            except (ValueError, TypeError):
                return self._not_found()
            if not scope:
                return self._not_found()
            triage.withdraw_at(STORE, scope, sig)
            # Redirect carrying the signature, not the outcome: the page re-reads the
            # store and says what is TRUE now, so a reload cannot repeat a stale claim.
            self.send_response(303)
            self.send_header("Location", "/rules?" + urllib.parse.urlencode(
                {"category": sig[0], "baseline": sig[1], "checkpoint": sig[2]}))
            return self.end_headers()

        m = re.match(r"^/run/([0-9a-f]{8})/mark/?$", post_path)
        if not m:
            return self._not_found()
        length = int(self.headers.get("Content-Length") or 0)
        fields = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"),
                                       keep_blank_values=True)
        if not mark(m.group(1), fields):
            return self._not_found()
        # Redirect after POST so a reload does not re-submit the judgement.
        self.send_response(303)
        self.send_header("Location", "/run/%s" % m.group(1))
        self.end_headers()


def _legacy_report(dry_run=True):
    """What the pre-scope per-run judgement files would become, without touching them."""
    by_id = {b["id"]: b["result"] for b in bundles()}
    return triage.adopt_legacy(STORE, OUT, by_id.get, dry_run=dry_run)


def startup_lines():
    """What the server says about itself before it serves anything.

    It REPORTS and never adopts. Adoption re-files a judgement from the run it was made
    against onto that run's plan, which widens what it suppresses in every future run; a
    widening is a decision, and a server starting up is not a person deciding. So startup
    names what is waiting and what would happen to it, and a person runs the command.
    """
    lines = ["%d run(s) found in %s" % (len(bundles()), OUT),
             "Judgements kept in %s" % STORE]
    waiting, lost = [], []
    for row in _legacy_report():
        if row["unrecoverable"]:
            lost.append(row)
        elif row["adopted"] or row["conflicts"]:
            waiting.append(row)
    for row in lost:
        lines.append(
            "AT RISK: %d judgement(s) from run %s are in %s and cannot be moved -- that "
            "run's bundle is gone, so their plan cannot be resolved. Deleting that "
            "directory destroys them." % (row["found"], row["run_id"], OUT))
    for row in waiting:
        detail = ("%d judgement(s)" % row["adopted"]) if row["adopted"] else ""
        if row["conflicts"]:
            detail += "%s%d needing review (already held in the opposite arm)" % (
                ", " if detail else "", row["conflicts"])
        lines.append(
            "AT RISK: %s from run %s are still in %s, which this project deletes and "
            "rebuilds. Run with --adopt-legacy to re-file them against plan %s -- note "
            "that this WIDENS them from one run to every future run of that plan."
            % (detail, row["run_id"], OUT, " / ".join(row["scope"][1:])))
    return lines


def adopt_lines():
    """Perform the widening, and say exactly what moved and what did not."""
    lines = []
    for row in _legacy_report(dry_run=False):
        if row["unrecoverable"]:
            lines.append("run %s: %d judgement(s) NOT moved -- bundle gone, plan unknown"
                         % (row["run_id"], row["found"]))
            continue
        # The widening clause describes an act. It is printed only when the act happened,
        # never as decoration on a pass that moved nothing.
        moved = ("%d of %d re-filed against plan %s, widening them from one run to every "
                 "future run of that plan" % (row["adopted"], row["found"],
                                              " / ".join(row["scope"][1:]))
                 if row["adopted"] else
                 "nothing re-filed (%d judgement(s) read)" % row["found"])
        lines.append("run %s: %s; %d already held, %d retracted by a reviewer, %d needing "
                     "review" % (row["run_id"], moved,
                                 row["found"] - row["adopted"] - row["retracted"]
                                 - row["conflicts"],
                                 row["retracted"], row["conflicts"]))
    return lines or ["No pre-scope judgement files found in %s" % OUT]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-p", "--port", type=int, default=8765)
    ap.add_argument("--adopt-legacy", action="store_true",
                    help="re-file pre-scope per-run judgements against their plan, "
                         "widening them from one run to every future run of that plan")
    args = ap.parse_args(argv)
    if args.adopt_legacy:
        for line in adopt_lines():
            print(line, flush=True)
        return 0
    # Bound to the loopback address only: this reads a local run and writes a local file,
    # and nothing about it is meant to be reachable from the network.
    server = HTTPServer(("127.0.0.1", args.port), Handler)
    print("Triage UI on http://127.0.0.1:%d  (Ctrl-C to stop)" % args.port, flush=True)
    for line in startup_lines():
        print(line, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
