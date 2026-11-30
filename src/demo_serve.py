"""Serve a built migration page and write its Applitools notes back.

    .venv/bin/python3 src/demo_serve.py out/demo-1a2b3c4d [--port 8765]

Opened as a file, the page shows the notes the run was fetched with and cannot change them:
a static page cannot hold a write key. Served by this, it reads each step's notes live and
can create, edit and delete them in Applitools. The key stays here, in this process; the
browser never sees it.

A note is a human annotation on one Eyes step: a bug region (`mismatching`) or a comment
(`remarks`). Applitools replaces a step's whole annotation set on every update, so every
write re-reads the step and re-posts ALL of it, changed in exactly one place. Posting only
the note being changed would delete every other note and match region on the step.

It can also stage one match region (ignore, layout, strict, content) on a box. Applitools holds that
as a staged resolution on the step, not in the baseline (docs/API-NOTES.md, "... is STAGED").

Only steps the served page shows may be written (`notes-targets.json`, written by
demo_page.py). The server listens on 127.0.0.1 only.
"""
import argparse
import copy
import datetime
import hashlib
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import api  # noqa: E402
import review_core  # noqa: E402
import sealed  # noqa: E402
import integrity  # noqa: E402
import proc_compat  # noqa: E402
try:                      # a copy of the review without link_rules.py has no link rules, and still starts
    import link_rules  # noqa: E402
except ImportError:
    link_rules = None
try:                      # a copy without a11y_settings.py reads every check (the default WCAG setting)
    import a11y_settings  # noqa: E402
except ImportError:
    a11y_settings = None
try:                                # a package's server/ may hold none of the speed lane: it then has no Speed
    import a11y_lane  # noqa: E402
    import link_probe  # noqa: E402
    import speed_reading  # noqa: E402
    import a11y_reading  # noqa: E402
except ImportError:
    a11y_lane = link_probe = speed_reading = a11y_reading = None

EYES = "https://eyes.applitools.com/api"


def eyes_api():
    """Where Applitools Eyes answers: EYES, or APPLITOOLS_SERVER_URL + /api when that is set (the Applitools SDKs'
    own name for a dedicated or private cloud). Read on every call, so a stand-in set by a test or by .env is used."""
    base = (os.environ.get("APPLITOOLS_SERVER_URL") or "").strip().rstrip("/")
    return f"{base}/api" if base else EYES
# The nine arrays Applitools keeps under a step's `annotations` (fetch_run.ANNOTATION_GROUPS).
GROUPS = ("ignore", "layout", "strict", "content", "dynamic",
          "remarks", "floating", "mismatching", "accessibility")
NOTE_GROUPS = ("mismatching", "remarks")
# The region kinds a reader can set on an area. `dynamic` is Applitools' default level, so it cannot be
# added as a region; `floating` and `accessibility` carry parameters this page does not ask for.
REGION_KINDS = ("ignore", "layout", "strict", "content")
ENV_PATH = os.path.join(ROOT, ".env")   # read again on every open/fetch: the keys a child gets are the .env of now
# open_runs.ABSENT, inlined: it is said exactly when open_runs is the module that is absent
OPEN_ABSENT = "This copy of the review cannot open other runs: it has no list of runs beside it."


def _seen_mod():
    """link_seen, or None where it is absent, so a package's server still starts (it then promotes nothing)."""
    try:
        import link_seen
        return link_seen
    except ImportError:
        return None


LINK_ROOT = os.path.join(ROOT, "images")      # where a run's stored link check and seen-issue record live


def link_store_root():
    """Where a run's link store lives (images/, holding links-<run id>/), read at call time so a test's LINK_ROOT holds."""
    return LINK_ROOT


def link_store_digest(page_dir):
    """link_seen.store_digest of the served page's run's store, read on every
    ask; the run is the one the page's own record names. None where the page holds no record (a package, a run with no
    id), the record cannot be read, or link_seen is absent: a tab then never reads its link check as changed."""
    ls = _seen_mod()
    if ls is None:
        return None
    try:
        with open(os.path.join(page_dir, ls.FILE), encoding="utf-8") as fh:
            run = json.load(fh).get("run")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(run, str) or not run:
        return None
    try:
        return ls.store_digest(ls.store_dir(link_store_root(), run))
    except OSError:      # an unreadable store answers no digest; /api/status itself never fails over it
        return None


def _open_mod():
    """open_runs, or None where it is absent: a package's server/ holds no open_runs, review_launch or results_list,
    so a package has no Open and still starts."""
    try:
        import open_runs
        return open_runs
    except ImportError:
        return None


def _bundle_of(page_dir):
    """The run file a page dir was built from, when its name says (review-<key>, open_runs.bundle_key), else None."""
    om, base = _open_mod(), os.path.basename(os.path.abspath(page_dir))
    if om is None or not base.startswith("review-"):
        return None
    return om.bundle_for_key(os.path.dirname(os.path.abspath(page_dir)), base[len("review-"):])


NOT_FROM_A_RUN = "This page was not opened from a run file here, so its links cannot be checked again."


CHECKING = "Links are already being checked for this run."
VERIFYING = "Links are being verified for this run."   # POST /api/links/verify holds busy (Verify links §5)
# A build without openpyxl writes no Excel workbook; the CSVs under File > Export are unaffected
WORKBOOK_ABSENT = ("This copy of the tool cannot write an Excel workbook: the openpyxl package is not installed "
                   "(pip install 'openpyxl>=3.1'). pages.csv and issues.csv are still under File > Export.")


def _page_data(page_dir):
    """A built page's DATA, read from the data block between its markers; {} when it holds none (OSError propagates)."""
    with open(os.path.join(page_dir, "index.html"), encoding="utf-8") as fh:
        html = fh.read()
    a, z = "/*__DATA__*/", "/*__END__*/"
    try:
        data = json.loads(html[html.index(a) + len(a):html.index(z)])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _checked_from(page_dir):
    """The built page's DATA.linkCheck.checked_from, read from its data block; None when the
    page holds no check (no http(s) link, or a run with no id)."""
    return (_page_data(page_dir).get("linkCheck") or {}).get("checked_from")


LINK_RULES_APPLYING = "Rebuilding this run with your link rules. Links are not checked again."
LINK_RULES_MISSING = ("{n} screenshots are not on this computer, so Apply used what is here; "
                      "Refresh from Applitools to fetch them.")


def _apply_sentence(page_dir):
    """The Apply toast, plus how many clean screenshots the offline build did
    not have, from the build's clean-missing.json; nothing extra when none or the file is not there."""
    try:
        with open(os.path.join(page_dir, "clean-missing.json")) as fh:
            n = json.load(fh).get("n")
    except (OSError, ValueError, AttributeError):
        n = None
    return LINK_RULES_APPLYING + (" " + LINK_RULES_MISSING.format(n=n) if isinstance(n, int) and n > 0 else "")
LINK_RULES_UNREADABLE = "That request could not be read."
LINK_RULES_NO_PAIR = "This page does not say which two sites it compares, so its link rules cannot be read or saved."
MAX_RULE_PATHS = 2000
LINK_RULES_ABSENT = "This copy of the review has no link rules engine."


def _link_rules_pair(page_dir):
    """(production host, migrated host) the served page was built with, or None (no page data, or a placeholder)."""
    try:
        run = _page_data(page_dir).get("run") or {}
    except OSError:
        return None
    prod, mig = run.get("prod"), run.get("mig")
    if all(isinstance(h, str) and h and "{" not in h for h in (prod, mig)):
        return prod, mig
    return None


def _run_production_paths(page_dir, prod):
    """This run's production paths, for the 5 s guard: the paths of its pages and of every production-host link the
    stored link check answered, as strings or (path, query), at most MAX_RULE_PATHS."""
    try:
        data = _page_data(page_dir)
    except OSError:
        return []
    seen = []
    for p in data.get("pages") or []:
        if isinstance(p, dict) and isinstance(p.get("path"), str):
            seen.append(p["path"] if p["path"].startswith("/") else "/" + p["path"])
    for u in ((data.get("linkCheck") or {}).get("results") or {}):
        sp = urllib.parse.urlsplit(u)
        if (sp.hostname or "").lower() == prod.lower():
            seen.append((sp.path or "/", sp.query) if sp.query else (sp.path or "/"))
    return list(dict.fromkeys(seen))[:MAX_RULE_PATHS]


def link_rules_state(page_dir):
    """GET /api/link-rules: {pair, prod, mig, defaults, rules} for the served run's site pair; "storeError" (the
    store's own sentence) when link-rules.json is there but unusable. None when the page names no pair."""
    pair = _link_rules_pair(page_dir)
    if pair is None:
        return None
    e = link_rules.entry(_env_dir(), *pair)
    out = {"pair": link_rules.pair_key(*pair), "prod": pair[0], "mig": pair[1], **e}
    if link_rules.LAST_ERROR:
        out["storeError"] = link_rules.LAST_ERROR
    return out


A11Y_SETTINGS_ABSENT = "This copy of the review has no WCAG setting store, so it checks with the default setting."
A11Y_SETTINGS_NO_PAIR = "This page does not say which two sites it compares, so its WCAG setting cannot be saved."
A11Y_SETTINGS_UNREADABLE = "That request could not be read."
A11Y_SETTINGS_NOT_SAVED = "Your WCAG setting was not saved: "
A11Y_SETTINGS_SAVED_NOT_BUILT = "Your WCAG setting was saved; the page could not be rebuilt: "     # + the reason
A11Y_SETTINGS_BUSY = ("This server is busy with another task, so your WCAG setting was not saved. "
                      "Try again when it ends.")
A11Y_SETTINGS_NOT_FROM_A_RUN = ("This page was not opened from a run file here, so it cannot be rebuilt with another "
                                "WCAG setting; your setting was not saved.")
A11Y_SETTINGS_NO_BUILD = ("This copy of the review cannot rebuild its page (a package cannot), so its WCAG setting "
                          "cannot be changed here.")
A11Y_SETTINGS_REBUILT = "Your WCAG setting was saved and the run rebuilt."
# Why the page's WCAG picker is disabled, said beside it (GET "why"); short, as a toolbar's note must be
A11Y_SETTINGS_WHY_NO_PAIR = "Cannot be changed here: this page does not say which two sites it compares."
A11Y_SETTINGS_WHY_NO_BUILD = "Cannot be changed here: this copy of the review cannot rebuild its page."
A11Y_SETTINGS_WHY_NOT_FROM_A_RUN = ("Cannot be changed here: this page was not opened from a run file beside it "
                                    "(open the run with File › Open run…).")
A11Y_SETTINGS_NO_REASON = "the rebuild gave no reason."


def _reason(body):
    """A failed step's own error, or a sentence -- never "None"."""
    e = body.get("error") if isinstance(body, dict) else None
    return e if isinstance(e, str) and e else A11Y_SETTINGS_NO_REASON


def a11y_settings_state(page_dir, from_run=True):
    """GET /api/a11y-settings : {setting, editable, pair, error, why} for the served run's site pair.
    editable only where Apply can succeed: a build module exists, the page names its pair and was opened from a run
    file here (`from_run`) -- else the page shows the setting as text (no disabled button, review M3); error is the
    store's own sentence when a11y-settings.json is there but unusable, else None. why: None when editable, else
    the reason the page's picker is disabled, in words the page prints as given."""
    pair = _link_rules_pair(page_dir)
    if pair is None:
        return {"setting": dict(a11y_settings.wl.DEFAULT), "editable": False, "pair": None, "error": None,
                "why": A11Y_SETTINGS_WHY_NO_PAIR}
    setting, err = a11y_settings.entry_with_error(_env_dir(), *pair)
    why = (A11Y_SETTINGS_WHY_NO_BUILD if _open_mod() is None
           else None if from_run else A11Y_SETTINGS_WHY_NOT_FROM_A_RUN)
    return {"setting": setting, "editable": why is None,
            "pair": a11y_settings.pair_key(*(h.lower() for h in pair)), "error": err, "why": why}


# The Layout drift threshold in Settings -- the WCAG setting's store, refusals and rebuild, its own words
LAYOUT_SETTINGS_NOT_SAVED = "Your Layout drift threshold was not saved: "
LAYOUT_SETTINGS_SAVED_NOT_BUILT = "Your Layout drift threshold was saved; the page could not be rebuilt: "
LAYOUT_SETTINGS_BUSY = ("This server is busy with another task, so your Layout drift threshold was not saved. "
                        "Try again when it ends.")
LAYOUT_SETTINGS_NOT_FROM_A_RUN = ("This page was not opened from a run file here, so it cannot be rebuilt with another "
                                  "Layout drift threshold; your threshold was not saved.")
LAYOUT_SETTINGS_NO_PAIR = "This page does not say which two sites it compares, so its Layout drift threshold cannot be saved."
LAYOUT_SETTINGS_NO_BUILD = ("This copy of the review cannot rebuild its page (a package cannot), so its Layout drift "
                            "threshold cannot be changed here.")
LAYOUT_SETTINGS_ABSENT = ("This copy of the review has no settings store, so it builds with the default Layout drift "
                          "threshold.")
