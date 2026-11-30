"""Build the custom-flow working page: a served directory for one custom-flow run.

The timeline is rendered here, in Python (`render_timeline`), from the flow model; the page's
JavaScript adds only interactivity. Every embedded image is re-hashed here: an image is copied
to img/<sha>.png only when its bytes hash to the digest recorded at fetch, whatever
`digest_verdict` says -- matching-capture environments are never verified upstream, so None
is never read as verified.
"""
import hashlib
import html
import json
import os
import re
import shutil

import figure_crop
import flow_view
import step_values

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
MISMATCH = "image does not match its recorded digest"
MISSING = "image file is missing"
NO_DIGEST = "no digest was recorded for this image, so it cannot be checked"
NOT_SUPPLIED = "the image file was not supplied to this record"
NO_BASELINE = "No baseline image for this checkpoint"
PROBLEMS = {"mismatch": MISMATCH, "missing": MISSING, "not recorded": NO_DIGEST,
            "not supplied": NOT_SUPPLIED}
_PLACEHOLDER = re.compile(r"__(TITLE|VERDICT|COUNTS|VENDOR|BARCLASS|IMAGELINE|TIMELINE|WORDS|MODEL)__")


_HTML_TAG = (r"(?:html|head|body|title|meta|link|style|script|h[1-6]|p|div|span|br|hr|a|b|i|u|em|strong|pre|code|"
             r"ul|ol|li|table|thead|tbody|tr|td|th|img|form|input|button|center|font)")
_REAL_TAG = re.compile(r"</?" + _HTML_TAG + r"(?:\s[^<>]*)?/?>|<!--.*?-->|<!doctype[^>]*>", re.I | re.S)
PLAIN_LIMIT = 400


def plain_error(text):
    """A reason a reader can take in: real HTML (tags, comments, the text of <style>/<script>) removed, whitespace
    collapsed, a cut made at a word and marked with an ellipsis. Text that merely contains < or > (an error such as
    "<urlopen error timed out>", or "x < y") is kept. Empty after stripping -> a fixed sentence."""
    t = re.sub(r"(?is)<(style|script)\b.*?</\1\s*>", " ", str(text or ""))
    t = " ".join(_REAL_TAG.sub(" ", t).split())
    if not t:
        return "the server gave no readable reason"
    if len(t) > PLAIN_LIMIT:
        t = t[:PLAIN_LIMIT].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return t


def _e(x):
    return html.escape("" if x is None else str(x), quote=False)


def _attr(x):
    return html.escape("" if x is None else str(x), quote=True)


def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve(path, base_dir):
    return path if os.path.isabs(path) else os.path.join(base_dir, path)


def _embed(path, recorded, base_dir, img_dir):
    """-> (page-relative name or None, verdict). Always re-hashes; always (re)writes the copy.

    verdict is "verified" (bytes hash to the recorded digest), "mismatch", "missing",
    "not recorded" (no digest to compare), or "not supplied" (the capture names no file).
    """
    if not path:
        return None, "not supplied"
    src = _resolve(path, base_dir)
    if not os.path.isfile(src):
        return None, "missing"
    actual = _sha(src)
    if not recorded:
        return None, "not recorded"
    if actual != str(recorded).lower():
        return None, "mismatch"
    os.makedirs(img_dir, exist_ok=True)
    shutil.copyfile(src, os.path.join(img_dir, actual + ".png"))
    return f"img/{actual}.png", "verified"


CROP_PAD = 40          # pixels of context around a cluster of differing regions


def _crop_caption(i, n, cl, size):
    k = cl["count"]
    return (f'Crop {i} of {n}: {k} differing region{"s" if k != 1 else ""}, at x {cl["left"]}–{cl["left"] + cl["width"]}, '
            f'y {cl["top"]}–{cl["top"] + cl["height"]} of the {size[0]}×{size[1]} capture')


def _clamp_cluster(cl, size):
    """The cluster's rectangle limited to a (w, h) image, with its count; None if it lies wholly outside the image."""
    l, t = max(0, cl["left"]), max(0, cl["top"])
    r, b = min(size[0], cl["left"] + cl["width"]), min(size[1], cl["top"] + cl["height"])
    if r <= l or b <= t:
        return None
    return {"left": l, "top": t, "width": r - l, "height": b - t, "count": cl["count"]}


