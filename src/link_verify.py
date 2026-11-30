"""Verify links (spec the design notes): the engine behind POST
/api/links/verify, free of any web framework.

The server builds the target set itself from the served page's DATA.issues (`targets`); a request never names an
address. The new answers are read in Python's words (`answers`), merged into a TEMPORARY copy of the run's
link-checks.json (`stage`) that an offline, no-probe rebuild reads, and kept (`promote_store`) only once that page is
served, so the store never runs ahead of a page someone saw. `result_line` names every issue whose state changed."""

import json
import os
import re
import shutil

import api
import link_lane
import link_probe
import link_seen

try:
    import integrity
except ImportError:                     # a package's server ships without it: no sweep of staged stores there
    integrity = None

UNKNOWN = "This page does not show that link issue, so it was not verified."
NOT_VERIFIABLE = ("Only a link the live check found can be verified; this issue needs a new Applitools run "
                  "(File › Run Test…).")
CLEAN_MISSING = ("Verify answered, but this page cannot be rebuilt here without changing other pages' text checks; "
                 "use File › Check links again.")
# final review #6: the guard names what the run-wide remedy would do, never sending the reader to it bare -- Check links
# again rebuilds whole and would drop the same issues with no state and no word
DROPPED = ("Verify answered, but the rebuilt page would drop {n} link issue{s} this page shows ({refs}) with no Resolved "
           "or Superseded state, so nothing was applied. File › Check links again rebuilds the whole run and would drop them "
           "the same way, without saying so.")
RULES_CHANGED = ("Your link rules changed after this page was built and are not applied to it yet: use Apply to this "
                 f"run ({api.SETTINGS_AT} › Link rules), then Verify.")
RULES_APPLIED = "It also applied the link rules saved since this page was built."


def rules_applied_line(before, after):
    """Final review #6 (b): Check links again's word when it applied link rules saved since the page was built, with
    what that changed in the link issues: those the page showed that the rebuilt page no longer lists (by id; a rule
    change gives them no Resolved or Superseded state) and the count of new ones."""
    b, a = _links(before), _links(after)
    gone, new = [r for r in b if r not in a], [r for r in a if r not in b]
    out = RULES_APPLIED
    if gone:
        out += (f" {len(gone)} link issue{'' if len(gone) == 1 else 's'} this page showed "
                f"{'is' if len(gone) == 1 else 'are'} no longer listed ({', '.join(gone)}).")
    if new:
        out += f" {len(new)} new link issue{'' if len(new) == 1 else 's'} {'is' if len(new) == 1 else 'are'} listed."
    return out
APPLIED = "Verified {n} link{s}; the page is updated."
NOT_PUT_BACK = ("The rebuilt page could not be served, and the stored link check could not be put back ({why}); it now "
                "reads ahead of this page, so use File › Check links again before you finalize.")
MAX_IDS = 5000
BEFORE = "link-checks.before.json"      # the stored check as it was, kept in the staged dir until the page is served


class Refused(ValueError):
    """A request Verify answers with `code` and its sentence, before anything is probed."""

    def __init__(self, code, sentence):
        super().__init__(sentence)
        self.code = code


_RULE_KEYS = ("id", "pattern", "replacement", "form", "match")


def _rules_key(defaults, rules):
    d = {**link_lane.DEFAULTS, **(defaults if isinstance(defaults, dict) else {})}
    return ({k: bool(v) for k, v in d.items()},
            [tuple(r.get(k) for k in _RULE_KEYS) + (r.get("on") is not False,) for r in rules or []
             if isinstance(r, dict)])


def rules_changed(data, saved):
    """Final review #6 (a): whether the link rules saved now (`saved`, link_rules.entry: {"defaults", "rules"}) differ
    from those the page was built with (DATA.linkRules; absent, every default on and no rule). Only what a rule IS
    counts, never what it matched. False when no saved rules can be read (`saved` None): nothing to compare."""
    if not isinstance(saved, dict):
        return False
    lr = data.get("linkRules") or {}
    return _rules_key(lr.get("defaults"), lr.get("rules")) != _rules_key(saved.get("defaults"), saved.get("rules"))


def ids_of(body):
    """The issue refs a request body names ({"ids": [str, ...]}, at least one), in order, once each; else ValueError."""
    ids = body.get("ids") if isinstance(body, dict) else None
    if not isinstance(ids, list) or not ids or len(ids) > MAX_IDS or not all(isinstance(i, str) and i for i in ids):
        raise ValueError("no ids")
    return list(dict.fromkeys(ids))