LAYOUT_SETTINGS_REBUILT = "Your Layout drift threshold was saved and the run rebuilt: blocks beyond {n}px."
# ("say so"): a rebuild takes the threshold by its precedence (option > stored > the page's own >
# 20), so a page built at 7 while 40 is stored rebuilds at 40; the sentence after the rebuild says when it changed
LAYOUT_THRESHOLD_CHANGED = "Layout drift threshold changed from {a}px to {b}px."


def page_threshold(page_dir):
    """The Layout drift threshold the page in `page_dir` was built at (DATA.layout.threshold); None when there is no
    page there or it records none."""
    try:
        n = (_page_data(page_dir).get("layout") or {}).get("threshold")
    except (OSError, AttributeError):
        return None
    return n if isinstance(n, int) and not isinstance(n, bool) else None


def layout_threshold_changed(before, after):
    """The sentence a rebuild says when it changed the page's Layout drift threshold; "" when it did not, or when
    either side records none (nothing to compare)."""
    if before is None or after is None or before == after:
        return ""
    return LAYOUT_THRESHOLD_CHANGED.format(a=before, b=after)


def rebuilt_words(sentence, before, after):
    """`sentence` (what the rebuild already says) with the threshold change appended when there is one."""
    return " ".join(x for x in (sentence, layout_threshold_changed(before, after)) if x)


def layout_threshold_state(page_dir, from_run=True):
    """GET /api/layout-threshold: {threshold, stored, editable, pair, error, why} for the served run's site pair --
    the threshold a build would take from Settings (the default when none is stored), whether one is stored, error the
    sentence saying a stored value or the store could not be used, and why when the
    page cannot apply one."""
    pair = _link_rules_pair(page_dir)
    if pair is None:
        return {"threshold": a11y_settings.LAYOUT_DEFAULT, "stored": False, "editable": False, "pair": None,
                "error": None, "why": A11Y_SETTINGS_WHY_NO_PAIR}
    import demo_page
    import review_launch
    # what a rebuild of this page would take, and the store's sentence naming that number
    n, err = demo_page.layout_threshold_for(None, review_launch.page_layout_threshold(page_dir), _env_dir(), *pair)
    stored = a11y_settings.layout_entry(_env_dir(), *(h.lower() for h in pair))[1]
    why = (A11Y_SETTINGS_WHY_NO_BUILD if _open_mod() is None
           else None if from_run else A11Y_SETTINGS_WHY_NOT_FROM_A_RUN)
    return {"threshold": n, "stored": stored, "editable": why is None,
            "pair": a11y_settings.pair_key(*(h.lower() for h in pair)), "error": err, "why": why}


def _a11y_issue_keys(page_dir):
    """The accessibility issue keys (a11y:<audit id>) a built page's DATA holds; None when its page cannot be read."""
    try:
        issues = _page_data(page_dir).get("issues") or []
    except OSError:
        return None
    return {i["key"] for i in issues if isinstance(i, dict) and isinstance(i.get("key"), str)
            and i["key"].startswith("a11y:")}


def _left_out_ids(pages):
    """{(page path, audit id)} for every check a page's facts say the WCAG setting left out (page["a11y"]["leftOut"],
    set by demo_page.attach_a11y on a judged page) -- what the setting in force did NOT raise from the readings."""
    out = set()
    for p in pages or []:
        f = p.get("a11y") if isinstance(p, dict) else None
        for x in (f.get("leftOut") or []) if isinstance(f, dict) else []:
            if isinstance(x, dict) and isinstance(x.get("id"), str):
                out.add((p.get("path"), x["id"]))
    return out


def _a11y_keys_under(target, pages, doc, wcag, left=None):
    """The a11y: issue keys a build of the served run would mint under WCAG setting `wcag` from readings `doc` --
    demo_page.attach_a11y as the build calls it, over a copy of the rebuilt page's own pages (the shape the build
    hands it), so the two agree. With `left` (a set), the checks that setting leaves out (_left_out_ids) are added
    to it."""
    import demo_page
    pages = [{**copy.deepcopy(p), "issues": []} for p in pages if isinstance(p, dict)]
    issues = []
    demo_page.attach_a11y(pages, copy.deepcopy(doc), target["full"], issues=issues, expected=a11y_expected(target),
                          wcag=wcag)
    if left is not None:
        left |= _left_out_ids(pages)
    return {x["key"] for x in issues if isinstance(x.get("key"), str) and x["key"].startswith("a11y:")}


def a11y_setting_effect(served, old, new, new_dir):
    """The sentence from the setting's OWN effect, never a before/after page diff (a page built before a
    re-measure would count the readings' drift as the setting's). Over the readings the build reads
    (demo_page.speed_path -- never <served out>/a11y, which may be another folder): the keys the old setting
    raises and the new one does not (left out: absent from the rebuilt page) and the reverse (returned: present on
    it). Self-check, first: the rebuilt page records the sha256 of the readings file it was built from
    (data.a11y.readingsSha256); the file the server reads must hash to it, else no count is said. Then (R24, and the
    When the keys computed under the new setting are not exactly the
    rebuilt page's a11y: keys, OR the checks it leaves out are not exactly the ones the rebuilt page says it left out
    -- the build read other readings, or another demo_page -- no count is said. The two together fix what the readings
    hold, so the old setting's keys are checked too: when both pages raise nothing, a server that read no readings
    still disagrees on what was left out, and never says "No issue changed." over issues that left. None (the
    caller's plain sentence) then, and on any fault: the page is rebuilt and served, so nothing here may say
    otherwise."""
    if a11y_lane is None:
        return None
    try:
        import demo_page
        code, target = speed_target(served)
        if code is not None:
            return None
        data = _page_data(new_dir)
        pages = data.get("pages") or []
        doc, sha = demo_page.speed_doc_and_sha(demo_page.speed_path(target["full"]))
        built_sha = (data.get("a11y") or {}).get("readingsSha256")
        if not sha or sha != built_sha:          # The server does not read the bytes the build read
            return None
        left = set()
        k_old, k_new = _a11y_keys_under(target, pages, doc, old), _a11y_keys_under(target, pages, doc, new, left)
        page_keys = _a11y_issue_keys(new_dir)
        page_left = _left_out_ids(pages)
    except Exception:
        return None
    if page_keys is None or k_new != page_keys or left != page_left:
        return None
    return a11y_apply_sentence(k_old - k_new, k_new - k_old)


def a11y_apply_sentence(before, after):
    """The one line after a WCAG Apply: the accessibility issues the new setting left out (their
    marks wait, MARKCARRY) and those it brought back, counted over a11y: keys only; "No issue changed." when neither."""
    before = {k for k in before if k.startswith("a11y:")}
    after = {k for k in after if k.startswith("a11y:")}
    out = []
    gone, back = len(before - after), len(after - before)
    if gone:
        out.append("1 accessibility issue left out; its marks are kept." if gone == 1
                   else f"{gone} accessibility issues left out; their marks are kept.")
    if back:
        out.append("1 accessibility issue returned." if back == 1 else f"{back} accessibility issues returned.")
    return " ".join(out) or "No issue changed."


def save_link_rules(page_dir, req):
    """POST /api/link-rules: validate every rule in the server (the guards, the 5 s child over this run's production
    paths and a probe path per rule) and write the pair's entry; nothing is written on a refusal (RuleError). A body
    without "defaults" or "rules" keeps the stored one. Returns the state as GET answers it."""
    pair = _link_rules_pair(page_dir)
    if pair is None:
        raise ValueError(LINK_RULES_NO_PAIR)
    if not isinstance(req, dict) or not isinstance(req.get("defaults", {}), dict):
        raise ValueError(LINK_RULES_UNREADABLE)
    rules = req.get("rules")
    if rules is not None and not isinstance(rules, list):
        raise ValueError(LINK_RULES_UNREADABLE)
    cur = link_rules.entry(_env_dir(), *pair)
    rules = cur["rules"] if rules is None else rules
    paths = _run_production_paths(page_dir, pair[0])
    for r in rules:
        if isinstance(r, dict):
            paths += [x for x in link_rules.probe_paths(r) if x not in paths]
    link_rules.save_entry(_env_dir(), *pair, req["defaults"] if "defaults" in req else cur["defaults"], rules,
                          paths=paths)
    return link_rules_state(page_dir)


def _served_hosts(om, page_dir):
    """(prod, mig) the served page was built with (DATA.run.prod / DATA.run.mig), so Check links again keeps a pair
    the reader overrode at launch (review_launch "type e to change them"); None, and the build guesses the pair, when
    the page cannot be read or either is not a host name (om._HOST: a {baseurl} placeholder is not)."""
    try:
        run = _page_data(page_dir).get("run") or {}
    except OSError:
        return None
    prod, mig = run.get("prod"), run.get("mig")
    if all(isinstance(h, str) and om._HOST.match(h) for h in (prod, mig)):
        return prod, mig
    return None


class NoteGone(Exception):
    """The note a change names is not on the step any more: someone changed it since."""


# --- pure --------------------------------------------------------------------------------

def _rect(a):
    return [a.get("left"), a.get("top"), a.get("width"), a.get("height")]


def human_notes(annotations):
    """The captioned bug and comment regions on a step, in the page's shape. A region with
    no caption is a match setting, not something a person said (fetch_run._is_human_annotation)."""
    out = []
    for g in NOTE_GROUPS:
        for a in (annotations or {}).get(g) or []:
            if isinstance(a, dict) and a.get("caption") is not None:
                out.append({"id": a.get("id"), "group": g, "caption": a.get("caption"),
                            "name": a.get("name"), "r": _rect(a),
                            "disabled": a.get("isDisabled"), "external_ids": a.get("externalIds")})
    return out


def staged_regions(annotations):
    """The match regions of the four settable kinds on a step: uncaptioned boxes (a captioned one is
    a note). Read from appOutputResolution, so a region here is STAGED, not applied: see
    docs/API-NOTES.md, "A region posted ... is STAGED"."""
    return [{"kind": g, "r": _rect(a)} for g in REGION_KINDS
            for a in (annotations or {}).get(g) or [] if isinstance(a, dict) and a.get("caption") is None]


def _box(r):
    if (not isinstance(r, (list, tuple)) or len(r) != 4
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in r) or r[2] <= 0 or r[3] <= 0):
        raise ValueError("A region needs a box with a width and a height.")
    return [round(v) for v in r]


def _find(annotations, change):
    """(group, index) of the note a change names: by id when it has one, else by its kind,
    words and box -- Applitools assigns no id to a note posted through the API."""
    want_id, m = change.get("id"), change.get("match") or {}
    hits = []
    for g in NOTE_GROUPS:
        for i, a in enumerate(annotations.get(g) or []):
            if want_id:
                if a.get("id") == want_id:
                    hits.append((g, i))
            elif (g == m.get("group") and a.get("caption") == m.get("caption")
                  and _rect(a) == list(m.get("r") or [])):
                hits.append((g, i))
    if not hits:
        raise NoteGone("That note is not on this step any more; reload to see it as it is now.")
    return hits[0]


def _check(note, need_box):
    if note.get("group") not in NOTE_GROUPS:
        raise ValueError("A note is a bug or a comment.")
    if not str(note.get("caption") or "").strip():
        raise ValueError("A note needs some words.")
    if need_box:
        r = note.get("r") or []
        if len(r) != 4 or any(not isinstance(v, (int, float)) for v in r) or r[2] <= 0 or r[3] <= 0:
            raise ValueError("A note needs a box with a width and a height.")


def _shape(group, obj):
    """Match what the Applitools UI writes: a bug carries isDisabled true and externalIds,
    a comment isDisabled false and no externalIds (every note in out/ reads this way)."""
    obj = dict(obj)
    obj["isDisabled"] = group == "mismatching"
    if group == "mismatching":
        obj.setdefault("externalIds", [])
    else:
        obj.pop("externalIds", None)
    return obj


def apply_change(annotations, change):
    """The step's whole annotation set with ONE note created, edited or deleted. Every other
    array and every other note is carried through untouched."""
    out = {g: [dict(a) for a in (annotations.get(g) or [])] for g in GROUPS}
    for g in annotations:                      # a tenth array is carried, never dropped
        out.setdefault(g, [dict(a) for a in annotations[g] or []])
    op = change.get("op")
    if op == "create":
        note = change.get("note") or {}
        _check(note, need_box=True)
        pins = [int(a["name"]) for g in NOTE_GROUPS for a in out[g]
                if str(a.get("name") or "").isdigit()]
        l, t, w, h = (round(v) for v in note["r"])
        out[note["group"]].append(_shape(note["group"], {
            "name": str(max(pins, default=0) + 1), "caption": note["caption"].strip(),
            "left": l, "top": t, "width": w, "height": h}))
    elif op == "edit":
        note = change.get("note") or {}
        _check(note, need_box="r" in note)
        g, i = _find(out, change)
        a = out[g].pop(i)
        a["caption"] = note["caption"].strip()
        if "r" in note:                        # moved or resized in the edit form
            a["left"], a["top"], a["width"], a["height"] = (round(v) for v in note["r"])
        if note["group"] == g:
            out[g].insert(i, _shape(g, a))
        else:
            out[note["group"]].append(_shape(note["group"], a))
    elif op == "delete":
        g, i = _find(out, change)
        out[g].pop(i)
    elif op == "region":
        # one kind per box: the same exact box leaves the other settable kinds; notes are never touched
        box, kind = _box(change.get("r")), change.get("kind")
        if kind is not None and kind not in REGION_KINDS:
            raise ValueError("A region is ignore, layout, strict or content (dynamic is the default "
                             "and cannot be added).")
        held = 0
        for g in REGION_KINDS:
            keep = [a for a in out[g] if a.get("caption") is not None or _rect(a) != box]
            held += len(out[g]) - len(keep)
            out[g] = keep
        if kind is None and not held:
            raise NoteGone("That region is not on this step any more; reload to see it as it is now.")
        if kind:
            out[kind].append({"left": box[0], "top": box[1], "width": box[2], "height": box[3]})
    else:
        raise ValueError("A change is create, edit, delete or region.")
    return out


