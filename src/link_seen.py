"""The record of the live-check link issues a page has shown (spec the design notes).

link-issues-seen.json holds, per issue key, what the reader was shown: the issue's id, its words, both targets, both
answers, the pages it sits on and when it was shown. Every build writes the record into its own out dir; only a page
that is being served promotes its record over the stored one (images/links-<run id>/), so a build nobody opened can
never move what a reader has seen. No key is ever removed. A record that cannot be read stops the build: it is never
silently reseeded over."""

import copy
import datetime
import hashlib
import json
import os

import link_lane

FILE = "link-issues-seen.json"
CHECKS = "link-checks.json"     # link_probe.FILE, named here so this module imports no prober
PROBE = "link check"


def store_dir(root, run_id):
    return os.path.join(root, f"links-{run_id}")


def empty(run_id):
    return {"run": run_id, "issues": {}}


def load(dir, run_id):
    """The record in `dir`, or empty(run_id) when there is none. An unreadable one raises ValueError."""
    if not dir:
        return empty(run_id)
    path = os.path.join(dir, FILE)
    if not os.path.exists(path):
        return empty(run_id)
    return _read(path)


def _read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            rec = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ValueError(f"the link-issues record {path} cannot be read ({exc}); it is not replaced") from exc
    if not isinstance(rec, dict) or not isinstance(rec.get("issues"), dict):
        raise ValueError(f"the link-issues record {path} is not a record; it is not replaced")
    return rec


def is_probe(x):
    return x.get("source") == PROBE


def _answer(data, issue, side):
    url = issue.get(side) or ""
    entry = ((data.get("linkCheck") or {}).get("results") or {}).get(url)
    reading = (issue.get("answers") or {}).get(side) or {}
    if not (entry or reading):
        return None
    kept = {k: v for k, v in (entry or {}).items() if k in ("status", "final", "error", "checked_at")}
    return {**kept, "words": reading.get("words")}


def updated(record, data, shown_at):
    """`record` with every produced probe issue of `data` set or refreshed. A derived row (Resolved, Superseded, Open on a
    not-settled answer) never refreshes its entry, so its Seen answer stays the one the page showed; a resolved one
    only stamps resolved_at, once. No key is removed."""
    out = copy.deepcopy(record)
    issues = out.setdefault("issues", {})
    out["run"] = (data.get("run") or {}).get("id", out.get("run"))
    for x in data.get("issues") or []:
        if not is_probe(x) or not x.get("pages"):
            continue
        key = x["key"]
        if x.get("derived"):
            # A resolve is stamped once while it stays resolved; one after the key was shown broken again (since
            # the last resolve) is a new fix and restamps, so a mark made in the second broken spell never counts
            if x.get("state") == "resolved" and key in issues and (not issues[key].get("resolved_at")
                                                                   or issues[key].get("brokeAgain")):
                issues[key]["resolved_at"] = shown_at
                issues[key].pop("brokeAgain", None)
            continue
        entry = issues.get(key, {})
        if entry.get("resolved_at"):
            entry["brokeAgain"] = shown_at
        entry.update({"ref": x.get("ref"), "words": x.get("text"),
                      "targets": {"prod": x.get("prod"), "mig": x.get("mig")},
                      "answers": {"prod": _answer(data, x, "prod"), "mig": _answer(data, x, "mig")},
                      "pages": [data["pages"][p]["path"] for p in x["pages"]],
                      "extOnly": bool(x.get("extOnly")), "shown": shown_at})
        issues[key] = entry
    return out


SETTLED = ("resolved", "superseded")


def settled(x):
    """Resolved or Superseded: never open, never Not a problem; its page lists it under sources.linkcheck.resolved."""
    return (x or {}).get("state") in SETTLED


def verify_kind(x):
    """The kind a Verify control's words count by -- "resolved" for a Resolved row; else
    the reading's kind (broken, server, redirect, old) on the migrated side, then production; an extension-only redirect
    issue "redirect"; None where no reading names one (a not-settled re-check). The page reads it only to choose
    `Verify N broken links` (every address asked held by a broken or server issue) over `Verify N links`."""
    if (x or {}).get("state") in SETTLED:
        # a Superseded row's migrated reading is its successor's; it lends no kind of its own
        return x["state"]
    for side in ("mig", "prod"):
        r = ((x or {}).get("answers") or {}).get(side) or {}
        if r.get("state") == "issue" and r.get("kind"):
            return r["kind"]
    return "redirect" if (x or {}).get("extOnly") else None


