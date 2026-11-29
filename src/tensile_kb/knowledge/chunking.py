"""Ordered page elements separate layout extraction from deterministic chunking."""

import hashlib
import itertools
import re
import sys
from contextlib import redirect_stdout
from dataclasses import dataclass

from tensile_kb.domain.models import RetrievalChunkContract

PDF_VERSION = "pymupdf_v1"
STANDARD_VERSION = "standards_yaml_v1"


@dataclass
class ParsedTable:
    caption: str
    rows: list[list[str]]
    footnote: str = ""

    def markdown(self):
        if not self.rows:
            return "\n".join(filter(None, [self.caption, self.footnote]))
        width = max(len(r) for r in self.rows)
        norm = [list(r) + [""] * (width - len(r)) for r in self.rows]
        rows = [norm[0], ["---"] * width, *norm[1:]]
        lines = ["| " + " | ".join(cell.replace("|", r"\|") for cell in row) + " |" for row in rows]
        return "\n".join(filter(None, [self.caption, *lines, self.footnote]))


@dataclass
class ParsedPage:
    page_no: int
    blocks: list[str | ParsedTable]


_HEADING = re.compile(
    r"(?:\d+(?:\.\d+)*\.?\s+\S.{0,100}|abstract|introduction|materials and methods|results(?: and discussion)?|discussion|conclusions?|references|摘要|引言|材料与方法|结果与讨论|结论)",
    re.IGNORECASE,
)


def make_chunk(source_id, version, index, content, origin, section, page, material, fulltext):
    content = content.strip()
    return RetrievalChunkContract(
        chunk_id=f"{source_id}::{version}::{index:04d}",
        source_id=source_id,
        chunk_index=index,
        chunker_version=version,
        content=content,
        origin_type=origin,
        section_path=section,
        page_no=page,
        material_class=material,
        fulltext_allowed=fulltext,
        content_sha256=hashlib.sha256(content.encode()).hexdigest(),
    )


def _windows(text, size, overlap):
    start = 0
    boundaries = [m.end() for m in re.finditer(r"\n+|[。！？]|[.!?](?=\s|$)", text)]
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            end = max((b for b in boundaries if start + overlap < b <= end), default=end)
        if part := text[start:end].strip():
            yield part
        if end == len(text):
            break
        start = end - overlap


def _elements(pages):
    """Yield prose sections and tables in reading order, carrying headings across pages."""
    section = None
    for page in pages:
        prose = []
        for block in page.blocks:
            if isinstance(block, ParsedTable):
                if prose:
                    yield page.page_no, section, "\n\n".join(prose)
                    prose.clear()
                yield page.page_no, section, block
            else:
                paragraph = []
                for line in block.strip().splitlines():
                    if _HEADING.fullmatch(line.strip()):
                        if paragraph:
                            prose.append(" ".join(paragraph))
                            paragraph.clear()
                        if prose:
                            yield page.page_no, section, "\n\n".join(prose)
                            prose.clear()
                        section = line.strip()
                    else:
                        paragraph.append(line.strip())
                if paragraph:
                    prose.append(" ".join(paragraph))
        if prose:
            yield page.page_no, section, "\n\n".join(prose)


def chunk_document(source_id, pages, material_class=None, *, max_chars=1000, overlap_chars=120):
    if not 0 <= overlap_chars < max_chars:
        raise ValueError("require 0 <= overlap_chars < max_chars")
    chunks = []
    for page, section, element in _elements(pages):
        if isinstance(element, ParsedTable):
            parts, origin = [element.markdown()], "parsed_table"
        else:
            parts, origin = _windows(element, max_chars, overlap_chars), "parsed_text"
        for part in parts:
            chunks.append(
                make_chunk(
                    source_id,
                    PDF_VERSION,
                    len(chunks),
                    part,
                    origin,
                    section,
                    page,
                    material_class,
                    True,
                )
            )
    return chunks


