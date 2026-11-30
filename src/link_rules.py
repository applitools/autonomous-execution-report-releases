"""Link mapping rules: how an old-site link is written on the new site.

A rule is an ordered pair pattern -> replacement applied to a PRODUCTION link's path. It only ever ADDS a match
(link_lane tries each enabled rule alone on the original path); this module is the pure engine: build a rule,
apply it, refuse it with a named sentence. Python owns the claim (PYTHON-OWNS-CLAIMS); no page code here.
"""
import json
import os
import re
import subprocess
import sys
import uuid

DEFAULTS = {"ext": True, "index": True, "slash": True, "asset": True}
MAX_LEN = 300
SLOW_SECONDS = 5

_GROUP_REF = re.compile(r"\\\\|\\(\d+)|\\g<(\w+)>")   # an escaped backslash pair is consumed first


class RuleError(ValueError):
    """A rule the server refuses to save. The message names the rule and carries the sentence."""


def rule(pattern, replacement, form="wildcard", match="path", on=True, id=None):  # noqa: A002 -- the store's own key
    return {"id": id or uuid.uuid4().hex[:8], "form": form, "pattern": pattern, "replacement": replacement,
            "match": match, "on": bool(on)}


def _name(r):
    return f"{r.get('pattern', '')} → {r.get('replacement', '')}: "


def wildcard_to_regex(pattern, replacement):
    """The anchored regex a wildcard compiles to, and its replacement template (what Advanced shows)."""
    regex = "^" + "(.+)".join(re.escape(p) for p in pattern.split("*")) + "$"
    # a wildcard's replacement text is literal: a backslash in it is doubled so re's template never reads it as a
    # group reference or an escape; \g<n> only where literal text starting with a digit follows the group
    parts = [p.replace("\\", "\\\\") for p in replacement.split("*")]
    template = parts[0]
    for i, p in enumerate(parts[1:], 1):
        template += ("\\g<%d>" if p[:1].isdigit() else "\\%d") % i + p
    return regex, template


def _compiled(r):
    """(compiled regex, replacement template) for either form. Raises re.error on a bad pattern."""
    if r.get("form", "wildcard") == "regex":
        return re.compile(r["pattern"]), r["replacement"]
    regex, template = wildcard_to_regex(r["pattern"], r["replacement"])
    # wildcard_to_regex escapes the literal text on both sides, so the template's backslashes are ours alone
    return re.compile(regex, re.DOTALL), template


def apply_rule(r, path, query=""):
    """The rewritten (path, query) when the enabled rule fully matches, else None. Match "path" sees the path
    alone (the query passes through); "path+query" sees path?query and the result splits at the first ?."""
    if not r.get("on", True):
        return None
    rx, template = _compiled(r)
    both = r.get("match", "path") == "path+query"
    subject = path + ("?" + query if query else "") if both else path
    m = rx.fullmatch(subject)
    if m is None:
        return None
    out = m.expand(template)
    if both:
        p, _, q = out.partition("?")
        return p, q
    return out, query


FORMS, MATCHES = ("wildcard", "regex"), ("path", "path+query")


def check_shape(r):
    """Raise RuleError unless r is a rule the engine can read: a dict with a text id, pattern and replacement, a
    known form and match when present, and `on` strictly true or false when present. A stored rule can be anything
    (the file is hand-editable), so nothing below this reads a rule that has not passed."""
    if not isinstance(r, dict):
        raise RuleError("This rule is not a rule the page can read.")
    who = _name(r)
    for k in ("id", "pattern", "replacement"):
        if not isinstance(r.get(k), str) or (k == "id" and not r[k]):
            raise RuleError(who + f"This rule's {k} is missing or is not text.")
    if r.get("form", "wildcard") not in FORMS:
        raise RuleError(who + "This rule's form is not one this page knows (wildcard or regex).")
    if r.get("match", "path") not in MATCHES:
        raise RuleError(who + "This rule's match is not one this page knows (path or path+query).")
    if "on" in r and not isinstance(r["on"], bool):
        raise RuleError(who + "This rule's on/off setting is not true or false.")


def _check_static(r):
    check_shape(r)
    pat, rep = r.get("pattern", ""), r.get("replacement", "")
    who = _name(r)
    if len(pat) > MAX_LEN or len(rep) > MAX_LEN:
        raise RuleError(who + "This rule is longer than 300 characters.")
    if r.get("form", "wildcard") == "wildcard":
        a, b = pat.count("*"), rep.count("*")
        if a != b:
            raise RuleError(who + f"Each * in the old address needs one in the new (old has {a}, new has {b}).")
    try:
        rx, _ = _compiled(r)
    except re.error as e:
        raise RuleError(who + f"This pattern is not a valid regular expression: {e}.")
    if r.get("form", "wildcard") == "regex":
        for num, name in _GROUP_REF.findall(rep):
            if not num and not name:
                continue
            if num and int(num) > rx.groups:
                raise RuleError(who + f"The new address uses \\{num}, but the pattern has {rx.groups} groups.")
            if name and not name.isdigit() and name not in rx.groupindex:
                raise RuleError(who + f"The new address uses \\g<{name}>, but the pattern has no group by that name.")
            if name and name.isdigit() and int(name) > rx.groups:
                raise RuleError(who + f"The new address uses \\{name}, but the pattern has {rx.groups} groups.")
        try:
            re.sub(rx, rep, "")      # a malformed template (bad escape) is refused here, not at build
        except re.error as e:
            raise RuleError(who + f"This pattern is not a valid regular expression: {e}.")


