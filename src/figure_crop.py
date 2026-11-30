"""The crop-and-scale measurement both records share.

Cropping a capture to a finding is a RENDER act, but it is the same render act in both
documents: the execution record binds the result into PDF flowables, the triage page
binds it into a <figure>. Two copies of it would drift, and then one record would
illustrate a finding with a picture the other does not — which is the same class of defect
as a caption and a figure sourced from different scopes.

So the measurement lives here, once, and imports no PDF-rendering library and emits no
HTML. What it returns is a written crop and the facts needed to say where it came from;
what a caller does with that is the caller's business.

Selection is NOT here. Which occurrence a defect is illustrated by is `compare_report.
figure_source`, and it stays there: this module crops the rectangle it is handed.
"""
import os
from dataclasses import dataclass

import execution_report as er


@dataclass
class FigureCrop:
    """A written crop, and the chain that makes it evidence rather than decoration."""
    #: Where the crop was written. Derived — it carries no digest of its own.
    path: str
    #: (left, top, right, bottom) in SOURCE pixels, so the cut is reproducible.
    box: tuple
    #: (width, height) of the source image in pixels.
    source_size: tuple
    #: SHA-256 of the SOURCE bytes, recomputed at build time. The crop is derived, so
    #: this is what the record can vouch for.
    source_digest: str
    #: `verify_screenshot`'s verdict sentence. It is written for the PDF and names the
    #: PDF's Screen index, so a caller with no Screen index must write its own sentence
    #: from `source_digest` rather than print this. See Review Focus 5.
    note: str
    #: (width, height) the crop should be DRAWN at, in the caller's units.
    display_size: tuple
    #: `display_size` as a fraction of the crop's own pixel size.
    scale: float


@dataclass
class FigureDeclined:
    """No crop, and which kind of no. The kinds are not interchangeable: callers print
    different things for them, and one of them (`no-box`) must never borrow the
    regions-reported-but-no-rectangle sentence, which makes a different claim."""
    reason: str
    #: "no-image" | "unverified" | "no-box" | "error"
    kind: str


def write_crop(source, box, directory, stem):
    """Cut `box` from `source` into `directory`, returning the written path.

    The crop is DERIVED, so it is written beside the record rather than pretending to be
    one of Applitools' stored screens: the source is what carries a digest, and the
    caller prints that digest and this box so the cut is reproducible.

    Moved here from `compare_report` so both records cut the same way; re-exported there
    under the name its callers and tests already use.
    """
    from PIL import Image as PILImage
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"{stem}.png")
    with PILImage.open(source) as im:
        im.convert("RGB").crop(box).save(path)
    return path


def crop_for_finding(*, image, digest, region, directory, stem,
                     max_w, max_h, max_aspect, min_w=0.0, max_h_tall=None,
                     capture="diff", pad=er.CROP_PAD, margin_frac=0.5):
    """Crop `image` to `region` and say how large to draw it.

    `max_aspect` is shared between the two records deliberately: it is what decides the
    crop BOX, so passing the same value is what makes both documents illustrate a finding
    with the same picture. `max_h`, `min_w` and `max_h_tall` are the caller's own page
    budget and are not shared — a browser has a scrollbar and needs no height clamp.

    Returns `FigureCrop` or `FigureDeclined`. It does not raise: a bad image must not kill
    a record, and the caller decides whether a decline is worth a sentence.
    """
    if not image or not os.path.exists(image):
        return FigureDeclined("no comparison image on disk for this occurrence",
                              "no-image")

    try:
        # The SOURCE is what carries a digest; the crop is derived from it. Re-hash
        # BEFORE cutting, so a figure is never cropped out of an image the record cannot
        # vouch for. Verification sits INSIDE this try along with the crop itself: a
        # path that exists but cannot be read (a directory, a permission-denied file)
        # must decline, not raise past the helper.
        shot = {"capture": capture, "path": image, "file": image, "export_sha256": digest}
        verified_file, note = er.verify_screenshot(shot)
        if not verified_file or shot.get("digest_verdict") == "mismatch":
            return FigureDeclined(note, "unverified")

        from PIL import Image as PILImage
        with PILImage.open(image) as im:
            iw, ih = im.size
        box = er.crop_box(region, (iw, ih), pad=pad, max_aspect=max_aspect, margin_frac=margin_frac)
        if not box:
            return FigureDeclined(
                "the rectangle for this occurrence carries no geometry to crop to",
                "no-box")
        path = write_crop(image, box, directory, stem)
        cw, ch = box[2] - box[0], box[3] - box[1]
        dw, dh, scale = er.screen_size(cw, ch, max_w, max_h=max_h)
        if min_w and max_h_tall and dw < min_w:
            # Height is binding and the crop has already been clamped about the finding
            # (crop_box's max_aspect), so the region genuinely covers most of its
            # capture. Give it the height rather than print evidence too small to read.
            dw, dh, scale = er.screen_size(cw, ch, max_w, max_h=max_h_tall)
    except Exception as exc:                 # a bad image must not kill the record
        return FigureDeclined(str(exc) or exc.__class__.__name__, "error")

    return FigureCrop(path=path, box=box, source_size=(iw, ih),
                      source_digest=shot.get("computed_sha256"), note=note,
                      display_size=(dw, dh), scale=scale)