def update_body(batch, session, index, annotations):
    """The body the Eyes UI posts to save a step's annotations. No replaceExpected: this
    never accepts or rejects anything, and never touches a baseline."""
    return {"updates": [{"id": session, "batchId": batch, "stepUpdates": [{
        "index": index, "variantId": None,
        "annotations": {g: annotations.get(g) or [] for g in {*GROUPS, *annotations}},
        "removedAnnotations": {g: [] for g in GROUPS}}]}]}


class Targets:
    """The steps the served page shows: the only ones this server will write."""

    def __init__(self, page_dir):
        path = os.path.join(page_dir, "notes-targets.json")
        with open(path) as fh:
            self.items = {(t["batch"], t["session"], int(t["index"])) for t in json.load(fh)}

    def allowed(self, batch, session, index):
        return (batch, session, int(index)) in self.items


class Kept:
    """Each step's last read from Applitools by THIS server, and the file that keeps a complete one.

    "i keep losing the new bugs and have to refetch". The page's notes are baked in at
    build time and a Refresh changed only the open tab, so a reload lost it. After a complete read the page
    asks for it to be kept (notes-kept.json beside the page) and uses it on its next open. Only reads this
    process made itself are written -- never notes a browser sends -- so "as read from Applitools at T" holds."""

    NAME = "notes-kept.json"

    def __init__(self, page_dir):
        self.path = os.path.join(page_dir, self.NAME)
        self.reads = {}
        self.lock = threading.Lock()

    @staticmethod
    def now():
        return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    def saw(self, batch, session, index, annotations):
        with self.lock:
            self.reads[(batch, session, int(index))] = {
                "notes": human_notes(annotations), "regions": staged_regions(annotations), "at": self.now()}

    def keep(self, steps):
        """Write the reads of `steps`, all of them or none; the file is dated by the oldest of those reads."""
        with self.lock:
            got = [self.reads.get(s) for s in steps]
            if not steps or not all(got):
                raise LookupError("Not kept: a step was not read from Applitools by this server.")
            body = {"at": min(g["at"] for g in got),
                    "steps": {f"{b}|{s}|{i}": {"notes": g["notes"], "regions": g["regions"]}
                              for (b, s, i), g in zip(steps, got)}}
            tmp = self.path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(body, fh)
            os.replace(tmp, self.path)
            return body["at"]


class Served:
    """What this ONE process serves now. File › Open swaps it (one process, one port, never a second
    server): the page dir, its notes targets, its kept reads and the run file it was built from."""

    def __init__(self, page_dir, targets=None, bundle=None):
        self.lock, self.busy = threading.Lock(), threading.Lock()
        self.job = None                      # the Open or fetch running now (open_runs.Job), for POST /api/cancel
        self.checking = False                # True while POST /api/links/check holds busy: its own busy word
        self.verifying = False               # True while POST /api/links/verify holds busy: VERIFYING
        self.speed, self.speed_lock = None, threading.Lock()   # the speed run (SpeedRun): its own lock, never busy
        self.rebuild = None                  # The last offline rebuild after an accessibility measure (offline_rebuild)
        self.speed_tools = SpeedTools()
        self.out_dir = os.path.dirname(os.path.abspath(page_dir))
        if targets is None:                  # handler(page_dir, None) built no Targets before Served: still none
            try:                             # when the dir holds none (tests lift _same_origin off such a handler)
                targets = Targets(page_dir)
            except (OSError, ValueError, KeyError, TypeError):
                targets = None
        self._put(page_dir, targets, bundle)

    def _put(self, page_dir, targets, bundle):
        self.page_dir, self.targets, self.kept, self.bundle = page_dir, targets, Kept(page_dir), bundle

    def now(self):
        with self.lock:
            return self.page_dir, self.targets, self.kept, self.bundle

    def swap(self, page_dir, bundle):
        targets = Targets(page_dir)          # read first: a page whose targets cannot be read is never served
        ls = _seen_mod()
        if ls is not None:
            # promote BEFORE serving, and let a fault propagate: a page served over a store that stayed behind would
            # let the next build read an older record and lose a key
            ls.promote(page_dir, LINK_ROOT)
        with self.lock:
            self._put(page_dir, targets, bundle)


def cancel_running(served, wait=10.0):
    """Stop the Open or fetch this server is running (LOADING-DIALOG) and wait until its busy lock is free, so
    the next Open can start at once. True when there was one to stop."""
    job = served.job
    if job is None:
        return False
    job.cancel()
    job.done.wait(wait)
    return True


def forget_records(out_dir, pid=None):
    """FILE-QUIT: remove every .review-<key>.json record naming this process, so the menu never offers a server
    that has stopped (review_launch writes them; open_runs.write_record rewrites them on an Open). A package's server
    has no open_runs, so this lives here."""
    import glob
    pid = os.getpid() if pid is None else pid
    for p in glob.glob(os.path.join(out_dir, ".review-*.json")):
        try:
            with open(p) as fh:
                if json.load(fh).get("pid") == pid:
                    os.remove(p)
        except (OSError, ValueError, AttributeError):
            continue


SHELL_ENV = dict(os.environ)   # the environment this process was started with, before serve_env put .env into it
PAGE_ARG = None               # the page_dir word on this process's command line
SERVED = None                 # the Served of main's server, so the re-exec names the page dir served NOW
RESTART = threading.Event()   # set by POST /api/restart; main re-execs itself once serve_forever has returned
BOOT = os.urandom(6).hex()    # new in every process, so a page can tell the restarted server from the one it asked
RESTART_BUSY = "A run is being opened — wait for it, then restart."
QUIT_BUSY = "A run is being opened on this server; quitting now would stop it."


KEYS = ("APPLITOOLS_API_KEY", "APPLITOOLS_READ_KEY", "APPLITOOLS_WRITE_KEY")
KEY_FROM = {}          # key variable -> ".env" | "the shell": where the value this server uses came from (never the value)


def register_keys():
    for name in KEYS:
        api.register_key(os.environ.get(name))


def serve_env(path, environ=None):
    """Resolve this server's keys: Settings (.env.settings) over .env, and NOTHING from the shell
    (NO-SHELL-KEYS-SERVED): the shell's APPLITOOLS_* are removed from `environ` first, so
    the server and every child it starts hold the same keys. Records where each key came from in KEY_FROM and returns
    the start line's words for it -- variable NAMES only, never a value."""
    environ = os.environ if environ is None else environ
    ignored = sorted(k for k in environ if k.startswith("APPLITOOLS_") and environ.get(k))
    for k in ignored:
        del environ[k]
    src = api.resolve_env(os.path.dirname(os.path.abspath(path)), environ)
    KEY_FROM.clear()
    KEY_FROM.update({k: v for k, v in src.items() if v != "the shell"})
    words = ["keys from Settings, then .env; none from the shell"]
    named = [f"{k} from {KEY_FROM[k]}" for k in KEYS + ("APPLITOOLS_ACCOUNT_ID",) if k in KEY_FROM]
    if named:
        words.append(", ".join(named))
    if ignored:
        words.append(f"ignored the shell's {', '.join(ignored)}")
    return "; ".join(words)


SETTINGS_BUSY = "A run is being opened — wait for it, then save."
SETTINGS_LOCK = threading.Lock()
# Set when a Settings save changes the read key or the account id, so the next Open says
# the list predates the keys (no network call); cleared by a successful Refresh list. In this process only: an account
# change outlives a restart anyway, as the snapshot's own account id (open_runs.other_account).
RUNS_STALE = threading.Event()
LISTS_ACCOUNT = ("APPLITOOLS_API_KEY", "APPLITOOLS_ACCOUNT_ID")
TEST_SENTENCES = {
    200: "This key can read this run.",
    401: "Applitools rejected this key.",
    403: "This key cannot read results (it may be an execute-only key).",
    404: "This key cannot see this run: its team may not hold it.",
}


def _env_dir():
    return os.path.dirname(os.path.abspath(ENV_PATH))


def settings_rows(targets):
    """GET /api/settings: each dialog row's NAME, whether it is set, where from, and what a Clear would fall back to.
    `value` only for the account id; never a key, its length or any part of it."""
    d = _env_dir()
    below_env = {}
    api.load_env(os.path.join(d, ".env"), below_env)
    rows = []
    for name in api.SETTINGS_NAMES:
        source = KEY_FROM.get(name) if os.environ.get(name) else None
        row = {"name": name, "set": bool(os.environ.get(name)), "source": source,
               "below": (".env" if below_env.get(name) else None) if source == "Settings" else None}
        if name == "APPLITOOLS_ACCOUNT_ID" and row["set"]:
            row["value"] = os.environ[name]
        rows.append(row)
    return {"rows": rows, "testable": bool(targets is not None and targets.items)}


def apply_settings(req):
    """POST /api/settings under one lock: register the submitted keys, write .env.settings, re-resolve from the
    start-up shell (minus its APPLITOOLS_*) plus both files, and assign each changed variable into os.environ."""
    if not isinstance(req, dict):
        raise ValueError("That request could not be read.")
    change, clear = req.get("set") or {}, req.get("clear") or []
    if not isinstance(change, dict) or not isinstance(clear, list):
        raise ValueError("That request could not be read.")
    with SETTINGS_LOCK:
        before = {k: os.environ.get(k) for k in LISTS_ACCOUNT}
        for name, value in change.items():
            if name in api.SETTINGS_KEYS and isinstance(value, str) and len(value.strip()) >= api.MIN_KEY:
                api.register_key(value.strip())
        api.write_settings(_env_dir(), set=change, clear=clear)
        fresh = {k: v for k, v in SHELL_ENV.items() if not k.startswith("APPLITOOLS_")}
        src = api.resolve_env(_env_dir(), fresh)
        for k in [k for k in os.environ if k.startswith("APPLITOOLS_") and k not in fresh]:
            os.environ.pop(k, None)
        for k, v in fresh.items():
            if k.startswith("APPLITOOLS_") and os.environ.get(k) != v:
                os.environ[k] = v
        KEY_FROM.clear()
        KEY_FROM.update({k: v for k, v in src.items() if v != "the shell"})
        register_keys()
        if any(os.environ.get(k) != before[k] for k in LISTS_ACCOUNT):
            RUNS_STALE.set()


def runs_inventory(om, served, refresh_failed=False):
    """GET /api/runs and POST /api/runs/refresh's dialog data: the inventory against the account in force, stale
    when a Settings save changed the keys since, refreshable because this server offers Refresh list; after a failed
    Refresh list its scope says it was tried."""
    return om.inventory(served.out_dir, serving=served.now()[3], account_id=os.environ.get("APPLITOOLS_ACCOUNT_ID"),
                        stale=RUNS_STALE.is_set(), refreshable=True, refresh_failed=refresh_failed)


def test_key(targets, typed=None):
    """POST /api/settings/test: {ok, sentence} for one step of the served run, read with the typed key or the one in
    force. Phrased from the status code alone; the URL (which carries the key) is never logged."""
    import start_review
    account = os.environ.get("APPLITOOLS_ACCOUNT_ID")
    if not account:
        return {"ok": False, "sentence": "Set the account id first; a key cannot be tested without it."}
    steps = sorted(targets.items) if targets is not None else []
    if not steps:
        return {"ok": False, "sentence": "This run has no step to test against."}
    key = (typed or "").strip() or os.environ.get("APPLITOOLS_API_KEY") or ""
    if typed and len(key) >= api.MIN_KEY:
        api.register_key(key)
    batch, session, _ = steps[0]
    base = (os.environ.get("APPLITOOLS_SERVER_URL") or "").strip().rstrip("/") or None
    code = start_review.key_status(account, key, batch, session, base)
    if not isinstance(code, int):
        return {"ok": False, "sentence": "Applitools could not be reached."}
    return {"ok": code == 200, "sentence": TEST_SENTENCES.get(code, f"Applitools answered HTTP {code}.")}


class StepFailed(Exception):
    """An Applitools call this server made failed; the text names the step, the call and the key variable."""


