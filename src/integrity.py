"""File-level integrity for fetching and building (Part 1, §1.2, §1.3, §1.6, §1.7).

A digest written here proves the bytes have not changed since they were fetched. It does not prove where they came
from: the Eyes arm images are addressed by Applitools' image id, not by content (README rule 3)."""
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import time
from datetime import datetime, timezone

import proc_compat

SIDECAR = ".sha256"
PART_RE = re.compile(r"^\.(?P<name>.+)\.part-(?P<pid>\d+)-[0-9a-f]{6}$")
_DIR_RE = re.compile(r"^\.(?P<page>.+)\.(?P<kind>building|old)-(?P<pid>\d+)$")


_NAME_MAX = 120          # the temp name's copy of the final name; PART_RE needs only the pid (m-6)


def write_atomic(path, data, exclusive=False):
    if isinstance(data, str):
        data = data.encode("utf-8")
    d, name = os.path.split(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, f".{name[:_NAME_MAX]}.part-{os.getpid()}-{secrets.token_hex(3)}")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if exclusive:
            os.link(tmp, path)          # FileExistsError exactly as O_EXCL
        else:
            os.replace(tmp, path)
    except BaseException:               # SystemExit from the SIGTERM handler included
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if exclusive:                       # the final file is written; a temp that will not go is the sweep's (m-5)
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return path


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def put(path, data):
    write_atomic(path, data)                                   # data first, then its digest
    write_atomic(path + SIDECAR, _sha(data) + "\n")
    return path


