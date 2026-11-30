"""The WCAG setting per site pair : a11y-settings.json beside .env,
{"version": 1, "pairs": {"<prod> -> <mig>": {"standard": "2.2-AA", "bp": true, "layout_threshold": 20}}}.

The pair's optional "layout_threshold" (whole pixels, at least MIN_THRESHOLD) rides in the
same entry, under the same lock, aside and version rules -- one store, never a second. A version 1 reader ignores the
key, so the version stays 1; an entry holding only a threshold holds no WCAG setting (the default, no complaint), and
each save keeps the other setting's keys.

Built the way link_rules' store is: read never raises (a missing, corrupt or other-version file reads as no store,
and LAST_ERROR says which); written whole through a temp file and os.replace, under one lock (a thread lock for this
process, flock on a sidecar file for another); an unreadable store is kept aside, never silently overwritten. Not a
secret; never read for keys."""
import json
import os
import tempfile
import threading
try:
    import fcntl
except ImportError:      # Windows (a package's recipient): the thread lock alone holds, one server per folder
    fcntl = None

import wcag_levels as wl
from link_rules import aside_name, pair_key

STORE = "a11y-settings.json"
LAST_ERROR = ""          # why the last read used the default -- for the whole store, or for the pair's own unusable
                         # entry -- ("" when it did not)
LAST_SAVE_NOTE = None    # the sentence save_entry returned last (a moved-aside store), else None
_LOCK = threading.Lock()


class SaveFailed(Exception):
    """The write failed after an unreadable store was kept aside: the reason, and where the old store now is (the
    caller must say both -- the store is no longer where it was)."""
    def __init__(self, reason, kept):
        super().__init__(f"{str(reason).rstrip('.')}. {STORE} could not be read; it was kept as {kept}.")
        self.kept = kept


WCAG_DEFAULT_USED = "; the default WCAG setting is used"
LAYOUT_USED = "{used}"                # the Layout reader ends the sentence with the threshold actually used
LAYOUT_KIND = "settings file this review can read"
LAYOUT_KEY = "layout_threshold"
MIN_THRESHOLD = 3                     # layout_drift.MIN_THRESHOLD: the store refuses what the build would refuse
LAYOUT_DEFAULT = 20                   # demo_page.LAYOUT_THRESHOLD
LAYOUT_REFUSED = "Layout drift threshold must be a whole number of pixels, 3 or more."
_WCAG_KEYS = ("standard", "bp")


def _read(env_dir, used=WCAG_DEFAULT_USED, kind="WCAG settings file"):
    """(doc, why): the store, or an empty one and the sentence saying why it could not be used ("" when it could);
    `used` ends it with what stands in, and `kind` names the file, in the reader's own words."""
    empty = {"version": 1, "pairs": {}}
    try:
        with open(os.path.join(env_dir, STORE), encoding="utf-8") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return empty, ""
    except OSError as e:
        return empty, f"{STORE} could not be read ({e.strerror or e}){used}."
    try:
        doc = json.loads(raw)
    except ValueError:
        return empty, f"{STORE} is not valid JSON{used}."
    if not isinstance(doc, dict) or doc.get("version") != 1 or not isinstance(doc.get("pairs"), dict):
        return empty, f"{STORE} is not a version 1 {kind}{used}."
    return doc, ""


def _load(env_dir):
    global LAST_ERROR
    doc, LAST_ERROR = _read(env_dir)
    return doc


def _key(prod, mig):
    """The pair's key, hosts lowercased (a host name is case-blind): save_entry and entry always agree, whatever case
    the page or the build spells the hosts in."""
    return pair_key(str(prod).lower(), str(mig).lower())


def _usable(raw):
    """True when wcag_levels.normal would read the stored entry as it is: a dict whose standard is one the page offers
    and whose bp is a bool (or 0/1, read as False/True and never widened)."""
    if not isinstance(raw, dict):
        return False
    std, bp = raw.get("standard"), raw.get("bp")
    return (isinstance(std, str) and std in dict(wl.STANDARDS)
            and (isinstance(bp, bool) or (type(bp) is int and bp in (0, 1))))


