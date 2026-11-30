"""Ordered page elements separate layout extraction from deterministic chunking."""

import hashlib
import itertools
import re
import statistics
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
    r"(?:\d+\s+)?(?:abstract|introduction|background|experimental|materials and methods|methods|"
    r"results(?: and discussion)?|discussion|conclusions?|acknowledg(?:e)?ments?|references|appendix|"
    r"摘要|引言|前言|实验方法|材料与方法|试验材料与方法|结果与讨论|结果|讨论|结论|致谢|参考文献)",
    re.IGNORECASE,
)
_DOTTED_HEADING = re.compile(
    r"(?:\d+\.\d+(?:\.\d+)*\.?|\d+\.)\s+[A-Z\u4e00-\u9fff]\S*(?:\s+\S+){0,9}"
)
_BARE_CJK_HEADING = re.compile(
    r"\d+\s+(?:摘要|引言|前言|绪论|背景|实验|实验方法|试验方法|材料与方法|试验材料与方法|"
    r"测试方法|结果|讨论|结果与讨论|试验结果|试验结果与分析|分析与讨论|结论|小结|展望|致谢|参考文献|附录)"
)
_SENTENCE_END = re.compile(r"[.?!;。？！；]$")
_CAPTION_RE = re.compile(r"(?:table|tab\.|表)\s*\d", re.IGNORECASE)
_FOOTNOTE_RE = re.compile(r"(?:notes?\s*[:：]|注\s*[:：]|\*)", re.IGNORECASE)


