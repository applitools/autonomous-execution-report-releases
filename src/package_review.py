"""Package a review for sending: one zip that someone else unzips and double-clicks to continue the review.

    .venv/bin/python3 src/package_review.py out/review-<id> [--marks marks.json] [--out DIR]

"a package that lets someone work just like we do here. with a miniserver to host it as if we
just opened the report here to work." The recipient's computer needs a system python3 and nothing installed: the
zip carries the review page as served, this server (stdlib only) and two launchers.

    Review-<run>-<YYYY-MM-DD>/
      READ ME FIRST.txt, Start Review.command (mac), Start Review.bat (Windows)
      server/      demo_serve.py api.py sealed.py start_review.py package_review.py
                   link_rules.py integrity.py review_core.py proc_compat.py
      link-rules.json   only when the run's site pair has an entry: that pair's link rules, nothing of any other pair
      review-<run>/ index.html img/ pages.csv issues.csv notes-targets.json marks-seed.js

Never in it: .env or any key, notes-kept.json (this machine's last read), a bundle, a PDF, an image outside the
run's img/. The page folder is copied by a list of what it may hold, never by "everything but", so a file that
lands beside the page later does not travel by default. As a last guard every member is searched for the value
of every APPLITOOLS_*KEY*/SECRET/TOKEN variable, in this process's environment AND in the .env beside the server
folder (the menu's `review` unsets APPLITOOLS_* and loads no .env, so the environment alone can be empty), and the
package is refused on a hit, naming the file and the variable, never the value.

The sender's marks live in the sender's browser, so they come in as an argument (the menu has none to give; the
served page's Export sends them to POST /api/package) and travel as marks-seed.js: `window.MARKS_SEED = {...};`,
which a page opened from a file can read as well as a served one. No marks: `window.MARKS_SEED = null;`.

This module is stdlib only and is itself one of the server files, so a package can make a package.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))

#: what the page folder may contribute, by name; img/ is taken by extension below
PAGE_FILES = ("index.html", "pages.csv", "issues.csv", "notes-targets.json")
IMG_EXT = (".png", ".webp", ".jpg", ".jpeg")
SERVER_FILES = ("demo_serve.py", "api.py", "sealed.py", "start_review.py", "package_review.py", "link_rules.py", "integrity.py", "review_core.py", "proc_compat.py")
SEED = "marks-seed.js"
#: a variable whose value must never travel: APPLITOOLS_ and KEY, SECRET or TOKEN anywhere after it
SECRET_NAME = re.compile(r"^APPLITOOLS_.*(KEY|SECRET|TOKEN)", re.I)
#: values shorter than this are not keys, and would match by chance
MIN_SECRET = 8
#: the .env this machine's key lives in: the repo root here, the package's top folder in a package
ENV_PATH = os.path.join(os.path.dirname(HERE), ".env")

COMMAND = """#!/bin/bash
# Double-click to open this review. Closing this window stops it.
case "$0" in */*) cd "${0%/*}" || exit 1 ;; esac
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; then
  printf '\\n  %s\\n' "This review needs Python 3 (3.9 or newer), and this Mac does not have it." \\
    "Install it from https://www.python.org/downloads/ (or ask IT to), then double-click Start Review again."
  read -r -p "  Press Enter to close. " _
  exit 1
fi
python3 server/start_review.py
status=$?
[ $status -ne 0 ] && read -r -p "  Press Enter to close. " _
exit $status
"""

BAT = """@echo off
rem Double-click to open this review. Closing this window stops it.
cd /d "%~dp0"
set PY=
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1 && set PY=py -3
if not defined PY python -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1 && set PY=python
if not defined PY (
  echo.
  echo   This review needs Python 3 ^(3.9 or newer^), and this computer does not have it.
  echo   Install it from https://www.python.org/downloads/ ^(or ask IT to^), then double-click Start Review again.
  pause
  exit /b 1
)
%PY% server\\start_review.py
if errorlevel 1 pause
""".replace("\n", "\r\n")

README = """How to continue this review
===========================

This folder holds one Applitools review: the pages, the differences found, and a small program that
shows them in your web browser and talks to Applitools for you.

1. Unzip it (you have, if you are reading this).

   On Windows, right-click the zip and choose "Extract All" first: a Start Review opened from inside
   the zip cannot run.

2. Double-click "Start Review".
   Mac:     Start Review.command
            If macOS says it cannot be opened: open System Settings, then Privacy & Security, scroll
            down to the message about "Start Review.command", click Open Anyway, then double-click
            Start Review.command again.
            (Older macOS: right-click it, choose Open, then Open again.)
   Windows: Start Review.bat

   It needs Python 3. If your computer does not have it, the window says so and where to get it.

3. The first time, it asks for your Applitools account id and your Applitools API key.
   Use your own key, with read and write permission, from the Applitools team that ran this test.
   Your typing of the key is hidden. They are kept in a file named .env in this folder;
   Settings ({settings}) on the review page changes them later.
   On a Mac (or Linux) only your user can read that file (mode 600). On Windows it sits in
   your own copy of this folder, under your user folder. Do not send that file to anyone.

4. Your browser opens the review. Work in it as usual: bugs and comments you add go to Applitools.
   The marks you make are kept in your browser, on this computer.

5. When you are done, press File › Save locked copy… in the page. It saves one file. Send that file back.

To stop, close the window that "Start Review" opened.
{marks}
Run {run}, packaged {date}.
"""


def _data(index_html):
    with open(index_html, encoding="utf-8") as fh:
        html = fh.read()
    a, z = "/*__DATA__*/", "/*__END__*/"
    try:
        return json.loads(html[html.index(a) + len(a):html.index(z)].replace("<\\/", "</"))
    except ValueError:
        return {}


