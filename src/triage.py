"""Post-run triage: deciding which differences a reviewer has already judged.

Applitools' match levels are applied BEFORE a run and are geometric -- Strict keeps
everything, Layout discards every text difference including the ones that matter. Neither
can express "that font rename is the rebrand, stop showing it to me", because that is a
judgement nobody can make until they have seen the run once. This module carries that
judgement, and carries it FORWARD to later runs of the same test.

The identity of a difference is `(category, baseline, checkpoint)` -- what changed, and
what it changed from and to. It is deliberately NOT geometric. Position identity was
tried twice in this project and failed both times: a page reflows, every rectangle moves,
and a rule keyed on position matches nothing the next day. The same font substitution at
the top of the page and at the bottom is ONE decision for a reviewer to make, not two.

A rule marks a signature Expected. It does NOT touch the Applitools baseline, which is
why the word here is `Expected` and never `Accepted` -- `Accepted` already means
"accepted into the baseline by a reviewer" elsewhere in this record, and a reader must be
able to tell those apart.
"""

import hashlib
import json
import os
import re

# The word a triaged difference carries, and its opposite. Both are defined in the
# rendered surfaces' glossary; neither is invented at the point of use.
EXPECTED = "Expected"
UNREVIEWED = "Unreviewed"


def signature(description):
    """The stable identity of one difference: what changed, from what, to what.

    Any positional key on the description is ignored, so the same substitution matches
    wherever it lands on the page and whatever the page does to reflow around it.
    """
    return (str(description.get("category") or ""),
            str(description.get("baseline") or ""),
            str(description.get("checkpoint") or ""))


def region_verdict(region, rules):
    """`Expected` only when EVERY way this region differs has been judged.

    A region that changed font AND size is not settled by a reviewer accepting the font:
    the size change is still unjudged, and colouring the region green would hide it. A
    region carrying no descriptions at all can never be reached by a category rule, so it
    stays Unreviewed rather than being swept into either verdict.
    """
    descriptions = (region or {}).get("descriptions") or []
    if not descriptions:
        return UNREVIEWED
    if all(signature(d) in rules for d in descriptions):
        return EXPECTED
    return UNREVIEWED


def load_rules(path):
    """Read a rule file; a missing or unreadable file means no rules, never an error.

    Returns `(rules, meta)` where `rules` is the set of accepted signatures and `meta`
    maps each signature to what the reviewer said about it.
    """
    try:
        with open(path) as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return set(), {}
    rules, meta = set(), {}
    for entry in raw.get("expected") or []:
        try:
            sig = (str(entry["category"]), str(entry["baseline"]), str(entry["checkpoint"]))
        except (KeyError, TypeError):
            continue
        rules.add(sig)
        meta[sig] = {"note": entry.get("note") or "", "marked_by": entry.get("marked_by") or "",
                     "marked_at": entry.get("marked_at") or "",
                     "match_reversed": bool(entry.get("match_reversed")),
                     # How this rule came to hold THIS scope. A reviewer who marked a
                     # difference chose the scope; a migration that re-filed an older mark
                     # did not, and the two must not read alike. Blank means unrecorded --
                     # never "reviewer", which would assert what the file cannot show.
                     "filed_from_run": entry.get("filed_from_run") or "",
                     "scope_source": entry.get("scope_source") or "",
                     # A widening is a SECOND act on top of the original judgement, by
                     # possibly a different person on a different day, so it records
                     # itself separately rather than overwriting who judged the
                     # difference. `widened_from` is the tier the rule was copied out of.
                     "widened_from": (tuple(entry["widened_from"])
                                      if isinstance(entry.get("widened_from"), list)
                                      and all(isinstance(x, str) for x in entry["widened_from"])
                                      else None),
                     "widened_by": entry.get("widened_by") or "",
                     "widened_at": entry.get("widened_at") or ""}
    return rules, meta


def _pages_given(entry):
    """Whether an exclusion's `pages` was actually given -- the ONE rule the reader
    (`load_exclusions`) and the writer (`_exclusion_entry`) both call, so they cannot
    silently drift apart again (Review Focus: NEW IMPORTANT 2).

    An explicit `pages_given` is authoritative when present -- that only happens for a dict
    that came out of `load_exclusions` itself (nothing on disk ever carries this key; the
    writer never persists it, by design). Everything else -- a raw dict straight off disk,
    which is what the preserve path hands `_exclusion_entry` -- falls back to the type of
    `pages`: a list means given, even `[]`; `null`, a bare string, or the key missing
    entirely all mean not given. This is `load_exclusions`'s original rule, now shared
    instead of duplicated so the two can't quietly stop agreeing.
    """
    if "pages_given" in entry:
        return bool(entry["pages_given"])
    return isinstance(entry.get("pages"), list)