_CHILD = r"""
import json, sys
spec = json.loads(sys.stdin.read())
sys.path.insert(0, spec["src"])
import link_rules
for p in spec["paths"]:
    link_rules.apply_rule(spec["rule"], p[0], p[1])
"""


def validate(r, paths=(), timeout=None):
    """Raise RuleError (naming the rule) unless the rule is safe to save. `paths` are this run's production
    paths (str, or (path, query)); the rule is run over them in a child process so a catastrophic-backtracking
    pattern is refused within `timeout` seconds instead of hanging a build."""
    _check_static(r)
    timeout = SLOW_SECONDS if timeout is None else timeout
    items = [(p, "") if isinstance(p, str) else (p[0], p[1]) for p in paths]
    if not items:
        return
    spec = json.dumps({"rule": r, "paths": items, "src": os.path.dirname(os.path.abspath(__file__))})
    try:
        out = subprocess.run([sys.executable, "-I", "-c", _CHILD], input=spec, text=True, capture_output=True,
                             timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuleError(_name(r) + "This rule took too long to run over this run's links. Simplify it.")
    if out.returncode:
        raise RuleError(_name(r) + "This rule could not be run over this run's links.")


def probe_paths(r):
    """Synthetic paths for a rule saved with no run to try it on: for each distinct letter or digit in the pattern,
    "/" + that character x 40 + "!". Catastrophic nesting such as (a+)+ backtracks on a long run of its own literal
    followed by a character it cannot match. Not a proof of safety -- a pattern whose trouble needs a mix of
    characters passes -- but it needs no run and refuses the textbook case."""
    chars = []
    for c in str(r.get("pattern", "")):
        if c.isalnum() and c not in chars:
            chars.append(c)
    return ["/" + c * 40 + "!" for c in chars[:8]]


def usable(rules, paths=(), timeout=None):
    """(rules the build may use, {rule id or index: sentence}) -- a stored rule never crashes a build. Each rule is
    checked in order: its shape, validate (guards and the child-process timeout over `paths`, this run's
    production paths) and that its id is not already taken. A rule that fails is left out, so it credits nothing,
    and is named with the refusal sentence prefixed by the rule, as validate does. `paths` already shown safe for
    a rule are not run again."""
    good, errors, seen = [], {}, set()
    for i, r in enumerate(rules or ()):
        rid = r.get("id") if isinstance(r, dict) else None
        key = rid if isinstance(rid, str) and rid and rid not in seen and rid not in errors else f"#{i}"
        try:
            rkey = (_dumps(r), SLOW_SECONDS if timeout is None else timeout)
            if rkey in _REFUSED:     # refused once in this process: the slow rule costs one check, not one per shot
                raise RuleError(_REFUSED[rkey])
            try:
                validate(r, paths=[x for x in paths if _SAFE.get((_dumps(r), x if isinstance(x, str) else tuple(x))) is None],
                         timeout=timeout)
            except RuleError as e:
                _REFUSED[rkey] = str(e)
                raise
            if r["id"] in seen:
                raise RuleError(_name(r) + f"Two rules have the id {r['id']}. Each rule needs its own id.")
        except RuleError as e:
            errors[key] = str(e)
            continue
        for x in paths:
            _SAFE[(_dumps(r), x if isinstance(x, str) else tuple(x))] = True
        seen.add(r["id"])
        good.append(r)
    return good, errors


_REFUSED = {}   # (rule json, timeout) -> the sentence validate refused it with
_SAFE = {}      # (rule json, path or (path, query)) the child run has already shown safe


def _dumps(r):
    return json.dumps(r, sort_keys=True, default=str)


# ---- the store ---------------------------------------------------------------------------------------------
# link-rules.json beside .env: {"version": 1, "pairs": {"<prod> -> <mig>": {"defaults": {...}, "rules": [...]}}}.
# Written whole through a temp file and os.replace, under one lock (a thread lock for this process, flock on a
# sidecar file for another), the way api.write_settings does. Not a secret; never read for keys.
import copy
try:
    import fcntl
except ImportError:      # Windows (a package's recipient): the thread lock alone holds, one server per folder
    fcntl = None
import tempfile
import threading
import time

STORE = "link-rules.json"
LAST_SAVE_NOTE = None    # the sentence save_entry returned last (a moved-aside store), else None
LAST_ERROR = ""          # why the last load treated the store as absent ("" when it did not)
_LOCK = threading.Lock()


def pair_key(prod, mig):
    return f"{prod} -> {mig}"


def aside_name(env_dir, store):
    """The name an unreadable store is kept under: <store>.unreadable-<UTC second>, with -2, -3 ... added when that name
    is taken, so a second move aside in the same second never overwrites the first copy. The one helper
    both stores (link-rules.json, a11y-settings.json) use; the caller holds the store's lock."""
    base = f"{store}.unreadable-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    name, n = base, 1
    while os.path.exists(os.path.join(env_dir, name)):
        n += 1
        name = f"{base}-{n}"
    return name


def load(env_dir):
    """The whole store. Never raises: a missing, corrupt or other-version file reads as no store (today's build),
    and LAST_ERROR says which, so the build can say so."""
    global LAST_ERROR
    empty = {"version": 1, "pairs": {}}
    path = os.path.join(env_dir, STORE)
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read()
    except FileNotFoundError:
        LAST_ERROR = ""
        return empty
    except OSError as e:
        LAST_ERROR = f"{STORE} could not be read: {e.strerror or e}."
        return empty
    try:
        doc = json.loads(raw)
    except ValueError:
        LAST_ERROR = f"{STORE} is not valid JSON; link rules are treated as absent."
        return empty
    if not isinstance(doc, dict) or doc.get("version") != 1 or not isinstance(doc.get("pairs"), dict):
        LAST_ERROR = f"{STORE} is not a version 1 link rules file; link rules are treated as absent."
        return empty
    LAST_ERROR = ""
    return doc


def entry(env_dir, prod, mig):
    """This site pair's defaults and rules; every default on and no rules when there is no entry."""
    e = load(env_dir)["pairs"].get(pair_key(prod, mig))
    if not isinstance(e, dict):
        return {"defaults": dict(DEFAULTS), "rules": []}
    defaults = dict(DEFAULTS)
    if isinstance(e.get("defaults"), dict):
        defaults.update({k: bool(v) for k, v in e["defaults"].items() if k in DEFAULTS})
    rules = [r for r in e.get("rules", []) if isinstance(r, dict)]
    return {"defaults": defaults, "rules": copy.deepcopy(rules)}


def save_entry(env_dir, prod, mig, defaults, rules, paths):
    """Validate every rule, then write this pair's entry. Nothing is
    written when any rule is refused; the other pairs' entries are kept as they are. `paths` is required: a caller with
    no run passes []; the rule is then run over synthetic probe paths built from its own literal characters (see
    probe_paths), so a pattern that backtracks on its own text is still refused. Returns None, or the sentence
    saying an unreadable link-rules.json was moved aside (and also kept in LAST_SAVE_NOTE)."""
    global LAST_SAVE_NOTE
    note = LAST_SAVE_NOTE = None
    if set(defaults) - set(DEFAULTS):
        raise RuleError("Unknown default rule: " + ", ".join(sorted(set(defaults) - set(DEFAULTS))) + ".")
    clean_defaults = {k: bool(defaults.get(k, DEFAULTS[k])) for k in DEFAULTS}
    clean_rules, ids = [], set()
    for r in rules:
        if not isinstance(r, dict):
            raise RuleError("This rule is not a rule the page can read.")
        r = {**rule(r.get("pattern", ""), r.get("replacement", "")), **r}
        validate(r, paths=list(paths) or probe_paths(r))
        if r["id"] in ids:
            raise RuleError(_name(r) + f"Two rules have the id {r['id']}. Each rule needs its own id.")
        ids.add(r["id"])
        clean_rules.append(r)
    path = os.path.join(env_dir, STORE)
    with _LOCK:
        with open(os.path.join(env_dir, STORE + ".lock"), "a") as lockfh:
            if fcntl:
                fcntl.flock(lockfh, fcntl.LOCK_EX)
            try:
                doc = load(env_dir)
                if LAST_ERROR and os.path.exists(path):      # the file is there but load could not use it
                    kept = aside_name(env_dir, STORE)
                    os.replace(path, os.path.join(env_dir, kept))
                    note = f"{STORE} could not be read; it was kept as {kept} and a new one was written."
                doc["pairs"][pair_key(prod, mig)] = {"defaults": clean_defaults, "rules": clean_rules}
                fd, tmp = tempfile.mkstemp(dir=env_dir, prefix=STORE + ".", suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(doc, fh, indent=2, ensure_ascii=False)
                        fh.write("\n")
                    os.replace(tmp, path)
                except BaseException:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                    raise
            finally:
                if fcntl:
                    fcntl.flock(lockfh, fcntl.LOCK_UN)
    LAST_SAVE_NOTE = note
    return note