def _pair(doc, why, prod, mig):
    """(setting, why): the pair's setting made safe, and the store's sentence -- or, when the store is usable but the
    pair's own entry is present and is not ("2.2-aaa"), the sentence saying the default stands in for it:
    a setting narrower than the one saved never applies silently."""
    key = _key(prod, mig)
    raw = doc["pairs"].get(key)
    # An entry holding only a Layout drift threshold holds no WCAG setting (the default, nothing to say)
    only_layout = isinstance(raw, dict) and LAYOUT_KEY in raw and not any(k in raw for k in _WCAG_KEYS)
    setting = wl.normal(raw)
    if not why and key in doc["pairs"] and not only_layout and not _usable(raw):
        shown = raw.get("standard") if isinstance(raw, dict) and isinstance(raw.get("standard"), str) else None
        what = f'its WCAG setting "{shown}"' if shown and shown not in dict(wl.STANDARDS) else "its WCAG setting"
        # say what is actually used, and the part the default stands in for -- a kept standard is not
        # "the default WCAG setting"
        if not isinstance(raw, dict):
            part = "the whole entry"
        else:
            bad = [p for p, ok in (("its standard", isinstance(raw.get("standard"), str)
                                    and raw.get("standard") in dict(wl.STANDARDS)),
                                   ("its best practice box", isinstance(raw.get("bp"), bool)
                                    or (type(raw.get("bp")) is int and raw.get("bp") in (0, 1)))) if not ok]
            part = " and ".join(bad)
        used = f"{dict(wl.STANDARDS)[setting['standard']]} rules" + (" + best practice" if setting["bp"] else "")
        why = (f"{STORE} holds {what} for this site pair in a form this page cannot use, so the default stands in "
               f"for {part}: the setting used is {used}.")
    return setting, why


def entry(env_dir, prod, mig):
    """This site pair's setting, made safe by wcag_levels.normal: no store or no entry reads as the default. Sets
    LAST_ERROR when the store, or the pair's own entry, could not be used."""
    global LAST_ERROR
    doc, why = _read(env_dir)
    setting, LAST_ERROR = _pair(doc, why, prod, mig)
    return setting


def entry_with_error(env_dir, prod, mig):
    """(setting, why or None): entry and the store's own sentence from the same read, for a caller that must not read
    LAST_ERROR after another thread's read (the server). Sets LAST_ERROR as entry does."""
    global LAST_ERROR
    doc, why = _read(env_dir)
    setting, why = _pair(doc, why, prod, mig)
    LAST_ERROR = why
    return setting, (why or None)


def _write(env_dir, path, doc):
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


def save_entry(env_dir, prod, mig, setting):
    """Write this pair's setting; the other pairs' entries are kept as they are. Raises ValueError, writing nothing,
    unless the standard is one the page offers and bp is a bool. Returns None, or the sentence saying an unreadable
    a11y-settings.json was moved aside (also kept in LAST_SAVE_NOTE); a write that fails after that move raises
    SaveFailed, which says where the old store went."""
    global LAST_SAVE_NOTE
    note = LAST_SAVE_NOTE = None
    std = setting.get("standard") if isinstance(setting, dict) else None
    if not isinstance(std, str) or std not in dict(wl.STANDARDS) or not isinstance(setting.get("bp"), bool):
        raise ValueError("That WCAG setting is not one this page offers.")
    path = os.path.join(env_dir, STORE)
    with _LOCK:
        with open(os.path.join(env_dir, STORE + ".lock"), "a") as lockfh:
            if fcntl:
                fcntl.flock(lockfh, fcntl.LOCK_EX)
            try:
                doc, why = _read(env_dir)                     # a local, not LAST_ERROR: a reader may set that meanwhile
                kept = None
                if why and os.path.exists(path):              # the file is there but could not be used
                    kept = aside_name(env_dir, STORE)
                    os.replace(path, os.path.join(env_dir, kept))
                    note = f"{STORE} could not be read; it was kept as {kept} and a new one was written."
                was = doc["pairs"].get(_key(prod, mig))
                keep = {LAYOUT_KEY: was[LAYOUT_KEY]} if isinstance(was, dict) and LAYOUT_KEY in was else {}
                doc["pairs"][_key(prod, mig)] = {"standard": std, "bp": setting["bp"], **keep}
                try:
                    _write(env_dir, path, doc)
                except Exception as exc:
                    if kept:
                        raise SaveFailed(str(exc), kept) from exc
                    raise
                _load(env_dir)                                # LAST_ERROR describes the store as now written
            finally:
                if fcntl:
                    fcntl.flock(lockfh, fcntl.LOCK_UN)
    LAST_SAVE_NOTE = note
    return note