def load_exclusions(path):
    """The `excluded` entries in one rule file, as plain dicts.

    A second KIND of entry in the same file, never a second store. Returned as
    dicts rather than signatures because an exclusion carries `pages`, which `signature`
    cannot express -- it discards every positional key by design.

    `pages_given` is carried separately from `pages` because an ABSENT field means every
    page in the plan and an EMPTY list means no page at all. Collapsing them here would
    hand `exclusion.py` a value it cannot refuse.
    """
    try:
        with open(path) as fh:
            payload = json.load(fh)
    except (OSError, ValueError):
        return []
    out = []
    for raw in (payload.get("excluded") or []):
        if not isinstance(raw, dict):
            continue
        given = _pages_given(raw)
        pages = raw.get("pages") if given else None
        out.append({"category": str(raw.get("category", "")),
                    "baseline": str(raw.get("baseline", "")),
                    "checkpoint": str(raw.get("checkpoint", "")),
                    "note": str(raw.get("note", "")),
                    "marked_by": str(raw.get("marked_by", "")),
                    "marked_at": str(raw.get("marked_at", "")),
                    "match_reversed": bool(raw.get("match_reversed")),
                    "filed_from_run": str(raw.get("filed_from_run", "")),
                    "scope_source": str(raw.get("scope_source", "")),
                    "pages": [str(x) for x in pages] if given else [],
                    "pages_given": given})
    return out


def load_withdrawn(path):
    """Signatures a reviewer has retracted at this scope, in either arm.

    A retraction is not the absence of a rule -- absence is also the state of a difference
    nobody has looked at. It has to be recorded, or a later migration re-asserts the
    judgement and reports it as a rescue.
    """
    try:
        with open(path) as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return set()
    out = set()
    for entry in raw.get("withdrawn") or []:
        try:
            out.add((str(entry["category"]), str(entry["baseline"]), str(entry["checkpoint"])))
        except (KeyError, TypeError):
            continue
    return out


def load_scope(path):
    """The tier this file's rules are held at, or None if the file does not say.

    A rule file has to name its own scope. The alternative -- recovering the tier by
    rebuilding candidate scopes from the bundles in `out/` and matching the filename
    digest -- makes a permanent, tracked judgement unnameable the moment its disposable
    bundle is deleted, which is the dependency moving the store out of `out/` removed.

    None is a real answer, not a failure: files written before this field existed cannot
    say, and the honest display is "not recorded", never a tier reconstructed from a slug.
    """
    try:
        with open(path) as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    scope = raw.get("scope")
    if isinstance(scope, list) and scope and all(isinstance(p, str) for p in scope):
        return tuple(scope)
    return None


_EXCLUSION_STR_FIELDS = ("category", "baseline", "checkpoint", "note", "marked_by",
                         "marked_at", "filed_from_run", "scope_source")


def _exclusion_entry(raw):
    """Turn one exclusion -- hand-built or round-tripped from `load_exclusions` -- into
    what gets written to disk.

    Starts from a COPY of `raw`, not a fresh dict of only the nine fields this task knows
    about: a later phase's field (an `exclusion_id`, say) must survive an unrelated save
    exactly like `widened_from` already survives one on the `expected` side, not vanish the
    first time something else in the same file changes. Only the fields this function
    actually owns are normalised in place.

    `pages_given` is `load_exclusions`'s READ-side flag; it must never be persisted, so it
    is dropped rather than copied through. Whether to write `pages` at all is decided by
    the shared `_pages_given` predicate -- the same one `load_exclusions` uses -- so the
    two cannot silently disagree about what "given" means the way they did before this
    fix: an entry read as absent must stay absent through an unrelated save, not become a
    written-out empty list that reads back as "no page at all".
    """
    entry = dict(raw)
    entry.pop("pages_given", None)
    for field in _EXCLUSION_STR_FIELDS:
        entry[field] = str(raw.get(field, ""))
    entry["match_reversed"] = bool(raw.get("match_reversed"))
    if _pages_given(raw):
        pages = raw.get("pages")
        entry["pages"] = [str(x) for x in pages] if isinstance(pages, list) else []
    else:
        entry.pop("pages", None)
    return entry