def _at(step, route, var, fn, *args):
    """fn(*args), with an HTTP or connection failure re-raised as a StepFailed naming `step`, `route` (the call,
    without its query: the query carries the key) and `var` (the key variable, and where its value came from).
    The bare "HTTP Error 403: Forbidden" said none of the three."""
    try:
        return fn(*args)
    except urllib.error.HTTPError as exc:
        hint = (f"; Applitools refused that key for this -- set {var} in Settings ({api.SETTINGS_AT}), or in .env"
                if exc.code in (401, 403) else "")
        raise StepFailed(f"{step} failed: Applitools answered HTTP {exc.code} {exc.reason} to {route}, sent with "
                         f"{var} from {KEY_FROM.get(var, 'the environment')}{hint}.") from None
    except urllib.error.URLError as exc:
        raise StepFailed(f"{step} failed: Applitools could not be reached for {route} ({exc.reason}).") from None


TEMPLATE = os.path.join(HERE, "demo_page.html")


def template_now():
    """FINALIZE-IS-CURRENT: the fingerprint of the page template on disk NOW (demo_page.template_sha's rule, the
    first 12 hex of the SHA-256 of its UTF-8 text), read on every ask so a template changed under a running server
    counts; None where no template ships (a package), and then a page never calls itself stale."""
    try:
        with open(TEMPLATE, encoding="utf-8") as fh:
            return hashlib.sha256(fh.read().encode("utf-8")).hexdigest()[:12]
    except OSError:
        return None


def safe_error(exc):
    return api.redact(str(exc))


# --- Applitools --------------------------------------------------------------------------

def _url(path, key, **q):
    q.update(accountId=os.environ.get("APPLITOOLS_ACCOUNT_ID", ""), apiKey=key)
    return f"{eyes_api()}/{path}?{urllib.parse.urlencode(q)}"


def read_step(batch, session, index):
    """The step's full annotation set, as Applitools holds it now (read key)."""
    url = _url(f"sessions/batches/{batch}/{session}", os.environ["APPLITOOLS_API_KEY"])
    with urllib.request.urlopen(url, timeout=60) as r:
        sess = json.loads(r.read().decode("utf-8"))
    return step_annotations(sess, index)


# One rule for the fetcher and the server: the staged set once a reviewer has touched it (even emptied),
# else the baseline's.
step_annotations = api.step_annotations


def post_update(batch, session, index, annotations, key):
    """POST the whole set, then wait for Applitools to finish (202, then poll to 201)."""
    body = json.dumps(update_body(batch, session, index, annotations)).encode("utf-8")
    req = urllib.request.Request(_url(f"sessions/batches/{batch}/updates", key), data=body,
                                 method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        code, loc = r.status, r.headers.get("Location")
    if code == 202 and loc:
        loc = urllib.parse.urljoin(eyes_api() + "/", loc)
        sep = "&" if "?" in loc else "?"
        if "apiKey=" not in loc:
            loc += f"{sep}{urllib.parse.urlencode({'apiKey': key, 'accountId': os.environ.get('APPLITOOLS_ACCOUNT_ID', '')})}"
        for _ in range(40):
            time.sleep(0.5)
            with urllib.request.urlopen(loc, timeout=60) as r:
                if r.status == 201:
                    return
        raise TimeoutError("Applitools accepted the change but had not finished after 20 seconds.")


# A team run's note writes hold one lock per (batch, session, step index) around read -> post ->
# read-back, since a post replaces the step's WHOLE annotation set and two reviewers on one step would each post a set
# without the other's note. The table only grows by steps written in team mode; Plan 1 (no author) never touches it.
STEP_LOCKS: dict[tuple[str, str, int], threading.Lock] = {}
_STEP_LOCKS_GUARD = threading.Lock()
AUTHOR_DASH = " \u2014 "             # a team note's text ends "<text> — <name>"


def step_lock(batch, session, index) -> threading.Lock:
    """The one Lock for this step, made once behind the guard so two first writers never get two locks."""
    k = (batch, session, int(index))
    with _STEP_LOCKS_GUARD:
        lock = STEP_LOCKS.get(k)
        if lock is None:
            lock = STEP_LOCKS[k] = threading.Lock()
        return lock


def _nfc(s) -> str:
    return unicodedata.normalize("NFC", str(s or ""))


def _drop_tail(t, name):
    """`t` without a trailing " — <name>" (or, when that is all of it, a bare "— <name>"), repeatedly."""
    mine, bare = AUTHOR_DASH + name, AUTHOR_DASH.lstrip() + name
    while True:
        if t == bare:
            return ""
        if not t.endswith(mine):
            return t
        t = t[:-len(mine)].rstrip()


def authored(text, author, old=None, known=()):
    """`text` as a team note stores it: "<text> — <author>", the name on once; "" when the text has no words of its own
    (nothing, or only a "— <name>" suffix), so the note is refused as any wordless note is. On an edit
    `old` is the stored caption: when its last " — X" names someone the run knows (`known`, the store's writers) or
    the author, and the edited text still ends with it, that suffix is replaced, never stacked; an unknown X is the
    reviewer's own words and stays. Compared after NFC, as names are stored."""
    author = _nfc(author)
    names = {_nfc(n) for n in known} | {author}
    t = _nfc(text).strip()
    if old is not None:
        stored = _nfc(old).strip()
        cut = stored.rfind(AUTHOR_DASH)
        if cut >= 0 and stored[cut + len(AUTHOR_DASH):] in names:
            t = _drop_tail(t, stored[cut + len(AUTHOR_DASH):])
    t = _drop_tail(t, author).strip()
    return t + AUTHOR_DASH + author if t else ""


def _with_author(annotations, change, author, known=()):
    """A copy of `change` whose note text carries the author; a region change or one with no note is returned
    unchanged; one whose text has no words of its own gets an empty text, which apply_change refuses."""
    note = change.get("note")
    if change.get("op") not in ("create", "edit") or not isinstance(note, dict) or not isinstance(note.get("caption"), str):
        return change
    if not authored(note["caption"], author):
        return {**change, "note": {**note, "caption": ""}}
    old = None
    if change.get("op") == "edit":
        g, i = _find(annotations, change)       # NoteGone here is the answer apply_change would give
        old = annotations[g][i].get("caption")
    text = authored(note["caption"], author, old, known)
    return {**change, "note": {**note, "caption": text}}


def write_change(batch, session, index, change, author: str | None = None, known=()):
    """Read the step, change one note or region, post the whole set, and read it back. The read-back
    is the proof: a 202 alone is not (a made-up batch answers 202 too). With `author` (a team run) the three run under
    the step's lock and a note's text carries "— <author>" (`known`: the run's writers, whose suffix an edit replaces);
    without one neither."""
    if author is None:
        return _write_change(batch, session, index, change, None, ())
    with step_lock(batch, session, index):
        return _write_change(batch, session, index, change, author, known)


def _write_change(batch, session, index, change, author, known):
    key = os.environ.get("APPLITOOLS_WRITE_KEY")
    if not key:
        raise PermissionError(f"No APPLITOOLS_WRITE_KEY is set (in Settings ({api.SETTINGS_AT}), or in .env), so notes "
                              "cannot be written.")
    get = f"GET sessions/batches/{batch}/{session}"
    before = _at("Reading the step before the change", get, "APPLITOOLS_API_KEY", read_step, batch, session, index)
    if author is not None:
        change = _with_author(before, change, author, known)
    new = apply_change(before, change)
    _at("Writing the change", f"POST sessions/batches/{batch}/updates", "APPLITOOLS_WRITE_KEY",
        post_update, batch, session, index, new, key)
    after = _at("Reading the change back", get, "APPLITOOLS_API_KEY", read_step, batch, session, index)
    key_of = lambda x: (x["kind"], x["r"])            # noqa: E731  (ids Applitools assigns are ignored)
    if (human_notes(after) != human_notes(new)
            or sorted(staged_regions(after), key=key_of) != sorted(staged_regions(new), key=key_of)):
        raise RuntimeError("Applitools took the change but the step does not read back as sent; "
                           "reload to see it as it is now.")
    return after


# --- page speed (the Speed toolbar's worker and its endpoints) -------------------------------

SPEED_FILE = "speed-run.json"       # demo_serve's own run record, beside a11y_lane's a11y-perf.json
SPEED_RUN_SECONDS = {"desktop": 12, "mobile": 18}   # measured 10-07 per Lighthouse run, until this run has its own
# Measure also runs accessibility for each page after its speed, one Lighthouse run a side per form
# (desktop -> the page's `a11y` at the run's viewport, mobile -> its `a11y_mobile`), estimated at a speed run's seconds
# until the run has its own
A11Y_RUNS = 1
SPEED_CANCEL_WAIT = 30.0
SPEED_ABSENT = "This copy of the review cannot measure speed."
A11Y_ABSENT = "This copy of the review cannot check accessibility."
SPEED_REFUSED = "A speed check is running ({done} of {total}). Cancel it on the Overview's Performance tab first."
SPEED_NOT_FROM_A_RUN = "This page was not opened from a run file here, so its speed cannot be measured."
SPEED_NO_HOSTS = "This page does not name its production and migrated hosts, so its speed cannot be measured."
SPEED_PATHS_ONLY = ('Speed is measured for this run\'s pages by their path ("all", "missing" or a list of the run\'s '
                    'page paths, and "mobile": true or false), never for a URL.')
SPEED_NONE_MISSING = "Every page of this run already has a speed reading."
A11Y_NONE_MISSING = "Every page of this run already has an accessibility reading."
SPEED_REFUSED_HOST = ("The {side} host is not measured: it resolves to a loopback, private, link-local or unspecified "
                      "address, or does not resolve.")
# G6 words (the 9acf9a03/d075241d defect printed "The mig host"): {side} is the side's name in the page's words
SPEED_SIDE_WORD = {"prod": "production", "mig": "migrated"}
SPEED_REFUSED_REASON = ("the page's host resolved to a loopback, private, link-local or unspecified address, or did "
                        "not resolve, so it was not measured")
SPEED_STILL_EXITING = "The speed check was asked to stop; its Lighthouse run has not exited yet."
SPEED_URL_REFUSED = ("{page} is not measured: its {side} URL is not plain http(s), carries a user name or password, "
                     "or names this server's own port.")
# an accessibility-only check refused before it runs says so in the accessibility words (Could not
# be measured's "was refused"), never "is not measured" (Performance's term); {side} is the side's name in the page's words
A11Y_REFUSED_HOST = ("The {side} host cannot be checked: it resolves to a loopback, private, link-local or unspecified "
                     "address, or does not resolve.")
A11Y_URL_REFUSED = ("{page} cannot be checked: its {side} URL is not plain http(s), carries a user name or password, "
                    "or names this server's own port.")
A11Y_SIDE_WORD = {"prod": "base URL", "mig": "checkpoint"}
# A page whose side answered an HTTP error in Applitools' data is never checked on that side
# -- Lighthouse would read the error page, and the page reads Couldn't check (HTTP error) whatever it measures. A check of
# only such pages is refused with these words; a check of others leaves them out and says so
A11Y_HTTP_REFUSED = ("Couldn't check (HTTP error): Applitools' data shows the {side} answered {what} with an HTTP error, "
                     "and Lighthouse would only check an error page.")
A11Y_HTTP_LEFT = ("Leaves out {n} {page} whose {side} answered an HTTP error in Applitools' data ({reads} Couldn't "
                  "check (HTTP error)). ")
SPEED_CHECKING_BUSY = "Links are being checked for this run; measure speed once that finishes."
SPEED_OTHER_BUSY = "This server is refreshing the list of runs or saving settings; try again in a moment."
SPEED_ELSEWHERE = ("Another review server on this computer is measuring this run's speed ({done} of {total}); "
                   "wait for it or cancel it there.")
SPEED_NO_CHROMIUM = "No Chromium was found to run Lighthouse on this computer (set CHROME_PATH), so nothing was measured."


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            got = json.load(fh)
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path, doc):
    """Replaced whole and atomically: a reader (the poll, the next build) never sees half a file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1)
    os.replace(tmp, path)


def speed_target(served):
    """(None, target) for the served run -- {dir, run, full, hosts, pages, viewport, http}: out/a11y/<run>, the run id as a11y_lane
    keys it, the full run id (raw reports go to a11y_lane.evidence_dir(full), even before any a11y-perf.json), the (prod, mig) hosts the page was built with and {page path: {prod, mig}} from a11y_lane.pages -- else
    (HTTP code, refusal sentence)."""
    page_dir, _, _, name = served.now()
    if name is None:
        return 409, SPEED_NOT_FROM_A_RUN
    om = _open_mod()
    hosts = _served_hosts(om, page_dir) if om is not None else None
    if hosts is None:
        return 409, SPEED_NO_HOSTS
    bundle = _load_json(os.path.join(served.out_dir, name))
    if not bundle:
        return 409, SPEED_NOT_FROM_A_RUN
    full = ((bundle.get("run") or {}).get("result") or {}).get("id") or "unknown"
    run_id = full[:8]
    prod, mig = (h.lower() for h in hosts)
    return None, {"dir": os.path.join(served.out_dir, "a11y", run_id), "run": run_id, "full": full,
                  "hosts": (prod, mig), "bundle": name,
                  "pages": a11y_lane.pages(bundle, prod, mig),
                  # A11Y-DESKTOP-DEFAULT: the run's captured desktop viewport (None: the plain desktop preset),
                  # for an accessibility measure (run_lane(viewport=)); speed's own form handling ignores it
                  "viewport": a11y_lane.viewport(bundle),
                  "http": _page_http(bundle, prod, mig)}


# --- File > Run Test... : the form, one start, the status -----------------------------

RUN_TOKENS = {}          # run id -> the read_token Applitools gave at execute; module-level, never in an answer or a log
RT_NO_RUN = "No run is open."
RT_NO_KEY = "No API key is set. Add one in Settings."
RT_FOREIGN = "Run Test runs this result's test only."
RT_UNREADABLE = "The test's parameters could not be read, so Run Test cannot offer them."
RT_NO_EXECUTE = "The key in Settings cannot start runs. It needs the Execute permission in Applitools."
RT_NO_ANSWER = "No answer from Applitools \u2014 the run MAY have started. Check Applitools before running again."
RT_NO_ID = "Applitools answered without a run id; check Applitools before running again."


def _rt_mask(text):
    """api.redact (keys) and every read_token this server holds, so no word to the page can carry either."""
    text = api.redact(str(text))
    for tok in RUN_TOKENS.values():
        if tok:
            text = text.replace(tok, "\u2022\u2022\u2022")
    return text


def _rt_key_missing():
    return None if os.environ.get("APPLITOOLS_API_KEY") else (503, {"error": RT_NO_KEY})


def _rt_reads(exec_id):
    """(execution, definition) as Applitools answers them; ApiError or SystemExit propagate to the caller."""
    acct = {"accountId": os.environ.get("APPLITOOLS_ACCOUNT_ID", "")}
    execution = api.call(f"testsuite-executions/{exec_id}", dict(acct))
    res = execution.get("resource") if isinstance(execution, dict) else None
    def_id = res.get("testsuite_def_id") if isinstance(res, dict) else None
    if not def_id:
        raise api.ApiError(None, "the execution carries no definition id")
    definition = api.call(f"testsuite-defs/{def_id}", dict(acct))
    if not isinstance(definition, dict) or not isinstance(definition.get("resource"), dict):
        raise api.ApiError(None, "the definition could not be read")
    return execution, definition


def _rt_in_bundle(bundle, exec_id):
    tests = (((bundle or {}).get("run") or {}).get("result") or {}).get("tests") or []
    return any(isinstance(t, dict) and t.get("id") == exec_id for t in tests)


def _rt_form(bundle, exec_id, prod, mig):
    """(None, form) or (code, answer)."""
    if not _rt_in_bundle(bundle, exec_id):
        return 400, {"error": RT_FOREIGN}
    try:
        execution, definition = _rt_reads(exec_id)
        import run_test
        return None, run_test.form(bundle, execution, definition, prod, mig)
    except (api.ApiError, SystemExit) as exc:
        return 502, {"error": RT_UNREADABLE, "why": _rt_mask(exc)}


def run_test_form(bundle, exec_id, prod, mig):
    """GET /api/run-test/form?exec=<id>: 200 the form | 400 not this result's test | 502 unreadable | 503 no key."""
    refused = _rt_key_missing()
    if refused:
        return refused
    code, obj = _rt_form(bundle, exec_id, prod, mig)
    return (200, obj) if code is None else (code, obj)