def _make_crops(env, tmp):
    """Cut a Crop for each cluster of the environment's differing regions, the same box on the Baseline and the
    Checkpoint, from copies in `tmp` that `_embed` just verified. The crop helper re-hashes its source again, so a crop
    is never cut from an image whose bytes did not match the digest recorded at fetch. Each crop file is named by its
    own hash; env["crops"] is [] where none can be made (the full images are then shown as before), and a failed
    attempt leaves no file behind in `tmp`. A cluster wholly outside the image gets no crop; one partly outside is
    clamped to the image, so a caption never prints a coordinate the capture does not have."""
    env["crops"] = []
    if env.get("status") == "Passed" or not env.get("regions") or env.get("checkpoint_digest") != "verified":
        return
    if env.get("baseline_digest") not in (None, "verified"):
        return
    from PIL import Image as PILImage
    try:
        with PILImage.open(os.path.join(tmp, os.path.basename(env["checkpoint_file"]))) as im:
            size = im.size
    except Exception:
        return
    clusters = [c for c in (_clamp_cluster(c, size) for c in flow_view.region_clusters(env["regions"])) if c]
    made, scratch = [], []
    try:
        for i, cl in enumerate(clusters, 1):
            sides = {}
            for side, file_key, digest_key in (("checkpoint", "checkpoint_file", "export_sha256"),
                                               ("baseline", "baseline_file", "baseline_export_sha256")):
                if not env.get(file_key):
                    continue
                stem = f".crop-{i}-{side}"
                scratch.append(os.path.join(tmp, stem + ".png"))
                res = figure_crop.crop_for_finding(
                    image=os.path.join(tmp, os.path.basename(env[file_key])), digest=env.get(digest_key), region=cl,
                    directory=tmp, stem=stem, max_w=1000, max_h=4000, max_aspect=None,
                    pad=CROP_PAD, margin_frac=0)
                if not isinstance(res, figure_crop.FigureCrop):
                    raise ValueError(res.reason)
                sides[side] = res
            if "checkpoint" not in sides or (len({(r.box, r.source_size) for r in sides.values()}) != 1):
                raise ValueError("no shared box")          # baseline and checkpoint differ in size
            ck = sides["checkpoint"]
            crop = {"caption": _crop_caption(i, len(clusters), cl, ck.source_size), "box": list(ck.box),
                    "count": cl["count"]}
            for side, res in sides.items():
                sha = _sha(res.path)
                final = os.path.join(tmp, sha + ".png")
                os.replace(res.path, final)
                made.append(final)
                crop[side + "_file"], crop[side + "_sha256"] = f"img/{sha}.png", sha
            env_crops = crop
            env["crops"].append(env_crops)
    except Exception:
        env["crops"] = []
        for f in scratch + made:
            # a crop file may share its name with a fetched image only if the bytes are identical; never remove one
            if os.path.exists(f) and os.path.basename(f) not in {os.path.basename(env.get(k) or "") for k in
                                                                  ("checkpoint_file", "baseline_file")}:
                os.remove(f)
    for f in scratch:                                      # a successful cut renames its scratch files away
        if os.path.exists(f):
            os.remove(f)


def _safe_link(url):
    u = str(url or "").strip()
    return u if u.lower().startswith(("http://", "https://")) else None


def _figure(label, file, problem):
    if file:
        return (f'<figure><img src="{_attr(file)}" alt="{label}">'
                f'<figcaption>{label}</figcaption></figure>')
    return (f'<figure class="none bad"><figcaption class="problem">{label} not shown: '
            f'{_e(problem)}</figcaption></figure>')


def _render_crop(c):
    base = (_figure("Baseline", c.get("baseline_file"), c.get("baseline_problem"))
            if c.get("baseline_file") or c.get("baseline_problem")
            else f'<figure class="none"><figcaption>{NO_BASELINE}</figcaption></figure>')
    chk = _figure("Checkpoint", c.get("checkpoint_file"), c.get("checkpoint_problem"))
    return f'<div class="crop"><p class="cropcap">{_e(c["caption"])}</p><div class="cropimgs">{base}{chk}</div></div>'


def _render_env(env, editable, extra=None, step=None):
    cls = "pass" if env.get("status") == "Passed" else "open"
    target = ""
    if editable and env.get("session"):
        target = f' data-batch="{_attr(env.get("batch"))}" data-session="{_attr(env.get("session"))}"'
    if env.get("baseline_file") or env.get("baseline_problem"):
        base = _figure("Baseline", env.get("baseline_file"), env.get("baseline_problem"))
    else:
        # Only a capture with no baseline recorded reads this way.
        base = f'<figure class="none"><figcaption>{NO_BASELINE}</figcaption></figure>'
    chk = _figure("Checkpoint", env.get("checkpoint_file"), env.get("checkpoint_problem"))
    crops = env.get("crops") or []
    if crops:
        shown = "".join(_render_crop(c) for c in crops)
        full = f'<details class="full"><summary>Full image</summary><div class="imgs">{base}{chk}</div></details>'
        images = shown + full
    else:
        images = f'<div class="imgs">{base}{chk}</div>'
    parts = [f'<div class="env {cls}"{target}><div class="envhead"><b>{_e(env.get("label"))}</b> '
             f'<span class="st">Eyes session status: {_e(env.get("status") or flow_view.er.NOT_REPORTED)}</span>']
    if env.get("match_level"):
        parts.append(f' <span class="ml">Match level: {_e(env["match_level"])}</span>')
    if env.get("capture_size"):
        parts.append(f' <span class="ml">Capture: {_e(env["capture_size"])}</span>')
    parts.append(f'</div>{images}')
    link = _safe_link(env.get("link"))
    if link:
        parts.append(f'<p><a href="{_attr(link)}" target="_blank" rel="noopener">Open in Applitools</a></p>')
    if extra:
        parts.append(extra["env"](step, env))
    parts.append("</div>")
    return "".join(parts)


