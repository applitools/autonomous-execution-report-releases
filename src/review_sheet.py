"""A customer's review sheet, read as a labelled source of PageSpeed Insights scores.

The sheet is typed by hand: one row per page, an Original group and an EDS group, each Link | Performance |
Accessibility, with cells such as "72 mobile / 97 desktop" or "93 (Mobile)\\n80 (Desktop)". Those numbers are
the sheet's, read by PageSpeed Insights on the scan date; they are never ours and never mixed with a fetched reading.

The parser is STRICT. A number is kept only when the sheet names its form factor next to it. A bare "96", "99/99",
"-", "Failed run (executed multiple times)" or an empty cell is None, and `why` quotes the sheet's own words. A
parenthetical that is not a form word ("drop due to DM link addition") is the sheet's note, kept verbatim.

The CSV holds only the words "PSI ↗"; where they point lives in the xlsx (sheet rels). Those links ARE the stored
reports behind the sheet's numbers (pagespeed.web.dev/analysis/<slug>/<report id>?form_factor=...). A link is kept
only when its slug names this row's URL for that side; a link to another page's report is refused, with why.

load(csv_path, xlsx_path=None) -> {page path: {
    name, row, scan_date, source, note, path_why,
    original: {url, performance: CELL, accessibility: CELL, link, link_form, link_why},
    migrated: {...same...}}}
CELL = {mobile, desktop, text, why, note}

The page path is a11y_lane.page_path(original URL): host and ".html" dropped, the key the review page and the
accessibility lane use. read returns the same pages plus `skipped` rows and link counts; match compares a sheet
with a run's page paths and reports both unmatched sides.
"""

import csv
import posixpath
import re
import zipfile
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as ET

import a11y_lane

SIDES = ("original", "migrated")
METRICS = ("performance", "accessibility")
FORMS = ("mobile", "desktop")
_SIDE_WORDS = {"original": "original", "eds": "migrated", "migrated": "migrated"}
_SIDE_LABEL = {"original": "Original", "migrated": "EDS"}

_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
       "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
       "rel": "http://schemas.openxmlformats.org/package/2006/relationships"}
_RID = "{%s}id" % _NS["r"]


# --- one cell ---------------------------------------------------------------------------------------------------

_FORM_PAREN = re.compile(r"^\s*(mobile|desktop)\s*$", re.I)
_TOKEN = r"(\d+)\s*(?:(mobile|desktop)\b|\(\s*(mobile|desktop)\s*\))"
_CELL = re.compile(rf"^\s*{_TOKEN}(?:\s*[/,;\n]?\s*{_TOKEN})?\s*$", re.I)


def _quote(text):
    return "'" + " ".join(str(text).split()) + "'"


def _none(text, why, note=None):
    return {"mobile": None, "desktop": None, "text": text, "why": why, "note": note}


def parse_cell(text):
    """One score cell -> {mobile, desktop, text, why, note}. Numbers only with an explicit form word; else None and
    `why` quotes the sheet."""
    raw = "" if text is None else str(text)
    if not raw.strip():
        return _none(raw, "the sheet leaves this cell empty")
    notes = [m.group(1).strip() for m in re.finditer(r"\(([^()]*)\)", raw) if not _FORM_PAREN.match(m.group(1))]
    body = re.sub(r"\(([^()]*)\)", lambda m: m.group(0) if _FORM_PAREN.match(m.group(1)) else " ", raw)
    m = _CELL.match(body)
    q = _quote(raw)
    # A form named twice anywhere in the cell -- in a note too ("97 desktop (95 desktop on rerun)") -- is two
    # numbers for one form; which one is the score cannot be said, so neither is kept
    twice = [f for f in FORMS if len(re.findall(rf"\b{f}\b", raw, re.I)) > 1]
    if twice:
        return _none(raw, f"the sheet reads {q}, naming {twice[0]} twice")
    if not m:
        if not re.search(r"\d", raw):
            return _none(raw, f"the sheet reads {q}, not a score")
        if not re.search(r"mobile|desktop", raw, re.I):
            return _none(raw, f"the sheet reads {q} without saying mobile or desktop")
        return _none(raw, f"the sheet reads {q}, not a score with mobile or desktop for every number")
    g = m.groups()
    pairs = [(g[0], (g[1] or g[2]).lower())]
    if g[3] is not None:
        pairs.append((g[3], (g[4] or g[5]).lower()))
    if len(pairs) == 2 and pairs[0][1] == pairs[1][1]:
        return _none(raw, f"the sheet reads {q}, naming {pairs[0][1]} twice")
    if any(not 0 <= int(n) <= 100 for n, _ in pairs):
        return _none(raw, f"the sheet reads {q}; a score runs 0 to 100")
    out = _none(raw, None, "; ".join(notes) or None)
    for n, form in pairs:
        out[form] = int(n)
    missing = [f for f in FORMS if out[f] is None]
    if missing:
        out["why"] = f"the sheet gives no {missing[0]} score: {q}"
    return out