def targets(data, ids):
    """(the asked issues, their unique http(s) prod/mig targets) from the page's DATA.issues. Any id the page does not
    show is Refused before an issue is looked at further; an issue the live check did not find (no `verify`: a
    capture-read link issue, a visual or text issue) is Refused."""
    by_ref = {x["ref"]: x for x in data.get("issues") or [] if isinstance(x, dict) and x.get("ref")}
    if any(i not in by_ref for i in ids):
        raise Refused(403, UNKNOWN)
    issues = [by_ref[i] for i in ids]
    if not all(x.get("verify") is True for x in issues):
        raise Refused(400, NOT_VERIFIABLE)
    urls = link_probe._http_targets([u for x in issues for u in (x.get("prod"), x.get("mig")) if isinstance(u, str)])
    if not urls:
        raise Refused(400, NOT_VERIFIABLE)
    return issues, urls


def _entry(results, url):
    if not url:
        return None
    return results.get(link_probe._canonical(url) or url) or results.get(url)


def answers(data, issues, results, defaults):
    """{ref: {"prod", "mig"}}: each side's new answer {words, checked_at} in link_lane.reading's words (None for a side
    with no address)."""
    prod_host = (data.get("run") or {}).get("prod") or ""
    out = {}
    for x in issues:
        sides = {}
        for side in ("prod", "mig"):
            url = x.get(side)
            if not url:
                sides[side] = None
                continue
            e = _entry(results, url)
            sides[side] = {"words": link_lane.reading(e, url, prod_host, defaults)["words"],
                           "checked_at": (e or {}).get("checked_at")}
        out[x["ref"]] = sides
    return out


def stage_dir(store_dir):
    """The staged store's dir: beside the store, `.links-<run>.verify-<pid>`, which sweep_stores removes once its
    process is dead."""
    return os.path.join(os.path.dirname(os.path.abspath(store_dir)), f".{os.path.basename(store_dir)}.verify-{os.getpid()}")