def _has_problem(step):
    return any(e.get("checkpoint_problem") or e.get("baseline_problem") for e in step["envs"])


def _render_values(values, ran_as=True):
    """A step's reported values: the summary lines (always visible), the value blocks in a collapsed accordion, and
    the Ran as line where the as-run text differs. Nothing at all where the step has none."""
    if not values:
        return ""
    out = []
    by = step_values.REPORTED
    if values.get("lines"):
        # The attribution ends the last summary line inline, as the PDF and Ran as do.
        lines = values["lines"]
        spans = "".join(f"<span>{_e(line)}</span>" for line in lines[:-1])
        spans += f'<span>{_e(lines[-1])}<span class="rep"> ({_e(by)})</span></span>'
        out.append(f'<p class="values">{spans}</p>')
    if ran_as and values.get("ran_as"):             # above the accordion, as in the PDF
        out.append(f'<p class="ranas">Ran as: {_e(values["ran_as"])}<span class="rep"> ({_e(by)})</span></p>')
    if values.get("blocks"):
        blocks = "".join(f'<div class="vlabel">{_e(b["label"])}</div><pre>{_e(b["text"])}</pre>'
                         for b in values["blocks"])
        out.append(f'<details class="values-detail"><summary>Values, {_e(by)}</summary>{blocks}</details>')
    return "".join(out)


def _render_step(step, editable, open_envs, extra=None):
    open_envs = open_envs or _has_problem(step)
    nc = ""
    row = (f'<div class="row {"u" if step["status"] != "Pass" else "p"}"><b>{_e(step["id"])}</b>'
           f'<span class="tx">{_e(step["text"])}</span><span class="stat">{_e(step["status"])}</span></div>')
    out = [f'<div class="step" id="step-{_attr(step["id"])}">', row]
    if step.get("basis"):
        out.append(f'<p class="basis">{_e(step["basis"])}</p>')
    if step.get("position_note"):
        out.append(f'<p class="basis">{_e(step["position_note"])}</p>')
    if step.get("note") and step["note"] not in str(step.get("basis") or ""):
        out.append(f'<p class="note">{_e(step["note"])}</p>')
    out.append(_render_values(step.get("values")))
    for i in step.get("inner") or []:
        nc = "" if i["counted"] else " · not counted"
        out.append(f'<div class="row inner{"" if i["counted"] else " n"}"><b>{_e(i["ui_step"])}</b>'
                   f'<span class="tx">{_e(i["text"])}{nc}</span><span class="stat">{_e(i["status"])}</span>'
                   f'<span class="by">{_e(i.get("basis") or flow_view.er.NOT_REPORTED)}</span></div>')
        out.append(_render_values(i.get("values"), ran_as=False))
    if extra:
        out.append(extra["step"](step))
    if step["envs"]:
        envs = "".join(_render_env(e, editable, extra, step) for e in step["envs"])
        if open_envs:
            out.append(f'<div class="envs">{envs}</div>')
        else:
            out.append(f'<details class="envs"><summary>{len(step["envs"])} environments</summary>{envs}</details>')
    out.append("</div>")
    return "".join(out)


def render_timeline(model, editable, extra=None):
    """The step timeline as HTML: a pure function of the model.

    `extra` (the locked copy only) is {"env": fn(env) -> html, "step": fn(step) -> html}: lines
    added inside each environment (hook gets step, env), under each step row, and "open"(step) says
    whether a step's envs and fold open. Without it the output is unchanged."""
    by_id = {s["id"]: s for s in model["steps"]}
    out = ['<div class="timeline">']
    for f in model["folds"]:
        steps = [by_id[i] for i in f["ids"]]
        if f["kind"] == "step":
            out.append(_render_step(steps[0], editable, open_envs=steps[0]["status"] != "Pass" or bool(extra and extra["open"](steps[0])), extra=extra))
        else:
            body = "".join(_render_step(s, editable, open_envs=bool(extra and (s["status"] != "Pass" or extra["open"](s))), extra=extra)
                           for s in steps)
            opened = " open" if any(_has_problem(s) or (extra and (s["status"] != "Pass" or extra["open"](s))) for s in steps) else ""
            out.append(f'<details class="fold"{opened}><summary>{_e(f["label"])}</summary>{body}</details>')
    out.append("</div>")
    return "".join(out)


