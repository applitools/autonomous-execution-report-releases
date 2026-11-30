"""The few process and desktop calls the Python package makes that differ between POSIX and Windows.

Every caller on the package's runtime path (menu -> tui, report, review_launch, open_runs, demo_serve, integrity) goes
through here, so the POSIX branch of each function is exactly what the caller did before, and Windows gets:

- a child in its own process group: `creationflags=CREATE_NEW_PROCESS_GROUP`, not `start_new_session=True`;
- stopping a child and everything it started: `taskkill /T /F /PID <pid>`, with `proc.kill` when taskkill is
  missing (`os.killpg` and `signal.SIGKILL` do not exist there);
- "is this pid alive": OpenProcess + GetExitCodeProcess. `os.kill(pid, 0)` on Windows is not a probe: it calls
  TerminateProcess, so a liveness check would end the process it asked about;
- opening a file or URL with the desktop's program: `os.startfile`, not `open`/`xdg-open`;
- the project's Python, as the setup check names it: `.venv\\Scripts\\python.exe`, not `.venv/bin/python3`.
"""
import os
import signal
import subprocess
import sys

_CREATE_NEW_PROCESS_GROUP = 0x00000200     # subprocess.CREATE_NEW_PROCESS_GROUP; the constant exists only on Windows
_STILL_ACTIVE = 259


def windows():
    return sys.platform == "win32"


def group_kwargs():
    """Popen keyword arguments that start the child in its own process group, so a stop reaches what it starts."""
    if windows():
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", _CREATE_NEW_PROCESS_GROUP)}
    return {"start_new_session": True}


def venv_python():
    """The project's Python as the reader types it on this computer."""
    return r".venv\Scripts\python.exe" if windows() else ".venv/bin/python3"


def _taskkill(pid):
    """True when taskkill ended the tree; False when it ran and refused (no such process); None when it is absent."""
    try:
        r = subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(pid))], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    return r.returncode == 0


def terminate_group(p):
    """One stop request to the child's group (the menu's Esc). POSIX: SIGTERM to the group, which report.py ends as
    exit 143. Windows: the tree is ended outright; the caller's own `cancelled` flag is what says it was a cancel."""
    if windows():
        if _taskkill(p.pid) is None:
            try:
                p.kill()
            except OSError:
                pass
        return
    try:
        os.killpg(p.pid, 15)
    except OSError:
        pass


def stop_tree(p, grace=3.0):
    """POSIX: SIGTERM to the child's whole process group, SIGKILL to what is left after `grace` seconds.
    Windows: taskkill the tree, then `p.kill` if the child outlives `grace` (or taskkill is not there)."""
    if windows():
        if _taskkill(p.pid) is None:
            try:
                p.kill()
            except OSError:
                pass
        try:
            p.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            try:
                p.kill()
            except OSError:
                pass
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(p.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            p.wait(timeout=grace)
            try:                                  # the child is gone; a grandchild may not be
                os.killpg(p.pid, 0)
            except ProcessLookupError:
                return
        except subprocess.TimeoutExpired:
            pass


def kill_pid(pid):
    """Stop a process this computer recorded by pid (a review server). Raises OSError when there is none to stop."""
    if windows():
        if _taskkill(pid) is False:
            raise ProcessLookupError(pid)
        return
    os.kill(pid, 15)


def _win_pid_alive(pid):
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    h = k.OpenProcess(0x1000, False, int(pid))          # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ctypes.get_last_error() == 5             # ERROR_ACCESS_DENIED: there, and not ours
    try:
        code = ctypes.c_ulong()
        if not k.GetExitCodeProcess(h, ctypes.byref(code)):
            return True
        return code.value == _STILL_ACTIVE
    finally:
        k.CloseHandle(h)


def pid_alive_windows(pid):
    """Windows only: is `pid` a running process. Never signals it."""
    try:
        if isinstance(pid, bool) or int(pid) <= 0:
            return False
        return bool(_win_pid_alive(int(pid)))
    except (TypeError, ValueError, OverflowError, OSError, AttributeError):
        return False


def open_path(target):
    """Open a file or URL with the desktop's program."""
    if windows():
        try:
            os.startfile(target)
        except OSError:
            pass
        return
    subprocess.run(["open" if sys.platform == "darwin" else "xdg-open", target], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