# --- the CSV ----------------------------------------------------------------------------------------------------

def _norm(s):
    return " ".join((s or "").split()).lower()


def _layout(rows):
    """Column indexes from the sheet's three header rows; ValueError naming what is missing."""
    h1 = next((i for i, r in enumerate(rows[:10]) if "original url" in map(_norm, r)), None)
    if h1 is None:
        raise ValueError("not a review sheet: no 'Original URL' header in the first 10 rows")
    head = [_norm(c) for c in rows[h1]]
    cols = {"page": head.index("page") if "page" in head else None,
            "original_url": head.index("original url"),
            "migrated_url": head.index("migrated url") if "migrated url" in head else None,
            "scan_date": next((j for j, c in enumerate(head) if "scan date" in c), None)}
    if cols["migrated_url"] is None:
        raise ValueError("not a review sheet: no 'Migrated URL' header")
    h3 = next((i for i in range(h1 + 1, min(h1 + 6, len(rows)))
               if {"link", "performance", "accessibility"} <= set(map(_norm, rows[i]))), None)
    if h3 is None:
        raise ValueError("not a review sheet: no 'Link | Performance | Accessibility' header row")
    group, side = rows[h3 - 1], None
    for j, word in enumerate(rows[h3]):
        if j < len(group) and _norm(group[j]):
            side = _SIDE_WORDS.get(_norm(group[j]))
        w = _norm(word)
        if side and w in ("link", *METRICS) and (side, w) not in cols:
            cols[(side, w)] = j
    for s in SIDES:
        for w in ("link", *METRICS):
            if (s, w) not in cols:
                raise ValueError(f"not a review sheet: no {_SIDE_LABEL[s]} '{w.title()}' column")
    return h3 + 1, cols


def _cell(row, j):
    return row[j] if j is not None and j < len(row) else ""


def _date(text):
    m = re.match(r"^\s*(\d{4}-\d{2}-\d{2})", text or "")
    return m.group(1) if m else None


def _slug(url):
    return re.sub(r"[^a-z0-9-]+", "-", (url or "").lower()).strip("-")


def _row(rownum, row, cols):
    o_url, m_url = _cell(row, cols["original_url"]).strip(), _cell(row, cols["migrated_url"]).strip()
    path = a11y_lane.page_path(o_url)
    date = _date(_cell(row, cols["scan_date"]))
    page = {"name": _cell(row, cols["page"]).strip() or None, "row": rownum, "scan_date": date,
            "source": f"PSI (review sheet, scanned {date})" if date else "PSI (review sheet, scan date not given)",
            "path_why": None}
    m_path = a11y_lane.page_path(m_url) if m_url else None
    if m_path and m_path != path:
        page["path_why"] = f"the sheet's migrated URL is on {m_path}, not {path}"
    notes = []
    for s, url in (("original", o_url), ("migrated", m_url)):
        side = {"url": url or None}
        for metric in METRICS:
            side[metric] = parse_cell(_cell(row, cols[(s, metric)]))
            if side[metric]["note"]:
                notes.append(f"{_SIDE_LABEL[s]} {metric}: {_quote(side[metric]['note'])}")
        text = _cell(row, cols[(s, "link")]).strip()
        side.update(link=None, link_form=None, link_text=text or None,
                    link_why="the sheet has no PSI link for this side" if not text else
                    f"the CSV holds the words {_quote(text)} but not where they point; no xlsx given")
        page[s] = side
    page["note"] = "; ".join(notes) or None
    return path, page


def _numbers(page):
    return sum(page[s][m][f] is not None for s in SIDES for m in METRICS for f in FORMS)


# --- the xlsx: hyperlinks only ----------------------------------------------------------------------------------

def _col_index(letters):
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


def _split_ref(ref):
    m = re.match(r"^([A-Z]+)(\d+)$", ref or "")
    return (_col_index(m.group(1)), int(m.group(2))) if m else (None, None)


def _expand(ref):
    """Every (row, col) a hyperlink's ref covers: "F4", or a range "F5:F7" (Excel links each cell in it)."""
    a, _, b = (ref or "").partition(":")
    (c1, r1), (c2, r2) = _split_ref(a), _split_ref(b or a)
    if None in (c1, r1, c2, r2):
        return []
    return [(r, c) for r in range(min(r1, r2), max(r1, r2) + 1) for c in range(min(c1, c2), max(c1, c2) + 1)]


def _rels(z, part):
    d, b = posixpath.split(part)
    name = posixpath.join(d, "_rels", b + ".rels")
    if name not in z.namelist():
        return {}
    root = ET.fromstring(z.read(name))
    return {r.get("Id"): r for r in root.findall("rel:Relationship", _NS)}


def _text(el):
    return "".join(t.text or "" for t in el.iter("{%s}t" % _NS["m"]))