def save_rules(path, rules, meta=None, withdrawn=None, scope=None, excluded=None):
    """Write the rule file. Sorted, so two sessions produce the same bytes.

    `withdrawn` defaults to whatever the file already records, so an ordinary save cannot
    silently forget a retraction. `excluded` behaves the same way -- see the comment below.
    """
    meta = meta or {}
    if withdrawn is None:
        withdrawn = load_withdrawn(path)
    if scope is None:
        scope = load_scope(path)
    entries = []
    for sig in sorted(rules):
        info = meta.get(sig, {})
        entry = {"category": sig[0], "baseline": sig[1], "checkpoint": sig[2],
                 "note": info.get("note", ""),
                 "marked_by": info.get("marked_by", ""),
                 "marked_at": info.get("marked_at", ""),
                 "match_reversed": bool(info.get("match_reversed")),
                 "filed_from_run": info.get("filed_from_run", ""),
                 "scope_source": info.get("scope_source", "")}
        # Written only for a rule that was actually widened. Emitting them empty would
        # rewrite every rule file already on disk the first time anything saved one,
        # which is a migration nobody asked for and a diff nobody can read.
        if info.get("widened_from"):
            entry["widened_from"] = list(info["widened_from"])
        for field in ("widened_by", "widened_at"):
            if info.get(field):
                entry[field] = info[field]
        entries.append(entry)
    gone = [{"category": s[0], "baseline": s[1], "checkpoint": s[2]}
            for s in sorted(withdrawn)]
    # `excluded` defaults to PRESERVE, not to empty. This function rewrites the whole file
    # from its arguments, so an omitted key is a deleted key: filing one Expected mark
    # through the triage UI would otherwise wipe every exclusion filed against the same
    # plan, with no error and nothing in the file to show it happened.
    if excluded is None:
        # A file that EXISTS and cannot be parsed is not "no exclusions" -- it is a file
        # this save cannot rewrite without erasing whatever it held. `load_rules` and
        # `load_withdrawn` both read a damaged file as "nothing", which is correct for a
        # MISSING file and silent data loss for a corrupt one; `widen` already refuses
        # its target on exactly this ground (`unreadable_file` at :571, used by `widen`
        # at :692, "A discarded withdrawal is exactly the harm the withdrawal rulings exist
        # to prevent"). `excluded` gets the same guard rather than inheriting the hole.
        if unreadable_file(path):
            raise ValueError(
                "%s exists and cannot be parsed; refusing to save over it without an "
                "explicit `excluded` list, which would silently discard what it held." % path)
        try:
            with open(path) as fh:
                excluded = (json.load(fh) or {}).get("excluded") or []
        except (OSError, ValueError):
            excluded = []
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        payload = {"version": 1, "expected": entries, "withdrawn": gone}
        # Written only when there is something to write. A file with no exclusions is
        # indistinguishable from one that has never heard of them -- load_exclusions
        # treats an absent key exactly like an empty list -- so emitting "excluded": []
        # unconditionally would rewrite the two committed rule files in triage/ (neither
        # carries this key today) the first time anything saved them, for no behaviour
        # change. Same reasoning as `scope` and `widened_from` below.
        if excluded:
            # A non-dict entry is skipped, exactly as `load_exclusions:134-135` skips one on
            # the way in -- the writer has to tolerate whatever shape the reader tolerates,
            # or an unrelated save on a file holding one crashes instead of leaving it be.
            payload["excluded"] = [_exclusion_entry(e) for e in excluded if isinstance(e, dict)]
        if scope is not None:
            payload["scope"] = list(scope)
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def summarise(screens, rules):
    """Group a run's differences by what changed, widest reach first.

    The unit a reviewer judges is the SIGNATURE, not the rectangle: one decision about a
    font substitution settles every place it occurs. So groups are counted in regions and
    in screens -- reach, not importance. A change on one page can matter more than a
    change on all of them, and only someone who knows the site can say which.

    A region carrying several descriptions appears under each of them, because it is
    genuinely evidence for each; the totals count every region exactly once.

    `rules` is either the set in force everywhere, or a callable taking a screen and
    returning the set in force for THAT screen. The callable form exists because a rule
    filed against one test must not colour a sibling test's regions, and which test a
    screen belongs to is a property of the screen.
    """
    resolve = rules if callable(rules) else (lambda screen: rules)
    groups = {}
    totals = {"regions": 0, "expected": 0, "unreviewed": 0, "undescribed": 0}
    for screen in screens or []:
        name = screen.get("file") or screen.get("path") or ""
        active = resolve(screen)
        for region in (screen.get("regions") or []):
            totals["regions"] += 1
            descriptions = region.get("descriptions") or []
            if not descriptions:
                totals["undescribed"] += 1
            verdict = region_verdict(region, active)
            totals["expected" if verdict == EXPECTED else "unreviewed"] += 1

            for description in descriptions:
                sig = signature(description)
                group = groups.setdefault(sig, {"category": sig[0], "baseline": sig[1],
                                                "checkpoint": sig[2], "count": 0,
                                                "screen_names": set(),
                                                "test_names": set(),
                                                "settled": 0,
                                                "judged_everywhere": True})
                group["count"] += 1
                # How many of the regions this row counts are ACTUALLY settled. A
                # signature can be judged everywhere it occurs and still settle nothing,
                # because each region it touches carries a second, unjudged change. A
                # green badge over a bare count of 17 would claim those 17 are done.
                if verdict == EXPECTED:
                    group["settled"] += 1
                # One occurrence nobody has judged keeps the whole group Unreviewed: the
                # same rule as a region with an unjudged description, for the same reason.
                if sig not in active:
                    group["judged_everywhere"] = False
                if name:
                    group["screen_names"].add(name)
                if screen.get("test_name"):
                    group["test_names"].add(str(screen["test_name"]))

    ranked = []
    for sig, group in groups.items():
        group["screens"] = len(group.pop("screen_names"))
        group["test_names"] = sorted(group["test_names"])
        group["verdict"] = EXPECTED if group.pop("judged_everywhere") else UNREVIEWED
        ranked.append(group)
    # Widest reach first; ties broken by name so the order is stable between sessions.
    ranked.sort(key=lambda g: (-g["count"], -g["screens"], g["category"], g["baseline"]))
    return {"groups": ranked, "totals": totals}


def reverse(sig):
    """The same difference seen from the other arm: baseline and checkpoint swapped."""
    return (sig[0], sig[2], sig[1])


def expand(rules, reversed_sigs=()):
    """Widen a rule set with the reversed form of the rules that opted into it.

    Which side Applitools labels `baseline` is a property of the run, not of the sites:
    the identical font substitution is recorded Slab->Humanist712 in one run of a migration
    plan and Humanist712->Slab in the next, because the tag names the ARM. A rule
    that could not survive that flip would be worth nothing on the second run, which is
    the only run it exists for.

    It stays an opt-in. Old->new and new->old are not the same event -- a page that has
    regressed to the old font is a real finding -- so the widening is recorded per rule
    and said out loud on the page, never assumed for everything.
    """
    widened = set(rules)
    for sig in reversed_sigs:
        widened.add(reverse(sig))
    return widened