def _json_for_script(obj):
    # <, > and & as \\u escapes: the JSON can never open a tag or an entity in the page.
    return (json.dumps(obj, ensure_ascii=False).replace("<", "\\u003c")
            .replace(">", "\\u003e").replace("&", "\\u0026"))


WORST = ["mismatch", "missing", "not supplied", "not recorded", "verified"]


def _worse(a, b):
    known = [v for v in (a, b) if v]
    return min(known, key=WORST.index) if known else None


def words_terms(model, controls=True):
    """The defined terms the page prints, derived from what Python rendered (not a text scan).

    Step and inner statuses, each step's basis word, the record verdict, the vendor status
    after the fixed "Applitools status" label, and "Baseline" whenever an environment draws
    a Baseline figure. Each environment status word printed gets its own definition (R36, "Passed (comparison)"
    and so on; "New" and "Not reported" keep theirs): listed only when some environment prints it.
    "Match level" is listed whenever an environment or a basis string prints one.
    """
    used = {"Applitools status"}
    for st in model["steps"]:
        used.add(st["status"])
        used.update(i["status"] for i in st.get("inner") or [])
        used.add(str(st.get("basis") or "").split(" · ")[0])
        if st["envs"]:
            used.update(("Baseline", "Eyes session status"))
    used.update((model["verdict"], model["vendor_status"]))
    used.add("Position")
    used.update(i["basis"] for st in model["steps"] for i in st.get("inner") or [] if i.get("basis"))
    if "Pass" in used:
        used.add("Not reported")        # the Pass definition names it
    envs = [e for st in model["steps"] for e in st["envs"]]
    if envs:
        used.update(("Checkpoint", "Environment", "Comparison", "Eyes", "New"))   # Eyes and Comparison name New
        used.update(flow_view.comparison_term(e["status"]) for e in envs)
        used.update(e["status"] for e in envs if e["status"] == flow_view.er.NOT_REPORTED)
    shown = [str(x) for st in model["steps"] for x in [st.get("basis")] + [i.get("basis") for i in st.get("inner") or []]]
    levels = {m.group(1) for x in shown for m in re.finditer(r"match level (\w+)", x)}
    if levels:
        used.add("Match level")
        used.update(levels & {"Dynamic", "Strict"})
    if any(e.get("match_level") for e in envs):
        used.add("Match level")
        used.update(e["match_level"] for e in envs if e.get("match_level") in ("Dynamic", "Strict"))
    if any(e.get("capture_size") for e in envs):
        used.add("Capture")
    if any(e.get("crops") for e in envs):
        used.update(("Crop", "Full image"))
    if any(e.get("crops") or e.get("checkpoint_problem") or e.get("baseline_problem") for e in envs):
        used.add("Digest")              # the Crop definition and an image's problem line both say "recorded digest"
    if any(_safe_link(e.get("link")) for e in envs):
        used.add("Open in Applitools")
    if any(s["flow"] for s in model["steps"]):
        used.add("Flow")
    if any(not i["counted"] for s in model["steps"] for i in s.get("inner") or []):
        used.add("Not counted")
    if "Skipped" in used:
        used.add("Not counted")         # the Skipped definition names it
    used |= step_values.terms([st.get("values") for st in model["steps"]]
                              + [i.get("values") for st in model["steps"] for i in st.get("inner") or []])
    if "Unresolved" in used:
        used.add("Failed")             # the Unresolved definition says "not a failure"; Failed is defined where it is used
    terms = [t for t, _m in model["definitions"] if t in used]
    if controls:
        terms += control_terms(model)
    return terms


def control_terms(model):
    """The labels the served page's own controls print, each defined: Bug and Comment where a step takes a note,
    Note where a step has no Applitools session, then the File menu and what it prints. The locked copy has none."""
    steps = model["steps"]
    takes = any(st.get("target_kind") in ("applitools", "local") for st in steps)
    local = any(st.get("target_kind") == "local" for st in steps)
    applitools = any(st.get("target_kind") == "applitools" for st in steps)
    return ((["Bug", "Comment"] if takes else []) + (["Note"] if local else [])
            + (["Notes could not be read from Applitools"] if applitools else [])
            + (["Notes kept with this record could not be read"] if local else []) + list(CONTROL_DEFINITIONS))


def used_definitions(model, timeline_html=None):
    keep = set(words_terms(model, controls=False))
    return [(t, m) for t, m in model["definitions"] if t in keep]


def render_words(model, timeline_html=None, controls=True):
    out = "".join(f"<dt>{_e(t)}</dt><dd>{_e(m)}</dd>" for t, m in used_definitions(model))
    if controls:
        defs = {**NOTE_DEFINITIONS, **CONTROL_DEFINITIONS}
        out += "".join(f"<dt>{_e(t)}</dt><dd>{_e(defs[t])}</dd>" for t in control_terms(model))
    return out