def _three_rule_tables(page):
    """Horizontal rules delimit header/body, not individual body rows. Recover rows
    from word baselines and column boundaries from header gaps inside those rules."""
    groups = {}
    for drawing in page.get_drawings():
        for item in drawing["items"]:
            if item[0] == "l" and abs(item[1].y - item[2].y) < 1.5 and abs(item[2].x - item[1].x) >= 40:
                x0, x1 = sorted((item[1].x, item[2].x))
                key = (round(x0 / 4) * 4, round(x1 / 4) * 4)
                groups.setdefault(key, set()).add((item[1].y + item[2].y) / 2)
            elif item[0] == "re":
                rect = item[1]
                if rect.height <= 3.0 and rect.width >= 40:
                    key = (round(rect.x0 / 4) * 4, round(rect.x1 / 4) * 4)
                    groups.setdefault(key, set()).add((rect.y0 + rect.y1) / 2)
    words = page.get_text("words")
    for (left, right), ys in groups.items():
        levels = sorted(ys)
        for top, middle, bottom in zip(levels, levels[1:], levels[2:]):
            lines = []
            inside = [
                w
                for w in words
                if left - 4 <= w[0] and w[2] <= right + 4 and top < (w[1] + w[3]) / 2 < bottom
            ]
            for w in sorted(inside, key=lambda w: (w[3], w[0])):
                if not lines or abs(lines[-1][0][3] - w[3]) > 2:
                    lines.append([])
                lines[-1].append(w)
            header_lines = [ln for ln in lines if ln[0][3] <= middle]
            body_lines = [ln for ln in lines if ln[0][3] > middle]
            if not header_lines or not body_lines:
                continue
            header = sorted(header_lines[0], key=lambda w: w[0])
            cuts = [(a[2] + b[0]) / 2 for a, b in itertools.pairwise(header) if b[0] - a[2] > 8]
            if not cuts:
                continue
            def _split(line, col_cuts):
                cells = [[] for _ in range(len(col_cuts) + 1)]
                for w in sorted(line, key=lambda w: w[0]):
                    cells[sum(w[0] > cut for cut in col_cuts)].append(w[4])
                return [" ".join(c) for c in cells]

            merged_header = [""] * (len(cuts) + 1)
            for hline in header_lines:
                for i, cell in enumerate(_split(hline, cuts)):
                    merged_header[i] = f"{merged_header[i]} {cell}".strip()
            rows = [merged_header, *(_split(bline, cuts) for bline in body_lines)]
            yield (left, top, right, bottom), rows


def _attach(blocks, box, above, pattern):
    neighbors = [
        (box.y0 - r.y1 if above else r.y0 - box.y1, i)
        for i, (r, t) in enumerate(blocks)
        if r.x1 >= box.x0 and r.x0 <= box.x1 and re.match(pattern, t, re.IGNORECASE)
    ]
    nearest = min((pair for pair in neighbors if 0 <= pair[0] <= 72), default=None)
    return blocks.pop(nearest[1])[1] if nearest else ""


def extract_pdf_pages_pymupdf(pdf_path):
    # Some PyMuPDF versions print import/layout notices on stdout. Keep CLI JSON clean.
    with redirect_stdout(sys.stderr):
        import fitz

        return _extract_pages(fitz, pdf_path)


def _extract_pages(fitz, pdf_path):
    pages = []
    with (
        fitz.open(stream=pdf_path, filetype="pdf")
        if isinstance(pdf_path, bytes)
        else fitz.open(pdf_path)
    ) as doc:
        for page in doc:
            detected = page.find_tables(vertical_strategy="text", horizontal_strategy="lines")
            tables = list(_three_rule_tables(page))
            for table in detected.tables:
                if any(fitz.Rect(box).intersects(table.bbox) for box, _ in tables):
                    continue
                rows = [
                    [(cell or "").replace("\n", " ") for cell in row] for row in table.extract()
                ]
                if rows:
                    tables.append((table.bbox, rows))
            blocks = [
                (fitz.Rect(b[:4]), b[4].strip())
                for b in page.get_text("blocks")
                if b[6] == 0 and b[4].strip()
            ]
            ordered = []
            for coords, rows in sorted(tables, key=lambda t: t[0][1]):
                box = fitz.Rect(coords)
                blocks = [(r, t) for r, t in blocks if not r.intersects(box)]

                ordered.append(
                    (
                        box,
                        ParsedTable(
                            _attach(blocks, box, True, r"(?:table|表)\s*\d"),
                            rows,
                            _attach(blocks, box, False, r"(?:notes?\s*[:：]|注\s*[:：]|\*)"),
                        ),
                    )
                )
            ordered.extend(blocks)
            ordered.sort(key=lambda b: (b[0].y0, b[0].x0))
            pages.append(ParsedPage(page.number + 1, [b for _, b in ordered]))
    return pages