def active_rules(rules, meta):
    """The signatures actually matched, given each rule's own opt-in."""
    return expand(rules, {s for s in rules if (meta.get(s) or {}).get("match_reversed")})


# ---------------------------------------------------------------------------
# Scope: where a judgement is held.
#
# A run id is a fact about one execution, so a judgement filed against it dies with that
# run and has to be copied by hand to the next one. A plan name is a fact about the thing
# being tested and survives the re-run: `Site Migration` names two of the bundles in
# `out/`, and both name the test `URLs 01`. Filing the judgement against the plan
# is therefore what removes the copy, rather than adding a button that performs it.
#
# Three tiers, each the parent of the next: global, then the plan, then one test within
# it. A test inherits its plan's judgements and the global ones. Rules are a SET of
# accepted signatures, so inheritance is a union and no tier can contradict another --
# the narrower tier only wins the note, never the verdict.
# ---------------------------------------------------------------------------

GLOBAL = ("global",)


def plan_scope(result):
    """The plan a run belongs to, keyed by application AND name.

    Name alone would collide: two teams both hold plans in this
    account, and nothing stops two applications naming a plan the same thing.
    """
    result = result or {}
    return ("plan", str(result.get("application") or ""), str(result.get("name") or ""))


def test_scope(result, test_name):
    """One test within its plan, keyed by NAME and never by id.

    The id is minted per execution -- `URLs 01` appears twice in one run of
    Site Migration under two different uuids -- so an id could not carry a judgement
    to the next run, which is the only thing this exists to do. Keying on the name means
    a filter covers every execution of that test, which is what a reviewer means by it.
    """
    _, application, plan = plan_scope(result)
    return ("test", application, plan, str(test_name or ""))


def scopes_for(result, test_name=None):
    """Every scope in force for a difference, WIDEST FIRST.

    Order is load order, which is what makes the narrowest reviewer's note the one that
    survives without any precedence rule being written down.
    """
    scopes = [GLOBAL, plan_scope(result)]
    if test_name:
        scopes.append(test_scope(result, test_name))
    return scopes


def _slug(text):
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", str(text).lower())).strip("-")


def scope_path(store_dir, scope):
    """The file one scope's rules live in.

    The readable half is for the human who has to find and share the file; the digest is
    what actually keeps two scopes apart, so a punctuation-only difference between two
    plan names cannot collapse them into one filter.
    """
    if tuple(scope) == GLOBAL:
        stem = "global"
    else:
        readable = "-".join(_slug(part) for part in scope[1:] if _slug(part))
        digest = hashlib.sha256("\u001f".join(scope).encode("utf-8")).hexdigest()[:8]
        stem = "%s-%s-%s" % (scope[0], readable[:60].strip("-"), digest)
    return os.path.join(store_dir, "triage-%s.json" % stem)


def save_scoped(store_dir, scope, rules, meta=None, withdrawn=None):
    """File a scope's rules, creating the store on first use."""
    os.makedirs(store_dir, exist_ok=True)
    return save_rules(scope_path(store_dir, scope), rules, meta, withdrawn, tuple(scope))


def load_scoped(store_dir, scopes):
    """Union the rules in force across `scopes`, widest first.

    A tier with no file contributes nothing and is never an error -- most runs will have
    a global filter and no test-level one, and that is the ordinary case, not a fault.
    """
    rules, meta = set(), {}
    for scope in scopes:
        scope_rules, scope_meta = load_rules(scope_path(store_dir, scope))
        rules |= scope_rules
        meta.update(scope_meta)
    return rules, meta


def withdraw(store_dir, scopes, sig):
    """Remove a judgement from every scope in force, in EITHER arm direction.

    The page posts the signature as this run records it; the rule may have been filed
    from a run that recorded the same change the other way round, and matched through
    `expand`. Discarding only the literal posted signature left the row green with a
    button that returned 303 and changed nothing.
    """
    removed = 0
    for scope in scopes:
        path = scope_path(store_dir, scope)
        rules, meta = load_rules(path)
        for candidate in (sig, reverse(sig)):
            if candidate in rules:
                rules.discard(candidate)
                meta.pop(candidate, None)
                removed += 1
        if removed:
            save_scoped(store_dir, scope, rules, meta,
                        load_withdrawn(path) | {sig, reverse(sig)})
    return removed


def _scope_sort_key(scope):
    """Widest tier first, then alphabetically; an unnamed file sorts last.

    `global` is one segment, a plan three, a test four, so segment count already orders
    the tiers. A file that does not record its scope has no place in that order and goes
    to the end rather than being guessed into one.
    """
    if scope is None:
        return (9, ())
    return (len(scope), tuple(scope))


def store_files(store_dir):
    """Every rule file in the store, whatever tier it holds.

    Driven by what is ON DISK, not by the scopes the bundles in `out/` suggest. A rule
    whose run has been deleted is exactly the rule a registry most needs to show.
    """
    try:
        names = sorted(os.listdir(store_dir))
    except OSError:
        return []
    return [os.path.join(store_dir, n) for n in names
            if n.startswith("triage-") and n.endswith(".json")]


