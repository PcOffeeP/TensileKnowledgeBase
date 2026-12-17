"""TensileKnowledgeBase 命令行工具 (`tkb`)."""

from __future__ import annotations

import csv
import importlib.util
import json
import sqlite3
from dataclasses import asdict
from enum import StrEnum
from pathlib import Path
from typing import Annotated
from zipfile import BadZipFile

import typer
import yaml

from tensile_kb.audit import AuditCheck, run_audit
from tensile_kb.config import (
    find_project_root,
    load_external_sources,
    load_extra_oa_paper_dirs,
    resolve_db_path,
)
from tensile_kb.db.connection import SCHEMA_VERSION, init_database, list_table_counts
from tensile_kb.domain.enums import HumanVerdict
from tensile_kb.ingest.curves import import_curves
from tensile_kb.ingest.scalar_table import import_scalar_table
from tensile_kb.ingest.visual_csv import import_visual_csv
from tensile_kb.kg.neo4j_sync import sync_neo4j
from tensile_kb.kg.store import expand_kg, import_kg_snapshot
from tensile_kb.knowledge.sources import ingest_papers, ingest_standards
from tensile_kb.retrieval.eval import run_eval, show_eval_run
from tensile_kb.retrieval.index import build_index, get_index_status
from tensile_kb.retrieval.search import search
from tensile_kb.review import list_review_records, record_human_verdict, show_review_record

app = typer.Typer(
    name="tkb",
    help="TensileKnowledgeBase: 多材料拉伸实验数据治理、混合检索与知识图谱 CLI",
    no_args_is_help=True,
)


@app.command("init-db")
def cmd_init_db(
    db_path: Annotated[
        Path | None,
        typer.Option("--db", help="自定义 SQLite 数据库文件路径（默认 var/tensile_kb.db）"),
    ] = None,
) -> None:
    """幂等初始化 SQLite 唯一事实主库与全部表结构."""
    target = db_path.expanduser() if db_path else resolve_db_path()
    tables = init_database(target)
    typer.echo(f"[OK] SQLite 主库已就绪: {target.resolve()}")
    typer.echo(
        f"[OK] Schema 版本: {SCHEMA_VERSION} | 共 {len(tables)} 张表 (12 张业务表 + 1 张迁移表): "
        f"{', '.join(tables)}"
    )


@app.command("schema-info")
def cmd_schema_info(
    db_path: Annotated[
        Path | None, typer.Option("--db", help="指定只读检查的 SQLite 数据库路径")
    ] = None,
) -> None:
    """以只读模式查看 SQLite 数据库各张表的记录行数统计."""
    target = db_path.expanduser().resolve() if db_path else resolve_db_path()
    if not target.is_file():
        typer.echo(f"[WARN] 数据库尚未创建: {target}（请先运行 `uv run tkb init-db`）")
        raise typer.Exit(code=1)
    counts = list_table_counts(target)
    typer.echo(f"数据库路径: {target}")
    for tbl, cnt in counts.items():
        typer.echo(f"  - {tbl:22s}: {cnt}")


def _probe_visual_csv_readonly(path: Path) -> str:
    """只读探测 28 列视觉标注 CSV 的行数与表头（兼容 UTF-8 BOM）."""
    if not path.is_file():
        return "缺失（待准备或检查路径配置）"
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if not header:
            return "空文件"
        row_count = sum(1 for _ in reader)
        return f"可读 | 列数={len(header)} (首列={header[0]!r}) | 数据行数={row_count}"


def _count_visible_files_recursive(directory: Path) -> int:
    """递归统计目录下非隐藏普通文件总数."""
    total = 0
    for child in directory.rglob("*"):
        if child.is_file() and not any(
            part.startswith(".") for part in child.relative_to(directory).parts
        ):
            total += 1
    return total


