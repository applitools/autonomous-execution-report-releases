"""The menu finalizes a report, with prompts for what the file shows.

The page's File › Finalize… item is the record's one maker (D-27). This module does not make a second one:
it presses that button headless, through `tools/finalize-page.js`, on the run's built review page, then
keeps the file it saved as a sealed copy through `sealed.record` -- the same rule the page's own
Finalize keeps its copy by -- so the run's Enter in the menu offers it as the sealed record afterwards.

What a finalized file can be told to show is what it stamps into itself and prints in its own "This
file" line: the layers drawn, the screenshot size, and who finalized it (1014-1: Include is retired, so a
locked copy always holds all pages and nothing asks which). The
eight control flags of the working page (Basic / More controls…) govern buttons, and a finalized file
has none, so they are not asked here. Enter on every prompt gives the file the page itself would save
from a new browser: Visual and Annotations drawn, all pages, Compact.

Headless Finalize needs Node and Playwright (`migration/node_modules`), which ./review does not
install. `tool_ready` says so in a sentence that points at the browser's File › Finalize… item, before
anything is built or asked.
"""
import getpass
import json
import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import review_launch  # noqa: E402
import sealed  # noqa: E402

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
NODE_PATH = os.path.join(ROOT, "migration", "node_modules")
TOOL = os.path.join(ROOT, "tools", "finalize-page.js")

#: Eight of the page's layers (its SHOW table), in its order and words, with what a new browser draws. Links Plan B
#: Links, after Text, on where a new browser opens it (Regular and Advanced; tools/finalize-page.js seeds
#: the page's own mig-links so a Links left out stays out). LAYOUT-DEFAULT-ON ("layout may be
#: turned off by default and set on in the settings. keep default on for now"): Layout, after Links as SHOW puts it, on
#: as a new browser draws it (finalize-page.js seeds mig-layout "1" only when it is chosen). A11Y-DEFAULT-ON
#: (Finalize offers Accessibility, on by default, like Layout): Accessibility, after Links and before
#: Layout as SHOW puts it, on as a new browser draws it (finalize-page.js seeds mig-a11y "1" only when it is chosen).
LAYERS = (("issues", "Visual", "every area Applitools flagged, open and marked not a problem", True),
          ("ignored", "Not a problem", "the areas and text marked not a problem", False),
          ("notes", "Annotations", "Applitools bug and comment boxes, and the flagged areas they touch", True),
          ("copy", "Text", "only the text that differs between the two pages' visible text", False),
          ("links", "Links", "each link that differs between the two pages, boxed dashed where it sits on the page", True),
          ("a11y", "Accessibility", "each element failing an accessibility check failing on the checkpoint page, boxed dashed on the migrated screenshot where Lighthouse's own load of the page placed it", True),
          ("layout", "Layout", "each page-level block from the captured page structure, outlined on both screenshots", True),
          ("applitools", "Image Diff", "Applitools' own diff image, magenta where pixels differ", False))

SIZES = {"compact": "Compact (recommended): every screenshot inside the file, made smaller",
         "links": "Links only: no screenshot inside; each links to Applitools"}


class FinalizeError(RuntimeError):
    """The file could not be made; the message says why and what to do instead."""


def defaults():
    return {"signer": getpass.getuser(), "layers": [k for k, _, _, on in LAYERS if on],
            "size": "compact"}


def _yn(ask, question, default):
    while True:
        a = (ask(question, default) or default).strip().lower()
        if a in ("y", "yes"):
            return True
        if a in ("n", "no"):
            return False


def _pick(ask, question, options, default):
    """One of `options` (a dict key -> words), by key or by the first word of its label."""
    while True:
        a = (ask(question, default) or default).strip().lower()
        if a in options:
            return a
        for k, words in options.items():
            if a and words.lower().startswith(a):
                return k


def choices(ask):
    """The prompts (1014-1: no Include question; every locked copy holds all pages). `ask(question, default)` returns the typed answer, "" for Enter."""
    d = defaults()
    signer = (ask("Saved by (your name):", d["signer"]) or d["signer"]).strip()
    while True:
        layers = [k for k, word, what, on in LAYERS
                  if _yn(ask, f"Show {word} ({what})? y/n:", "y" if on else "n")]
        if layers:
            break
        # the page's own Save locked copy… is disabled with nothing drawn (FINALIZE_HIDE); say the same thing
        ask("Choose at least one layer to show: with nothing drawn the file would show no difference. "
            "Press Enter to choose again.", "")
    size = _pick(ask, "Screenshots in the file: compact (recommended) or links only? compact/links:",
                 SIZES, d["size"])
    return {"signer": signer or d["signer"], "layers": layers, "size": size}