def registry(store_dir):
    """Every rule in force, at every tier, with what established it.

    One row per (scope, signature). The provenance fields travel with the row because
    "who decided this" and "did anyone decide this AT THIS SCOPE" are different questions:
    an adopted rule was filed by a reviewer against a RUN, and a migration -- not that
    reviewer -- chose the plan it now suppresses across. A registry that showed both as
    `marked_by: barrysolomon` would attribute a widening to someone who never made it.
    """
    entries = []
    for path in store_files(store_dir):
        scope = load_scope(path)
        rules, meta = load_rules(path)
        for sig in sorted(rules):
            info = meta.get(sig) or {}
            entries.append({
                "scope": scope, "path": path, "signature": sig,
                "note": info.get("note", ""),
                "marked_by": info.get("marked_by", ""),
                "marked_at": info.get("marked_at", ""),
                "match_reversed": bool(info.get("match_reversed")),
                "filed_from_run": info.get("filed_from_run", ""),
                "scope_source": info.get("scope_source", ""),
                "widened_from": info.get("widened_from"),
                "widened_by": info.get("widened_by", ""),
                "widened_at": info.get("widened_at", ""),
            })
    entries.sort(key=lambda e: (_scope_sort_key(e["scope"]), e["signature"]))
    return entries


def unreadable_file(path):
    """True only for a file that EXISTS and cannot be parsed.

    The distinction the readers cannot make: a missing rule file and a corrupt one both
    read as "no rules", which is correct for the first and destroys the second the moment
    anything writes back what it read.
    """
    if not os.path.exists(path):
        return False
    try:
        with open(path) as fh:
            json.load(fh)
    except (OSError, ValueError):
        return True
    return False


def held_by(store_dir, sig, skip_path=None):
    """Every scope whose rules would still suppress `sig`, ignoring one file.

    Run through `active_rules`, not the raw set, because a rule filed from the other arm
    with `match_reversed` on genuinely matches this signature. Comparing literal sets
    would report a difference as no longer suppressed while the next run still drew it
    green -- the failure a registry exists to end.
    """
    out = []
    for path in store_files(store_dir):
        if skip_path and os.path.abspath(path) == os.path.abspath(skip_path):
            continue
        rules, meta = load_rules(path)
        if sig in active_rules(rules, meta):
            out.append(load_scope(path))
    out.sort(key=_scope_sort_key)
    return out


# Which tiers a judgement may be widened ONTO. The product owner has said he will want global
# ("will want global scope too. there will be multiple plans, so be prepared"), and
# everything below already covers it -- the act is recorded, the scope reads Derived, the
# withdrawal is at the widened tier, and `held_by` names what still holds the signature
# afterwards. What is missing is only permission, and it is this tuple. Adding "global"
# to it, plus a control that offers it, is the whole remaining step; nothing here has to
# learn a new safety argument first.
#
# Keeping it a tuple rather than a boolean is deliberate. A rule widened to every plan on
# this machine is NOT a global rule: it reaches exactly the plans it names, and a run in a
# plan nobody has fetched still shows the difference Unreviewed. Those two states have to
# stay distinguishable in the store, and they are -- N plan files versus one `global` file.
#
# Claim review, ruled 2026-09-22, ahead of anyone building it: a GLOBAL offer may show NO single
# number. Every figure `reach` produces is measured over the bundles on this machine,
# which is a capped, named crawl -- legitimate for a plan, because the plan is named and
# the sample is stated beside it. Global's denominator is unobtainable IN PRINCIPLE: it
# reaches runs nobody has fetched, so any count quoted for it is a floor presented as a
# gain. If global is ever added to this tuple, the control that offers it must print no
# aggregate at all.
WIDENABLE_TIERS = ("plan",)