def run_prefix(review_dir):
    """The run's first eight characters: from the page's own data, else the folder's name (review-<run>)."""
    rid = str(((_data(os.path.join(review_dir, "index.html")).get("run") or {}).get("id")) or "")
    if not rid:
        base = os.path.basename(os.path.normpath(review_dir))
        rid = base[len("review-"):] if base.startswith("review-") else base
    rid = re.sub(r"[^A-Za-z0-9]", "", rid)[:8]
    if not rid:
        raise ValueError("This folder does not say which run it is.")
    return rid


def check_marks(marks):
    """None, or the page's marks in its v2 or v3 shape (marksNow): {"v": 3, "issues": [...], ...}; v3 adds each page
    and box mark's own signer and time, pageSigs {ref: {path: [by, at]}} and blockSigs {key: [by, at]}."""
    if marks is None:
        return None
    if not isinstance(marks, dict) or marks.get("v") not in (2, 3) or not isinstance(marks.get("issues", []), list):
        raise ValueError("The marks are not the review page's own (version 2 or 3) marks.")
    for i, x in enumerate(marks.get("issues", [])):
        # marksNow: [ref, text, [page path, ...], by or null]
        if not (isinstance(x, list) and len(x) == 4 and isinstance(x[0], str) and isinstance(x[1], str)
                and isinstance(x[2], list) and all(isinstance(p, str) for p in x[2])
                and (x[3] is None or isinstance(x[3], str))):
            raise ValueError(f"The marks' issue {i + 1} is not [ref, text, [page paths], by]; nothing was packaged.")
    for k in ("blocks", "pairs", "pagesOut"):
        if not isinstance(marks.get(k, []), list):
            raise ValueError(f"The marks' {k} are not a list; nothing was packaged.")
    for k in ("pageSigs", "blockSigs"):
        if not isinstance(marks.get(k, {}), dict):
            raise ValueError(f"The marks' {k} are not a map; nothing was packaged.")
    return marks


def _n(count, one, many):
    return f"{count} {one if count == 1 else many}"


def carried(marks):
    """What the seed carries, in the READ ME's words: "2 issues, 1 area mark", or "" when it carries nothing."""
    m = marks or {}
    parts = [(len(m.get("issues") or []), "issue", "issues"), (len(m.get("blocks") or []), "area mark", "area marks"),
             (len(m.get("pairs") or []), "link", "links"),
             (len(m.get("pagesOut") or []), "page left out", "pages left out")]
    return ", ".join(_n(*p) for p in parts if p[0])


def seed_js(marks):
    # "</" escaped, so a mark's words can never close a <script> the seed is read through
    return "window.MARKS_SEED = " + json.dumps(marks, ensure_ascii=False).replace("</", "<\\/") + ";\n"


def default_out(review_dir, home=None):
    """~/Downloads when there is one, else the folder the review folder sits in."""
    dl = os.path.join(home or os.path.expanduser("~"), "Downloads")
    return dl if os.path.isdir(dl) else os.path.dirname(os.path.abspath(review_dir))