def bar_class(verdict):
    return "v-" + re.sub(r"[^a-z]+", "-", str(verdict).lower()).strip("-")


def image_line(model):
    """The exception line under the verdict: every image the page does not show -- a fetched image or a crop, mismatched
    or missing -- why, and where (None if none)."""
    by_reason = {}
    for st in model["steps"]:
        for e in st["envs"]:
            probs = [(p, st["id"], False) for p in (e.get("checkpoint_problem"), e.get("baseline_problem"))]
            for c in e.get("crops") or []:
                probs += [(p, st["id"], True) for p in (c.get("checkpoint_problem"), c.get("baseline_problem"))]
            for p, sid, crop in probs:
                if p:
                    slot = by_reason.setdefault(p, [0, [], [], 0])
                    slot[0] += 1
                    slot[3] += crop
                    if sid not in slot[2 if crop else 1]:
                        slot[2 if crop else 1].append(sid)
    if not by_reason:
        return None
    n = sum(v[0] for v in by_reason.values())

    def where(fetched, crops, many):
        out = []
        if fetched:
            out.append(f'position{"s" if len(fetched) != 1 else ""} {", ".join(fetched)}')
        if crops:
            out.append(f'the crop{"s" if many else ""} of position{"s" if len(crops) != 1 else ""} {", ".join(crops)}')
        return " and ".join(out)
    each = "; ".join(f"{p} at {where(f, c, nc > 1)}" for p, (_n, f, c, nc) in by_reason.items())
    return f'{n} image{"s" if n != 1 else ""} not shown: {each}'


def build_flow_page(bundle_path, page_dir, base_dir=None):
    """Write index.html, img/, notes-targets.json and flow.json into `page_dir`."""
    base_dir = base_dir or REPO_ROOT
    with open(bundle_path) as fh:
        bundle = json.load(fh)
    model = flow_view.flow_model(bundle)
    os.makedirs(page_dir, exist_ok=True)
    final = os.path.join(page_dir, "img")
    if os.path.islink(final):
        raise RuntimeError(f"refusing to build: {final} is a symlink")
    tmp = os.path.join(page_dir, ".img-building")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    targets = []
    for step in model["steps"]:
        for env in step["envs"]:
            ck, v1 = _embed(env.get("checkpoint_file"), env.get("export_sha256"), base_dir, tmp)
            if env.get("baseline_file"):
                bl, v2 = _embed(env["baseline_file"], env.get("baseline_export_sha256"), base_dir, tmp)
            elif env.get("baseline_export_sha256"):
                # A digest was recorded for a baseline, but the capture names no file for it.
                bl, v2 = None, "not supplied"
            else:
                bl, v2 = None, None
            env["checkpoint_file"], env["baseline_file"] = ck, bl
            env["checkpoint_digest"], env["baseline_digest"] = v1, v2
            env["digest_verdict"] = _worse(v1, v2)
            env["checkpoint_problem"] = PROBLEMS.get(v1)
            env["baseline_problem"] = PROBLEMS.get(v2)
            env["image_problem"] = "; ".join(p for p in (env["checkpoint_problem"], env["baseline_problem"]) if p) or None
            _make_crops(env, tmp)
            if env.get("session") and step["target_kind"] == "applitools":
                targets.append({"batch": env.get("batch"), "session": env["session"], "index": 0})
    # All images embedded: swap the new directory in whole.
    shutil.rmtree(final, ignore_errors=True)
    os.replace(tmp, final)
    model["image_line"] = image_line(model)
    model["group_labels"] = GROUP_LABELS                 # the page's Bug / Comment words come from here, not from its script
    timeline = render_timeline(model, editable=True)
    model["definitions"] = used_definitions(model)
    with open(os.path.join(page_dir, "flow.json"), "w") as fh:
        json.dump(model, fh, ensure_ascii=False, indent=1)
    with open(os.path.join(page_dir, "notes-targets.json"), "w") as fh:
        json.dump(targets, fh, indent=1)
    with open(os.path.join(HERE, "flow_page.html")) as fh:
        tpl = fh.read()
    line = model["image_line"]
    parts = {"TITLE": _e(f'{model["test"]} · run {model["run"]}'),
             "VERDICT": _e(model["headline"]),
             "COUNTS": f'<p class="vendor" id="counts">{_e(model["counts_line"])}</p>',
             "VENDOR": _e(model["vendor_status"]),
             "BARCLASS": bar_class(model["verdict"]),
             "IMAGELINE": f'<p class="problem" id="imageline">{_e(line)}</p>' if line else "",
             "TIMELINE": timeline,
             "WORDS": render_words(model),
             "MODEL": _json_for_script(model)}
    # One pass: inserted text is never rescanned for placeholders.
    page = _PLACEHOLDER.sub(lambda m: parts[m.group(1)], tpl)
    with open(os.path.join(page_dir, "index.html"), "w") as fh:
        fh.write(page)