def widen(store_dir, source_scope, sig, target_scope, by="", at=None):
    """File an existing judgement at one ADDITIONAL named tier, as a recorded act.

    The gain that justifies this is plan-scoped -- the rebrand rule touches 2551 regions
    in a plan it does not reach and would settle 563 of them -- so the operation that
    earns it names that plan explicitly. Nothing is claimed over runs nobody has seen.

    The widened rule is a rule in its own right, in the target tier's own file. That is
    what makes it withdrawable AT the tier it was made, which `withdraw_at` already
    does, and visible as its own row in the registry. Recording it instead as a list of
    extra plans hung off the source rule would leave `withdraw_at(target)` with no file
    to act on, and would break the registry's one-row-per-(tier, signature) shape.

    What travels: the judgement -- the note, who made it, when, the run it was first seen
    in, and the reversed-arm opt-in, because all of that is what the reviewer decided
    about the DIFFERENCE. What does not: any suggestion that someone reviewed this
    difference in the target plan. `scope_source` reads `widened`, and `widened_by` /
    `widened_at` / `widened_from` record the second act separately from the first.

    Returns `{"widened": bool, "reason": str, "scope": ..., "held_by": [...]}`; `reason`
    is empty on success. A refusal is a state of the store, so it is named rather than
    raised -- the caller has a page to draw, not an exception to swallow.
    """
    source_scope, target_scope = tuple(source_scope), tuple(target_scope)
    result = {"widened": False, "reason": "", "scope": target_scope, "held_by": [],
              "path": ""}

    # SHAPE before tier. A scope is a fixed number of segments -- `("plan")` is not a
    # short plan, it is not a plan at all -- and the only thing that had ever checked was
    # `target_scope[0]`. A POST carrying `target=["plan"]` therefore wrote a real rule
    # file at scope `("plan")`, which every later `view_rules` raised IndexError on,
    # and `triage/` is tracked, so the file was committable. Refusing the write is the
    # fix; the page being defensive about a file already on disk is the other half.
    if not target_scope or not all(isinstance(p, str) for p in target_scope):
        result["reason"] = "bad-target-scope"
        return result
    if target_scope[0] not in WIDENABLE_TIERS:
        result["reason"] = "tier-not-widenable"
        return result
    if len(target_scope) != 3 or not all(target_scope):
        result["reason"] = "bad-target-scope"
        return result
    if target_scope == source_scope:
        result["reason"] = "same-scope"
        return result

    src_path = scope_path(store_dir, source_scope)
    src_rules, src_meta = load_rules(src_path)
    # The source may hold this difference from the other arm; that rule is the one being
    # widened, and it keeps its own key so the file it lands in reads the same way.
    held = sig if sig in src_rules else (reverse(sig) if reverse(sig) in src_rules else None)
    if held is None:
        result["reason"] = "not-held-at-source"
        return result

    tgt_path = scope_path(store_dir, target_scope)
    result["path"] = tgt_path
    # `load_rules` and `load_withdrawn` both answer "nothing" for a file they cannot
    # parse, which is the right answer for a MISSING file and a silent discard for a
    # damaged one: the save below would rewrite it from that empty reading and take its
    # `withdrawn` list with it. A discarded withdrawal is exactly the harm the withdrawal
    # rulings exist to prevent, so a target that exists and cannot be read is refused.
    if unreadable_file(tgt_path):
        result["reason"] = "target-file-unreadable"
        return result
    tgt_rules, tgt_meta = load_rules(tgt_path)
    gone = load_withdrawn(tgt_path)
    if held in gone or reverse(held) in gone:
        # Somebody withdrew this at the target. Re-filing it from a sibling tier is the
        # adoption defect one door over: a judgement a person retracted, silently back.
        result["reason"] = "withdrawn-at-target"
        return result
    if held in tgt_rules or reverse(held) in tgt_rules:
        result["reason"] = "already-held-at-target"
        result["held_by"] = held_by(store_dir, held)
        return result

    info = dict(src_meta.get(held) or {})
    info["scope_source"] = "widened"
    info["widened_from"] = source_scope
    info["widened_by"] = by or ""
    info["widened_at"] = at or ""
    tgt_rules.add(held)
    tgt_meta[held] = info
    save_scoped(store_dir, target_scope, tgt_rules, tgt_meta, gone)

    result["widened"] = True
    result["held_by"] = held_by(store_dir, held)
    return result


def withdraw_at(store_dir, scope, sig):
    """Retract one judgement at ONE tier, and say what is still suppressing it.

    Deliberately narrower than `withdraw`. There, the reviewer points at a green row in
    a run and means "stop calling this expected", so every tier in force is cleared. Here
    they point at one rule in one tier, and clearing the others would discard judgements
    the row they clicked does not name.

    The cost of the narrower rule is that a withdrawal can leave the difference green,
    because a wider tier still holds it. That is a true state of the store, so it is
    reported rather than prevented: `still_held` is what the page must show instead of a
    bare confirmation.
    """
    path = scope_path(store_dir, scope)
    rules, meta = load_rules(path)
    removed = False
    for candidate in (sig, reverse(sig)):
        if candidate in rules:
            rules.discard(candidate)
            meta.pop(candidate, None)
            removed = True
    if removed:
        save_scoped(store_dir, scope, rules, meta,
                    load_withdrawn(path) | {sig, reverse(sig)})
    return {"removed": removed, "still_held": held_by(store_dir, sig, skip_path=path)}