def run_test_start(bundle, exec_id, values, prod, mig):
    """POST /api/run-test: re-reads the form (the definition id is derived from the execution, never taken from the
    page), builds the body, sends ONE execute. Refused (an HTTP code came back) and no answer (none did) are told
    apart by api.ApiError.code: a code means Applitools refused; no code, or a SystemExit, means the run may have
    started."""
    refused = _rt_key_missing()
    if refused:
        return refused
    if not _rt_in_bundle(bundle, exec_id):
        return 400, {"error": RT_FOREIGN}
    code, form = _rt_form(bundle, exec_id, prod, mig)
    if code is not None:
        return code, form
    import run_test
    try:
        body = run_test.body_for(form, values if isinstance(values, dict) else {})
    except ValueError as exc:
        return 400, {"error": str(exc)}
    try:
        out = api.call(f"test/{form['def_id']}/execute", method="POST", json_body=body)
    except api.ApiError as exc:
        if exc.code == 403:
            return 403, {"error": RT_NO_EXECUTE}
        if exc.code:
            return 502, {"error": f"Applitools refused the run (HTTP {exc.code}); no run was started."}
        return 502, {"error": RT_NO_ANSWER}
    except SystemExit:
        return 502, {"error": RT_NO_ANSWER}
    res = (out or {}).get("result") if isinstance(out, dict) else None
    run_id = (res or {}).get("id")
    if not run_id:
        return 502, {"error": RT_NO_ID}
    RUN_TOKENS[run_id] = res.get("read_token") or None
    return 200, {"run_id": run_id}


def run_test_status(run_id):
    """GET /api/run-test/status?run=<id>: only a run this server started is answered (its read_token is kept here)."""
    refused = _rt_key_missing()
    if refused:
        return refused
    if run_id not in RUN_TOKENS:
        return 404, {"error": "This server did not start that run."}
    try:
        tok = RUN_TOKENS[run_id]
        out = api.call(f"result/{run_id}", {"read_token": tok} if tok else {})
    except (api.ApiError, SystemExit) as exc:
        return 502, {"error": "Applitools did not answer the status read.", "why": _rt_mask(exc)}
    if not isinstance(out, dict):
        return 502, {"error": "Applitools did not answer the status read."}
    res = out.get("result")
    res = res or {}
    return 200, {"status": res.get("status"), "url": res.get("planResultsUrl") or None}


def run_test_open(served):
    """(200, {bundle, prod, mig}) for the served run, else (409, {"error"}): no run open / unreadable bundle / no hosts."""
    page_dir, _, _, name = served.now()
    bundle = _load_json(os.path.join(served.out_dir, name)) if name else None
    if not bundle:
        return 409, {"error": RT_NO_RUN}
    om = _open_mod()
    hosts = _served_hosts(om, page_dir) if om is not None else None
    if hosts is None:
        return 409, {"error": SPEED_NO_HOSTS}
    return 200, {"bundle": bundle, "prod": hosts[0], "mig": hosts[1]}


def _page_http(bundle, prod, mig):
    """{page path: {prod: [codes], mig: [codes]}}: each page's HTTP statuses exactly as demo_page.build gives them to
    attach_speed (demo_page._http over the bundle's step_statuses, which keeps only integer codes, so http_error's
    int never meets "n/a"); {} when this copy holds no demo_page."""
    try:
        import demo_page
    except ImportError:
        return {}
    http = demo_page._http(bundle, prod, mig)
    paths = {path for path, _ in http}
    return {path: {side: sorted(http.get((path, side), ())) for side in ("prod", "mig")} for path in paths}


def _speed_pages_as_built(target):
    """The run's pages shaped as demo_page.build hands them to attach_speed: path and HTTP statuses."""
    http = target.get("http") or {}
    return [{"path": p, "http": http.get(p) or {"prod": [], "mig": []}} for p in target["pages"]]


def _store_path(target):
    return os.path.join(target["dir"], a11y_lane.FILE)


def _store_pages(target):
    """The run's stored readings by page, joined by the one page path (task INDEX-READINGS: a reading kept under an
    older form of the path, ".../index", is that page's)."""
    return a11y_lane.stored_pages(_load_json(_store_path(target)).get("pages"))


def a11y_report(served, name):
    """R-A11Y-PATH: the bytes of the Lighthouse HTML report the served run's a11y-perf.json lists under basename
    `name`, only while its SHA-256 still matches the one recorded; else None (the route answers 404)."""
    if not re.fullmatch(r"[A-Za-z0-9._-]+\.html", name or ""):
        return None
    err, target = speed_target(served)
    if err is not None:
        return None
    doc = _load_json(_store_path(target)) or {}
    for v in (doc.get("pages") or {}).values():
        for side in ("prod", "mig"):
            s = (((v or {}).get("a11y") or {}).get(side)) or {}
            if s.get("html") and os.path.basename(s["html"]) == name and s.get("html_sha256"):
                try:
                    with open(s["html"], "rb") as fh:
                        body = fh.read()
                except OSError:
                    return None
                return body if hashlib.sha256(body).hexdigest() == s["html_sha256"] else None
    return None


def _checked_address(host, resolve, port=443):
    """The address the host resolves to now when every address it resolves to passes link_probe.refused_address,
    else None (refused, or not resolving)."""
    if not host:
        return None
    try:
        addrs = resolve(host, port)
    except Exception:
        return None
    if not addrs or any(link_probe.refused_address(a) for a in addrs):
        return None
    v4 = [a for a in addrs if ":" not in a]
    return (v4 or addrs)[0]


def _url_shape_refused(url, serve_port=None):
    """True for a URL that is not plain http(s), carries a user name or password, or names this server's own port
    (a missing port is 80 for http, 443 for https). The one rule before the run and at runtime."""
    try:
        u = urllib.parse.urlsplit(url or "")
        port = u.port or (80 if u.scheme == "http" else 443)
    except ValueError:
        return True
    if u.scheme not in ("http", "https") or u.username is not None or u.password is not None:
        return True
    return serve_port is not None and port == serve_port


def _url_refused(url, resolve, serve_port=None):
    """True for a URL Lighthouse must not be aimed at: not http(s), carrying a user name or password, on this
    server's own port, or on a host that resolves now to a refused address (or not at all)."""
    if _url_shape_refused(url, serve_port):
        return True
    u = urllib.parse.urlsplit(url)
    port = u.port or (80 if u.scheme == "http" else 443)
    return _checked_address((u.hostname or "").lower(), resolve, port) is None


def _not_run(url, form, reason):
    """A run that never reached Lighthouse, as a11y_lane's RUN reads one not measured. `form` None for an accessibility
    run: nothing was measured at any size, so the reading says the refusal, never "measured at another size"."""
    return {"measured": False, "reason": reason, "score": None, "failing": {}, "audits": {}, "raw": None,
            "sha256": None, "requested": url, "final": None, "form": form, "fetched": None, "lighthouse": None,
            "user_agent": None, "benchmark": None}


SPEED_PIN_MISSED = "did not load at the checked address"


def _pin_flags(target):
    """I1-PIN (controller 10-07): Chromium resolves the run's two hosts to the addresses checked before the run, never
    again by itself, so a DNS answer that changes mid-run cannot aim Lighthouse elsewhere. One flag; a11y_lane quotes
    a value holding spaces or commas itself, so it is passed unquoted."""
    pin = target.get("pin") or {}
    if not pin:
        return ()
    rules = ", ".join(f"MAP {h} {f'[{ip}]' if ':' in ip else ip}" for h, ip in pin.items())
    return (f"--host-resolver-rules={rules}",)


def _guarded(runner, resolve, serve_port=None, pinned=False):
    """The runner a11y_lane.run_speed calls, behind the guard: a URL refused by _url_refused now never reaches
    Lighthouse, and a run whose final URL is refused is read not measured (its report kept). A set cancel starts
    nothing (as a11y_lane.run_one). Redirects and the page's own subresources load as in any browser: what stops the
    browser being aimed is that the endpoint takes page ids only."""
    def run(url, side, path, category, raw_dir, rep=None, form=None, cancel=None, **kw):
        nf = None if category == "accessibility" else form
        if cancel is not None and cancel.is_set():
            return _not_run(url, nf, a11y_lane.CANCELLED)
        if _url_refused(url, resolve, serve_port):
            return _not_run(url, nf, SPEED_REFUSED_REASON)
        r = runner(url, side, path, category, raw_dir, rep=rep, form=form, cancel=cancel, **kw)
        if pinned and not r.get("measured") and r.get("reason") != a11y_lane.CANCELLED:
            # under the pin a page that did not load is a fact about the address, never a speed result
            r = {**r, "reason": f"{SPEED_PIN_MISSED} ({r.get('reason') or 'no reason recorded'})"}
        if (r.get("reason") != a11y_lane.CANCELLED and r.get("final")
                and _url_refused(r["final"], resolve, serve_port)):
            r = {**r, "measured": False, "reason": SPEED_REFUSED_REASON, "score": None}
            r.pop("metrics", None)
        return r
    return run


def speed_page(target, path, form, runner, cancel, resolve):
    """THE measuring seam: one page, one form factor, speed only -- a11y_lane.run_speed with the two hosts pinned to
    the addresses checked before the run (_pin_flags), which writes the page's speed[form] atomically and returns
    the page, or None (nothing written) when the cancel cut it short."""
    flags = _pin_flags(target)
    return a11y_lane.run_speed(path, target["pages"][path], target["dir"], target["run"], target["hosts"], form=form,
                               runner=_guarded(runner, resolve, target.get("serve_port"), pinned=bool(flags)),
                               cancel=cancel, chrome_flags=flags, evidence_id=target["full"])


