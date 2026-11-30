"""Compare extractors on a caller-authorized OA PDF; does not ingest into the KB."""

import argparse
import json
from pathlib import Path

from tensile_kb.config import assert_writable_artifact_path, find_project_root
from tensile_kb.knowledge.chunking import ParsedPage, chunk_document, extract_pdf_pages_pymupdf


def compare(pdf):
    try:
        from docling.document_converter import DocumentConverter
    except ImportError as exc:
        raise SystemExit("Install the optional docling extra to run this comparison.") from exc

    pages = extract_pdf_pages_pymupdf(pdf)
    chunks = chunk_document("comparison", pages)
    tables = [c.content for c in chunks if c.origin_type == "parsed_table"]
    doc = DocumentConverter().convert(pdf).document
    paragraphs = {n: [] for n in doc.pages}
    for item, _ in doc.iterate_items():
        if getattr(item, "label", None) == "table" or hasattr(item, "export_to_markdown"):
            continue
        if item.prov and getattr(item, "text", None):
            paragraphs[item.prov[0].page_no].append(item.text)
    doc_chunks = chunk_document("comparison", [ParsedPage(n, p) for n, p in paragraphs.items()])
    return {
        "pymupdf": {
            "pages": len(pages),
            "text_chunks": len(chunks) - len(tables),
            "table_chunks": len(tables),
            "sample_table": next(iter(tables), None),
        },
        "docling": {
            "pages": len(doc.pages),
            "text_chunks": len(doc_chunks),
            "table_chunks": len(doc.tables),
            "sample_table": doc.tables[0].export_to_markdown(doc=doc) if doc.tables else None,
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--report", type=Path, help="Output path under var/reports/")
    args = parser.parse_args()
    target = None
    if args.report:
        root = find_project_root()
        target = assert_writable_artifact_path(root / args.report, kind="report")
        if root / "var/reports" not in target.parents or target == args.pdf.resolve():
            parser.error("report must be a separate file under var/reports/")
    report = json.dumps(compare(args.pdf), ensure_ascii=False, indent=2)
    if target:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(report + "\n", encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