def verify_addr(x):
    """The link a Verify of `x` asks, the unit a scope's N counts -- its migrated address as the check
    requests it (no fragment), else its production one; a Superseded row and its successor share it."""
    for side in ("mig", "prod"):
        u = (x or {}).get(side)
        if u:
            got = link_lane.canonical_url(u)
            return got[0] if got else u
    return None


def _side(answer):
    return {"words": answer.get("words"), "checked_at": answer.get("checked_at")} if answer else None


def rows(record, found, pages, checks, prod_host, defaults):
    """Spec §7: every recorded key the current classification (`found`, {(page index, bp): page_links}) does not produce,
    as classify-shaped entries {(pid, bp): [entry]} -- one per seen page still in the run and per breakpoint its
    migrated anchor sits on (none left: the page's first breakpoint, boxes empty; never dropped). The state is the
    key's over its pages: "superseded" (supersededByKey) when a current probe issue on a page has its migrated target;
    else "resolved" when that target now reads answered and both answers carry their times; else none (Open) -- a
    not-settled or not-probed reading never resolves. Readings come from the shots' own, else link_lane.reading of the
    stored answer."""
    checks = checks or {}
    produced = {e["key"] for r in found.values() for f in ("issues", "extIssues") for e in r.get(f) or []
                if e.get("source") == PROBE}
    at = {}
    for pid, p in enumerate(pages):
        at.setdefault(p.get("path"), pid)
    out = {}
    for key, s in ((record or {}).get("issues") or {}).items():
        t = s.get("targets") or {}
        prod, mig = t.get("prod") or "", t.get("mig") or ""
        here = list(dict.fromkeys(at[q] for q in s.get("pages") or [] if q in at))
        if key in produced or not mig or not here:
            continue
        seen_ans = s.get("answers") or {}
        placed, states, successors, label, now_reads = [], [], [], "", {}
        for pid in here:
            shots = sorted(((bp, r) for (q, bp), r in found.items() if q == pid), key=lambda kv: str(kv[0]))
            reads = {}
            for _, r in shots:
                reads.update(r.get("readings") or {})

            def now(u):
                return reads.get(u) or link_lane.reading(checks.get(u), u, prod_host, defaults)
            rm, rp = now(mig), (now(prod) if prod else None)
            now_reads.setdefault("mig", rm)
            if prod:
                now_reads.setdefault("prod", rp)
            by = [e for _, r in shots for e in r.get("issues") or [] if e.get("source") == PROBE and e.get("mig") == mig]
            successors.append(list(dict.fromkeys(e["key"] for e in by)))
            if by:
                states.append("superseded")
            elif (rm["state"] == "answered" and (seen_ans.get("mig") or {}).get("checked_at")
                  and (checks.get(mig) or {}).get("checked_at")):
                states.append("resolved")
            else:
                states.append(None)
            boxed = [(bp, link_lane.seen_boxes(r, prod, mig)) for bp, r in shots]
            boxed = [(bp, b) for bp, b in boxed if b["prod"] or b["mig"]]
            if not label:
                label = next((m.get("nl") or "" for _, r in shots for m in r.get("migrated") or []
                              if m.get("url") == mig), "")
            if not boxed:
                first = next(iter(pages[pid].get("shots") or {}), None)
                boxed = [(first, {"prod": [], "mig": []})] if first is not None else []
            placed.extend((pid, bp, b) for bp, b in boxed)
        # like Resolved, Superseded needs every page: one successor present on each page of the row; any page with
        # none (or a different one) leaves the row Open there, so the row stays Open
        common = [k for k in successors[0] if all(k in s_ for s_ in successors)] if successors else []
        by_key = common[0] if common else None
        state = ("superseded" if by_key else
                 "resolved" if states and all(x == "resolved" for x in states) else None)
        words = s.get("words") or json.loads(key)[1]
        side_now = {side: ({"words": now_reads[side]["words"], "checked_at": (checks.get(u) or {}).get("checked_at")}
                           if u else None) for side, u in (("prod", prod), ("mig", mig))}
        for pid, bp, boxes in placed:
            e = {"kind": "Links", "source": PROBE, "text": words, "key": key, "prod": prod, "mig": mig,
                 "frag": {"prod": "", "mig": ""}, "label": label, "basis": link_lane.CHECKED_LIVE, "boxes": boxes,
                 "answers": {"prod": now_reads.get("prod"), "mig": now_reads["mig"]},
                 "seen": {"words": words, "prod": _side(seen_ans.get("prod")), "mig": _side(seen_ans.get("mig"))},
                 "now": side_now, "verify": True, "derived": True,
                 **({"extOnly": True} if s.get("extOnly") else {})}
            if state:
                e["state"] = state
            if state == "superseded":
                e["supersededByKey"] = by_key
            if state == "resolved":
                e["head"] = "Resolved: the migrated link " + now_reads["mig"]["words"]
            out.setdefault((pid, bp), []).append(e)
    return out