def a11y_page(target, path, form, runner, cancel, resolve):
    """The accessibility seam -- one page, one form, after its speed: a11y_lane.run_lane for that page alone, one
    side at a time, behind the same guard and pin as speed, at the run's captured viewport on desktop (A11Y-
    DESKTOP-DEFAULT) and Lighthouse's own phone screen on mobile, written to the page's `a11y` or `a11y_mobile`
    atomically with the rest of the file untouched. Returns the page, or None (nothing written) when cancelled."""
    flags = _pin_flags(target)
    guarded, got = _guarded(runner, resolve, target.get("serve_port"), pinned=bool(flags)), []

    def run(*a, **kw):
        got.append(guarded(*a, **kw))
        return got[-1]
    doc = a11y_lane.run_lane({path: target["pages"][path]}, target["dir"], target["run"], target["hosts"], workers=1,
                             runner=run, cancel=cancel, chrome_flags=flags, evidence_id=target["full"],
                             viewport=target.get("viewport") if form == "desktop" else None, a11y_form=form,
                             a11y_side=target.get("a11y_side", "mig"))
    if len(got) < 1 or a11y_lane._cut(got):   # cut short: run_lane wrote nothing for the page
        return None
    return (doc.get("pages") or {}).get(path)


def a11y_expected(target):
    """The form and size a desktop accessibility reading must have for this run (demo_page.a11y_expected's rule)."""
    return {"form": "desktop", **(target.get("viewport") or {})}


def _has_a11y(page, form, expected, side="mig"):
    page = page or {}
    e = page.get("a11y_mobile") if form == "mobile" else page.get("a11y")
    exp = {"form": "mobile"} if form == "mobile" else expected
    return a11y_reading.checked_side(e, side, exp)[0] is not None


def _chromium_label(path):
    """Which Chromium, without the home folder: Playwright's chromium-<n> folder, else the file's name."""
    if not path:
        return None
    parts = os.path.normpath(path).split(os.sep)
    return next((x for x in parts if x.startswith("chromium-")), os.path.basename(path))


class SpeedTools:
    """The worker's injectable seams: Lighthouse's runner (a11y_lane.run_one), the resolver (link_probe.resolve),
    the measuring seam (speed_page), the clock, the Chromium finder, and the rebuild on finish after a measure that
    took accessibility readings -- offline_rebuild: the served run rebuilt OFFLINE, never
    open_runs' build, which re-fetches (--fetch-clean) and may probe links (--check-links); offline_build keeps the
    page-text lane a build without --fetch-clean drops (demo_page OFFLINE-TEXT-NOT-CHECKED) by running
    fetch_clean offline over the local cache. Speed readings still reach the open page on the poll alone."""

    def __init__(self):
        self.runner = None
        self.resolve = None
        self.page = speed_page
        self.a11y = a11y_page     # Accessibility after speed on each page; None: speed only
        self.rebuild = offline_rebuild
        self.clock = time.monotonic
        self.chrome = lambda: a11y_lane.chrome_path()   # $CHROME_PATH, else the newest Playwright Chromium (Mac arm64)


def _minutes(s):
    return max(1, round(s / 60))


def _pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if proc_compat.windows():           # os.kill(pid, 0) on Windows is TerminateProcess, not a probe
        return proc_compat.pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class SpeedRun:
    """One speed run: its own thread, one page at a time, desktop then (asked) mobile on each page, its record
    written after each page. Never holds served.busy (busy for 50 minutes would block every other action).
    `plan` is [(page path, (form, ...))] in path order."""

    def __init__(self, served, target, plan, tools, port, chromium=None, skip=()):
        self.served, self.target, self.plan, self.tools, self.port = served, target, plan, tools, port
        self.skip = set(skip)     # (page, form, "speed"|"a11y") a "missing" measure leaves as stored; a11y_only: speed
        self.a11y_only = False    # No speed step (every (page, form, "speed") is in skip)
        self.took_a11y = False    # An accessibility reading was stored, so the page is rebuilt when the run ends
        self.chromium = chromium
        self.cancel, self.measured = threading.Event(), threading.Event()
        self.state, self.done, self.page, self.secs = "running", 0, None, []
        self.finished, self.touched = [], []          # pages whose every asked form finished; pages with any stored
        self.started_at = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        self.thread = threading.Thread(target=self._go, name="speed-run", daemon=True)

    @property
    def total(self):
        return len(self.plan)

    @property
    def forms(self):
        return sorted({f for _, fs in self.plan for f in fs}, key=speed_reading.FORMS.index)

    def eta(self):
        left = self.plan[self.done:]
        if self.secs:
            return round(len(left) * sum(self.secs) / len(self.secs))
        return round(sum(SPEED_RUN_SECONDS[f] * self._runs(p, f) for p, fs in left for f in fs))

    def _runs(self, path, form):
        """Lighthouse runs a side this run makes for one page and form: speed's REPEATS, then accessibility's one."""
        return ((0 if (path, form, "speed") in self.skip else a11y_lane.REPEATS * 2)
                + (0 if self.tools.a11y is None or (path, form, "a11y") in self.skip else A11Y_RUNS))

    def refusal(self):
        return SPEED_REFUSED.format(done=self.done, total=self.total)

    def record(self):
        return {"state": self.state, "started_at": self.started_at, "done": self.done, "total": self.total,
                "forms": self.forms, "page": self.page, "pages": [p for p, _ in self.plan],
                "finished": list(self.finished), "touched": list(self.touched), "chromium": self.chromium,
                "a11y_only": self.a11y_only, "a11y_side": self.target.get("a11y_side", "mig"), "boot": BOOT, "pid": os.getpid()}

    def save(self):
        try:
            _write_json(os.path.join(self.target["dir"], SPEED_FILE), self.record())
        except OSError:
            pass

    def _go(self):
        t = self.tools
        runner = t.runner or a11y_lane.run_one
        resolve = t.resolve or link_probe.resolve
        try:
            for path, forms in self.plan:
                if self.cancel.is_set():
                    break
                self.page = path
                self.save()
                t0, cut = t.clock(), False
                for form in forms:
                    steps = [] if (path, form, "speed") in self.skip else [t.page]
                    if t.a11y is not None and (path, form, "a11y") not in self.skip:
                        steps.append(t.a11y)
                    for step in steps:
                        if step(self.target, path, form, runner, self.cancel, resolve) is None:
                            cut = True
                            break
                        if step is t.a11y:
                            self.took_a11y = True
                        if path not in self.touched:
                            self.touched.append(path)
                    if cut:
                        break
                if cut:
                    break
                self.secs.append(t.clock() - t0)
                self.done += 1
                self.finished.append(path)
                self.save()
            # A cancel that lands after the last page finished leaves a complete run, read as done
            self.state = "cancelled" if self.cancel.is_set() and self.done < self.total else "done"
        except Exception:
            self.state = "failed"
        finally:
            if self.state == "running":
                self.state = "failed"
            self.page = None
            self.save()
            self.measured.set()
        if self.took_a11y and t.rebuild is not None:
            try:
                t.rebuild(self.served, self.port)
            except Exception:
                pass


# every route that builds, replaces or re-execs the served run, or seals it, refuses while a speed run goes; Check
# links again does not (I2: its build writes no a11y-perf.json), nor does Refresh from Applitools
SPEED_REFUSES = ("/api/open", "/api/fetch", "/api/restart", "/api/finalized")


def speed_running(served):
    """The speed run going now in this process, else None."""
    w = served.speed
    return w if w is not None and w.state == "running" else None


def _record_elsewhere(rec):
    """A record a LIVE other review server is writing -- running, another boot, and its process alive and not
    this one (a restart re-execs this pid with a new boot, and that run stopped)."""
    return (rec.get("state") == "running" and rec.get("boot") != BOOT and rec.get("pid") != os.getpid()
            and _pid_alive(rec.get("pid")))


def speed_elsewhere(target):
    """The record of a speed run another live review server is running on this run, else None."""
    rec = _load_json(os.path.join(target["dir"], SPEED_FILE))
    return rec if _record_elsewhere(rec) else None


def _missing(store, pages, form, expected=None, a11y=True):
    """The pages lacking this form's speed reading -- or, with `a11y` (D1: Measure also runs accessibility), its
    accessibility reading (_has_a11y)."""
    return [p for p in sorted(pages) if speed_reading.form_entry((store.get(p) or {}).get("speed"), form) is None
            or (a11y and not _has_a11y(store.get(p), form, expected))]


def _skip(store, pages, forms, expected):
    """For a "missing" measure: the (page, form, kind) already stored, which it leaves as they are."""
    out = set()
    for p in pages:
        for f in forms:
            if speed_reading.form_entry((store.get(p) or {}).get("speed"), f) is not None:
                out.add((p, f, "speed"))
            if _has_a11y(store.get(p), f, expected):
                out.add((p, f, "a11y"))
    return out


def _http_error_pages(target):
    """The run's pages either site answered with an HTTP error, as the build reads them (demo_page.http_error)."""
    try:
        import demo_page
    except ImportError:
        return set()
    http = target.get("http") or {}
    return {p for p in target["pages"] if any(demo_page.ar.http_code(c) >= 400 for c in (http.get(p) or {}).get(target.get("a11y_side", "mig")) or [])}


def _speed_plan(asked, target, forms, a11y_only=False):
    """[(page path, forms)] a measure asks for, in path order; None for a body that is not page paths of this run.
    "missing" takes, per page, only the asked forms it has no reading for; with `a11y_only`, no
    accessibility reading."""
    pages = target["pages"]
    if asked == "missing":
        store = _store_pages(target)
        exp = a11y_expected(target)
        # a11y_only: a page whose asked side answered an HTTP error is left out by the route (after the
        # plan, so its refusal or sentence names it -- never "already has an accessibility reading")
        lack = {f: ({p for p in pages if not _has_a11y(store.get(p), f, exp, target.get("a11y_side", "mig"))} if a11y_only
                    else set(_missing(store, pages, f, exp))) for f in forms}
        return [(p, tuple(f for f in forms if p in lack[f])) for p in sorted(pages) if any(p in lack[f] for f in forms)]
    if asked == "all":
        return [(p, forms) for p in sorted(pages)]
    if not isinstance(asked, list) or not asked or not all(isinstance(p, str) and p in pages for p in asked):
        return None
    if len(set(asked)) != len(asked):
        return None
    return [(p, forms) for p in sorted(asked)]


def speed_about(target):
    """R-ABOUT-POLL (PYTHON-OWNS-CLAIMS): the run's About speed lines and per-word counts over every page of the
    run, from the stored a11y-perf.json read as the build reads it -- demo_page.attach_speed's own `about` and
    `summary`, never a second copy of its logic (it moves to speed_reading when demo_page.py is next ours). None, None
    when this copy of the server holds no demo_page (the page then keeps the lines it was built with)."""
    try:
        import demo_page
    except ImportError:
        return None, None, None
    doc = demo_page._speed_doc(_store_path(target))
    data = demo_page.attach_speed(_speed_pages_as_built(target), doc, target["full"])
    return data["about"], data["summary"], data.get("ovAbout")   # The Overview's where/when cells ride with them


def wcag_setting(target):
    """WCAG setting: (the served pair's stored setting, the store's error
    sentence or None), so a poll or a re-measure reads the checks the pair's setting judges and says when the store
    was unusable; (None, None) -- the default -- in a copy without a11y_settings."""
    import demo_page
    return demo_page.stored_wcag(_env_dir(), *target["hosts"]) if a11y_settings is not None else (None, None)


def a11y_poll(target):
    """The run's accessibility as the build reads it, for the poll -- demo_page.attach_a11y over every page of the
    run from the stored a11y-perf.json (a new reading on one page moves "also fails on production" on others), at
    this run's form and size: {"run": data["a11y"], "pages": {path: {a11y, a11yRow, a11yRest}}}. The page swaps them
    in place. Issues are minted by the next build only. None when this copy holds no demo_page."""
    try:
        import demo_page
    except ImportError:
        return None
    doc = demo_page._speed_doc(_store_path(target))
    pages = _speed_pages_as_built(target)
    wcag, err = wcag_setting(target)
    run = demo_page.attach_a11y(pages, doc, target["full"], expected=a11y_expected(target), wcag=wcag)
    demo_page.stamp_wcag(run, *target["hosts"], err)   # as the build names it, so the page's swap keeps pair and note
    return {"run": run, "pages": {p["path"]: {k: p.get(k) for k in ("a11y", "a11yRow", "a11yRest", "a11yMobile")}
                                  for p in pages}}


_PERF_BUILT = {}


