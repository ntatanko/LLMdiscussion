"""Convert documents to Markdown, so models get their text instead of a binary file or raw markup.

Word, PowerPoint and Excel files are converted when they are uploaded (the models can't read them
otherwise). HTML and PDF only on request: an HTML file may be code to review, and a pasted PDF
already goes into prompts as text.

context/X.docx becomes context/X.docx.md, and the original moves to originals/X.docx, next to
context/. Originals are not listed, not pasted and not copied into a model's turn folder.
"""
from __future__ import annotations

import re
import zipfile
from pathlib import Path

ORIGINALS = "originals"
OFFICE = {".docx", ".pptx", ".xlsx", ".xlsm"}
ON_REQUEST = {".html", ".htm", ".pdf"}
OLD_OFFICE = {".doc": ".docx", ".ppt": ".pptx", ".xls": ".xlsx"}
MAX_CHARS = 2_000_000
MAX_UNZIPPED = 500 * 1024 * 1024


class CantConvert(Exception):
    """Shown to the user; the file stays as it was."""


def can_convert(name: str) -> bool:
    return Path(name).suffix.lower() in OFFICE | ON_REQUEST


def to_markdown(path: Path, name: str = "") -> str:
    """The file's text as Markdown, with a first line saying where it came from."""
    name = name or path.name
    ext = Path(name).suffix.lower()
    try:
        if ext in OFFICE:
            with zipfile.ZipFile(path) as z:
                if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED:
                    raise CantConvert(f"{name}: too big to convert")
        text, left_out = _CONVERTERS[ext](path)
    except CantConvert:
        raise
    except KeyError:
        raise CantConvert(f"{name}: can't convert this file type") from None
    except zipfile.BadZipFile:
        raise CantConvert(f"{name}: not a valid {ext} file (damaged, or protected with a password)") from None
    except Exception as e:  # noqa: BLE001  any parser error: keep the original, tell the user
        raise CantConvert(f"{name}: could not be converted ({type(e).__name__}: {str(e)[:200]})") from e
    text = re.sub(r"[ \t]+\n", "\n", text.replace("\r\n", "\n").replace("\xa0", " "))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not re.search(r"\w", text):
        raise CantConvert(f"{name}: no text found in it (a scan or only pictures?)")
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + "\n\n[... cut here: the file is too long ...]"
    note = f"Converted from {name}." + (f" Left out: {left_out}." if left_out else "")
    return f"<!-- {note.replace('--', '- -')} -->\n\n{text}\n"


def _count(n: int, what: str) -> str:
    return f"{n} {what}{'' if n == 1 else 's'}" if n else ""


def _html_to_md(html: str) -> tuple[str, int]:
    from bs4 import BeautifulSoup
    from markdownify import markdownify

    soup = BeautifulSoup(html, "html.parser")
    for el in soup(["script", "style", "noscript", "template", "head", "svg", "iframe"]):
        el.decompose()
    images = soup.find_all("img")
    for im in images:  # the picture itself is lost (and a data: URL would be huge): keep its description
        alt = " ".join((im.get("alt") or "").split())
        im.replace_with(f"[image: {alt}]" if alt else "[image]")
    for cell in soup.find_all(["td", "th"]):
        for s in cell.find_all(string=lambda t: "|" in t):
            if s.find_parent(["td", "th"]) is cell:  # once, also in a table inside a table
                s.replace_with(s.replace("|", "\\|"))
    for a in soup.find_all("a"):
        if (a.get("href") or "").startswith(("data:", "javascript:", "#")) or not a.get("href"):
            a.unwrap()  # table-of-contents jumps and the like: only the text matters
    return markdownify(str(soup), heading_style="ATX", bullets="-", table_infer_header=True,
                       escape_underscores=False, escape_asterisks=False), len(images)


def _html(path: Path) -> tuple[str, str]:
    from bs4 import UnicodeDammit

    raw = path.read_bytes()
    text, n = _html_to_md(UnicodeDammit(raw, ["utf-8"]).unicode_markup or raw.decode(errors="replace"))
    return text, _count(n, "image")


def _docx(path: Path) -> tuple[str, str]:
    import mammoth

    with path.open("rb") as f:
        html = mammoth.convert_to_html(f, convert_image=mammoth.images.img_element(lambda im: {"src": ""})).value
    text, n = _html_to_md(html)
    return text, _count(n, "image")


def _cell(v) -> str:
    return " ".join(str(v).split()).replace("|", "\\|")


def _table(rows: list[list[str]]) -> str:
    """A Markdown table; empty rows and columns are dropped."""
    rows = [r for r in rows if any(r)]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    keep = [i for i in range(width) if any(r[i] for r in rows)]
    lines = ["| " + " | ".join(r[i] for i in keep) + " |" for r in rows]
    return "\n".join([lines[0], "|" + "---|" * len(keep), *lines[1:]])