# --- Layout drift threshold -------------------------------------------------------------------------

def threshold_ok(n):
    """True when `n` is a Layout drift threshold the build takes: a whole number (never a bool) of MIN_THRESHOLD or
    more."""
    return isinstance(n, int) and not isinstance(n, bool) and n >= MIN_THRESHOLD


def layout_entry(env_dir, prod, mig):
    """(threshold, stored, reason): the pair's stored Layout drift threshold, made safe -- no store or no threshold
    reads as LAYOUT_DEFAULT with stored False; a stored value the build cannot take (2, 2.5, "40") reads as the
    default, stored True; an unusable store reads as the default, stored False. reason is None when nothing needs
    saying, else a sentence holding "{used}" where the caller says which threshold was used instead (
    the store never claims a threshold the build did not use)."""
    doc, why = _read(env_dir, LAYOUT_USED, LAYOUT_KIND)
    raw = doc["pairs"].get(_key(prod, mig))
    if why or not isinstance(raw, dict) or LAYOUT_KEY not in raw:
        return LAYOUT_DEFAULT, False, (why or None)
    n = raw[LAYOUT_KEY]
    if threshold_ok(n):
        return n, True, None
    shown = json.dumps(n, ensure_ascii=False)
    return LAYOUT_DEFAULT, True, (f"{STORE} holds a Layout drift threshold of {shown} for this site pair, which is not "
                                  f"a whole number of pixels of {MIN_THRESHOLD} or more{LAYOUT_USED}.")


def save_layout_threshold(env_dir, prod, mig, n):
    """Write this pair's Layout drift threshold, keeping its WCAG setting and every other pair as they are. Raises
    ValueError (LAYOUT_REFUSED), writing nothing, unless threshold_ok(n). Returns None or the moved-aside sentence, and
    raises SaveFailed, exactly as save_entry does (the same lock, aside and write)."""
    global LAST_SAVE_NOTE
    note = LAST_SAVE_NOTE = None
    if not threshold_ok(n):
        raise ValueError(LAYOUT_REFUSED)
    path = os.path.join(env_dir, STORE)
    with _LOCK:
        with open(os.path.join(env_dir, STORE + ".lock"), "a") as lockfh:
            if fcntl:
                fcntl.flock(lockfh, fcntl.LOCK_EX)
            try:
                doc, why = _read(env_dir, LAYOUT_USED, LAYOUT_KIND)
                kept = None
                if why and os.path.exists(path):
                    kept = aside_name(env_dir, STORE)
                    os.replace(path, os.path.join(env_dir, kept))
                    note = f"{STORE} could not be read; it was kept as {kept} and a new one was written."
                was = doc["pairs"].get(_key(prod, mig))
                doc["pairs"][_key(prod, mig)] = {**(was if isinstance(was, dict) else {}), LAYOUT_KEY: n}
                try:
                    _write(env_dir, path, doc)
                except Exception as exc:
                    if kept:
                        raise SaveFailed(str(exc), kept) from exc
                    raise
                _load(env_dir)
            finally:
                if fcntl:
                    fcntl.flock(lockfh, fcntl.LOCK_UN)
    LAST_SAVE_NOTE = note
    return note