GROUP_LABELS = {"mismatching": "Bug", "remarks": "Comment"}
NO_NOTE = "no note from the engineer"
KEPT = "kept with this record, not in Applitools"
UNREAD = "Notes could not be read from Applitools at finalize ({reason})"


def _data_uri(raw):
    import base64
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def _inline_side(env, file_key, digest_key, problem_key, img_dir):
    """Re-hash the image `file_key` names inside img_dir against the recorded digest; -> verdict."""
    name = env.get(file_key)
    if not name:
        return None if not env.get(problem_key) else next(
            (k for k, v in PROBLEMS.items() if v == env[problem_key]), None)
    path = os.path.join(img_dir, os.path.basename(name))
    recorded = env.get(digest_key)
    if not os.path.isfile(path):
        verdict, uri = "missing", None
    else:
        with open(path, "rb") as fh:
            raw = fh.read()
        if not recorded:
            verdict, uri = "not recorded", None
        elif hashlib.sha256(raw).hexdigest() != str(recorded).lower():
            verdict, uri = "mismatch", None
        else:
            verdict, uri = "verified", _data_uri(raw)
    env[file_key] = uri
    env[problem_key] = PROBLEMS.get(verdict)
    return verdict


# New text for the served page's File menu (wording owed to the product owner, as Bug and Comment are).
CONTROL_DEFINITIONS = {
    "File": "The menu at the top right of this page. It holds Refresh from Applitools and Finalize.",
    "Refresh from Applitools": "Fetches this run from Applitools again, works out every status and the verdict again "
                               "from what Applitools now says, and opens the rebuilt record. Notes already saved, in "
                               "Applitools or with this record, are kept; a note being typed is not.",
    "Finalize": "Makes the locked copy of this record: the steps, every note read from Applitools at that moment, "
                "every note kept with this record, and any note that could not be read. The copy is read-only and "
                "not signed. The page then downloads it.",
    "Locked copy kept as": "Printed after Finalize: the name and place of the locked copy that was just kept.",
    "File SHA-256": "A fingerprint of the locked copy's exact bytes. Whoever is given the file can work it out again "
                    "and compare; it shows the file is unchanged since it was kept, not who wrote it.",
    "Not finalized": "Printed when Finalize kept no locked copy; the reason the server gave follows.",
    "Not refreshed": "Printed when Refresh from Applitools could not fetch the run; the reason follows and the page "
                     "you had stays open.",
}
NOTE_DEFINITIONS = {
    "Bug": "A note an engineer left on this step saying something here is wrong. On a checkpoint it is an "
           "Applitools note on that environment; on a step with no Applitools session it is kept with this record.",
    "Comment": "A note an engineer left on this step that does not say it is wrong. It is kept in the same "
               "place a Bug would be.",
    "Notes could not be read from Applitools": (
        "Applitools did not return the notes on this checkpoint, so none is shown; that does not mean there is none. "
        "The words in brackets say why. HTTP is the web's reply code: 401 or 403 means Applitools did not accept "
        "the key, 404 means it found nothing at that address, and 500 or above means Applitools, or a server between "
        "it and this page, failed."),
    "Notes kept with this record could not be read": (
        "The notes kept with this record, which are not in Applitools, could not be read, so none is shown; that does "
        "not mean there is none. The words in brackets say why."),
    "Note": "A note an engineer left on this step that is neither a Bug nor a Comment. It is kept in the "
            "same place a Bug would be.",
}


LOCKED_DEFINITIONS = {
    "Locked copy": "This file: the steps, the notes read from Applitools when it was made and any notes kept with "
                   "the record, fixed as they were then. It has no controls and is not signed.",
    "Re-hashed": "Each embedded image's bytes were run through SHA-256 again when this copy was made. A fetched image "
                 "is compared with the digest recorded when the run was fetched; a crop, which is cut from a fetched "
                 "image, with the digest recorded when this copy was built. An image that did not match, or could "
                 "not be checked, is not shown.",
    "no note from the engineer": "Nobody left a note on this step or environment, in Applitools or kept with this "
                                 "record, that this copy could read.",
}


def _all(n):
    """"both" for two, "all N" otherwise: the words a re-hash line uses when every image matched."""
    return "both" if n == 2 else f"all {n}"