def tool_ready():
    """None when headless Finalize can run here; else one sentence saying what is missing."""
    missing = []
    if not shutil.which("node"):
        missing.append("Node")
    if not os.path.isdir(os.path.join(NODE_PATH, "playwright")):
        missing.append("Playwright (migration/node_modules)")
    if not missing:
        return None
    return (f"{' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} not installed on this machine, "
            f"so the menu cannot save a locked copy here. Open the review page in the browser (Enter on the run) "
            f"and use File › Save locked copy… there instead; it saves the same file.")


def finalize_cmd(page_dir, out_html, c):
    # 1014-1: always all pages -- the tool refuses the retired "notes", whatever a stale choice says
    return ["node", TOOL, page_dir, out_html, c["signer"], c["size"], ",".join(c["layers"]), "all"]


def page_key(prefix, bundle_path=None):
    """The review page a run FILE builds: review-<key>/, keyed by the file's name as the launcher keys it
    (`results_list.bundle_key`), so Finalize and Package use the page Enter served for the same row. A row
    with no file here keeps the run's eight characters."""
    if bundle_path:
        try:
            return review_launch.bundle_key(os.path.basename(bundle_path))
        except ValueError:
            pass
    return prefix


def _ensure_page(out_dir, prefix, bundle_path, ask, say):
    page = os.path.join(out_dir, f"review-{page_key(prefix, bundle_path)}")
    if os.path.isfile(os.path.join(page, "index.html")):
        return page
    if not bundle_path or not os.path.isfile(bundle_path):
        raise FinalizeError("This run's review page is not built and its run has not been fetched here, "
                            "so there is nothing to save a locked copy of. Press Enter on the run first to fetch it.")
    with open(bundle_path) as fh:
        bundle = json.load(fh)
    hosts = review_launch.infer_hosts(bundle)
    if hosts is None:
        ask = ask or (lambda q, d: (input(f"  {q} [{d}] ").strip() or d))
        say("  This run does not say which site is which, so please tell me.")
        prod = ask("Production (the baseline) host, e.g. www.example.com:", "")
        mig = ask("Migrated (the checkpoint) host, e.g. staging.example.com:", "")
        if not prod or not mig:
            raise FinalizeError("Both hosts are needed to build the review page.")
    else:
        prod, mig = hosts
    say(f"\n  Building the review page for {prefix} from {os.path.basename(bundle_path)} …\n")
    rc = review_launch._run(review_launch.build_cmd(bundle_path, prod, mig, page, check_links=False))   # from HEAD; never probes
    if rc != 0 or not os.path.isfile(os.path.join(page, "index.html")):
        raise FinalizeError("The review page could not be built; the lines above say why.")
    return page


def finalize(out_dir, prefix, c, bundle_path=None, ask=None, say=print):
    """Make the finalized file with choices `c`, keep it as a sealed copy, say its fingerprint.

    Order: the tool check first (nothing built or asked when it cannot run), the page built if it
    is missing, then Finalize pressed headless into a temporary file, then `sealed.record`, which
    keeps the copy only when the bytes' SHA-256 is the one the page printed for the sender.
    """
    msg = tool_ready()
    if msg:
        raise FinalizeError(msg)
    page = _ensure_page(out_dir, prefix, bundle_path, ask, say)
    say(f"\n  Saving a locked copy of {prefix}: shown {', '.join(w for k, w, _, _ in LAYERS if k in c['layers'])}; "
        f"all pages; {c['size']} …\n")
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "final.html")
        r = subprocess.run(finalize_cmd(page, out, c), cwd=ROOT, capture_output=True, text=True,
                           env=dict(os.environ, NODE_PATH=NODE_PATH), check=False)
        try:
            receipt = json.loads(r.stdout or "{}")
        except ValueError:
            receipt = {}
        if r.returncode != 0 or not os.path.isfile(out):
            raise FinalizeError("Save locked copy… did not save a file: "
                                + ((r.stderr or "").strip().splitlines() or ["no reason given"])[-1])
        with open(out, "rb") as fh:
            data = fh.read()
        name = receipt.get("suggested") or f"migration-check-{prefix}-final.html"
        try:
            s = sealed.record(out_dir, prefix, name, data, signer=c["signer"],
                              sha256=receipt.get("file_sha256") or "")
        except sealed.BadName:
            s = sealed.record(out_dir, prefix, f"migration-check-{prefix}-final.html", data,
                              signer=c["signer"], sha256=receipt.get("file_sha256") or "")
        except ValueError as exc:
            raise FinalizeError(f"Not kept: {exc}") from exc
    say(f"  Saved {s.path} ({sealed._pretty_size(s.bytes)}).")
    say(f"  Its fingerprint, the SHA-256 of the whole file: {s.sha256}")
    say("  Send this with the file, separately (in the email or the ticket). Anyone can check it with:"
        f" shasum -a 256 {s.name}")
    say("  The menu offers this file as the sealed record the next time you press Enter on the run.")
    return s