def link_rules_member(review_dir, env_dir):
    """The bytes of a link-rules.json holding ONLY this run's site pair's entry from the store beside .env, else None
    (no store, an unusable one, no entry for the pair, or a page that names no pair). Link rules ."""
    try:
        import link_rules
    except ImportError:
        return None
    run = _data(os.path.join(review_dir, "index.html")).get("run") or {}
    prod, mig = run.get("prod"), run.get("mig")
    if not (isinstance(prod, str) and isinstance(mig, str) and prod and mig):
        return None
    key = link_rules.pair_key(prod, mig)
    e = link_rules.load(env_dir)["pairs"].get(key)
    if not isinstance(e, dict):
        return None
    return (json.dumps({"version": 1, "pairs": {key: e}}, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def members(review_dir, marks, prefix, today, env_dir=None):
    """[(name in the zip, bytes, unix mode)] -- the whole package, in order. `env_dir` is where this machine's .env and
    link-rules.json sit (the repo root here); the pair's link rules travel in the top folder, where the recipient's
    .env goes."""
    top = f"Review-{prefix}-{today}"
    page = f"{top}/review-{prefix}"
    what = carried(marks)
    said = (f"\nThe marks the sender made ({what}) come with it and show when you\n"
            f"first open the review on your computer.\n" if what else "")
    out = [(f"{top}/READ ME FIRST.txt", README.format(marks=said, run=prefix, date=today, settings=_settings_at()).encode(), 0o644),
           (f"{top}/Start Review.command", COMMAND.encode(), 0o755),
           (f"{top}/Start Review.bat", BAT.encode(), 0o644)]
    for f in SERVER_FILES:
        with open(os.path.join(HERE, f), "rb") as fh:
            out.append((f"{top}/server/{f}", fh.read(), 0o644))
    for f in PAGE_FILES:
        path = os.path.join(review_dir, f)
        if not os.path.isfile(path):
            raise ValueError(f"This review folder has no {f}, so it cannot be packaged; build the review page first.")
        with open(path, "rb") as fh:
            out.append((f"{page}/{f}", fh.read(), 0o644))
    out.append((f"{page}/{SEED}", seed_js(marks).encode("utf-8"), 0o644))
    rules = link_rules_member(review_dir, env_dir or os.path.dirname(ENV_PATH))
    if rules is not None:
        out.append((f"{top}/link-rules.json", rules, 0o644))
    img = os.path.join(review_dir, "img")
    for f in sorted(os.listdir(img)) if os.path.isdir(img) else []:
        path = os.path.join(img, f)
        if f.lower().endswith(IMG_EXT) and os.path.isfile(path) and not os.path.islink(path):
            with open(path, "rb") as fh:
                out.append((f"{page}/img/{f}", fh.read(), 0o644))
    return top, out


def _settings_at():
    import api                                          # a server file too, so this works inside a package
    return api.SETTINGS_AT


def secrets(environ, env_path=None):
    """[(variable NAME, value bytes)] for every key-like APPLITOOLS_* value in `environ` and in the .env file.
    The values never leave this module; callers see names."""
    import api                                          # a server file too, so this works inside a package
    from_file = {}
    api.load_env(env_path or ENV_PATH, from_file)
    settings = {}                                       # the Settings dialog's keys, beside .env (never packaged)
    api.load_env(os.path.join(os.path.dirname(env_path or ENV_PATH), ".env.settings"), settings)
    from_file.update({f"{k} (Settings)": v for k, v in settings.items()})
    out = {}
    for src in (from_file, environ):
        for k, v in src.items():
            if SECRET_NAME.match(k) and isinstance(v, str) and len(v.strip()) >= MIN_SECRET:
                out.setdefault(v.strip().encode(), k)
    return [(k, v) for v, k in out.items()]


def _no_keys(items, environ, env_path=None):
    import urllib.parse
    # each value's raw bytes and its percent-encoded forms, as api.redact masks them
    keys = [(k, f) for k, v in secrets(environ, env_path) for f in
            {v, *(e(v.decode(errors="replace")).encode() for e in
                  (lambda s: urllib.parse.quote(s, safe=""), urllib.parse.quote, urllib.parse.quote_plus))}]
    for name, blob, _ in items:
        for k, v in keys:
            if v in blob:
                raise ValueError(f"Not packaged: {name} contains the value of {k}.")


def package(review_dir, marks=None, out_dir=None, today=None, environ=None, env_path=None):
    """Write Review-<run>-<date>.zip. Returns {"path", "bytes", "sha256", "members"}."""
    review_dir = os.path.abspath(review_dir)
    marks = check_marks(marks)
    prefix = run_prefix(review_dir)
    today = today or datetime.date.today().isoformat()
    top, items = members(review_dir, marks, prefix, today, os.path.dirname(env_path or ENV_PATH))
    _no_keys(items, os.environ if environ is None else environ, env_path)
    out_dir = out_dir or default_out(review_dir)
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{top}.zip")
    tmp = path + ".part"
    with zipfile.ZipFile(tmp, "w") as z:
        for name, blob, mode in items:
            info = zipfile.ZipInfo(name, date_time=datetime.datetime.now().timetuple()[:6])
            info.create_system = 3                      # unix, so the mode below is honoured on unzip
            info.external_attr = (0o100000 | mode) << 16
            info.compress_type = zipfile.ZIP_STORED if name.lower().endswith(IMG_EXT) else zipfile.ZIP_DEFLATED
            z.writestr(info, blob)
    os.replace(tmp, path)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return {"path": path, "bytes": os.path.getsize(path), "sha256": h.hexdigest(), "members": [n for n, _, _ in items]}


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("review_dir")
    ap.add_argument("--marks", help="a marks JSON file (the page's own v2 marks); none by default")
    ap.add_argument("--out", help="the folder the zip goes in (default: ~/Downloads)")
    return ap


def main(argv=None):
    a = build_parser().parse_args(argv)
    marks = None
    if a.marks:
        with open(a.marks) as fh:
            marks = json.load(fh)
    try:
        got = package(a.review_dir, marks=marks, out_dir=a.out)
    except ValueError as exc:
        print(f"  {exc}", file=sys.stderr)
        return 1
    print(f"  {got['path']}\n  {got['bytes']:,} bytes · SHA-256 {got['sha256']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