def _built_perf(page_dir):
    """What the served page was built with for its Performance view: the review sheet it read, and each page's id and
    URLs; read once per index.html (by its modification time). None when the page has no Performance view."""
    f = os.path.join(page_dir, "index.html")
    try:
        mtime = os.path.getmtime(f)
    except OSError:
        return None
    kept = _PERF_BUILT.get(f)
    if kept and kept[0] == mtime:
        return kept[1]
    try:
        d = _page_data(page_dir)
    except OSError:
        return None
    v = None
    if isinstance(d.get("perfSheet"), dict):
        v = {"review": d["perfSheet"].get("review"),
             "pages": {p["path"]: {"id": p.get("id"), "urls": p.get("urls")} for p in d.get("pages") or []
                       if isinstance(p, dict) and p.get("path")}}
    _PERF_BUILT[f] = (mtime, v)
    return v


def perf_poll(target, page_dir):
    """(rerun selected): the Performance view's rows recomputed in Python (perf_sheet, as the build
    computes them) from the stored a11y-perf.json and psi.json, for the poll; the page swaps them in. None when this
    copy holds no demo_page or the page was built without the view."""
    try:
        import demo_page
        import perf_sheet
    except ImportError:
        return None
    built = _built_perf(page_dir)
    if not built:
        return None
    doc = demo_page._speed_doc(_store_path(target))
    pages = _speed_pages_as_built(target)
    wcag = wcag_setting(target)[0]   # the Performance view carries no data.a11y: no store note to ride
    demo_page.attach_a11y(pages, doc, target["full"], expected=a11y_expected(target), wcag=wcag)
    for p in pages:
        b = built["pages"].get(p["path"]) or {}
        p["id"], p["urls"] = b.get("id"), b.get("urls") or {}
    psi = demo_page._speed_doc(os.path.join(target["dir"], "psi.json"))
    return perf_sheet.sheet(pages, demo_page.wcag_doc(doc, wcag), psi, target["full"], review=built["review"],
                            expected=a11y_expected(target), hosts=target["hosts"])


def _poll_readings(target, path, speed):
    """A measured page's readings on the poll: "Speed: not compared (HTTP error)" in both forms for a page either
    site answered with an HTTP error, as the build reads it (demo_page.http_error / _http_error_reading); else
    speed_reading's own."""
    try:
        import demo_page
    except ImportError:
        demo_page = None
    if demo_page is not None and demo_page.http_error({"http": (target.get("http") or {}).get(path)}):
        return {f: demo_page._http_error_reading(f) for f in speed_reading.FORMS}
    return speed_reading.page_readings(speed)


def speed_status(served):
    """GET /api/speed: the run's state (idle | running | stopped), progress, ETA and the readings of the pages
    measured since it started, from speed_reading (no host name), plus how many pages lack each form's reading, and
    the run's About speed lines and per-word counts as the build computes them (speed_about)."""
    idle = {"state": "idle", "done": 0, "total": 0, "page": None, "eta_s": None, "started_at": None,
            "readings": {}, "missing": None, "missing_mobile": None, "sentence": None, "ended": None,
            "chromium": None, "elsewhere": False, "about": None, "summary": None, "ovAbout": None,
            "rebuild": dict(served.rebuild) if served.rebuild else None}
    if a11y_lane is None:
        return idle
    code, target = speed_target(served)
    if code is not None:
        return idle
    w = served.speed
    live = speed_running(served)
    rec = w.record() if w is not None and w.target["dir"] == target["dir"] else \
        _load_json(os.path.join(target["dir"], SPEED_FILE))
    elsewhere = live is None and _record_elsewhere(rec)
    store = _store_pages(target)
    state = "running" if live or elsewhere else "stopped" if rec.get("state") == "running" else "idle"
    done, total = rec.get("done") or 0, rec.get("total") or 0
    shown = rec.get("touched") or rec.get("finished") or []
    out = {**idle, "state": state, "done": done, "total": total,
           "page": rec.get("page") if state == "running" else None, "elsewhere": bool(elsewhere),
           "started_at": rec.get("started_at"), "ended": None if state != "idle" else rec.get("state"),
           "chromium": rec.get("chromium"),
           "readings": {p: _poll_readings(target, p, (store.get(p) or {}).get("speed"))
                        for p in shown if p in target["pages"]},
           "missing": len(_missing(store, target["pages"], "desktop", a11y_expected(target))),
           "missing_mobile": len(_missing(store, target["pages"], "mobile", a11y_expected(target)))}
    out["about"], out["summary"], out["ovAbout"] = speed_about(target)
    out["a11y"] = a11y_poll(target) if out["readings"] else None
    out["perf"] = perf_poll(target, served.now()[0]) if out["readings"] else None
    if live:
        out["eta_s"] = live.eta()
        out["sentence"] = (f"{('Checking base URL accessibility' if live.target.get('a11y_side') == 'prod' else 'Checking checkpoint accessibility') if live.a11y_only else 'Measuring speed and checkpoint accessibility'}: page {min(done + 1, total)} of {total} "
                           f"({live.page or ''}) — about {_minutes(out['eta_s'])} min left")
    elif elsewhere:
        out["sentence"] = (f"Measuring speed and accessibility in another review server on this computer: page "
                           f"{min(done + 1, total)} of {total} ({rec.get('page') or ''})")
    elif state == "stopped":
        out["sentence"] = f"Speed and accessibility check stopped at {done} of {total} (the server stopped)."
    return out


# the served page rebuilt offline after an accessibility measure -----------------------
# "for results previously opened without accessibility need a way to run accessibility checks". The
# accessibility readings reach the page's facts block on the poll (a11y_poll), but its issues and their boxes are made
# by a build only; so when a measure that took accessibility readings finishes, the worker rebuilds the served run from
# the same run file OFFLINE -- demo_page's build, then fetch_clean over the local screenshot cache (offline=True: no
# key, no Applitools call; the page-text lane still runs), links read as stored (never probed) -- into a temp dir
# swapped in only on success (open_runs._swap_in: notes-kept.json and every file the build does not write move across
# untouched), under the busy lock, as an Open is. The build runs from HEAD's src/ (head_build, SERVE-FROM-HEAD) with no
# APPLITOOLS_* variable in its environment. The poll's "rebuild" says how it ended, for the page to reload and toast.

OFFLINE_BUILD = "--offline-build"     # demo_serve.py's own command word for the child: offline_build_main
REBUILD_WAIT = 300.0                  # seconds the finished worker waits for an Open, fetch or links check to end
REBUILD_TIMEOUT = 600.0
REBUILDING = "Adding the accessibility issues to this page..."
REBUILD_FAILED = ("The page could not be rebuilt with the accessibility readings; they are kept, and the next "
                  "open of this run shows its accessibility issues.")
REBUILD_BUSY = "The server stayed busy with another run's build."
REBUILD_MOVED = ("Another run was opened before this page could be rebuilt; the accessibility readings are kept for "
                 "the next open of the run they were taken on.")
REBUILD_ABSENT = "This copy of the review cannot rebuild its page; the accessibility readings are kept."
_REBUILDS = iter(range(1, 1 << 62))


def added_words(n):
    """The toast: how many accessibility issues the rebuild added (after minus before)."""
    if n > 0:
        return f"{n} accessibility issue{'s' if n != 1 else ''} added."
    if n < 0:
        return f"{-n} accessibility issue{'s' if n != -1 else ''} no longer found."
    return "No accessibility issues added."


def _a11y_issue_count(page_dir):
    """The built page's accessibility issues on at least one page (demo_page's source "accessibility")."""
    try:
        data = _page_data(page_dir)
    except OSError:
        return 0
    return sum(1 for x in data.get("issues") or []
               if isinstance(x, dict) and x.get("source") == "accessibility" and x.get("pages"))


def offline_rebuild(served, port):
    """SpeedTools.rebuild: the served run rebuilt offline (see above). True when the rebuilt page is served. Its outcome
    is served.rebuild = {id, state: running | done | failed | skipped, added, issues, sentence}: `added` is the page's
    accessibility issues after minus before, `issues` after; both None unless done."""
    rid = f"{BOOT}-{next(_REBUILDS)}"

    def say(state, sentence, added=None, issues=None):
        served.rebuild = {"id": rid, "state": state, "added": added, "issues": issues, "sentence": sentence}

    om = _open_mod()
    if om is None:
        say("skipped", REBUILD_ABSENT)
        return False
    w = served.speed
    want = (w.target.get("bundle") if w is not None else None)
    say("running", REBUILDING)
    if not served.busy.acquire(timeout=REBUILD_WAIT):
        say("failed", f"{REBUILD_FAILED} {REBUILD_BUSY}")
        return False
    job = om.Job()
    served.job = job
    try:
        page_dir, _, _, name = served.now()
        if name is None or (want is not None and name != want):
            say("skipped", REBUILD_MOVED)
            return False
        try:
            held = om.build_lock(page_dir)         # OOS-4: every swap runs under the page's build lock
        except integrity.Locked as exc:
            say("failed", f"{REBUILD_FAILED} " + om._locked_sentence(exc.holder, om.BUILD_LOCKED, om.BUILD_LOCKED_NO_TIME))
            return False
        with held:
            return _offline_rebuild_locked(served, om, job, page_dir, name, say)
    except Exception as exc:                 # the worker's thread ends either way; the poll says why
        say("failed", f"{REBUILD_FAILED} {safe_error(exc)}")
        return False
    finally:
        served.job = None
        served.busy.release()
        job.done.set()


def _offline_build_argv(bundle, hosts, target, out, page_dir, old):
    """The offline rebuild's child command for run file `bundle` into `out`, refreshing `page_dir`; the page's data
    `old` gives the Layout drift threshold it was built at, passed on as the kept one: the rebuild keeps it unless
    Settings holds one for the pair."""
    import review_launch
    n = review_launch.stored_layout_threshold(old)
    return ([sys.executable, os.path.join("src", "demo_serve.py"), OFFLINE_BUILD, bundle,
             "--production", hosts[0], "--migrated", hosts[1], "-o", out,
             "--speed-file", _store_path(target), "--psi-file", os.path.join(target["dir"], "psi.json"),
             "--source-page", page_dir]
            + (["--layout-threshold-kept", str(n)] if n is not None else []))


def _offline_rebuild_locked(served, om, job, page_dir, name, say):
    tmp = review = None
    try:
        code, target = speed_target(served)
        if code is not None:
            say("failed", f"{REBUILD_FAILED} {target}")
            return False
        try:
            old = _page_data(page_dir)
        except OSError:
            old = {}
        before = _a11y_issue_count(page_dir)
        hosts = _served_hosts(om, page_dir) or target["hosts"]
        tmp = om._building_dir(page_dir)
        shutil.rmtree(tmp, ignore_errors=True)
        argv = _offline_build_argv(os.path.join(served.out_dir, name), hosts, target, tmp, page_dir, old)
        sheet = (old.get("perfSheet") or {}).get("review") if isinstance(old.get("perfSheet"), dict) else None
        if sheet is not None:
            # the review sheet the page was built with (an untracked file, read at its build): carried whole
            review = f"{tmp}.review.json"
            _write_json(review, sheet)
            argv += ["--review", review]
        env = {k: v for k, v in os.environ.items() if not k.startswith("APPLITOOLS_")}
        env["PYTHONUNBUFFERED"] = "1"
        import head_build
        cmd, env = head_build.pinned(argv, ROOT, env)
        p = job.start(cmd, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                      stderr=subprocess.STDOUT, text=True)
        if p is None:
            say("failed", f"{REBUILD_FAILED} It was cancelled.")
            return False
        try:
            out, _ = p.communicate(timeout=REBUILD_TIMEOUT)
        except subprocess.TimeoutExpired:
            om._kill_group(p)
            out = "the build ran out of time"
        if job.cancelled:
            say("failed", f"{REBUILD_FAILED} It was cancelled.")
            return False
        if p.returncode != 0 or not om._targets_readable(tmp):
            say("failed", f"{REBUILD_FAILED} The builder said: {api.redact(om._tail(out or ''))}".rstrip())
            return False
        try:
            om._swap_in(tmp, page_dir)
            served.swap(page_dir, name)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            say("failed", f"{REBUILD_FAILED} {safe_error(exc)}")
            return False
        after = _a11y_issue_count(page_dir)
        was = (old.get("layout") or {}).get("threshold") if isinstance(old.get("layout"), dict) else None
        was = was if isinstance(was, int) and not isinstance(was, bool) else None
        say("done", rebuilt_words(added_words(after - before), was, page_threshold(page_dir)),
            added=after - before, issues=after)
        return True
    except Exception as exc:                 # the worker's thread ends either way; the poll says why
        say("failed", f"{REBUILD_FAILED} {safe_error(exc)}")
        return False
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
        if review:
            try:
                os.remove(review)
            except OSError:
                pass