def _read(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def get(path):
    data, side = _read(path), _read(path + SIDECAR)
    if data is None or side is None:
        return None
    return data if side.decode("ascii", "replace").strip().lower() == _sha(data) else None


def _drop(path):
    for p in (path, path + SIDECAR):
        try:
            os.unlink(p)
        except OSError:
            pass


def adopt(path, check, write=True):
    """get(path), or a legacy file (no sidecar) that passes `check`. Online (`write`), a legacy file that passes gets
    its sidecar and one that fails, or any file whose sidecar disagrees, is deleted so the caller fetches it. Offline
    nothing is written or deleted."""
    got = get(path)
    if got is not None:
        return got
    data = _read(path)
    if data is None:
        return None
    try:
        passed = bool(check(data))
    except Exception:                    # a check that cannot decide has not passed the file (m-7)
        passed = False
    if os.path.exists(path + SIDECAR) or not passed:
        if write:
            _drop(path)
        return None
    if write:
        write_atomic(path + SIDECAR, _sha(data) + "\n")
    return data


def png_ok(data):
    if not data or not data.endswith(b"IEND\xaeB`\x82"):
        return False
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            im.verify()
        return True
    except Exception:
        return False


def alive(pid):
    if isinstance(pid, bool):
        return False
    try:
        if int(pid) <= 0:               # os.kill(0 or -1, 0) signals a group, not a process (m-3)
            return False
        if proc_compat.windows():       # os.kill(pid, 0) on Windows is TerminateProcess, not a probe
            return proc_compat.pid_alive_windows(int(pid))
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (TypeError, ValueError, OverflowError):
        return False
    return True


class Locked(Exception):
    def __init__(self, holder):
        self.holder = holder
        super().__init__(f"held by pid {holder.get('pid')}")


_UNREADABLE_GRACE = 30.0  # seconds a lock with no readable pid is taken as held (I-1)


def _ident(path):
    """(inode, device, body bytes, mtime) of the file at `path`, read through one descriptor; None if absent."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        chunks = []
        while True:
            c = os.read(fd, 65536)
            if not c:
                break
            chunks.append(c)
        return st.st_ino, st.st_dev, b"".join(chunks), st.st_mtime
    except OSError:
        return None
    finally:
        os.close(fd)


def _parse(body):
    try:
        h = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    return h if isinstance(h, dict) else {}


def holder(path):
    """The body of the lock at `path` as a dict: {} when it is absent or unreadable."""
    got = _ident(path)
    return _parse(got[2]) if got else {}


_holder = holder        # the name used (preflight I7)


def _stale(ident, stale_after):
    """Spec §1.6: dead pid, or an mtime older than `stale_after`. A body with no usable pid is never written by
    lock (the name only appears once the body is whole), so it is held until it is `_UNREADABLE_GRACE` old."""
    age = time.time() - ident[3]
    pid = _parse(ident[2]).get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return age > _UNREADABLE_GRACE
    return not alive(pid) or age > stale_after


def _same(a, b):
    return a is not None and b is not None and a[:3] == b[:3]


def _remove_if_same(path, judged):
    """Remove the lock at `path` only if it is still the file judged stale (I-3). The file is first renamed to a
    name only this call uses, so no other remover can act on it in between; if it is not the judged file (another
    taker put a fresh lock there), it is linked back, which fails rather than clobbers. Returns True if removed."""
    aside = f"{path}.reclaim-{os.getpid()}-{secrets.token_hex(3)}"
    try:
        os.rename(path, aside)
    except OSError:
        return False                    # gone already: nothing to remove
    if _same(_ident(aside), judged):
        try:
            os.unlink(aside)
        except OSError:
            pass
        return True
    try:
        os.link(aside, path)            # put another taker's lock back
    except OSError:
        pass
    try:
        os.unlink(aside)
    except OSError:
        pass
    return False


class Lock:
    def __init__(self, path, body=b""):
        self.path, self.held, self.body = path, True, body

    def _mine(self):
        got = _ident(self.path)
        if got is not None and got[2] != self.body:
            self.held = False           # reclaimed by a successor: never speak for it (I-2)
        return got is not None and self.held

    def touch(self):
        if self.held and self._mine():
            try:
                os.utime(self.path)
            except OSError:
                pass

    def release(self):
        if self.held:
            mine = self._mine()
            self.held = False
            if mine:
                try:
                    os.unlink(self.path)
                except OSError:
                    pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()
        return False


BUILD_STALE = 3600.0     # a build is slower than a fetch's silent stretch; it touches its lock per page


def lock(path, what, run_id, stale_after=600.0):
    body = json.dumps({"pid": os.getpid(), "run_id": run_id, "what": what,
                       "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "token": secrets.token_hex(8)}).encode("utf-8")
    for attempt in (1, 2):
        try:
            write_atomic(path, body, exclusive=True)    # the name exists only once the whole body does (I-1)
            return Lock(path, body)
        except FileExistsError:
            pass
        judged = _ident(path)
        if judged is None:
            continue                                    # released between the two calls: try again
        if attempt == 1 and _stale(judged, stale_after):
            _remove_if_same(path, judged)
            continue
        raise Locked(_parse(judged[2]))
    raise Locked(holder(path))


def _sweep_olds(out_dir, page_name, page, names, lines, mtime):
    for n in names:
        p = os.path.join(out_dir, n)
        if not os.path.exists(page):
            try:
                os.rename(p, page)
                lines.append(f"restored {page_name} from a dead process's {n}")
                continue
            except FileNotFoundError:
                continue
            except OSError:
                if not os.path.exists(page):
                    break               # the restore failed and the page is still missing: keep every
                                        # copy (the newest stays the one restored) for a later sweep (N-1)
                                        # else the page appeared meanwhile: this copy is not the only one
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
            lines.append(f"removed a dead process's {n}")


def sweep(out_dir=None, image_dirs=()):
    """Remove what a dead process left: `.part-<pid>-*` files, `.locks/*` and `.building-<pid>` dirs; a dead pid's
    `.old-<pid>` dir is renamed back when its page is missing (it is then the only copy; of two, the newest), else
    removed. A live pid's files are never touched. Anything that vanishes or appears mid-sweep (another process at
    work) is skipped, never raised. Returns one line per action."""
    lines = []

    def part(d, n):
        m = PART_RE.match(n)
        if m and not alive(m["pid"]):
            try:
                os.unlink(os.path.join(d, n))
            except FileNotFoundError:
                return
            lines.append(f"removed a dead process's partial file {n}")

    def mtime(p):
        try:
            return os.path.getmtime(p)
        except OSError:
            return 0.0

    if out_dir and os.path.isdir(out_dir):
        olds = {}
        for n in sorted(os.listdir(out_dir)):
            p = os.path.join(out_dir, n)
            m = _DIR_RE.match(n)
            if m and os.path.isdir(p) and not alive(m["pid"]):
                if m["kind"] == "old":
                    olds.setdefault(m["page"], []).append(n)
                else:
                    shutil.rmtree(p, ignore_errors=True)
                    lines.append(f"removed a dead process's {n}")
            elif os.path.isfile(p):
                part(out_dir, n)
        for page_name, names in olds.items():
            page = os.path.join(out_dir, page_name)
            names.sort(key=lambda n: mtime(os.path.join(out_dir, n)), reverse=True)    # newest first (m-4)
            # OOS-4: a live build is between its two renames with the page briefly missing; the sweep acts on this
            # page only while it holds the page's build lock, and leaves a page whose lock is held alone.
            try:
                held = lock(os.path.join(out_dir, ".locks", f"build-{page_name[len('review-'):]}.lock"), "sweep",
                            page_name, stale_after=BUILD_STALE)
            except Locked:
                continue
            with held:
                _sweep_olds(out_dir, page_name, page, names, lines, mtime)
        locks = os.path.join(out_dir, ".locks")
        for n in sorted(os.listdir(locks)) if os.path.isdir(locks) else ():
            lp = os.path.join(locks, n)
            if not os.path.isfile(lp) or os.path.islink(lp):
                continue
            judged = _ident(lp)
            if judged is None:
                continue                        # released between the listing and the read
            pid = _parse(judged[2]).get("pid")
            dead = (time.time() - judged[3] > _UNREADABLE_GRACE) if (not isinstance(pid, int) or
                                                                    isinstance(pid, bool)) else not alive(pid)
            if dead and _remove_if_same(lp, judged):
                lines.append(f"removed a dead process's lock {n}")
    for top in image_dirs:
        for d, _, files in os.walk(top):
            for n in files:
                part(d, n)
    return lines