def _xlsx(path):
    """(cells {(row, col): text}, links {(row, col): target}) from the workbook's first sheet."""
    with zipfile.ZipFile(path) as z:
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        first = wb.find("m:sheets/m:sheet", _NS)
        if first is None:
            raise ValueError(f"{path}: a workbook with no sheet")
        wrels = _rels(z, "xl/workbook.xml")
        part = posixpath.normpath(posixpath.join("xl", wrels[first.get(_RID)].get("Target")))
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            shared = [_text(si) for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", _NS)]
        sheet = ET.fromstring(z.read(part))
        cells = {}
        for c in sheet.iter("{%s}c" % _NS["m"]):
            col, row = _split_ref(c.get("r"))
            v = c.find("m:v", _NS)
            t = c.get("t")
            if t == "s" and v is not None:
                cells[(row, col)] = shared[int(v.text)]
            elif t == "inlineStr":
                cells[(row, col)] = _text(c.find("m:is", _NS))
            elif v is not None:
                cells[(row, col)] = v.text or ""
        srels = _rels(z, part)
        links, own = {}, set()
        for h in sheet.iter("{%s}hyperlink" % _NS["m"]):
            rel = srels.get(h.get(_RID))
            if rel is not None and rel.get("TargetMode") == "External":
                single = ":" not in (h.get("ref") or "")
                for cell in _expand(h.get("ref")):
                    if single or cell not in own:     # a cell's own link beats any range over it, in any order
                        links[cell] = rel.get("Target")
                    if single:
                        own.add(cell)
    return cells, links


def _attach_links(pages_by_row, rows, cols, xlsx_path):
    cells, links = _xlsx(xlsx_path)
    counts = {"found": 0, "mapped": 0, "refused": 0}
    link_cols = {cols[(s, "link")]: s for s in SIDES}
    for (rownum, col), target in sorted(links.items()):
        side = link_cols.get(col)
        if side is None or not re.match(r"^https://pagespeed\.web\.dev/analysis/", target or ""):
            continue
        counts["found"] += 1
        csv_row = rows[rownum - 1] if 0 < rownum <= len(rows) else []
        if cells.get((rownum, cols["original_url"]), "").strip() != _cell(csv_row, cols["original_url"]).strip():
            raise ValueError(f"the xlsx and the CSV are not the same sheet: row {rownum}'s Original URL differs")
        page = pages_by_row.get(rownum)
        if page is None:
            counts["refused"] += 1
            continue
        s = page[side]
        u = urlsplit(target)
        seg = u.path.split("/")
        slug = seg[2] if len(seg) > 2 else ""
        if slug != _slug(s["url"]):
            s["link_why"] = f"the sheet's PSI link here analyses {slug}, not this row's URL"
            counts["refused"] += 1
            continue
        form = (parse_qs(u.query).get("form_factor") or [None])[0]
        s.update(link=target, link_form=form if form in FORMS else None, link_why=None)
        counts["mapped"] += 1
    for page in pages_by_row.values():
        for s in SIDES:
            if page[s]["link"] is None and page[s]["link_why"] and page[s]["link_why"].startswith("the CSV holds"):
                page[s]["link_why"] = "the sheet has no PSI link for this side"
    return counts


# --- public -----------------------------------------------------------------------------------------------------

def read(csv_path, xlsx_path=None):
    """{"pages": {path: page}, "skipped": [{row, path, why}], "links": {found, mapped, refused} | None}."""
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    start, cols = _layout(rows)
    pages, skipped, by_row = {}, [], {}
    for i in range(start, len(rows)):
        url = _cell(rows[i], cols["original_url"]).strip()
        if not re.match(r"^https?://", url, re.I):
            continue
        path, page = _row(i + 1, rows[i], cols)
        kept = pages.get(path)
        if kept is None or _numbers(page) > _numbers(kept):
            if kept is not None:
                by_row.pop(kept["row"], None)
                skipped.append({"row": kept["row"], "path": path,
                                "why": f"a second row for {path}; row {page['row']} is kept"})
            pages[path] = page
            by_row[page["row"]] = page
        else:
            skipped.append({"row": page["row"], "path": path,
                            "why": f"a second row for {path}; row {kept['row']} is kept"})
    links = _attach_links(by_row, rows, cols, xlsx_path) if xlsx_path else None
    return {"pages": pages, "skipped": skipped, "links": links}


def load(csv_path, xlsx_path=None):
    """{page path: page} — see the module doc for the shape."""
    return read(csv_path, xlsx_path)["pages"]


def match(sheet, paths):
    """Which of a run's page paths the sheet has a row for, and which rows name no page of the run."""
    paths = list(dict.fromkeys(paths))
    return {"matched": [p for p in paths if p in sheet], "run_only": [p for p in paths if p not in sheet],
            "sheet_only": [p for p in sheet if p not in set(paths)]}