def _when(t):
    """An answer's time for ordering; one with no time or no zone sorts last, never first."""
    try:
        d = datetime.datetime.fromisoformat(str(t).replace("Z", "+00:00"))
    except ValueError:
        d = None
    if d is None or d.tzinfo is None:
        return datetime.datetime.max.replace(tzinfo=datetime.timezone.utc)
    return d


def after_ids(data):
    """After stable_ids and triage_reach.annotate (refs and box ids final): a superseded row names the issue that took
    its place (supersededBy, its head "Superseded by <ref>"), which carries `earlier` -- the seen words and time; a
    resolved row whose box (bid, on the same page) also holds an open issue lists it under stillOpen [{ref, text}]:
    the open style wins there and the card names it."""
    issues = data.get("issues") or []
    by_key = {x["key"]: x for x in issues if x.get("key") and not x.get("derived")}
    for x in issues:
        y = by_key.get(x.get("supersededByKey"))
        if x.get("state") == "superseded" and y is not None:
            x["supersededBy"] = y["ref"]
            x["head"] = f"Superseded by {y['ref']}"
            seen = x.get("seen") or {}
            earlier = {"words": seen.get("words"), "checked_at": (seen.get("mig") or {}).get("checked_at")}
            # "Earlier: <the seen words>, checked <time>": two seen rows on one successor keep the oldest
            if "earlier" not in y or _when(earlier["checked_at"]) < _when(y["earlier"]["checked_at"]):
                y["earlier"] = earlier
    still = {}
    for p in data.get("pages") or []:
        boxes = {}
        for s in (p.get("shots") or {}).values():
            for side in ("prod", "mig"):
                for g in ((s or {}).get(side) or {}).get("linkAreas") or []:
                    if g.get("bid"):
                        boxes.setdefault(g["bid"], []).extend(g.get("issues") or [])
        for ids in boxes.values():
            for i in ids:
                if issues[i].get("state") == "resolved":
                    for j in ids:
                        if j != i and not issues[j].get("state") and not issues[j].get("extOnly"):
                            still.setdefault(i, {}).setdefault(j, None)
    for x in issues:
        if x.get("state") == "resolved":
            if x["id"] in still:
                x["stillOpen"] = [{"ref": issues[j]["ref"], "text": issues[j]["text"]} for j in still[x["id"]]]
            else:
                x.pop("stillOpen", None)


def _write(path, record):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)
    return path


def save(out_dir, record):
    return _write(os.path.join(out_dir, FILE), record)


def promote(page_dir, root):
    """Replace the stored record of the page's run with the page's own; None when the page has no record."""
    src = os.path.join(page_dir, FILE)
    if not os.path.exists(src):
        return None
    record = _read(src)
    if not record.get("run"):
        return None
    return _write(os.path.join(store_dir(root, record["run"]), FILE), record)


def digest(checks_bytes, record_bytes):
    """The SHA-256 of a link store, the link-checks.json bytes and the
    link-issues-seen.json bytes separated by one 0 byte (neither file is binary, so a byte cannot move between them
    unseen). A page embeds the digest of the store it was built from; /api/status reports the stored one now."""
    return hashlib.sha256(bytes(checks_bytes or b"") + b"\0" + bytes(record_bytes or b"")).hexdigest()


def _raw(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def store_digest(dir):
    """The digest of the store in `dir` as it stands now; None when it holds no record (no page of the run was served
    from it, so there is nothing to compare). A run never checked has no link-checks.json: it reads as empty bytes,
    exactly as a build that read no check stamps it."""
    if not dir:
        return None
    record = _raw(os.path.join(dir, FILE))
    if record is None:
        return None
    return digest(_raw(os.path.join(dir, CHECKS)) or b"", record)