@app.command("doctor")
def cmd_doctor(
    as_json: Annotated[
        bool, typer.Option("--json", help="以 JSON 格式输出诊断结果")
    ] = False,
) -> None:
    """零副作用只读检查主库状态、外部数据源可达性与按阶段可选依赖安装情况."""
    root = find_project_root()
    db_path = resolve_db_path(root)
    sources = load_external_sources(root)
    standards_seed = root / "data" / "standards" / "standards_seed.yaml"

    source_report: dict[str, str] = {}
    for key, p in sources.items():
        if key.endswith("_csv"):
            source_report[key] = f"{p} -> {_probe_visual_csv_readonly(p)}"
        elif p.is_file():
            source_report[key] = f"{p} -> 文件存在 ({p.stat().st_size} bytes)"
        elif p.is_dir():
            file_cnt = _count_visible_files_recursive(p)
            source_report[key] = f"{p} -> 目录存在 ({file_cnt} 个可见文件)"
        else:
            source_report[key] = f"{p} -> 尚未就绪（Stage 1/2 按需放入）"

    extra = load_extra_oa_paper_dirs(root)
    if extra:
        source_report["oa_papers_extra_dirs"] = "; ".join(f"{p} ({'available' if p.is_dir() else 'missing'})" for p in extra)

    optional_pkgs = {
        "curves (numpy/scipy/openpyxl)": all(
            importlib.util.find_spec(m) is not None for m in ("numpy", "scipy", "openpyxl")
        ),
        "rag (pymupdf/rank_bm25/jieba/chromadb/sentence_transformers)": all(
            importlib.util.find_spec(m) is not None
            for m in ("fitz", "rank_bm25", "jieba", "chromadb", "sentence_transformers")
        ),
        "docling": importlib.util.find_spec("docling") is not None,
        "kg (neo4j)": importlib.util.find_spec("neo4j") is not None,
    }

    payload = {
        "project_root": str(root),
        "sqlite_db": {
            "path": str(db_path),
            "initialized": db_path.is_file(),
            "table_counts": list_table_counts(db_path) if db_path.is_file() else {},
        },
        "standards_seed_exists": standards_seed.is_file(),
        "external_sources": source_report,
        "optional_dependency_groups": optional_pkgs,
    }

    if as_json:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    typer.echo(f"=== TensileKnowledgeBase 环境与数据源诊断 ({root}) ===")
    typer.echo(
        f"[主库] {db_path} ({'已初始化' if db_path.is_file() else '未初始化，可运行 tkb init-db'})"
    )
    typer.echo(
        f"[标准摘要种子] {standards_seed} ({'已就绪' if standards_seed.is_file() else '缺失'})"
    )
    typer.echo("\n[外部只读源探测]")
    for k, desc in source_report.items():
        typer.echo(f"  - {k}: {desc}")
    typer.echo("\n[按阶段可选依赖组]")
    for grp, installed in optional_pkgs.items():
        typer.echo(
            f"  - {grp}: {'已安装' if installed else '未安装（进入对应阶段时 uv sync --extra 安装）'}"
        )


