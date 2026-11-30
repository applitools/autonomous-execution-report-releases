"""What a rule set says about one run — the decision, never the rendering.

This module is the ONE place that knows how a reviewer's rule meets a register row.
`triage` owns the store and answers "what was filed"; `compare_model` owns the register and
answers "what was found"; the two key differently. Measured directly against the
shipped bundles, the signatures whose raw spelling is not the normalised spelling the register
keys on are a minority of each run, not the whole of it: 3 of 34 signatures on one run
(8.8%), 7 of 33 on one run (21.2%), 10 of 82 on another (12.2%), 2 of 58 on another
(3.4%). The spec's own §5.3 table reports 4/34, 8/33, 11/82 and 3/58 for the same bundles
(11.8%, 24.2%, 13.4%, 5.2%) -- measured against the register as it would be WITHOUT `build`'s
comparability gate, which reproduces all four exactly. Across both readings the exposure runs
~3-24%, never the total failure this docstring previously claimed.

Every one of those counts a POTENTIAL miss -- a signature the register would hold a row for
under some other spelling. What a raw join FAILS TO REACH on a given run is a different
number, because it depends on what that run's register actually holds. On one run the
register holds exactly one row, `('Availability', '', 'HTTP 404 (current)')`, which no
description-level signature can ever spell: all 34 are unreachable there, not 3.

one run cannot evidence a register-JOINING claim at all: all 18 of its comparisons are
HTTP 404 (`Not retrieved`), so `compare_model.build`'s comparability gate never runs
`_visual` and its register holds exactly one non-visual defect. Its 34 signatures are real
(carried as capture metadata on the gated comparisons), but there is only one defect for any
of them to join. One run is the bundle that actually exercises the join: at the defect
grain, moving from a raw-string join to this module's normalised one raises how many of its
82 defects a signature-shaped rule set can reach from 71 to 81 (also measured: one run
38->47 of 48, one run 25->32 of 33, another 20->24 of 25). The one defect every one of
those bundles still cannot reach is `compare_model`'s synthesised
`('Unclassified', '', 'cause not attributable')` key, minted for regions that carried no
description at all -- it names no change a rule could ever file, so no join, however
correct, can reach it.

Nothing here imports reportlab, opens an image or writes a file. A generator asks this
module a question and prints the answer; it never recomputes one.
"""
import compare_model as cm


def join_key(category, baseline, checkpoint):
    """The one identity a rule and a register row are compared in.

    `cm.normalise` is applied to BOTH sides at the point of comparison, which is the whole
    of the fix: a rule filed on the raw string `Color [A=255, R=255, G=255, B=255]` and a
    register row keyed on that colour's hex are the same finding, and under their own
    spellings they are two.

    The category is NOT normalised. It is a closed vocabulary term the payload itself
    supplies -- nine distinct values across every bundle measured (`ContentGraphic`,
    `ContentTextLong`, `ContentTextShort`, `FontColor`, `FontFamily`, `FontSize`,
    `HeadingRole`, `LayoutBackgroundColor`, `LayoutBorderStyle`), none of them
    colour-shaped, and `cm.normalise` changes none of the nine. There is nothing here for
    normalising to collapse, today. The real, measured consequence of leaving it alone:
    category whitespace is significant on the rule side -- a rule filed as `"FontColor "`
    never joins a register row filed as `"FontColor"`, because `triage.load_exclusions`
    does not strip it either. That fails CLOSED (the rule silently matches nothing, never
    the wrong thing), which is why it is left as a known, silent gap rather than patched
    here by normalising the category -- normalising it would also let two categories that
    happen to share a colour-shaped spelling collide into the same key.
    """
    return (str(category), cm.normalise(baseline), cm.normalise(checkpoint))


def entry_key(entry):
    """The join key of one stored exclusion entry (a dict from `triage.load_exclusions`)."""
    return join_key(entry.get("category", ""), entry.get("baseline", ""),
                    entry.get("checkpoint", ""))


def defect_key(defect):
    """The join key of one `compare_model.Defect`.

    Built from the defect's VALUES rather than from its own `defect_key` tuple, so that a
    later change to how the model composes that tuple cannot silently un-join every rule.
    """
    return join_key(defect.category, defect.baseline_value, defect.checkpoint_value)


def entry_keys(entry):
    """Every join key one entry matches: its own, plus the swapped arms when the entry
    opted in. `match_reversed` is per-rule and both rules in the real store set it."""
    keys = [entry_key(entry)]
    if entry.get("match_reversed"):
        k = keys[0]
        keys.append((k[0], k[2], k[1]))
    return keys
