"""SERVE-FROM-HEAD (NO-ISSUE-LINE §Hazard): a page a server builds is built from the last COMMIT.

The product owner's long-lived server rebuilt his page on File › Open from the repo's WORKING TREE while an implementer was
mid-edit, so a half-built page reached his screen. Every build the server performs (File › Open, its fetch) and the
launcher's build (menu, TUI) therefore runs src/ as HEAD holds it: `git archive <HEAD> src` into
out/.head-src/<sha>/, extracted once per commit and reused while HEAD is unchanged, so freshly committed work is
picked up by the next build with no restart. Beside that src/ each entry src/ reads through its root (out/, images/,
.env, .venv, migration/, tools/: SIBLINGS) is a symlink to the repo's own, so a build reads and writes exactly what it
did before.

Where there is no git -- a package, a git-archive export, a copy with no .git of its own -- the build runs the files
it ships, as before, and nothing is said.
"""
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
CACHE = os.path.join("out", ".head-src")
KEEP = 3                                       # extracted commits kept; a build still running may use an older one


def _git_env():
    """The environment our own git calls run with: no GIT_DIR / GIT_INDEX_FILE / ... inherited from the shell, so
    they ask the repo at `root` and nothing else."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(root, *args):
    p = subprocess.run(["git", "-C", root, *args], capture_output=True, env=_git_env(), stdin=subprocess.DEVNULL,
                       timeout=60)
    return p.stdout if p.returncode == 0 else None


def head(root=ROOT):
    """(sha, absolute git dir) of the repo whose top level is `root`, or None: no git, no commit, or `root` is only a
    folder inside some other repo (a package unzipped into a checkout builds from its own files)."""
    try:
        top = _git(root, "rev-parse", "--show-toplevel")
        sha = _git(root, "rev-parse", "--verify", "-q", "HEAD^{commit}")
        gdir = _git(root, "rev-parse", "--absolute-git-dir")
    except (OSError, subprocess.SubprocessError):
        return None
    if not (top and sha and gdir):
        return None
    if os.path.realpath(top.decode().strip()) != os.path.realpath(root):
        return None
    return sha.decode().strip(), gdir.decode().strip()


# link-rules.json: the site pair's link rules, which a build reads beside .env.
# What src/ reads through its ROOT and nothing else (Fable M4: every top-level entry was linked, x/ and .worktrees
# included). `out` stays although the cache lives inside it -- out/.head-src/<sha>/out is a link back to out/ --
# because demo_page's WebP cache and a build's own paths resolve there; a walker of out/ must not follow links.
SIBLINGS = (".env", ".env.settings", "link-rules.json", "a11y-settings.json",
            ".venv", "images", "migration", "out", "tools")


def _link_siblings(root, dest):
    """Each SIBLINGS entry the repo has, as a symlink in dest -- refreshed on every build, so a .env written after
    the first build of this commit is read by the next."""
    for name in ("out", "images"):                # made first: a dangling link would turn a makedirs into an error
        os.makedirs(os.path.join(root, name), exist_ok=True)
    for name in SIBLINGS:
        if not os.path.lexists(os.path.join(root, name)):
            continue
        link = os.path.join(dest, name)
        if os.path.lexists(link):
            continue
        try:
            os.symlink(os.path.join(root, name), link)
        except FileExistsError:
            pass


def _extract(root, sha, final):
    cache = os.path.dirname(final)
    os.makedirs(cache, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=f".tmp-{sha[:12]}-", dir=cache)
    try:
        p = subprocess.Popen(["git", "-C", root, "archive", "--format=tar", sha, "src"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, env=_git_env())
        with tarfile.open(fileobj=p.stdout, mode="r|") as tar:
            tar.extractall(tmp, filter="data")
        if p.wait() != 0 or not os.path.isdir(os.path.join(tmp, "src")):
            raise OSError(f"git archive {sha[:12]} src did not finish")
        try:
            os.rename(tmp, final)              # whole or not at all: a dir named by its sha is always complete
        except OSError:
            if not os.path.isdir(os.path.join(final, "src")):
                raise
    finally:
        if os.path.isdir(tmp):
            shutil.rmtree(tmp, ignore_errors=True)


def _prune(cache, keep):
    try:
        dirs = [os.path.join(cache, d) for d in os.listdir(cache) if not d.startswith(".")]
    except OSError:
        return
    dirs = sorted((d for d in dirs if os.path.isdir(d)), key=os.path.getmtime, reverse=True)
    for d in dirs[KEEP:]:
        if os.path.realpath(d) != os.path.realpath(keep):
            shutil.rmtree(d, ignore_errors=True)


def source_root(root=ROOT, h=None):
    """The directory whose src/ a build runs: out/.head-src/<HEAD sha> when `root` is a git repo, else `root`."""
    h = h or head(root)
    if h is None:
        return root
    sha = h[0]
    cache = os.path.join(root, CACHE)
    final = os.path.join(cache, sha)
    if not os.path.isdir(os.path.join(final, "src")):
        _extract(root, sha, final)
        _prune(cache, final)
    else:
        os.utime(final)                        # most recently used: the last to be pruned
    _link_siblings(root, final)
    return final


def python(root=ROOT):
    """The repo's .venv python when it has one, else the one running this."""
    venv = os.path.join(root, ".venv", "bin", "python3")
    return venv if os.access(venv, os.X_OK) else sys.executable


def pinned(cmd, root=ROOT, env=None):
    """(cmd, env) for running `cmd` -- [python, "src/<script>.py", args...], run with cwd=root -- from HEAD's src/.

    Only the script and the interpreter change: every argument still resolves against cwd=root as before. The child
    gets GIT_DIR and GIT_WORK_TREE naming the repo with the extracted tree as its work tree, so a build stamp's
    `git log -- src/demo_page.html` still names the template's commit. With no git, `cmd` and `env` come back as
    they were."""
    script = cmd[1] if len(cmd) > 1 else ""
    rel = os.path.relpath(script, root) if os.path.isabs(script) else script
    if not rel.startswith("src" + os.sep):
        return cmd, env
    h = head(root)
    if h is None:
        return cmd, env
    src_root = source_root(root, h)
    child = dict(os.environ if env is None else env)
    child["GIT_DIR"], child["GIT_WORK_TREE"] = h[1], src_root
    return [python(root), os.path.join(src_root, rel)] + list(cmd[2:]), child


def run(cmd, root=ROOT, env=None, **kw):
    """subprocess.run(cmd, cwd=root, env=env, **kw), from HEAD's src/ (see `pinned`)."""
    cmd, env = pinned(cmd, root, env)
    return subprocess.run(cmd, cwd=root, env=env, **kw)