def _xlsx(path: Path) -> tuple[str, str]:
    import datetime

    from openpyxl import load_workbook

    def show(v, formula) -> str:
        if v is None:  # a formula saved without its result: the formula is better than nothing
            return _cell(formula) if isinstance(formula, str) else ""
        if isinstance(v, datetime.datetime) and v.time() == datetime.time():
            v = v.date()
        if isinstance(v, float):
            v = f"{v:.12g}"  # 0.1 + 0.2 is 0.3 for the reader
        return _cell(v)
    values, formulas = (load_workbook(path, read_only=True, data_only=d) for d in (True, False))
    out, charts, size = [], 0, 0
    try:
        for ws in values.worksheets:
            rows = []
            for vs, fs in zip(ws.iter_rows(values_only=True), formulas[ws.title].iter_rows(values_only=True)):
                row = [show(v, f) for v, f in zip(vs, fs)]
                while row and not row[-1]:
                    row.pop()
                if row:
                    rows.append(row)
                    size += sum(map(len, row))
                if size > MAX_CHARS:
                    break
            hidden = " (hidden sheet)" if ws.sheet_state != "visible" else ""
            out.append(f"## Sheet: {ws.title}{hidden}\n\n{_table(rows) or '(empty)'}")
            if size > MAX_CHARS:
                break
        charts = len(values.chartsheets)
    finally:
        values.close()
        formulas.close()
    if all(o.endswith("(empty)") for o in out):
        return "", ""
    return "\n\n".join(out), "charts, images, formatting" if not charts else "chart sheets, charts, images, formatting"


def _pptx(path: Path) -> tuple[str, str]:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    pictures = charts = 0

    def walk(shapes, title):
        nonlocal pictures, charts
        for sh in shapes:
            if title is not None and sh.shape_id == title.shape_id:
                continue
            if sh.shape_type == MSO_SHAPE_TYPE.GROUP:
                yield from walk(sh.shapes, None)
            elif getattr(sh, "has_table", False) and sh.has_table:
                yield _table([[_cell(c.text) for c in r.cells] for r in sh.table.rows])
            elif getattr(sh, "has_chart", False) and sh.has_chart:
                charts += 1
                yield "[chart]"
            elif sh.shape_type == MSO_SHAPE_TYPE.PICTURE:
                pictures += 1
                yield "[image]"
            elif sh.has_text_frame:
                ps = [("  " * p.level, " ".join(p.text.split())) for p in sh.text_frame.paragraphs if p.text.strip()]
                yield ps[0][1] if len(ps) == 1 else "\n".join(f"{ind}- {t}" for ind, t in ps)
    out = []
    for i, slide in enumerate(Presentation(str(path)).slides, 1):
        title = slide.shapes.title
        head = " ".join(title.text_frame.text.split()) if title is not None else ""
        parts = [f"## Slide {i}" + (f": {head}" if head else ""), *walk(slide.shapes, title)]
        if slide.has_notes_slide and (tf := slide.notes_slide.notes_text_frame) is not None and tf.text.strip():
            parts.append("Speaker notes: " + " ".join(tf.text.split()))
        out.append("\n\n".join(p for p in parts if p))
    if not any(re.search(r"\w", o.split("\n", 1)[-1] if "\n" in o else o.partition(": ")[2]) for o in out):
        return "", ""
    return "\n\n".join(out), ", ".join(x for x in (_count(pictures, "image"), _count(charts, "chart")) if x)


def _pdf(path: Path) -> tuple[str, str]:
    from pypdf import PdfReader

    pages = [(pg.extract_text() or "").strip() for pg in PdfReader(str(path)).pages]
    if sum(map(len, pages)) < 20 * len(pages):
        raise CantConvert(f"{path.name}: almost no text in it. It looks like a scan, which needs text recognition (OCR) first")
    return "\n\n".join(f"## Page {i}\n\n{t}" for i, t in enumerate(pages, 1) if t), "images and drawings"


_CONVERTERS = {".docx": _docx, ".pptx": _pptx, ".xlsx": _xlsx, ".xlsm": _xlsx,
               ".html": _html, ".htm": _html, ".pdf": _pdf}


# ---------- files in a chat or project folder ----------

def original_of(base: Path, rel: str) -> str | None:
    """context/X.docx.md -> originals/X.docx, if that original was kept."""
    if not (rel.startswith("context/") and rel.endswith(".md")):
        return None
    o = f"{ORIGINALS}/{rel.removeprefix('context/').removesuffix('.md')}"
    return o if can_convert(o) and (base / o).is_file() else None


def convert_in_place(base: Path, rel: str, before=lambda dest: None) -> str:
    """Turn context/X.docx into context/X.docx.md and move X.docx to originals/. Returns the new path.
    before(path) is called for each file about to be replaced."""
    src = base / rel
    text = to_markdown(src)
    new = src.with_name(src.name + ".md")
    keep = base / ORIGINALS / rel.removeprefix("context/")
    if new.is_dir() or keep.is_dir():
        raise CantConvert(f"{src.name}: there is already a folder with the name of the converted file")
    keep.parent.mkdir(parents=True, exist_ok=True)
    for f in (new, keep):
        before(f)
    new.write_text(text, encoding="utf-8")
    src.replace(keep)
    return f"{rel}.md"
