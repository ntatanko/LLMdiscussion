"""Markdown output document -> styled PDF (WeasyPrint)."""
from __future__ import annotations

import html
import multiprocessing
import os
import re
import time
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path


class PdfUnavailable(RuntimeError):
    pass


CSS = """
@page { size: A4; margin: 18mm 16mm 20mm;
  @bottom-right { content: counter(page) " / " counter(pages); font-size: 8.5pt; color: #888; }
  @bottom-left { content: string(doctitle); font-size: 8.5pt; color: #888; } }
html { font-family: "DejaVu Sans", "Noto Sans", Helvetica, Arial, sans-serif; font-size: 10pt;
  line-height: 1.45; color: #1d1d1b; }
.meta { border-bottom: 1.5pt solid #4a5bd4; padding-bottom: 6pt; margin-bottom: 14pt; }
.meta .chat { font-size: 15pt; font-weight: 700; string-set: doctitle content(); }
.meta .sub { color: #666; font-size: 8.5pt; margin-top: 3pt; }
h1 { font-size: 16pt; margin: 0 0 8pt; } h2 { font-size: 13pt; margin: 14pt 0 6pt; color: #2c3790; }
h3 { font-size: 11pt; margin: 12pt 0 4pt; } h2, h3 { break-after: avoid; }
p, li { orphans: 3; widows: 3; } ul, ol { padding-left: 16pt; } li { margin: 2pt 0; }
code { font-family: "DejaVu Sans Mono", monospace; font-size: 8.8pt; background: #f3f3ef; padding: 0 2pt; }
pre { background: #f3f3ef; padding: 6pt 8pt; border-radius: 3pt; white-space: pre-wrap; font-size: 8.5pt; }
pre code { background: none; padding: 0; }
table { border-collapse: collapse; width: 100%; margin: 6pt 0; font-size: 9pt; }
th, td { border: 0.6pt solid #ccc; padding: 3pt 5pt; text-align: left; vertical-align: top; }
th { background: #f1f1ee; } blockquote { border-left: 2pt solid #ccc; margin: 6pt 0; padding-left: 8pt; color: #555; }
"""


def render_pdf(markdown_text: str, theme: dict, out: Path) -> Path:
    try:
        import markdown
        from weasyprint import HTML
    except (ImportError, OSError) as e:  # OSError: missing pango system libraries
        raise PdfUnavailable(
            "PDF export needs WeasyPrint and its system libraries. It works out of the box in the "
            f"Docker container; for the local server install Pango "
            f"(macOS: `brew install pango`, Debian/Ubuntu: `apt install libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0`). ({e})"
        ) from e

    text = re.sub(r"^<!--.*?-->\s*", "", markdown_text, flags=re.S)  # older files start with a 'written by' comment
    body = markdown.markdown(text, extensions=["tables", "fenced_code", "sane_lists"])
    doc = f"""<!doctype html><html><head><meta charset="utf-8"><style>{CSS}</style></head><body>
<div class="meta"><div class="chat">{html.escape(theme.get('title', ''))}</div>
<div class="sub">{time.strftime('%Y-%m-%d')}</div></div>
{body}</body></html>"""
    def no_fetch(url, *a, **k):  # model-written HTML must not pull in remote or local resources
        raise ValueError(f"blocked resource: {url[:80]}")

    HTML(string=doc, url_fetcher=no_fetch).write_pdf(str(out))
    return out


WORKERS = 4  # PDFs rendered at the same time


def render_many(jobs: list[tuple[str, Path]], theme: dict) -> Iterator[Path]:
    """Render (markdown, output path) pairs, yielding each path when its PDF is ready (in any order).
    Rendering is pure CPU work, so several documents go to separate processes, the longest first."""
    if len(jobs) < 2:
        for text, out in jobs:
            yield render_pdf(text, theme, out)
        return
    info = {"title": theme.get("title", "")}
    # spawn: the server has threads, and a fork of it could hang
    pool = ProcessPoolExecutor(min(WORKERS, len(jobs), os.cpu_count() or 1), mp_context=multiprocessing.get_context("spawn"))
    try:
        todo = [pool.submit(render_pdf, text, info, out) for text, out in sorted(jobs, key=lambda j: -len(j[0]))]
        for f in as_completed(todo):
            yield f.result()
    finally:  # also when the download is given up: what hasn't started is dropped
        pool.shutdown(wait=True, cancel_futures=True)