def reach(entries, runs):
    """How far each registry rule reaches, and what widening it would actually move.

    Three numbers, at two grains, because the difference between them is the decision.

    `covered` and `uncovered` are regions this signature TOUCHES: in runs the rule's own
    tier covers, and in runs NO tier holding this signature covers. `uncovered` excludes
    what a sibling rule already reaches -- two tiers holding the same signature are each
    literally right that they do not cover the other's plan, and a reader adding those
    rows up concludes far more is unsuppressed than is.

    `would_settle` is the subset of `uncovered` that would actually turn Expected if this
    rule reached them: regions where every description is either this signature or one
    already judged at that screen, EXCLUDING the regions that are already Expected under
    a sibling tier -- counted separately as `already_expected`, because a region that is
    Expected today is not a gain, and a plan with no region outside that set is not a gap
    at all and is dropped from `uncovered_plans`. Measured on the real store, the rebrand
    signature
    touches 2551 regions in a third plan and would settle 563 of them -- the rest carry a
    second, never-judged difference and stay Unreviewed whatever scope this rule holds.
    Offering the larger number to someone choosing whether to widen overstates the gain
    fivefold. It is `settled != judged`, one layer out from `summarise`.

    Both are also reported PER UNCOVERED PLAN, in `uncovered_plans`, because one widening
    reaches one named plan: the row's total `would_settle` is the gain from widening to
    every plan at once, which is not an act anyone can perform. With one plan uncovered
    the two coincide; with several they do not, and the per-plan number is the decision's
    grain. Each entry carries the plan's SCOPE, since a widening is addressed by scope and
    two applications may name a plan the same thing.

    `runs` is an iterable of `(result, screens)`, supplied by the caller, so the measure is
    explicitly over whatever bundles that caller could see -- never a claim about the
    plan's history. `scanned_runs` and `scanned_regions` travel with every row so no
    number is shown without the denominator it was taken against.
    """
    rows = []
    for entry in entries:
        sig = entry["signature"]
        wanted = {sig}
        if entry.get("match_reversed"):
            wanted.add(reverse(sig))
        rows.append(dict(entry, covered=0, covered_settled=0, uncovered=0,
                         would_settle=0, already_expected=0, _wanted=wanted, _plans={}))

    # What each tier matches, rebuilt from the registry itself so this stays a pure
    # function of `entries` -- the same union `active_rules` computes per file.
    by_scope = {}
    for row in rows:
        if row["scope"] is None:
            continue
        by_scope.setdefault(tuple(row["scope"]), set()).update(row["_wanted"])

    # Every tier that would suppress a given signature, whichever row filed it.
    holders = {}
    for row in rows:
        holders[row["signature"]] = {sc for sc, matched in by_scope.items()
                                     if row["signature"] in matched}

    scanned_runs, scanned_regions = 0, 0
    for result, screens in runs or []:
        scanned_runs += 1
        # Keyed on the plan SCOPE, not the plan name: a widening is addressed by scope,
        # and two applications may name a plan the same thing -- the collision
        # `plan_scope` exists to prevent, which a name-keyed tally would re-open.
        plan = plan_scope(result)
        for screen in screens or []:
            in_force = {tuple(sc) for sc in scopes_for(result, screen.get("test_name"))}
            judged = set()
            for scope in in_force & set(by_scope):
                judged |= by_scope[scope]
            # Read once per screen: the region grain counts them, and the screen grain
            # below asks a question of the whole screen, which cannot be answered while
            # walking one region at a time.
            region_sigs = [[signature(d) for d in (region.get("descriptions") or [])]
                           for region in (screen.get("regions") or [])]

            for sigs in region_sigs:
                scanned_regions += 1
                if not sigs:
                    continue
                for row in rows:
                    if row["scope"] is None or not any(s in row["_wanted"] for s in sigs):
                        continue
                    if tuple(row["scope"]) in in_force:
                        row["covered"] += 1
                        # What the tier actually SETTLES, not what it touches. The two
                        # differ by the regions carrying a second, never-judged change,
                        # and the registry printed only the larger -- 2551 where 563
                        # turn Expected -- while the console printed the smaller for the
                        # same rule on the same run. One product, two measures, and
                        # nothing saying which was which.
                        if all(s in judged for s in sigs):
                            row["covered_settled"] += 1
                    elif not (holders[row["signature"]] & in_force):
                        row["uncovered"] += 1
                        tally = row["_plans"].setdefault(plan, [0, 0, 0, 0, 0])
                        tally[0] += 1
                        if all(s in judged for s in sigs):
                            # ALREADY Expected, by a rule this row is not. A sibling tier
                            # holding the reversed arm matches through `by_scope` and so
                            # enters `judged`, but `holders[]` is keyed on this row's
                            # LITERAL signature and missed it -- so the gap was reported
                            # and the region counted as a gain on a region
                            # `region_verdict` already calls Expected. Widening moves
                            # nothing here, and a gain is what would MOVE.
                            row["already_expected"] += 1
                            tally[4] += 1
                        elif all(s in judged or s in row["_wanted"] for s in sigs):
                            row["would_settle"] += 1
                            # Per plan, because one widening reaches ONE plan. The total
                            # is a gain no single act delivers, and with several plans
                            # uncovered it is the number a reader would act on wrongly.
                            tally[1] += 1

            # The SCREEN grain. A region count is not the number a
            # reviewer experiences: measured on the real store, widening the rebrand rule
            # into `Migration URLs - 6 templates` settles 563 regions and ZERO of
            # the 12 screens, because every one of them carries a second unjudged
            # difference. Someone choosing on 563 alone expects their screen list to
            # shorten and it does not. A screen settles only when EVERY region on it is
            # Expected -- `region_verdict`'s own rule, including its rule that a region
            # carrying no description at all is never Expected.
            for row in rows:
                if row["scope"] is None or tuple(row["scope"]) in in_force:
                    continue
                if holders[row["signature"]] & in_force:
                    continue
                if not any(any(s in row["_wanted"] for s in sigs) for sigs in region_sigs):
                    continue
                unreviewed_now = any(not sigs or not all(s in judged for s in sigs)
                                     for sigs in region_sigs)
                if not unreviewed_now:
                    continue
                wide = judged | row["_wanted"]
                unreviewed_after = any(not sigs or not all(s in wide for s in sigs)
                                       for sigs in region_sigs)
                tally = row["_plans"].setdefault(plan, [0, 0, 0, 0, 0])
                tally[2] += 1
                if not unreviewed_after:
                    tally[3] += 1

    out = []
    for row in rows:
        # A plan every one of whose touched regions is ALREADY Expected is not a gap: no
        # act on this row changes anything there, and reporting it produced an offer
        # reading "1 region would turn Expected ... 0 of 0 screens" over a region that is
        # Expected today. The screen grain already declined to count it; the region grain
        # now agrees rather than the two disagreeing on one line.
        plans = [{"plan": sc[2] if len(sc) > 2 else "", "scope": sc,
                   "regions": n, "would_settle": k, "already_expected": a,
                   "screens": ns, "screens_settled": ks}
                  for sc, (n, k, ns, ks, a) in sorted(row.pop("_plans").items(),
                                                      key=lambda kv: (-kv[1][1], -kv[1][0],
                                                                      kv[0]))
                  if n > a]
        row.pop("_wanted")
        # A file that never recorded its scope cannot be placed in a tier, so it cannot be
        # said to cover or miss anything. None is the measurement, not zero.
        if row["scope"] is None:
            row["covered"] = row["uncovered"] = row["would_settle"] = None
            row["covered_settled"] = row["already_expected"] = None
        row["uncovered_plans"] = plans
        row["scanned_runs"] = scanned_runs
        row["scanned_regions"] = scanned_regions
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# Where the store lives.
#
# A bundle is derived data: `fetch_run.py` rebuilds it from the API, which is why
# `.gitignore` discards `out/*` wholesale and CLAUDE.md calls it rebuildable. A judgement
# is the opposite -- it is the one thing here no API can return, because it is what a
# human concluded. Keeping the two in one directory meant `rm -rf out/`, which this
# project's own workflow invites, destroyed every judgement ever filed and reported
# nothing. The store therefore lives outside `out/` by construction, not by convention.
# ---------------------------------------------------------------------------