def offline_build_main(argv):
    """The child offline_rebuild starts: demo_page's build of one run file with fetch_clean OFFLINE (only the local
    screenshot and DOM cache; no key read, no Applitools call) and links read as stored, written to -o. --review
    carries the review sheet the replaced page was built with (perfSheet.review), read as demo_page's own build would
    have read the sheet itself."""
    import demo_page as dp
    ap = argparse.ArgumentParser(prog=f"demo_serve.py {OFFLINE_BUILD}")
    ap.add_argument("bundle")
    ap.add_argument("--production", required=True)
    ap.add_argument("--migrated", required=True)
    ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--speed-file")
    ap.add_argument("--psi-file")
    ap.add_argument("--review")
    ap.add_argument("--source-page", help="refresh measurements in the existing review without regrouping findings")
    ap.add_argument("--layout-threshold", type=dp.layout_threshold_arg, default=None, metavar="N")
    ap.add_argument("--layout-threshold-kept", type=dp.layout_threshold_arg, default=None, metavar="N")
    a = ap.parse_args(argv)
    sheet = None
    if a.review:
        with open(a.review, encoding="utf-8") as fh:
            review = json.load(fh)
        dp.rsheet.read = lambda *_a, **_k: review          # this child's own copy of the module: the build reads it
        sheet = a.review
    with open(a.bundle, encoding="utf-8") as fh:
        bundle = json.load(fh)
    if a.source_page:
        import measurement_refresh
        existing = _page_data(a.source_page)
        # The readings and their digest from ONE read, as the build takes them
        readings, readings_sha = dp.speed_doc_and_sha(a.speed_file or dp.speed_path(existing.get("run", {}).get("id")))
        # The refresh reads the pair's STORED WCAG setting from this server's env dir (beside .env)
        data = measurement_refresh.refresh(existing, readings, bundle, psi_file=a.psi_file, env_dir=_env_dir(),
                                           readings_sha=readings_sha)
        measurement_refresh.write(data, a.source_page, a.out)
        return 0
    wc = dp.stored_wcag(_env_dir(), a.production, a.migrated) if a11y_settings is not None else (None, None)
    lt = (dp.layout_threshold_for(a.layout_threshold, a.layout_threshold_kept, _env_dir(), a.production, a.migrated)
          if a11y_settings is not None else
          (next(n for n in (a.layout_threshold, a.layout_threshold_kept, dp.LAYOUT_THRESHOLD) if n is not None), None))
    data = dp.build(bundle, a.production, a.migrated, speed_file=a.speed_file, psi_file=a.psi_file, sheet_csv=sheet,
                    wcag=wc[0], layout_threshold=lt[0])
    dp.stamp_wcag(data.get("a11y"), a.production, a.migrated, wc[1])
    dp.stamp_layout(data, lt[1])
    dp.fetch_clean(data, os.path.join(dp.ROOT, "images", "demo-clean"), offline=True,
                   link_checks=dp.link_checks_for(data, "never"))
    dp.write(data, a.out)
    return 0


# --- HTTP --------------------------------------------------------------------------------

review_core.bind(sys.modules[__name__])        # the core's GET routes call this module's helpers


def handler(page_dir, targets, served=None, team=None):
    """The stdlib handler class for one served run. `team` (a team_gate.Team, AER_TEAM) gates every core built here
    and the asgi server's (it reads H.core.team); None is Plan 1's server."""
    served = served or Served(page_dir, targets, _bundle_of(page_dir))

    class H(http.server.SimpleHTTPRequestHandler):
        core = review_core.Core(served, team=team)   # the run this handler serves; each request answers from a core whose stop
                                          # shuts down the server that took it, as review_asgi's server does

        def __init__(self, *a, **kw):
            # the core answers every file (review_core.static), so http.server never reads this directory; it is named
            # only because, named none, SimpleHTTPRequestHandler calls os.getcwd on every request, which raises once
            # the working directory this server started in has been deleted
            super().__init__(*a, directory=served.now()[0], **kw)

        def log_message(self, fmt, *args):
            sys.stderr.write(api.redact(fmt % args) + "\n")

        def send_header(self, keyword, value):
            if keyword.lower() == "cache-control":
                self._no_cache_sent = True
            super().send_header(keyword, value)

        def end_headers(self):
            # File › Open serves another directory under the SAME URLs (/, pages.csv, img/<step id>-<arm>: image names
            # are shared by every page dir of one run), so nothing this server sends may be reused unasked
            # (FILE-OPEN-NOW: Chrome's heuristic cache showed the old run's page after an Open). The core's
            # answers carry the header already; the POST answers written here get it now.
            if not getattr(self, "_no_cache_sent", False):
                self.send_header(*review_core.NO_CACHE)
            self._no_cache_sent = False
            super().end_headers()

        def _peer(self):
            return str((self.client_address or ("",))[0])

        def _same_origin(self):
            return review_core.same_origin(self.headers, self.server.server_port)

        def _answering(self):
            """The core that answers this request: Quit's and Restart's stop shuts down self.server, the server that
            took it (shutdown waits for serve_forever, so it runs on a thread of its own)."""
            server = self.server
            return review_core.Core(served, lambda: threading.Thread(target=server.shutdown, daemon=True).start(),
                                    team=team)

        def _core(self, method, body=b"", core=None):
            """Ask the core about this request and write its answer. The request path is the raw one, no query.
            The answer's `after` runs once writing it was attempted, whether or not the write raised."""
            raw = self.path.split("#", 1)[0]
            path, _, qs = raw.partition("?")
            core = core or self._answering()
            resp = core.answer(review_core.Req(method, path, urllib.parse.parse_qs(qs), self.headers, body,
                                               self.server.server_port, qs, self._peer()))
            try:
                self.send_response(resp.status)
                for k, v in resp.headers:
                    self.send_header(k, v)
                self.end_headers()
                if method != "HEAD":
                    if resp.stream is not None:
                        for chunk in resp.stream:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    else:
                        self.wfile.write(resp.body)
            except (BrokenPipeError, ConnectionResetError):
                # the reader went away: a stream's work goes on without it (the run and the page stand), and this
                # connection ends here with no traceback
                self.close_connection = True
            finally:
                close = getattr(resp.stream, "close", None)
                if close is not None:
                    close()
                if resp.after is not None:
                    resp.after()

        def _core_post(self):
            """The POST routes the core answers: its Req carries the body, read by Content-Length as the routes read
            it. A Content-Length that is not a number, or too big to read, reads as no body at all (None), so
            each route says "could not be read" as it did when its own read raised. A body route whose body the
            core said not to read gets None too: never an empty body it would act on."""
            raw = self.path.split("#", 1)[0]
            path, _, qs = raw.partition("?")
            body, core = b"", self._answering()
            if core.reads_body(review_core.Req("POST", path, {}, self.headers, b"", self.server.server_port, qs,
                                               self._peer())):
                try:
                    body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                except (ValueError, OverflowError, MemoryError):
                    body = None
            elif path in review_core.BODY_POSTS:
                body = None
            self._core("POST", body, core)

        def do_HEAD(self):
            self._core("HEAD")

        def do_GET(self):
            self._core("GET")

        def do_POST(self):
            self._core_post()
    return H


ASGI_PACKAGES = ("fastapi", "uvicorn", "starlette", "anyio", "h11")     # what review_asgi imports from outside


def default_server():
    """The server Server builds when neither `kind` nor AER_SERVER names one: FastAPI + uvicorn ("asgi") where
    review_asgi.py sits beside this file, as in this tool's src/. A review package ships no review_asgi.py and
    runs on a system Python with no FastAPI, so its server is http.server ("stdlib")."""
    return "asgi" if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "review_asgi.py")) \
        else "stdlib"


def Server(addr, handler_cls, kind=None):
    """The review server on `addr`: FastAPI + uvicorn ("asgi"), or http.server's ThreadingHTTPServer ("stdlib"), as
    `kind` names it (default: env AER_SERVER; unset or empty: default_server, uvicorn here). AER_SERVER=stdlib keeps
    http.server as the fallback for one release. Both answer from the core of `handler_cls` (a handler
    class). review_asgi is imported only here, only for "asgi": a review package's server runs on a Python with no
    FastAPI."""
    kind = (kind if kind is not None else os.environ.get("AER_SERVER")) or default_server()
    if kind == "asgi":
        try:
            import review_asgi
        except ModuleNotFoundError as e:
            if e.name == "review_asgi":
                raise SystemExit("AER_SERVER=asgi names a FastAPI server this copy does not have (no review_asgi.py "
                                 "beside demo_serve.py, as in a review package): unset AER_SERVER, or start it with "
                                 "AER_SERVER=stdlib to serve on http.server.") from None
            if (e.name or "").split(".")[0] not in ASGI_PACKAGES:
                raise
            raise SystemExit(f"The review server needs {e.name} (FastAPI + uvicorn), which this Python ({sys.executable}) "
                             f"does not have: install requirements.txt, or start it with AER_SERVER=stdlib to serve "
                             f"on http.server.") from None
        return review_asgi.AsgiServer(addr, handler_cls)
    if kind != "stdlib":
        raise ValueError(f"AER_SERVER must be 'stdlib' or 'asgi', not {kind!r}")
    return _StdlibServer(addr, handler_cls)


class _StdlibServer(http.server.ThreadingHTTPServer):
    """http.server's server, except that the traceback of an exception escaping a request goes out through
    api.redact: socketserver's own handle_error prints it raw, and it can carry a key."""

    def handle_error(self, request, client_address):
        import traceback
        sys.stderr.write("-" * 40 + "\n" + api.redact(
            f"Exception occurred during processing of request from {client_address}\n{traceback.format_exc()}")
            + "-" * 40 + "\n")


def start_sweep(page_dir, image_dirs=None):
    """Spec §1.7: at start, remove what a dead process left in out/ and images/, and put back a page dir a dead
    server left only as its .old copy. Each action is one line on the console. `image_dirs` defaults to this tool's
    images/ (a test passes a temp dir)."""
    dirs = [os.path.join(ROOT, "images")] if image_dirs is None else list(image_dirs)
    lines = integrity.sweep(os.path.dirname(os.path.abspath(page_dir)), dirs)
    try:
        import link_verify                     # Verify's staged stores a dead process left beside images/links-*
    except ImportError:
        link_verify = None
    for d in dirs if link_verify is not None else ():
        lines += link_verify.sweep_stores(d)
    for line in lines:
        print(line)
    return lines


def _team_from_env(out_dir):
    """The team layer when AER_TEAM=1, else None. Imported only then: a review package ships no team
    an AER_TEAM that is off (unset, empty, 0, false, no) never exits there."""
    word = (os.environ.get("AER_TEAM") or "").strip().lower()
    if word in ("", "0", "false", "no"):                 # team_config.FALSY, spelt here: a package has no team_config
        return None
    try:
        import team_config
        import team_core                                 # team_gate's Team, grown by the delta store
    except ImportError:
        raise SystemExit("AER_TEAM is set, but this copy of the review server has no team review (no team_config.py "
                         "beside demo_serve.py): unset AER_TEAM to serve it alone.") from None
    cfg = team_config.TeamConfig.from_env(os.environ, out_dir)
    if cfg is None:
        return None
    import team_runs                                     # every run at /r/<run>/, one Served per run
    return team_core.Team(cfg, runs=team_runs.Registry(out_dir, _served_for, env_path=ENV_PATH))


def _served_for(page_dir):
    """A run's own Served, made by the team registry the first time the run is asked for."""
    return Served(page_dir, Targets(page_dir), _bundle_of(page_dir))


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("page_dir")
    ap.add_argument("--port", type=int, default=8765)
    return ap


def main(argv=None):
    a = build_parser().parse_args(argv)
    keys = serve_env(ENV_PATH)
    register_keys()
    page_dir = os.path.abspath(a.page_dir)
    team = _team_from_env(os.path.dirname(page_dir))      # refuses to start here, before anything is bound
    bind = team.cfg.bind if team is not None else "127.0.0.1"
    start_sweep(page_dir)
    targets = Targets(page_dir)
    global SERVED, PAGE_ARG
    PAGE_ARG = a.page_dir
    SERVED = Served(page_dir, targets, _bundle_of(page_dir))
    srv = Server((bind, a.port), handler(page_dir, targets, SERVED, team=team))
    write = "can write notes" if os.environ.get("APPLITOOLS_WRITE_KEY") else \
        "READ-ONLY: no APPLITOOLS_WRITE_KEY in Settings or .env"
    print(f"http://127.0.0.1:{a.port}/  ({len(targets.items)} steps, {write}; {keys}) -- Ctrl-C to stop")
    if team is not None:
        print(f"Team review on {bind}:{a.port}; the team opens " +
              (", ".join(f"http://{h}/" for h in sorted(team.cfg.hosts)) or "it on this computer only") +
              " and enters the team passcode.")
    try:
        srv.serve_forever()          # returns after POST /api/quit (FILE-QUIT) shuts it down
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    if RESTART.is_set():
        # same interpreter, argv and port; the listening socket is closed, the pid is kept (so .review-*.json records
        # stay true), and serve_env runs again in the fresh image, reading .env now
        sys.stdout.flush()
        # the run served NOW (File > Open swaps it) replaces the page_dir word, and the environment is the one this
        # process started with, so .env is applied onto the true shell and a key deleted from .env is gone
        argv = [sys.executable] + [SERVED.now()[0] if w == PAGE_ARG else w for w in sys.argv]
        os.execve(sys.executable, argv, SHELL_ENV)


if __name__ == "__main__":
    if sys.argv[1:2] == [OFFLINE_BUILD]:
        sys.exit(offline_build_main(sys.argv[2:]))
    main()