@app.command("audit")
def cmd_audit(
    db: Annotated[Path | None, typer.Option("--db")] = None,
    strict: Annotated[bool, typer.Option("--strict")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Read-only integrity and compliance checks."""
    target = db.expanduser().resolve() if db else resolve_db_path()
    report = run_audit(target)
    if strict:
        report.checks.append(
            AuditCheck(
                "results_readable", not report.unreadable_files, ", ".join(report.unreadable_files)
            )
        )
    if as_json:
        typer.echo(json.dumps({"passed": report.passed, **asdict(report)}, ensure_ascii=False))
    else:
        for check in report.checks:
            typer.echo(
                f"[{'PASS' if check.passed else 'FAIL'}] {check.name} {check.detail}".rstrip()
            )
    if not report.passed:
        raise typer.Exit(1)


ingest_app = typer.Typer(name="ingest", help="Import validated source snapshots.")
review_app = typer.Typer(name="review", help="Inspect flags and record human decisions.")
app.add_typer(ingest_app)
app.add_typer(review_app)


class VisualSource(StrEnum):
    ALL = "all"
    REAL = "real"
    SYNTHETIC = "synthetic"


DbOption = Annotated[Path | None, typer.Option("--db")]
JsonOption = Annotated[bool, typer.Option("--json")]


def _target(db):
    return db.expanduser() if db else resolve_db_path()


def _report(fn, as_json, *args, **kwargs):
    try:
        result = fn(*args, **kwargs)
    except (
        ValueError, LookupError, OSError, sqlite3.Error, csv.Error, yaml.YAMLError, ImportError, RuntimeError, BadZipFile
    ) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(result, ensure_ascii=False, indent=None if as_json else 2))


kg_app = typer.Typer(no_args_is_help=True)
app.add_typer(kg_app, name="kg")


@kg_app.command("import")
def cmd_kg_import(file: Annotated[Path, typer.Option()], db: DbOption = None, as_json: JsonOption = False):
    """Reconcile the complete KG snapshot (absent assertions and entities are removed)."""
    _report(import_kg_snapshot, as_json, _target(db), file)


@kg_app.command("expand")
def cmd_kg_expand(query: str, category: str | None = None, assertion_kind: str | None = None,
                  direction: str = "both", limit: int = 50, db: DbOption = None, as_json: JsonOption = False):
    """Expand approved evidence by one hop, offline."""
    _report(expand_kg, as_json, _target(db), query, category=category, assertion_kind=assertion_kind,
            direction=direction, limit=limit)


@kg_app.command("query")
def cmd_kg_query(query: str, backend: str = "sqlite", index_dir: Path | None = None,
                 mode: str = "hybrid", top_k: int = 5, candidate_top_k: int | None = None,
                 category: str | None = None, assertion_kind: str | None = None,
                 direction: str = "both", kg_limit: int = 50, material_class: str | None = None,
                 source_kind: str | None = None, origin_type: str | None = None,
                 kg_sources_only: bool = False, allow_draft_index: bool = False,
                 uri: str | None = None, user: str | None = None, password: str | None = None,
                 database: str = "neo4j", namespace: str = "tensile_kb", db: DbOption = None,
                 as_json: JsonOption = False):
    """Expand approved evidence and retrieve supporting chunks."""
    from tensile_kb.kg.query import query_kg_and_rag

    _report(query_kg_and_rag, as_json, _target(db), query, backend=backend, index_dir=index_dir,
            mode=mode, top_k=top_k, candidate_top_k=candidate_top_k, category=category,
            assertion_kind=assertion_kind, direction=direction, kg_limit=kg_limit,
            material_class=material_class, source_kind=source_kind, origin_type=origin_type,
            kg_sources_only=kg_sources_only, allow_draft_index=allow_draft_index, uri=uri,
            user=user, password=password, database=database, namespace=namespace)


report_app = typer.Typer(no_args_is_help=True)
app.add_typer(report_app, name="report")


@report_app.command("export")
def cmd_report_export(output_dir: Path | None = None, index_dir: Path | None = None,
                      overwrite: bool = False, db: DbOption = None, as_json: JsonOption = False):
    """Publish the audited JSON and Markdown evidence summaries."""
    from tensile_kb.report import export_report_pack

    _report(export_report_pack, as_json, _target(db), output_dir, index_dir=index_dir, overwrite=overwrite)


@kg_app.command("sync-neo4j")
def cmd_kg_sync(uri: str | None = None, user: str | None = None, password: str | None = None,
                database: str = "neo4j", namespace: str = "tensile_kb", dry_run: bool = False,
                db: DbOption = None, as_json: JsonOption = False):
    """Project approved evidence and prune stale nodes in one namespace."""
    _report(sync_neo4j, as_json, _target(db), uri=uri, user=user, password=password, database=database,
            namespace=namespace, dry_run=dry_run)


index_app = typer.Typer(no_args_is_help=True)
eval_app = typer.Typer(no_args_is_help=True)
app.add_typer(index_app, name="index")
app.add_typer(eval_app, name="eval")


@index_app.command("build")
def cmd_index_build(
    index_dir: Path | None = None,
    include_draft: bool = False,
    dense_backend: str = "chroma_bge_m3",
    tokenizer_backend: str = "builtin",
    embedding_model: str = "BAAI/bge-m3",
    embedding_revision: str | None = None,
    rrf_k: int = 60,
    candidate_top_k: int = 30,
    db: DbOption = None,
    as_json: JsonOption = False,
):
    """Build and activate a generation; use --dense-backend local_hash for offline previews."""
    _report(
        build_index,
        as_json,
        _target(db),
        index_dir,
        include_draft=include_draft,
        dense_backend=dense_backend,
        tokenizer_backend=tokenizer_backend,
        embedding_model=embedding_model,
        embedding_revision=embedding_revision,
        rrf_k=rrf_k,
        candidate_top_k=candidate_top_k,
    )


@index_app.command("status")
def cmd_index_status(
    index_dir: Path | None = None, db: DbOption = None, as_json: JsonOption = False
):
    """Compare the active manifest with the live SQLite corpus."""
    _report(get_index_status, as_json, _target(db), index_dir)


@app.command("search")
def cmd_search(
    query: str,
    index_dir: Path | None = None,
    mode: str = "hybrid",
    top_k: int = 5,
    material_class: str | None = None,
    source_kind: str | None = None,
    origin_type: str | None = None,
    db: DbOption = None,
    as_json: JsonOption = False,
):
    """Retrieve chunks with provenance using hybrid, dense, or bm25 ranking."""
    _report(
        search,
        as_json,
        _target(db),
        query,
        index_dir,
        mode=mode,
        top_k=top_k,
        material_class=material_class,
        source_kind=source_kind,
        origin_type=origin_type,
    )


@eval_app.command("run")
def cmd_eval_run(
    eval_set: Annotated[Path, typer.Option()],
    index_dir: Path | None = None,
    top_k: int = 5,
    export: Path | None = None,
    overwrite: bool = False,
    db: DbOption = None,
    as_json: JsonOption = False,
):
    """Measure source-level Recall@K on the formal corpus and optionally export a report."""
    _report(
        run_eval,
        as_json,
        _target(db),
        eval_set,
        index_dir,
        top_k=top_k,
        export=export,
        overwrite=overwrite,
    )


@eval_app.command("show")
def cmd_eval_show(run_id: str | None = None, db: DbOption = None, as_json: JsonOption = False):
    """Read a persisted evaluation (latest by default)."""
    _report(show_eval_run, as_json, _target(db), run_id)


@ingest_app.command("standards")
def cmd_standards(
    file: Path | None = None,
    include_draft: bool = False,
    db: DbOption = None,
    as_json: JsonOption = False,
):
    """Reconcile the complete standards summary snapshot."""
    _report(ingest_standards, as_json, _target(db), file, include_draft)


@ingest_app.command("papers")
def cmd_papers(
    manifest: Annotated[Path, typer.Option()],
    papers_dir: Path | None = None,
    extra_dir: list[Path] | None = None,
    include_draft: bool = False,
    db: DbOption = None,
    as_json: JsonOption = False,
):
    """Reconcile the complete OA license manifest."""
    _report(
        ingest_papers, as_json, _target(db), manifest, papers_dir, extra_dir or None, include_draft
    )


@ingest_app.command("scalar")
def ingest_scalar(
    config: Annotated[Path, typer.Option()],
    file: Annotated[Path, typer.Option()],
    db: DbOption = None,
    as_json: JsonOption = False,
):
    """Import a process–property table without creating experiment records."""
    _report(import_scalar_table, as_json, _target(db), config, file)


@ingest_app.command("curves")
def ingest_curves(
    config: Annotated[Path, typer.Option()],
    input_dir: Annotated[Path, typer.Option()],
    channels_dir: Path | None = None,
    allow_reextract_approved_kg: bool = False,
    db: DbOption = None,
    as_json: JsonOption = False,
):
    """Normalize measured curves and extract descriptive features."""
    _report(
        import_curves,
        as_json,
        _target(db),
        config,
        input_dir,
        channels_dir,
        allow_reextract_approved_kg=allow_reextract_approved_kg,
    )


@ingest_app.command("visual")
def ingest_visual(
    source: VisualSource = VisualSource.ALL,
    db: DbOption = None,
    real_csv: Path | None = None,
    synthetic_csv: Path | None = None,
    synthetic_manifest: Path | None = None,
    as_json: JsonOption = False,
):
    paths = load_external_sources()
    _report(
        import_visual_csv,
        as_json,
        _target(db),
        real_csv=(real_csv or paths["real_visual_csv"])
        if source != VisualSource.SYNTHETIC
        else None,
        synthetic_csv=(synthetic_csv or paths["synthetic_visual_csv"])
        if source != VisualSource.REAL
        else None,
        manifest_path=synthetic_manifest or paths["synthetic_manifest_json"],
    )


@review_app.command("list")
def review_list(
    status: str = "review_required",
    pending_human: bool = False,
    include_synthetic: bool = False,
    material_class: str | None = None,
    limit: int | None = None,
    db: DbOption = None,
    as_json: JsonOption = False,
):
    _report(
        list_review_records,
        as_json,
        _target(db),
        status=status,
        pending_human=pending_human,
        include_synthetic=include_synthetic,
        material_class=material_class,
        limit=limit,
    )


@review_app.command("show")
def review_show(record_id: str, db: DbOption = None, as_json: JsonOption = False):
    _report(show_review_record, as_json, _target(db), record_id)


@review_app.command("decide")
def review_decide(
    record_id: str,
    verdict: Annotated[HumanVerdict, typer.Option()],
    reviewer: Annotated[str, typer.Option()],
    rationale: Annotated[str, typer.Option()],
    evidence: str | None = None,
    db: DbOption = None,
    as_json: JsonOption = False,
):
    _report(
        record_human_verdict,
        as_json,
        _target(db),
        record_id=record_id,
        verdict=verdict,
        reviewer=reviewer,
        rationale=rationale,
        evidence={"text": evidence} if evidence is not None else None,
    )


def main() -> None:
    app()


if __name__ == "__main__":
    main()