def stage(store_dir, results, page_dir=None):
    """A dir beside the store holding link-checks.json (the stored check with `results` merged in as a Verify:
    checked_from kept, each written entry `later`) and the seen-issue record the rebuild derives from: the stored one
    with the served page's own record (`page_dir`'s link-issues-seen.json, what the reader was shown) over it, key by
    key, so no issue the page showed is lost when the store holds no record or an older one. An unreadable record
    raises (it is never reseeded). Its path."""
    tmp = stage_dir(store_dir)
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    try:
        doc = link_probe.merged(link_probe.load(store_dir), results, None)
        with open(os.path.join(tmp, link_probe.FILE), "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1, sort_keys=True)
        rec = link_seen.load(store_dir, None)
        mine = link_seen.load(page_dir, None) if page_dir else link_seen.empty(None)
        if rec.get("issues") or mine.get("issues"):
            out = {**rec, **{k: v for k, v in mine.items() if k != "issues"}}
            out["issues"] = _merged_issues(rec.get("issues") or {}, mine.get("issues") or {})
            out["run"] = mine.get("run") or rec.get("run")
            link_seen.save(tmp, out)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return tmp


def _latest(entry):
    """An entry's newest stamp (shown, resolved_at, brokeAgain: "YYYY-MM-DD HH:MM UTC" or ISO with a zone) as a datetime;
    one with none readable reads oldest."""
    import datetime
    best = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    for k in ("shown", "resolved_at", "brokeAgain"):
        t = str((entry or {}).get(k) or "").strip()
        if t.endswith(" UTC"):
            t = t[:-4] + "+00:00"
        try:
            d = datetime.datetime.fromisoformat(t.replace("Z", "+00:00"))
        except ValueError:
            continue
        if d.tzinfo is not None and d > best:
            best = d
    return best


def _merged_issues(stored, page):
    """Final review #12: the seen record the rebuild derives from, key by key -- the served page's entry (what the reader
    was shown) unless the store's is newer (a later build of the run promoted it), so a resolved_at or brokeAgain stamp
    is never lost to an older page."""
    out = dict(stored)
    for k, v in page.items():
        if k not in stored or _latest(stored[k]) <= _latest(v):
            out[k] = v
    return out


def promote_store(tmp, store_dir):
    """Put the staged link-checks.json over the stored one (one os.replace), keeping the stored one aside in `tmp` so
    restore_store can put it back if the page is then not served."""
    os.makedirs(store_dir, exist_ok=True)
    cur = os.path.join(store_dir, link_probe.FILE)
    if os.path.exists(cur):
        shutil.copy2(cur, os.path.join(tmp, BEFORE))
    os.replace(os.path.join(tmp, link_probe.FILE), cur)


def restore_store(tmp, store_dir):
    """Undo promote_store: the stored check as it was (none, when there was none). Raises when it cannot."""
    cur, before = os.path.join(store_dir, link_probe.FILE), os.path.join(tmp, BEFORE)
    if os.path.exists(before):
        os.replace(before, cur)
    elif os.path.exists(cur):
        os.remove(cur)


def dropped(before, after):
    """Spec §9: the refs of the link issues `before` (the served page) shows that `after` (the rebuilt page) does not
    hold at all -- neither open nor Resolved nor Superseded."""
    have = set(_links(after))
    return [r for r in _links(before) if r not in have]


_STORE_RE = re.compile(r"^\.links-.+\.verify-(?P<pid>\d+)$")


def sweep_stores(root):
    """Remove the staged stores a dead process left in `root` (images/); one line per removal."""
    lines = []
    if integrity is None or not os.path.isdir(root):
        return lines
    for n in sorted(os.listdir(root)):
        m = _STORE_RE.match(n)
        p = os.path.join(root, n)
        if m and os.path.isdir(p) and not integrity.alive(int(m["pid"])):
            shutil.rmtree(p, ignore_errors=True)
            lines.append(f"removed a dead process's staged link check {n}")
    return lines


def staging_dir(page_dir):
    """Where Verify builds the page: `.review-<key>.verify.building-<pid>`, a name integrity.sweep removes once its
    process is dead."""
    return os.path.join(os.path.dirname(page_dir), f".{os.path.basename(page_dir)}.verify.building-{os.getpid()}")


def old_dir(page_dir):
    """Where the served page dir waits while the rebuilt one is served: `.review-<key>.old-<pid>`, which
    integrity.sweep puts back after a crash between the two renames."""
    return os.path.join(os.path.dirname(page_dir), f".{os.path.basename(page_dir)}.old-{os.getpid()}")


_PATH_RE = re.compile(r"(?<![\w:/.])/(?:[^\s'\"/]+/)+([^\s'\"/]*)")


def plain_error(exc):
    """An error's words with no local path in them: an OSError reads as its errno words (and the file's name), any
    other text has each absolute path cut to its last part."""
    if isinstance(exc, OSError) and exc.strerror:
        name = os.path.basename(str(exc.filename)) if exc.filename else ""
        return exc.strerror + (f" ({name})" if name else "")
    return no_paths(str(exc))


def no_paths(text):
    return _PATH_RE.sub(lambda m: m.group(1) or "", str(text))


def clean_missing(page_dir):
    """How many clean screenshots the offline build did not have (its clean-missing.json), 0 when none or unreadable
    as a count."""
    try:
        with open(os.path.join(page_dir, "clean-missing.json")) as fh:
            n = json.load(fh).get("n")
    except (OSError, ValueError, AttributeError):
        return 0
    return n if isinstance(n, int) and not isinstance(n, bool) else 0


def swap_page(built, page_dir, serve):
    """Put the `built` page dir where `page_dir` is and call `serve` -> (code, body). The old page dir is kept aside
    until serve answers 200; on any other answer, or a raise, it is put back byte for byte and the built one dropped.
    A file the old page dir holds and the build did not write (notes-kept.json) is copied across, as open_runs does."""
    if not os.path.isdir(page_dir):
        os.rename(built, page_dir)
        old = None
    else:
        for n in os.listdir(page_dir):
            src, dst = os.path.join(page_dir, n), os.path.join(built, n)
            if not os.path.lexists(dst):
                (shutil.copytree if os.path.isdir(src) and not os.path.islink(src) else shutil.copy2)(src, dst)
        old = old_dir(page_dir)
        shutil.rmtree(old, ignore_errors=True)
        os.rename(page_dir, old)
        try:
            os.rename(built, page_dir)
        except OSError:
            os.rename(old, page_dir)
            raise

    def put_back():
        if old is None:
            return
        shutil.rmtree(page_dir, ignore_errors=True)
        os.rename(old, page_dir)
    try:
        code, body = serve()
    except BaseException:
        put_back()
        raise
    if code != 200:
        put_back()
    elif old is not None:
        shutil.rmtree(old, ignore_errors=True)
    return code, body


# --- the result line -----------------------------------------------------------------------------------

def _words(x):
    st = x.get("state")
    if st == "resolved":
        return "Resolved"
    if st == "superseded":
        return f"Superseded by {x.get('supersededBy') or x.get('supersededByKey') or 'another issue'}"
    return x.get("text") or ""


def _links(data):
    return {x["ref"]: x for x in (data or {}).get("issues") or []
            if isinstance(x, dict) and x.get("ref") and x.get("kind") == "Links"}


def result_line(before, after, asked):
    """One sentence naming every issue whose state words changed: the asked ones by bucket (resolved, still broken,
    still redirects, not settled, changed), then every other link issue that changed or appeared."""
    b, a = _links(before), _links(after)
    asked = list(dict.fromkeys(asked))
    resolved, broken, again, redirects, unsettled, changed, tails = [], [], [], [], [], [], []
    n_unsettled = 0
    for ref in asked:
        x = a.get(ref)
        if x is None:
            changed.append(f"{ref} is no longer shown")
            continue
        st = x.get("state")
        if st == "resolved":
            resolved.append(ref)
            tails.extend(f"{s.get('text')} ({s.get('ref')})" for s in x.get("stillOpen") or [])
            continue
        if st == "superseded":
            changed.append(f"{ref} now reads {_words(x)}")
            continue
        ans = x.get("answers") or {}
        reads = [r for r in (ans.get("mig"), ans.get("prod")) if isinstance(r, dict)]
        # the migrated side decides (a 429 there is not settled whatever production answered); production only
        # where the migrated side holds no issue and no unsettled answer
        r = next((r for r in reads if r.get("state") in ("issue", "not settled", "not probed")), None)
        if r is None and x.get("extOnly"):
            r = next((r for r in reads if r.get("extOnly") and r.get("final")), None)
            if r is not None:
                r = {**r, "kind": "redirect"}
        if r is None:
            changed.append(f"{ref} reads {_words(x)}")
        elif r.get("state") in ("not settled", "not probed"):
            n_unsettled += 1
            w = str(r.get("words") or "")
            w = w[len("not settled: "):] if w.startswith("not settled: ") else w
            if w not in unsettled:
                unsettled.append(w)
        elif r.get("kind") in ("broken", "server"):
            # final review #11: an issue Resolved before this Verify broke again; "still broken" was broken before
            (again if (b.get(ref) or {}).get("state") == "resolved" else broken).append(f"answered {r.get('code')}, {ref}")
        elif r.get("kind") in ("redirect", "old"):
            redirects.append(f"to {r.get('final')}, {ref}")
        else:
            changed.append(f"{ref} reads {_words(x)}")
    others = [f"{ref} now reads {_words(x)}" for ref, x in a.items()
              if ref not in asked and (ref not in b or _words(b[ref]) != _words(x))]
    others += [f"{ref} is no longer shown" for ref in b if ref not in a and ref not in asked]
    parts = []
    if resolved:
        parts.append(f"{len(resolved)} resolved ({', '.join(resolved)})")
    if broken:
        parts.append(f"{len(broken)} still broken ({'; '.join(broken)})")
    if again:
        parts.append(f"{len(again)} broke again ({'; '.join(again)})")
    if redirects:
        parts.append(f"{len(redirects)} still redirects ({'; '.join(redirects)})")
    if unsettled:
        parts.append(f"{n_unsettled} not settled ({'; '.join(unsettled)})")
    if changed:
        parts.append(f"{len(changed)} changed ({'; '.join(changed)})")
    if others:
        parts.append(f"{len(others)} other issue{'' if len(others) == 1 else 's'} changed: {'; '.join(others)}")
    # final review #10: N counts the distinct addresses asked, as the button's "Verify N links" does (issues sharing a
    # link count once); an issue with no address counts as its own
    n = len({link_seen.verify_addr(b.get(ref) or a.get(ref) or {}) or ref for ref in asked})
    line = f"Verified {n} link{'' if n == 1 else 's'}: " + ", ".join(parts)
    tails = list(dict.fromkeys(tails))
    if tails:
        line += "; still open on this link: " + ", ".join(tails)
    return line + "."
