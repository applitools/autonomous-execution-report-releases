"""Refresh measurement evidence without rebuilding the served review's other findings."""
import copy
import json
import os
import shutil

import demo_page as dp
import triage_reach


# the words when the setting a page was built with is not one the page offers (no env dir to read)
BUILT_SETTING_UNREADABLE = ("The WCAG setting this review was built with could not be read, so the default "
                            "(WCAG 2.2 AA + best practice) applies.")


def _wcag(data, env_dir):
    """(setting, storeError) for a refresh: the pair's STORED setting when there is an env dir to read it from;
    else the setting the page was built with, carrying the build's own store note forward."""
    run = data.get('run') or {}
    if env_dir:
        return dp.stored_wcag(env_dir, run.get('prod') or '', run.get('mig') or '')
    w = (data.get('a11y') or {}).get('wcag') or {}
    s = w.get('setting')
    if s is not None and dp.wl.normal(s) != s:
        return None, BUILT_SETTING_UNREADABLE
    return s, w.get('storeError')


def refresh(data, readings, bundle, psi_file=None, env_dir=None, readings_sha=None):
    """The served review's data with its measurements rebuilt from `readings` (the readings file's doc). `readings_sha`:
    the sha256 of that file's bytes (demo_page.speed_doc_and_sha), recorded as the build records it -- None
    when not known, which the WCAG Apply self-check reads as a mismatch (the safe direction)."""
    data = copy.deepcopy(data)
    run_id = data['run']['id']
    if run_id != bundle['run']['result']['id']:
        raise ValueError('Measurement refresh must use the served run')
    # Numeric IDs are internal array positions. Stable issue refs and unrelated evidence stay unchanged.
    kept = [x for x in data['issues'] if x.get('source') != dp.A11Y]
    ids = {x['id']: i for i, x in enumerate(kept)}
    def remap(values):
        return [ids[i] for i in values if i in ids]
    for i, x in enumerate(kept):
        x['id'] = i
    data['issues'] = kept
    for p in data['pages']:
        for key in ('issues', 'allIssues'):
            if key in p:
                p[key] = remap(p[key])
        for source in p['sources'].values():
            source['issues'] = remap(source.get('issues', []))
        p['sources']['a11y'] = {'ran': False, 'compared': None, 'issues': [], 'check': None}
        p.pop('a11yBoxed', None)
        for shot in p['shots'].values():
            for side in ('prod', 'mig'):
                arm = shot.get(side)
                if not isinstance(arm, dict):
                    continue
                arm.pop('a11yAreas', None)
                for key in ('regions', 'textAreas', 'linkAreas'):
                    for area in arm.get(key) or []:
                        if 'issues' in area:
                            area['issues'] = remap(area['issues'])
    expected = dp.a11y_expected(bundle)
    data['speed'] = dp.attach_speed(data['pages'], readings, run_id)
    # WCAG setting: the pair's stored setting (the build's with no env dir), and its note
    wcag, store_error = _wcag(data, env_dir)
    data['a11y'] = dp.attach_a11y(data['pages'], readings, run_id, data['issues'], expected=expected, wcag=wcag)
    dp.stamp_wcag(data['a11y'], data['run']['prod'], data['run']['mig'], store_error)
    dp.stamp_readings_sha(data['a11y'], readings_sha)
    new = [x for x in data['issues'] if x.get('source') == dp.A11Y]
    dp.stable_ids(new)
    for x in new:
        x['type'] = str(x['text']).split(':', 1)[0].strip() or 'Accessibility'
    # triage panel §6: the rebuilt a11yAreas get their box ids again, as write stamps them
    triage_reach.annotate(data)
    for p in data['pages']:
        p.update(dp.reading(p))
    review = (data.get('perfSheet') or {}).get('review')
    # Reuse the stored sheet rather than reopening a user file that may have changed.
    original = dp.rsheet.read
    try:
        if review is not None:
            dp.rsheet.read = lambda *_a, **_k: copy.deepcopy(review)
        data['perfSheet'] = dp.perf_view(data['pages'], readings, run_id, bundle,
            data['run']['prod'], data['run']['mig'], psi_file=psi_file,
            sheet_csv='stored-review' if review is not None else None, wcag=wcag)
    finally:
        dp.rsheet.read = original
    return data


def write(data, source_dir, out_dir):
    """Stage the unchanged assets and fresh HTML/CSVs; the server atomically swaps the directory."""
    os.makedirs(out_dir, exist_ok=True)
    shutil.copytree(os.path.join(source_dir, 'img'), os.path.join(out_dir, 'img'))
    shutil.copy2(os.path.join(source_dir, 'notes-targets.json'), os.path.join(out_dir, 'notes-targets.json'))
    # notes-kept.json is deliberately not copied: _swap_in moves its latest version at publication time.
    # Final review #13: the record of the link issues shown goes with the page, so the served
    # page still names its run's link store (link_store_digest) and Save locked copy can say the link check changed
    seen = os.path.join(source_dir, dp.link_seen.FILE)
    if os.path.exists(seen):
        shutil.copy2(seen, os.path.join(out_dir, dp.link_seen.FILE))
    dp.write_csvs(data, out_dir)
    data['csv'] = {}
    for name in ('pages.csv', 'issues.csv'):
        with open(os.path.join(out_dir, name), newline='') as f:
            data['csv'][name] = f.read()
    if dp.has_ext(data):
        data['csvExt'] = dp.csvs_for_sources(data, (*dp.SOURCE_KEYS, dp.EXT))
    with open(dp.TEMPLATE) as f:
        template = f.read()
    data['run']['template'] = dp.template_sha(template)
    data['build'] = dp._build_stamp(data['run']['template'])
    with open(os.path.join(out_dir, 'index.html'), 'w') as f:
        f.write(dp.embed(template, data))
