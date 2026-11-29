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


_CANONICAL_HEADING = re.compile(
    r"(?:abstract|introduction|background|experimental|materials and methods|methods|"
    r"results(?: and discussion)?|discussion|conclusions?|acknowledg(?:e)?ments?|references|appendix|"
    r"摘要|引言|前言|实验方法|材料与方法|试验材料与方法|结果与讨论|结果|讨论|结论|致谢|参考文献)",
    re.IGNORECASE,
)
_NUMBERED_HEADING = re.compile(
    r"(?:(?:\d+\.\d+(?:\.\d+)*\.?|\d+\.)\s+(?:[A-Z\u4e00-\u9fff]\S*)"
    r"|\d+\s+[\u4e00-\u9fff]\S*)(?:\s+\S+){0,9}"
)
_SENTENCE_END = re.compile(r"[.?!;。？！；]$")


def _is_heading(line: str) -> bool:
    text = line.strip()
    if not text or len(text) > 80 or _SENTENCE_END.search(text):
        return False
    return bool(_CANONICAL_HEADING.fullmatch(text) or _NUMBERED_HEADING.fullmatch(text))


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
                    if _is_heading(line):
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


def _extract_tokens_with_baseline(page):
    """Return word tokens as (x0, y0, x1, y1, baseline_y, text) using span typographic baselines."""
    spans = []
    for block in page.get_text("dict").get("blocks", ()):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            for span in line.get("spans", ()):
                bbox = span.get("bbox")
                origin = span.get("origin")
                if bbox and origin:
                    spans.append((bbox, origin[1]))

    tokens = []
    for w in page.get_text("words"):
        x0, y0, x1, y1, text = w[0], w[1], w[2], w[3], w[4]
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        baseline = None
        for (sx0, sy0, sx1, sy1), origin_y in spans:
            if sx0 - 1 <= cx <= sx1 + 1 and sy0 - 1 <= cy <= sy1 + 1:
                baseline = origin_y
                break
        tokens.append((x0, y0, x1, y1, y1 if baseline is None else baseline, text))
    return tokens


def _merge_wrapped_body_rows(raw_rows: list[list[str]]) -> list[list[str]]:
    """Merge single-column wrapped continuation lines into their owning logical table row."""
    merged: list[list[str]] = []
    for row in raw_rows:
        non_empty = [i for i, cell in enumerate(row) if cell]
        if not non_empty:
            continue
        if merged:
            prev = merged[-1]
            prev_non_empty = [i for i, cell in enumerate(prev) if cell]
            if len(non_empty) == 1 and len(prev_non_empty) >= 2:
                idx = non_empty[0]
                prev[idx] = f"{prev[idx]} {row[idx]}".strip()
                continue
            if len(prev_non_empty) == 1 and len(non_empty) >= 2:
                for i, cell in enumerate(row):
                    if cell:
                        prev[i] = f"{prev[i]} {cell}".strip()
                continue
        merged.append(list(row))
    return merged


def _dedupe_levels(ys: set[float], tol: float = 2.0) -> list[float]:
    levels: list[float] = []
    for y in sorted(ys):
        if not levels or y - levels[-1] > tol:
            levels.append(y)
    return levels


def _three_rule_tables(page):
    """Horizontal rules delimit header/body, not individual body rows. Recover non-overlapping
    tables using span baselines and merge wrapped header/body cells."""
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
    tokens = _extract_tokens_with_baseline(page)
    for (left, right), ys in groups.items():
        levels = _dedupe_levels(ys)
        i = 0
        while i + 2 < len(levels):
            top, middle, bottom = levels[i], levels[i + 1], levels[i + 2]
            inside = [
                t
                for t in tokens
                if left - 4 <= t[0] and t[2] <= right + 4 and top < (t[1] + t[3]) / 2 < bottom
            ]
            lines: list[list[tuple]] = []
            for tok in sorted(inside, key=lambda t: (t[4], t[0])):
                placed = False
                for line in lines:
                    ref_base = line[0][4]
                    ref_y0 = min(x[1] for x in line)
                    ref_y1 = max(x[3] for x in line)
                    overlap = min(ref_y1, tok[3]) - max(ref_y0, tok[1])
                    min_h = max(min(ref_y1 - ref_y0, tok[3] - tok[1]), 1e-6)
                    if abs(tok[4] - ref_base) <= 3.0 or overlap >= 0.5 * min_h:
                        line.append(tok)
                        placed = True
                        break
                if not placed:
                    lines.append([tok])
            lines.sort(key=lambda ln: min(t[4] for t in ln))
            header_lines = [ln for ln in lines if min(t[4] for t in ln) <= middle]
            body_lines = [ln for ln in lines if min(t[4] for t in ln) > middle]
            if not header_lines or not body_lines:
                i += 1
                continue
            header = sorted(header_lines[0], key=lambda t: t[0])
            cuts = [(a[2] + b[0]) / 2 for a, b in itertools.pairwise(header) if b[0] - a[2] > 8]
            if not cuts:
                i += 1
                continue

            def _split(line, col_cuts):
                cells = [[] for _ in range(len(col_cuts) + 1)]
                for t in sorted(line, key=lambda item: item[0]):
                    cells[sum(t[0] > cut for cut in col_cuts)].append(t[5])
                return [" ".join(c) for c in cells]

            merged_header = [""] * (len(cuts) + 1)
            for hline in header_lines:
                for col_i, cell in enumerate(_split(hline, cuts)):
                    merged_header[col_i] = f"{merged_header[col_i]} {cell}".strip()
            body_rows = _merge_wrapped_body_rows([_split(bline, cuts) for bline in body_lines])
            if not body_rows:
                i += 1
                continue
            yield (left, top, right, bottom), [merged_header, *body_rows]
            i += 3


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