def rehash_line(hashed, matched, crops=(0, 0, 0), unchecked=0):
    """What the copy did to its images (rule 3). Fetched images are counted against the digests recorded when the run was
    fetched. Crops, which are cut from those images, are counted as crops (a Baseline and a Checkpoint piece each) with
    their image count beside, against the digests recorded when this copy was built; that check shows only that a crop
    file was not altered after this copy was built. An image that did not match is not shown, and neither is one that
    could not be checked (`unchecked`: file missing, no digest). `crops` is (images, images matched, crops)."""
    tail = "against the digests recorded when the run was fetched"
    parts = []
    n, m, k = crops
    if not hashed and not n:
        parts.append(f"No image was re-hashed {tail}.")
    elif hashed and matched == hashed:
        parts.append(f"{hashed} embedded images were re-hashed {tail}; {_all(hashed)} matched." if hashed > 1
                     else f"1 embedded image was re-hashed {tail}; it matched.")
    elif hashed:
        bad = hashed - matched
        parts.append(f"{hashed} images were re-hashed {tail}; {matched} matched and {'is' if matched == 1 else 'are'} "
                     f"embedded, {bad} did not match and {'is' if bad == 1 else 'are'} not shown.")
    ctail = "against the digests recorded when this copy was built"
    proof = " This shows only that the crop files were not altered after this copy was built."
    if n:
        k = k or 1
        what = f"{k} crop{'s' if k != 1 else ''} ({n} image{'s' if n != 1 else ''})"
        src = "those images" if n != 1 else "that image"
        verb = "were" if k != 1 else "was"
        if m == n:
            parts.append(f"{what}, cut from {src}, {verb} re-hashed {ctail}; "
                         + (f"{_all(n)} matched." if n > 1 else "it matched.") + proof)
        else:
            bad = n - m
            parts.append(f"{what}, cut from {src}, {verb} re-hashed {ctail}; {m} matched and "
                         f"{'is' if m == 1 else 'are'} embedded, {bad} did not match and "
                         f"{'is' if bad == 1 else 'are'} not shown." + proof)
    if unchecked:
        parts.append(f"{unchecked} image{'s' if unchecked != 1 else ''} could not be re-hashed (the file is missing, the capture "
                     f"names no file, or no digest was recorded) and {'is' if unchecked == 1 else 'are'} not shown.")
    return " ".join(parts)