def _is_heading(line: str) -> bool:
    text = line.strip()
    if not text or len(text) > 80 or _SENTENCE_END.search(text):
        return False
    return bool(
        _CANONICAL_HEADING.fullmatch(text)
        or _DOTTED_HEADING.fullmatch(text)
        or _BARE_CJK_HEADING.fullmatch(text)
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


def _extract_tokens_and_lines(fitz, page):
    """Return word tokens with span baselines and individual text lines with block IDs."""
    spans = []
    text_lines = []
    for block_idx, block in enumerate(page.get_text("dict").get("blocks", ())):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            parts = []
            for span in line.get("spans", ()):
                bbox = span.get("bbox")
                origin = span.get("origin")
                if bbox and origin:
                    spans.append((bbox, origin[1]))
                if span.get("text"):
                    parts.append(span["text"])
            line_text = "".join(parts).strip()
            if line_text and line.get("bbox"):
                text_lines.append((fitz.Rect(line["bbox"]), line_text, block_idx))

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
    return tokens, text_lines


def _merge_wrapped_body_rows(
    body_entries: list[tuple[float, float, float, list[str]]],
) -> list[list[str]]:
    """Merge wrapped single-column continuation lines using vertical layout evidence while
    preserving independent sparse rows (e.g. a specimen with a missing measurement)."""
    if not body_entries:
        return []
    heights = [max(y1 - y0, 1.0) for _, y0, y1, _ in body_entries]
    med_h = statistics.median(heights)
    full_steps = [
        body_entries[k][0] - body_entries[k - 1][0]
        for k in range(1, len(body_entries))
        if (
            sum(bool(c) for c in body_entries[k - 1][3]) >= 2
            and sum(bool(c) for c in body_entries[k][3]) >= 2
        )
        or (body_entries[k][1] - body_entries[k - 1][2]) > 0.65 * med_h
    ]
    typical_step = statistics.median(full_steps) if full_steps else None

    def _is_tight_continuation(prev_entry, cur_entry, next_full_entry) -> bool:
        prev_base, _, prev_y1, _ = prev_entry
        cur_base, cur_y0, _, _ = cur_entry
        v_gap = cur_y0 - prev_y1
        base_step = cur_base - prev_base
        if v_gap > 0.65 * med_h:
            return False
        if typical_step is not None:
            return base_step <= 0.85 * typical_step
        if next_full_entry is not None:
            next_step = next_full_entry[0] - cur_base
            return next_step > 0 and base_step <= 0.85 * next_step
        # Insufficient inter-row spacing evidence: keep independent row rather than merging.
        return False

    merged_rows: list[list[str]] = []
    merged_meta: list[tuple[float, float, float, list[str]]] = []
    for idx, entry in enumerate(body_entries):
        base_y, y0, y1, row = entry
        non_empty = [i for i, cell in enumerate(row) if cell]
        if not non_empty:
            continue
        next_full = next(
            (e for e in body_entries[idx + 1 :] if sum(bool(c) for c in e[3]) >= 2),
            None,
        )
        if merged_rows:
            prev_row = merged_rows[-1]
            prev_entry = merged_meta[-1]
            prev_non_empty = [i for i, cell in enumerate(prev_row) if cell]
            if (
                len(non_empty) == 1
                and len(prev_non_empty) >= 2
                and _is_tight_continuation(prev_entry, entry, next_full)
            ):
                col = non_empty[0]
                prev_row[col] = f"{prev_row[col]} {row[col]}".strip()
                merged_meta[-1] = (base_y, prev_entry[1], max(prev_entry[2], y1), prev_row)
                continue
            if (
                len(prev_non_empty) == 1
                and len(non_empty) >= 2
                and _is_tight_continuation(prev_entry, entry, next_full)
            ):
                for col, cell in enumerate(row):
                    if cell:
                        prev_row[col] = f"{prev_row[col]} {cell}".strip()
                merged_meta[-1] = (base_y, prev_entry[1], max(prev_entry[2], y1), prev_row)
                continue
        copied = list(row)
        merged_rows.append(copied)
        merged_meta.append((base_y, y0, y1, copied))
    return merged_rows


def _dedupe_levels(ys: set[float], tol: float = 2.0) -> list[float]:
    levels: list[float] = []
    for y in sorted(ys):
        if not levels or y - levels[-1] > tol:
            levels.append(y)
    return levels


def _partition_rule_levels(levels: list[float], left: float, right: float, text_lines) -> list[list[float]]:
    """Split horizontal rule levels into independent table regions using intervening captions,
    footnotes, or section headings so a failed table can never borrow rules from another table."""
    if not levels:
        return []
    regions: list[list[float]] = [[levels[0]]]
    for prev_y, cur_y in itertools.pairwise(levels):
        has_boundary = any(
            r.x1 >= left - 4
            and r.x0 <= right + 4
            and prev_y < (r.y0 + r.y1) / 2 < cur_y
            and (
                _CAPTION_RE.match(t)
                or _FOOTNOTE_RE.match(t)
                or _is_heading(t)
            )
            for r, t, _ in text_lines
        )
        if has_boundary:
            regions.append([cur_y])
        else:
            regions[-1].append(cur_y)
    return regions


def _three_rule_tables(page, tokens, text_lines):
    """Recover non-overlapping three-rule tables per partitioned rule region."""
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

    for (left, right), ys in groups.items():
        levels = _dedupe_levels(ys)
        for region in _partition_rule_levels(levels, left, right, text_lines):
            if len(region) < 3:
                continue
            # Within one partitioned table region (delimited by captions/footnotes/headings),
            # region[0] is top rule, region[1] separates header/body, and region[-1] is bottom rule
            # (supporting both 3-rule booktabs tables and 4+ rule tables with mid-body separators).
            top, middle, bottom = region[0], region[1], region[-1]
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
                continue
            cuts: list[float] = []
            for candidate in (*header_lines, *body_lines):
                ordered_toks = sorted(candidate, key=lambda t: t[0])
                cand_cuts = [
                    (a[2] + b[0]) / 2
                    for a, b in itertools.pairwise(ordered_toks)
                    if b[0] - a[2] > 8
                ]
                if len(cand_cuts) > len(cuts):
                    cuts = cand_cuts
            if not cuts:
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
            body_entries = [
                (
                    min(t[4] for t in bline),
                    min(t[1] for t in bline),
                    max(t[3] for t in bline),
                    _split(bline, cuts),
                )
                for bline in body_lines
            ]
            body_rows = _merge_wrapped_body_rows(body_entries)
            if not body_rows:
                continue
            yield (left, top, right, bottom), [merged_header, *body_rows]


def _attach(lines, box, above, pattern):
    neighbors = []
    for i, (r, t, _) in enumerate(lines):
        if r.x1 >= box.x0 - 4 and r.x0 <= box.x1 + 4 and re.match(pattern, t, re.IGNORECASE):
            cy = (r.y0 + r.y1) / 2
            if (above and cy <= box.y0) or (not above and cy >= box.y1):
                dist = (box.y0 - r.y1) if above else (r.y0 - box.y1)
                if -6.0 <= dist <= 72.0:
                    neighbors.append((max(dist, 0.0), i))
    nearest = min(neighbors, default=None)
    if not nearest:
        return ""
    anchor_r, anchor_t, anchor_blk = lines.pop(nearest[1])
    parts = [anchor_t]
    last_r = anchor_r
    # Collect contiguous wrapped continuation lines belonging to the same caption/footnote block.
    while True:
        line_h = max(last_r.y1 - last_r.y0, 8.0)
        cont_idx = None
        for i, (r, t, blk) in enumerate(lines):
            if blk != anchor_blk or _is_heading(t) or _CAPTION_RE.match(t) or _FOOTNOTE_RE.match(t):
                continue
            cy = (r.y0 + r.y1) / 2
            if (above and cy > box.y0) or (not above and cy < box.y1):
                continue
            gap = r.y0 - last_r.y1
            if above:
                is_wrap = gap <= 0.65 * line_h
            else:
                is_wrap = gap <= 0.65 * line_h and (
                    (not _SENTENCE_END.search(parts[-1]) and not t[0].isupper())
                    or parts[-1].endswith((",", ";", ":", "-", "，", "；", "："))
                )
            if -2.0 <= gap and is_wrap and r.x1 >= box.x0 - 4 and r.x0 <= box.x1 + 4:
                cont_idx = i
                break
        if cont_idx is None:
            break
        cont_r, cont_t, _ = lines.pop(cont_idx)
        parts.append(cont_t)
        last_r = cont_r
    return " ".join(parts)


def _reassemble_prose_blocks(fitz, lines):
    """Rebuild contiguous prose blocks from surviving lines without merging across headings."""
    blocks = []
    cur_block = None
    cur_rect = None
    cur_lines = []
    for rect, text, block_idx in lines:
        if (
            cur_block is not None
            and block_idx == cur_block
            and not _is_heading(text)
            and not _is_heading(cur_lines[-1])
        ):
            cur_rect |= rect
            cur_lines.append(text)
        else:
            if cur_lines:
                blocks.append((cur_rect, "\n".join(cur_lines)))
            cur_block = block_idx
            cur_rect = fitz.Rect(rect)
            cur_lines = [text]
    if cur_lines:
        blocks.append((cur_rect, "\n".join(cur_lines)))
    return blocks


def _sort_reading_order(ordered, page_width: float):
    """Preserve column-major reading order on two-column academic pages, partitioned by
    full-width elements (titles, abstracts, full-width tables)."""
    mid = page_width / 2.0
    gutter = 10.0
    full, left, right = [], [], []
    for item in ordered:
        rect = item[0]
        if rect.x0 < mid - gutter and rect.x1 > mid + gutter:
            full.append(item)
        elif rect.x1 <= mid + gutter:
            left.append(item)
        else:
            right.append(item)
    is_two_col = bool(left and right) and (
        any(min(lr[0].y1, rr[0].y1) > max(lr[0].y0, rr[0].y0) for lr in left for rr in right)
        or any(rr[0].x0 >= mid for rr in right)
    )
    if not is_two_col:
        return sorted(ordered, key=lambda b: (b[0].y0, b[0].x0))

    full.sort(key=lambda b: (b[0].y0, b[0].x0))
    left.sort(key=lambda b: (b[0].y0, b[0].x0))
    right.sort(key=lambda b: (b[0].y0, b[0].x0))
    result = []
    li = ri = 0
    for f_item in full:
        fy = f_item[0].y0
        band_left = []
        while li < len(left) and (left[li][0].y0 + left[li][0].y1) / 2 < fy:
            band_left.append(left[li])
            li += 1
        band_right = []
        while ri < len(right) and (right[ri][0].y0 + right[ri][0].y1) / 2 < fy:
            band_right.append(right[ri])
            ri += 1
        result.extend(band_left)
        result.extend(band_right)
        result.append(f_item)
    result.extend(left[li:])
    result.extend(right[ri:])
    return result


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
            tokens, text_lines = _extract_tokens_and_lines(fitz, page)
            detected = page.find_tables(vertical_strategy="text", horizontal_strategy="lines")
            tables = list(_three_rule_tables(page, tokens, text_lines))
            for table in detected.tables:
                if any(fitz.Rect(box).intersects(table.bbox) for box, _ in tables):
                    continue
                rows = [
                    [(cell or "").replace("\n", " ") for cell in row] for row in table.extract()
                ]
                if rows:
                    tables.append((table.bbox, rows))

            table_boxes = [fitz.Rect(coords) for coords, _ in tables]
            # Filter at line granularity using line center so captions/footnotes/prose sharing
            # a PyMuPDF text block with a table boundary are never dropped.
            outside_lines = [
                (r, t, b_idx)
                for r, t, b_idx in text_lines
                if not any(
                    box.x0 - 4 <= (r.x0 + r.x1) / 2 <= box.x1 + 4
                    and box.y0 < (r.y0 + r.y1) / 2 < box.y1
                    for box in table_boxes
                )
            ]

            ordered = []
            for coords, rows in sorted(tables, key=lambda t: t[0][1]):
                box = fitz.Rect(coords)
                ordered.append(
                    (
                        box,
                        ParsedTable(
                            _attach(outside_lines, box, True, r"(?:table|tab\.|表)\s*\d"),
                            rows,
                            _attach(outside_lines, box, False, r"(?:notes?\s*[:：]|注\s*[:：]|\*)"),
                        ),
                    )
                )
            ordered.extend(_reassemble_prose_blocks(fitz, outside_lines))
            sorted_items = _sort_reading_order(ordered, page.rect.width)
            pages.append(ParsedPage(page.number + 1, [b for _, b in sorted_items]))
    return pages