STORE_ENV = "APPLITOOLS_TRIAGE_STORE"

_LEGACY_RE = re.compile(r"^run-([0-9a-f]{8})-triage\.json$")


def _repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def default_store():
    """The directory judgements are kept in, overridable for a backed-up volume.

    The override is floored rather than trusted. A blank value is an unset variable
    written a different way, a relative path means two launches from two directories
    disagree about where the judgements are, and a path inside `out/` re-opens the exact
    defect this store was moved to escape -- so that last one is refused outright rather
    than accepted with a warning nobody reads.
    """
    default = os.path.join(_repo_root(), "triage")
    override = (os.environ.get(STORE_ENV) or "").strip()
    if not override:
        return default
    resolved = os.path.abspath(os.path.expanduser(override))
    out = os.path.abspath(os.path.join(_repo_root(), "out"))
    if resolved == out or resolved.startswith(out + os.sep):
        raise ValueError(
            "%s points inside out/, which this repo deletes and rebuilds; a judgement "
            "kept there cannot be recovered. Choose a directory outside it." % STORE_ENV)
    return resolved


def adopt_legacy(store_dir, legacy_dir, resolve, dry_run=False):
    """Carry judgements out of the pre-scope per-run files into the scope they belong to.

    Before the scope model, a mark was filed against the run that happened to find it, in
    `out/run-<id>-triage.json`. Those files are no longer read by anything, so the marks
    in them are invisible but not gone. Each one is re-filed against its run's PLAN, which
    is where the same mark would be filed today, and which is the narrowest scope that
    still survives the re-run the judgement was made for.

    `resolve` maps a run id to that run's result, or to None when the bundle has been
    cleaned away -- an absent bundle is the ordinary case, never an error, because the
    bundle is the disposable half of the pair.

    An existing judgement always wins: recovery may add a signature nobody has ruled on,
    and may never overwrite what a reviewer has since said. Returns one report row per
    legacy file, so the caller can name what it found rather than migrating in silence.
    """
    report = []
    try:
        names = sorted(os.listdir(legacy_dir))
    except OSError:
        return report
    for name in names:
        match = _LEGACY_RE.match(name)
        if not match:
            continue
        run_id = match.group(1)
        legacy_rules, legacy_meta = load_rules(os.path.join(legacy_dir, name))
        result = resolve(run_id)
        if result is None:
            # The bundle is gone, so the plan cannot be resolved and the judgement
            # cannot be moved. It stays in the disposable directory: this is the one
            # outcome that ends in a judgement being lost, so it is never silent.
            report.append({"run_id": run_id, "scope": None, "adopted": 0,
                           "found": len(legacy_rules), "conflicts": 0, "retracted": 0,
                           "unrecoverable": bool(legacy_rules)})
            continue
        scope = plan_scope(result)
        path = scope_path(store_dir, scope)
        rules, meta = load_rules(path)
        gone = load_withdrawn(path)
        adopted, conflicts, retracted = 0, 0, 0
        for sig in legacy_rules:
            if sig in gone or reverse(sig) in gone:
                retracted += 1          # the reviewer has since said no. Leave it said.
                continue
            if sig in rules:
                continue
            if reverse(sig) in rules:
                # Held in the other arm. That covers this difference only if the held rule
                # opted into reversed matching; when it did not, neither rule matches and
                # dropping this one silently loses the judgement.
                if meta.get(reverse(sig), {}).get("match_reversed"):
                    continue
                conflicts += 1
                continue
            rules.add(sig)
            info = dict(legacy_meta.get(sig, {}))
            info["filed_from_run"] = run_id
            info["scope_source"] = "adopted"
            meta[sig] = info
            adopted += 1
        if adopted and not dry_run:
            save_scoped(store_dir, scope, rules, meta, gone)
        report.append({"run_id": run_id, "scope": scope, "adopted": adopted,
                       "found": len(legacy_rules), "conflicts": conflicts,
                       "retracted": retracted, "unrecoverable": False})
    return report