def finalized_html(model, notes, local, read_errors, img_dir):
    """The locked copy of the flow page: static HTML, images inlined after a fresh re-hash.

    Same render functions as the served page (editable=False); every string is escaped.
    notes / read_errors are keyed by (batch, session); local is flow_notes.load's list."""
    fingerprint = hashlib.sha256(json.dumps(
        {"model": model, "notes": sorted(([list(k), v] for k, v in (notes or {}).items()), key=repr),
         "local": local or [], "read_errors": sorted(([list(k), v] for k, v in (read_errors or {}).items()),
                                                      key=repr)},
        sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()
    model = json.loads(json.dumps(model))
    hashed = [0, 0]                      # fetched images re-hashed, of which matched
    crop_hashed = [0, 0, 0]              # crop images re-hashed, of which matched, and the crops they belong to
    unchecked = [0]                      # images not shown that could not be re-hashed at all
    for st in model["steps"]:
        for env in st["envs"]:
            v1 = _inline_side(env, "checkpoint_file", "export_sha256", "checkpoint_problem", img_dir)
            v2 = _inline_side(env, "baseline_file", "baseline_export_sha256", "baseline_problem", img_dir)
            env["checkpoint_digest"], env["baseline_digest"] = v1, v2
            env["digest_verdict"] = _worse(v1, v2)
            env["image_problem"] = "; ".join(p for p in (env["checkpoint_problem"], env["baseline_problem"]) if p) or None
            def count(v, tally):
                if v in ("verified", "mismatch"):
                    tally[0] += 1
                    tally[1] += v == "verified"
                elif v is not None:
                    unchecked[0] += 1
            count(v1, hashed)
            count(v2, hashed)
            for c in env.get("crops") or []:               # a crop is a pair of embedded images, each re-hashed against its own digest
                before = crop_hashed[0]
                for side in ("checkpoint", "baseline"):
                    count(_inline_side(c, side + "_file", side + "_sha256", side + "_problem", img_dir), crop_hashed)
                crop_hashed[2] += crop_hashed[0] > before
    model["image_line"] = image_line(model)
    ids = {st["id"] for st in model["steps"]}
    local_by_step, orphans = {}, []
    for n in local or []:
        (local_by_step.setdefault(str(n.get("step")), []) if str(n.get("step")) in ids else orphans).append(n)
    printed = set()
    no_note = [0]                       # whether the copy prints "no note from the engineer" anywhere
    unread_placed = [0]

    def label(n):
        lab = GROUP_LABELS.get(n.get("group"), "Note")
        printed.add(lab)
        return lab

    def note_lines(items):
        lis = "".join(f'<li><b>{label(n)}</b> {_e(n.get("caption"))}</li>' for n in items)
        return f'<ul class="notes">{lis}</ul>'

    def placed(env):
        return bool(env.get("session"))

    def env_state(env):
        """"read" (a read error), "notes", "none" (non-pass, nothing to show: says so) or None (silent, a Passed env)."""
        if placed(env):
            key = (env.get("batch"), env["session"])
            if key in read_errors:
                return "read"
            if notes.get(key):
                return "notes"
        return "none" if env.get("status") != "Passed" else None

    def env_extra(step, env):
        state = env_state(env)
        if state == "read":
            unread_placed[0] += 1
            return f'<p class="note unread problem">{_e(UNREAD.format(reason=read_errors[(env.get("batch"), env["session"])]))}</p>'
        if state == "notes":
            return note_lines(notes[(env.get("batch"), env["session"])])
        if state == "none":
            no_note[0] = 1
            return f'<p class="note">{NO_NOTE}</p>'
        return ""

    def step_extra(step):
        out = []
        mine = local_by_step.get(str(step["id"]), [])
        if mine:
            out.append(note_lines(mine) + f'<p class="note">{KEPT}</p>')
        speaks = mine or any(env_state(e) for e in step["envs"])   # a note, a read error, or an env's own no-note line
        if (step["status"] != "Pass" or any(e.get("status") != "Passed" for e in step["envs"])) and not speaks:
            no_note[0] = 1
            out.append(f'<p class="note">{NO_NOTE}</p>')
        return "".join(out)

    def is_open(step):
        if local_by_step.get(str(step["id"])):
            return True
        for e in step["envs"]:
            if placed(e) and ((e.get("batch"), e["session"]) in read_errors or notes.get((e.get("batch"), e["session"]))):
                return True
        return False

    extra = {"env": env_extra, "step": step_extra, "open": is_open}
    timeline = render_timeline(model, editable=False, extra=extra)
    model["definitions"] = used_definitions(model)
    orphan_html = ""
    for n in orphans:
        where = ("Local note with no step id" if n.get("step") in (None, "")
                 else f'Local note on step {_e(n.get("step"))}, which is not in this run')
        orphan_html += (f'<p class="problem">{where}: {label(n)} — {_e(n.get("caption"))} '
                        f'<span class="note">{KEPT}</span></p>')
    with open(os.path.join(HERE, "flow_page.html"), encoding="utf-8") as fh:
        tpl = fh.read()
    style = re.search(r"(?s)<style>.*?</style>", tpl).group(0)
    unread = ""
    if unread_placed[0]:
        unread = f'<p class="problem">Notes could not be read for {unread_placed[0]} environment(s).</p>'
    unread += orphan_html
    words = render_words(model, controls=False) + "".join(
        f"<dt>{_e(t)}</dt><dd>{_e(NOTE_DEFINITIONS[t])}</dd>" for t in ("Bug", "Comment", "Note") if t in printed)
    if unread_placed[0]:
        words += f"<dt>{_e('Notes could not be read from Applitools')}</dt><dd>{_e(NOTE_DEFINITIONS['Notes could not be read from Applitools'])}</dd>"
    locked = ["Locked copy", "Re-hashed"] + (["no note from the engineer"] if no_note[0] else [])
    words += "".join(f"<dt>{_e(t)}</dt><dd>{_e(LOCKED_DEFINITIONS[t])}</dd>" for t in locked)
    if "<dt>Digest</dt>" not in words:               # the re-hash line and the data fingerprint always print it
        words += "".join(f"<dt>{_e(t)}</dt><dd>{_e(m)}</dd>" for t, m in flow_view.definitions() if t == "Digest")
    line = model["image_line"]
    title = _e(f'{model["test"]} · run {model["run"]}')
    page = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{title}</title>{style}</head>'
            f'<body><main><h1>{title}</h1>'
            f'<p class="vendor"><b>Locked copy: read-only, not signed</b></p>'
            f'<div class="bar {bar_class(model["verdict"])}" id="verdict">{_e(model["headline"])}</div>'
            f'<p class="vendor">Applitools status: {_e(model["vendor_status"])}</p>'
            f'<p class="vendor"><a href="#words">Words used in this record</a></p>'
            f'<p class="vendor" id="counts">{_e(model["counts_line"])}</p>'
            f'<p class="vendor" id="rehashed">{_e(rehash_line(*hashed, crops=tuple(crop_hashed), unchecked=unchecked[0]))}</p>'
            f'{unread}'
            + (f'<p class="problem" id="imageline">{_e(line)}</p>' if line else "")
            + f'{timeline}'
            f'<p class="vendor">Data fingerprint (SHA-256): <span class="mono">{fingerprint}</span>. '
            f'It is worked out from the data this copy was built from (the run, its notes and any unread notes)'
            f' and is not the SHA-256 of this file, which the sender gives separately. It proves nothing '
            f'on its own: whoever edits this file can change the printed value too.</p>'
            f'<details class="words" id="words" open><summary>Words used in this record</summary>'
            f'<dl class="words">{words}</dl></details>'
            f'</main></body></html>')
    return page.encode("utf-8")
