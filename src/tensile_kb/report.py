"""Publish allowlisted ledger summaries, never raw evidence or storage paths."""

import hashlib
import json
import os
import re
import stat
import threading
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import asdict
from importlib.metadata import PackageNotFoundError, metadata
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import yaml

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

from tensile_kb.audit import (
    _has_private_path,
    _markdown_has_standard_fulltext,
    _standard_fulltext,
    database_checks,
)
from tensile_kb.config import find_project_root
from tensile_kb.db.connection import SCHEMA_VERSION, sqlite_session
from tensile_kb.domain.enums import EntityCategory
from tensile_kb.kg.store import fetch_approved_kg_snapshot
from tensile_kb.retrieval.eval import _validate_export_target, safe_eval_summary
from tensile_kb.retrieval.index import active, corpus, fingerprint, location

_EXPORT_LOCKS_GUARD = threading.Lock()
_EXPORT_THREAD_LOCKS: dict[Path, threading.Lock] = {}

_EXTERNAL_URI_RE = re.compile(r"^external://([A-Za-z0-9][A-Za-z0-9._-]{0,63})$")
_DOI_PREFIX_RE = re.compile(r"^10\.\d{4,9}$")
_DOI_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._()-]{0,63}$")
_ZENODO_RECORD_PATH_RE = re.compile(r"^/records/(\d{1,12})/?$")
_STANDARD_SECTIONS = frozenset({"scope_summary", "validity_notes"})
_STRUCTURED_NUM = r"(?:[A-Z]\.?)?\d+(?:[.-]\d+){0,3}"
_LOCATOR_PATTERNS = (
    (re.compile(rf"^(?:table|表)\s*({_STRUCTURED_NUM})$", re.IGNORECASE), "Table"),
    (re.compile(rf"^(?:fig\.?|figure|图)\s*({_STRUCTURED_NUM})$", re.IGNORECASE), "Figure"),
    (re.compile(rf"^(?:section|sec\.?|节|章)\s*({_STRUCTURED_NUM})$", re.IGNORECASE), "Section"),
    (re.compile(rf"^(?:clause|条款)\s*({_STRUCTURED_NUM})$", re.IGNORECASE), "Clause"),
    (
        re.compile(rf"^(?:appendix|附录)\s*([A-Z]|{_STRUCTURED_NUM})$", re.IGNORECASE),
        "Appendix",
    ),
    (
        re.compile(r"^(?:page|p\.?|pp\.?)\s*(\d+(?:-\d+)?)$", re.IGNORECASE),
        "Page",
    ),
    (re.compile(r"^第\s*(\d+(?:-\d+)?)\s*页$"), "Page"),
)

_TABLES = [
    "datasets",
    "ingest_batches",
    "experiment_records",
    "visual_samples",
    "curve_records",
    "scalar_benchmarks",
    "validity_reviews",
    "knowledge_sources",
    "retrieval_chunks",
    "eval_runs",
    "kg_entities",
    "kg_assertions",
]


def _rows(c, sql):
    return [dict(row) for row in c.execute(sql)]


def _groups(c, table, keys):
    return _rows(
        c, f"SELECT {keys}, count(*) AS count FROM {table} GROUP BY {keys} ORDER BY {keys}"
    )


def _distribution(rows, key):
    return Counter(row[key] for row in rows)


def _experiments(c, counts):
    records = _rows(
        c,
        """SELECT record_id,data_modality,origin,material_class,auto_review_status,
        (SELECT human_verdict FROM validity_reviews v WHERE v.record_id=e.record_id AND entry_kind='human_verdict'
        ORDER BY rowid DESC LIMIT 1) AS verdict FROM experiment_records e ORDER BY record_id""",
    )
    summary = {
        f"by_{k}": _distribution(records, k) for k in ("data_modality", "origin", "material_class")
    }
    summary.update(
        paired_self_test_count=summary["by_data_modality"]["paired_self_test"],
        real_visual_count=sum(
            r["data_modality"] == "video_only" and r["origin"] == "real_experiment" for r in records
        ),
        synthetic_visual_count=summary["by_origin"]["synthetic_geometry"],
        public_curve_count=summary["by_data_modality"]["public_curve_only"],
        scalar_benchmark_count=counts["scalar_benchmarks"],
    )
    flags = defaultdict(list)
    for rid, code in c.execute(
        "SELECT record_id,flag_code FROM validity_reviews WHERE entry_kind='auto_flag' ORDER BY flag_code,rule_version"
    ):
        flags[rid].append(code)
    reviews = {}
    for synthetic, group in [(False, "real_and_public"), (True, "synthetic_geometry")]:
        rows = [r for r in records if (r["origin"] == "synthetic_geometry") == synthetic]
        reviews[group] = {
            "auto_review_status": _distribution(rows, "auto_review_status"),
            "auto_flags_by_code": Counter(code for r in rows for code in flags[r["record_id"]]),
            "effective_human_verdicts": {
                v: sum(r["verdict"] == v for r in rows)
                for v in ("valid", "invalid", "inconclusive")
            },
            "pending_human_review_count": sum(
                r["auto_review_status"] == "review_required" and not r["verdict"] for r in rows
            ),
        }
    curves = _rows(
        c,
        """SELECT c.record_id,dataset_id,source_file_rel,point_count,c.strain_method,stress_convention,
        slope_is_apparent_crosshead,linear_slope_mpa,linear_r2,slope_point_count,peak_stress_mpa,strain_at_peak,
        load_drop_count,max_drop_ratio,rule_status,normalized_channels_sha256 FROM curve_records c JOIN experiment_records
        USING(record_id) ORDER BY dataset_id,record_id""",
    )
    verdict = {r["record_id"]: r["verdict"] for r in records}
    datasets = defaultdict(list)
    for row in curves:
        rid = row["record_id"]
        row.update(auto_flags=flags[rid], effective_human_verdict=verdict[rid])
        datasets[row["dataset_id"]].append(row)
    by_dataset = {
        k: dict(
            total=len(rows),
            successful_slope_count=sum(r["linear_slope_mpa"] is not None for r in rows),
            apparent_slope_count=sum(
                bool(r["slope_is_apparent_crosshead"]) and r["linear_slope_mpa"] is not None
                for r in rows
            ),
            auto_flag_count=sum(bool(r["auto_flags"]) for r in rows),
            **{
                key: _distribution(rows, key)
                for key in ("strain_method", "stress_convention", "rule_status")
            },
        )
        for k, rows in datasets.items()
    }
    return {
        "experiment_summary": summary,
        "review_summary": reviews,
        "curve_qc": {"by_dataset": by_dataset, "records": curves},
    }


def _kg(c):
    snap = fetch_approved_kg_snapshot(c)
    names = {e["entity_id"]: e["canonical_name"] for e in snap["entities"]}
    sources = {s["source_id"]: s for s in snap["sources"]}
    chunk_ids = sorted(
        {
            cid
            for a in snap["assertions"]
            if a["assertion_kind"] == "standard_rule"
            for cid in a.get("evidence_chunk_ids", ())
        }
    )
    chunk_sections: dict[str, str | None] = {}
    for start in range(0, len(chunk_ids), 500):
        batch = chunk_ids[start : start + 500]
        placeholders = ",".join("?" for _ in batch)
        for cid, section_path in c.execute(
            f"SELECT chunk_id, section_path FROM retrieval_chunks WHERE chunk_id IN ({placeholders})",
            batch,
        ):
            chunk_sections[cid] = section_path
    cases = []
    for a in snap["assertions"]:
        case = {
            k: a[k]
            for k in (
                "assertion_id",
                "subject_id",
                "predicate",
                "object_id",
                "assertion_kind",
                "source_id",
                "experiment_record_id",
                "review_status",
            )
        }
        bound_sections = [
            chunk_sections[cid]
            for cid in a.get("evidence_chunk_ids", ())
            if chunk_sections.get(cid)
        ]
        case["evidence_locator"] = _safe_evidence_locator(
            a.get("evidence_locator"),
            assertion_kind=a["assertion_kind"],
            bound_sections=bound_sections,
        )
        source = sources.get(a["source_id"], {})
        cases.append(
            dict(
                case,
                subject_name=names[a["subject_id"]],
                object_name=names[a["object_id"]],
                standard_code=source.get("standard_code"),
                doi=source.get("doi"),
            )
        )
    categories = dict.fromkeys(EntityCategory, 0)
    categories.update(c.execute("SELECT category,count(*) FROM kg_entities GROUP BY category"))
    return {
        "entities_by_category": categories,
        "assertions_by_kind_and_status": _groups(
            c, "kg_assertions", "assertion_kind, review_status"
        ),
        "approved_snapshot_counts": {k: len(v) for k, v in snap.items()},
        "approved_cases": cases,
    }


def _retrieval(c, index_dir, root):
    index = latest = None
    if (location(index_dir, root) / "current.json").is_file():
        _, m = active(index_dir, root)
        index = {
            k: m[k]
            for k in (
                "generation_id",
                "created_at",
                "corpus_scope",
                "corpus_sha256",
                "chunk_count",
                "source_count",
                "dense_backend",
                "embedding_model",
                "embedding_revision",
                "tokenizer_backend",
                "tokenizer_version",
                "rrf_k",
                "candidate_top_k",
                "chunker_versions",
            )
        }
        index["is_stale"] = (
            fingerprint(corpus(c, m["corpus_scope"], metadata_only=True)) != m["corpus_sha256"]
        )
    row = c.execute("SELECT * FROM eval_runs ORDER BY rowid DESC LIMIT 1").fetchone()
    if row:
        latest = safe_eval_summary(
            dict(
                dict(row),
                **json.loads(row["config_json"]),
                per_question=json.loads(row["per_question_json"]),
            )
        )
    return {"active_index": index, "latest_eval_run": latest}


def _collect(c, index_dir, root):
    counts = {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in _TABLES}
    checks = [
        {"name": "db_exists", "passed": True, "detail": ""},
        *(asdict(x) for x in database_checks(c)),
    ]
    datasets = _rows(
        c,
        "SELECT dataset_id,name,data_modality,origin,source_uri,source_sha256,license_note FROM datasets ORDER BY dataset_id",
    )
    for ds in datasets:
        ds["source_uri"] = _public_source_uri(ds.get("source_uri"))
    batches = _rows(
        c,
        """SELECT dataset_id,batch_id,source_sha256,importer_version,row_count,error_count,status,finished_at
        FROM ingest_batches b WHERE rowid=(SELECT rowid FROM ingest_batches WHERE dataset_id=b.dataset_id AND status='succeeded'
        ORDER BY finished_at DESC,rowid DESC LIMIT 1) ORDER BY dataset_id""",
    )
    compose = root / "compose.yaml"
    image = (
        yaml.safe_load(compose.read_text())["services"]["neo4j"]["image"]
        if compose.is_file()
        else "neo4j:5.26-community"
    )
    try:
        python_requires = metadata("tensile-kb")["Requires-Python"]
    except PackageNotFoundError:
        python_requires = ">=3.11,<3.13"
    return dict(
        schema_version=SCHEMA_VERSION,
        table_counts=counts,
        audit={"passed": all(x["passed"] for x in checks), "checks": checks},
        datasets=datasets,
        ingest_batches=batches,
        **_experiments(c, counts),
        scalar_summary=_groups(c, "scalar_benchmarks", "dataset_id, material_class"),
        knowledge_summary={
            "sources": _groups(c, "knowledge_sources", "source_kind, review_status"),
            "standard_summary_fulltext_allowed_count": c.execute(
                "SELECT count(*) FROM knowledge_sources WHERE source_kind='standard_summary' AND fulltext_allowed=1"
            ).fetchone()[0],
            "chunks_by_origin_type": _groups(c, "retrieval_chunks", "origin_type"),
        },
        retrieval_and_eval=_retrieval(c, index_dir, root),
        kg_summary=_kg(c),
        reproducibility={
            "schema_version": SCHEMA_VERSION,
            "neo4j_image": image,
            "python_requires": python_requires,
        },
    )


def _local_path(value):
    """Reject local filesystem references even outside the audit's home-directory patterns."""
    if isinstance(value, dict):
        return any(_local_path(k) or _local_path(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_local_path(v) for v in value)
    if isinstance(value, str):
        value = value.strip()
        return (
            value.lower().startswith("file:")
            or Path(value).is_absolute()
            or PureWindowsPath(value).is_absolute()
        )
    return False


def _public_source_uri(uri: str | None) -> str | None:
    """Reconstruct only strictly validated public source identifiers; never echo raw URLs."""
    if uri is None:
        return None
    stripped = uri.strip()
    if not stripped:
        return None
    if _has_private_path(stripped) or _local_path(stripped):
        raise ValueError("dataset source_uri contains a private or local path")
    if ext := _EXTERNAL_URI_RE.fullmatch(stripped):
        return f"external://{ext.group(1)}"
    parsed = urlsplit(stripped)
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return None
    netloc = parsed.netloc.lower()
    if netloc == "doi.org":
        parts = parsed.path.lstrip("/").split("/")
        if len(parts) < 2 or len(parts) > 4:
            return None
        prefix, suffix_parts = parts[0], parts[1:]
        if not _DOI_PREFIX_RE.fullmatch(prefix):
            return None
        if any(
            not _DOI_SEGMENT_RE.fullmatch(seg) or ".." in seg for seg in suffix_parts
        ):
            return None
        return f"https://doi.org/{prefix}/{'/'.join(suffix_parts)}"
    if netloc == "zenodo.org" and (rec := _ZENODO_RECORD_PATH_RE.fullmatch(parsed.path)):
        return f"https://zenodo.org/records/{rec.group(1)}"
    return None


def _safe_evidence_locator(
    locator: str | None,
    *,
    assertion_kind: str | None = None,
    bound_sections: list[str] | None = None,
) -> str | None:
    """Validate and reconstruct structured locators by assertion kind; drop free text."""
    if assertion_kind == "standard_rule":
        valid_bound = {s for s in (bound_sections or ()) if s in _STANDARD_SECTIONS}
        if len(valid_bound) == 1:
            return next(iter(valid_bound))
        if locator is not None and locator.strip() in _STANDARD_SECTIONS:
            return locator.strip()
        return None
    if locator is None:
        return None
    stripped = locator.strip()
    if not stripped or "\n" in stripped or "\r" in stripped or len(stripped) > 40:
        return None
    if stripped in _STANDARD_SECTIONS:
        return stripped
    for pattern, kind in _LOCATOR_PATTERNS:
        if match := pattern.fullmatch(stripped):
            ident = match.group(1).upper()
            if kind == "Page":
                return f"pp. {ident}" if "-" in ident else f"p. {ident}"
            return f"{kind} {ident}"
    return None


def _read_regular_file_bytes(target: Path) -> bytes:
    """Read an existing target non-blockingly and refuse non-regular files (e.g. FIFO)."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(target, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"report target must be a regular file: {target.name}")
        chunks: list[bytes] = []
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _lock_target_for_output(out_dir: Path, root: Path | None = None) -> Path:
    """Return a stable, TMPDIR-independent lock file path never removed by output_dir rollback."""
    del root
    resolved = out_dir.resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:32]
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path("/tmp") / f"tkb-report-export-{uid}-{digest}.lock"


@contextmanager
def _output_dir_lock(out_dir: Path, root: Path | None = None):
    """Serialize concurrent report exports via a stable, TMPDIR-independent kernel flock."""
    if fcntl is None:
        raise RuntimeError("cross-process file locking (fcntl) is required for report export")
    anchor = _lock_target_for_output(out_dir, root)
    with _EXPORT_LOCKS_GUARD:
        lock = _EXPORT_THREAD_LOCKS.setdefault(anchor, threading.Lock())
    with lock:
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(anchor, flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise PermissionError(f"report lock target must be a regular file: {anchor.name}")
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _unlink_best_effort(paths: list[Path]) -> list[str]:
    """Remove temporary files one by one, collecting cleanup errors without masking callers."""
    errors: list[str] = []
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            errors.append(f"{path.name} ({exc})")
    return errors


def _publish_files(pairs: list[tuple[Path, str]], *, overwrite: bool) -> None:
    """Stage all report artifacts before publishing, preserving backups if rollback fails."""
    staged: list[tuple[Path, Path]] = []
    backups: list[tuple[Path, Path | None]] = []
    published: list[Path] = []
    preserved_backups: set[Path] = set()
    try:
        for target, text in pairs:
            with NamedTemporaryFile("w", dir=target.parent, encoding="utf-8", delete=False) as stream:
                staged.append((target, Path(stream.name)))
                stream.write(text)
        if overwrite:
            for target, _ in staged:
                if target.exists() or target.is_symlink():
                    st = os.lstat(target)
                    if not stat.S_ISREG(st.st_mode):
                        raise PermissionError(
                            f"report target must be a regular file: {target.name}"
                        )
                    raw = _read_regular_file_bytes(target)
                    with NamedTemporaryFile("wb", dir=target.parent, delete=False) as bak_stream:
                        backups.append((target, Path(bak_stream.name)))
                        bak_stream.write(raw)
                else:
                    backups.append((target, None))
        for target, tmp in staged:
            if overwrite:
                os.replace(tmp, target)
            else:
                os.link(tmp, target)
            published.append(target)
    except BaseException as exc:
        restore_failures: list[str] = []
        if overwrite:
            for target, bak in reversed(backups):
                if target in published:
                    if bak is not None and bak.exists():
                        try:
                            os.replace(bak, target)
                        except OSError as restore_exc:
                            preserved_backups.add(bak)
                            restore_failures.append(
                                f"{target.name} backup preserved at {bak.name} ({restore_exc})"
                            )
                    else:
                        try:
                            target.unlink(missing_ok=True)
                        except OSError as unlink_exc:
                            restore_failures.append(
                                f"failed to remove partial {target.name} ({unlink_exc})"
                            )
        else:
            for target in reversed(published):
                try:
                    target.unlink(missing_ok=True)
                except OSError as unlink_exc:
                    restore_failures.append(
                        f"failed to remove partial {target.name} ({unlink_exc})"
                    )
        cleanup_errors = _unlink_best_effort(
            [tmp for _, tmp in staged]
            + [bak for _, bak in backups if bak is not None and bak not in preserved_backups]
        )
        if restore_failures:
            detail = "; ".join(restore_failures)
            if cleanup_errors:
                detail += f"; cleanup errors: {', '.join(cleanup_errors)}"
            raise RuntimeError(
                f"report overwrite failed and rollback could not restore prior files: {detail}"
            ) from exc
        raise
    _unlink_best_effort(
        [tmp for _, tmp in staged] + [bak for _, bak in backups if bak is not None]
    )


def _cell(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.4g}"
    if isinstance(value, list):
        return ", ".join(_cell(v) for v in value) if value else "-"
    if isinstance(value, dict):
        return ", ".join(f"{k}={v}" for k, v in sorted(value.items())) if value else "-"
    return str(value).replace("|", "\\|").replace("\r\n", " ").replace("\n", " ")


def _md_table(headers: list[str], rows: list[list]) -> str:
    if not rows:
        return "_无记录_\n"
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_cell(v) for v in row) + " |")
    return "\n".join(lines) + "\n"


def _render_markdown(payload: dict) -> str:
    exp = payload["experiment_summary"]
    repro = payload["reproducibility"]
    audit = payload["audit"]
    rev = payload["review_summary"]
    curve = payload["curve_qc"]
    know = payload["knowledge_summary"]
    ret = payload["retrieval_and_eval"]
    kg = payload["kg_summary"]
    batches_by_ds = {b["dataset_id"]: b for b in payload["ingest_batches"]}

    sections = [
        "# TensileKnowledgeBase 合规答辩证据包摘要",
        (
            f"- **数据库审计**：`{'PASS' if audit['passed'] else 'FAIL'}`"
            f"（共 {len(audit['checks'])} 项）\n"
            f"- **Schema / 环境基线**：`{repro['schema_version']}`"
            f" | Python `{repro['python_requires']}` | Neo4j `{repro['neo4j_image']}`\n"
            f"- **实验域总览**：真实视觉 `{exp['real_visual_count']}` 条、"
            f"Blender 合成视觉 `{exp['synthetic_visual_count']}` 条、"
            f"公开实测曲线 `{exp['public_curve_count']}` 条、"
            f"同试样同步配对 `{exp['paired_self_test_count']}` 条、"
            f"标量基准 `{exp['scalar_benchmark_count']}` 组\n"
            "- **口径声明**：自动提醒（`auto_flag`）不等于人工裁决；"
            "横梁位移（`crosshead_displacement`）或未知应变方式所算斜率为表观斜率，不冒充标距弹性模量；"
            "受版权保护标准严禁全文解析（`fulltext_allowed = 0`）。"
        ),
        "## 1. SQLite 主库表行数与合规审计\n\n"
        + _md_table(
            ["表名", "行数"],
            [[tbl, cnt] for tbl, cnt in payload["table_counts"].items()],
        )
        + "\n"
        + _md_table(
            ["审计项", "结果", "说明"],
            [[c["name"], "PASS" if c["passed"] else "FAIL", c["detail"]] for c in audit["checks"]],
        ),
        "## 2. 数据集与最新成功导入批次哈希\n\n"
        + _md_table(
            ["数据集", "模态", "来源性质", "SHA-256（前12位）", "许可说明", "最近批次", "行数", "状态"],
            [
                [
                    d["dataset_id"],
                    d["data_modality"],
                    d["origin"],
                    (d["source_sha256"] or "")[:12] or "-",
                    d["license_note"],
                    batches_by_ds[d["dataset_id"]]["batch_id"][:12]
                    if d["dataset_id"] in batches_by_ds
                    else "-",
                    batches_by_ds[d["dataset_id"]]["row_count"]
                    if d["dataset_id"] in batches_by_ds
                    else "-",
                    batches_by_ds[d["dataset_id"]]["status"]
                    if d["dataset_id"] in batches_by_ds
                    else "-",
                ]
                for d in payload["datasets"]
            ],
        ),
        "## 3. 有效性复核队列汇总（真实/公开与合成物理隔离）\n\n"
        + _md_table(
            ["队列分组", "自动复核状态分布", "自动提醒计数", "人工裁决分布", "待人工复核"],
            [
                [
                    grp,
                    rev[grp]["auto_review_status"],
                    rev[grp]["auto_flags_by_code"],
                    rev[grp]["effective_human_verdicts"],
                    rev[grp]["pending_human_review_count"],
                ]
                for grp in ("real_and_public", "synthetic_geometry")
            ],
        ),
        "## 4. 公开实测曲线质检汇总与逐文件明细\n\n"
        + _md_table(
            ["数据集", "曲线数", "算出斜率数", "表观斜率数", "带自动提醒数", "应变方式", "规则状态"],
            [
                [
                    ds,
                    st["total"],
                    st["successful_slope_count"],
                    st["apparent_slope_count"],
                    st["auto_flag_count"],
                    st["strain_method"],
                    st["rule_status"],
                ]
                for ds, st in curve["by_dataset"].items()
            ],
        )
        + "\n"
        + _md_table(
            [
                "record_id",
                "dataset_id",
                "source_file_rel",
                "点数",
                "应变方式",
                "表观斜率",
                "斜率(MPa)",
                "R²",
                "峰值应力(MPa)",
                "载荷突降",
                "自动提醒",
                "人工裁决",
            ],
            [
                [
                    r["record_id"],
                    r["dataset_id"],
                    r["source_file_rel"],
                    r["point_count"],
                    r["strain_method"],
                    "是" if r["slope_is_apparent_crosshead"] else "否",
                    r["linear_slope_mpa"],
                    r["linear_r2"],
                    r["peak_stress_mpa"],
                    r["load_drop_count"],
                    r["auto_flags"],
                    r["effective_human_verdict"],
                ]
                for r in curve["records"]
            ],
        ),
        "## 5. 标量基准表汇总（独立于 experiment_records）\n\n"
        + _md_table(
            ["数据集", "材料类别", "条数"],
            [[r["dataset_id"], r["material_class"], r["count"]] for r in payload["scalar_summary"]],
        ),
        "## 6. 知识源、活跃检索索引与 Recall@K 评测\n\n"
        + f"- 标准摘要允许全文数量（应恒为 0）：`{know['standard_summary_fulltext_allowed_count']}`\n\n"
        + _md_table(
            ["知识源类型", "审核状态", "数量"],
            [[r["source_kind"], r["review_status"], r["count"]] for r in know["sources"]],
        )
        + "\n"
        + _md_table(
            ["切片类型", "数量"],
            [[r["origin_type"], r["count"]] for r in know["chunks_by_origin_type"]],
        )
        + "\n"
        + (
            "### 活跃检索索引\n\n"
            + _md_table(
                ["generation_id", "scope", "dense_backend", "embedding_model", "revision", "chunks", "sources", "is_stale"],
                [
                    [
                        ret["active_index"]["generation_id"],
                        ret["active_index"]["corpus_scope"],
                        ret["active_index"]["dense_backend"],
                        ret["active_index"]["embedding_model"],
                        ret["active_index"]["embedding_revision"],
                        ret["active_index"]["chunk_count"],
                        ret["active_index"]["source_count"],
                        ret["active_index"]["is_stale"],
                    ]
                ],
            )
            if ret["active_index"]
            else "### 活跃检索索引\n\n_尚未构建索引_\n"
        )
        + "\n"
        + (
            "### 最新评测结果\n\n"
            + f"- `run_id`: `{ret['latest_eval_run']['run_id']}` | `eval_set_version`: `{ret['latest_eval_run']['eval_set_version']}`"
            + f" | `top_k`: `{ret['latest_eval_run']['top_k']}`\n"
            + f"- 宏平均 Recall@{ret['latest_eval_run']['top_k']}：dense=`{ret['latest_eval_run']['dense_recall_at_k']:.4f}`"
            + f" | bm25=`{ret['latest_eval_run']['bm25_recall_at_k']:.4f}`"
            + f" | hybrid=`{ret['latest_eval_run']['hybrid_recall_at_k']:.4f}`\n\n"
            + _md_table(
                ["question_id", "dense", "bm25", "hybrid", "gold_exceeds_top_k", "theoretical_max_recall"],
                [
                    [
                        q["question_id"],
                        f"{q['dense']['numerator']}/{q['dense']['denominator']}",
                        f"{q['bm25']['numerator']}/{q['bm25']['denominator']}",
                        f"{q['hybrid']['numerator']}/{q['hybrid']['denominator']}",
                        q["gold_exceeds_top_k"],
                        q["theoretical_max_recall"],
                    ]
                    for q in ret["latest_eval_run"]["per_question"]
                ],
            )
            if ret["latest_eval_run"]
            else "### 最新评测结果\n\n_尚未运行评测_\n"
        ),
        "## 7. 知识图谱审核统计与双层审核案例\n\n"
        + _md_table(
            ["实体类别", "数量"],
            [[cat, cnt] for cat, cnt in kg["entities_by_category"].items()],
        )
        + "\n"
        + _md_table(
            ["断言类型", "审核状态", "数量"],
            [[r["assertion_kind"], r["review_status"], r["count"]] for r in kg["assertions_by_kind_and_status"]],
        )
        + "\n"
        + f"- 双层审核有效快照计数：`{_cell(kg['approved_snapshot_counts'])}`\n\n"
        + _md_table(
            ["assertion_id", "主体", "谓词", "客体", "证据类型", "来源/标准号/DOI/实验", "定位"],
            [
                [
                    c["assertion_id"],
                    c["subject_name"],
                    c["predicate"],
                    c["object_name"],
                    c["assertion_kind"],
                    c["standard_code"] or c["doi"] or c["experiment_record_id"] or c["source_id"],
                    c["evidence_locator"],
                ]
                for c in kg["approved_cases"]
            ],
        ),
    ]
    return "\n\n".join(sections).rstrip() + "\n"


def _validate_pack_targets(
    out: Path, *, root: Path, overwrite: bool, db_path
) -> list[Path]:
    paths: list[Path] = []
    for name in ("summary.json", "summary.md"):
        path = _validate_export_target(
            out / name, project_root=root, overwrite=overwrite, protected_paths=[db_path]
        )
        if path != out.resolve() / name or (out / name).is_symlink():
            raise PermissionError("report file must not be a symbolic link")
        paths.append(path)
    return paths


def _missing_dir_chain(path: Path) -> list[Path]:
    """Return directories that do not yet exist, ordered deepest-first for safe rollback."""
    missing: list[Path] = []
    cur = path
    while not cur.exists():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    return missing


def export_report_pack(
    db_path, output_dir=None, *, index_dir=None, overwrite=False, project_root=None
) -> dict:
    root = Path(project_root or find_project_root()).resolve()
    out = Path(output_dir or root / "docs/results").expanduser()
    if out.exists() and not out.is_dir():
        raise NotADirectoryError("output_dir must be a directory")
    # Pre-validate target path rules before acquiring the cross-process lock.
    _validate_pack_targets(out, root=root, overwrite=overwrite, db_path=db_path)
    with _output_dir_lock(out, root):
        if out.exists() and not out.is_dir():
            raise NotADirectoryError("output_dir must be a directory")
        paths = _validate_pack_targets(out, root=root, overwrite=overwrite, db_path=db_path)
        created_dirs = _missing_dir_chain(out)
        succeeded = False
        try:
            with sqlite_session(Path(db_path), readonly=True) as c:
                c.execute("BEGIN")
                payload = _collect(c, index_dir, root)
            data = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
            markdown = _render_markdown(payload)
            if (
                _has_private_path(payload)
                or _local_path(payload)
                or _has_private_path(markdown)
                or _standard_fulltext(payload)
                or _markdown_has_standard_fulltext(markdown)
            ):
                raise ValueError("report contains private paths or restricted standard fulltext")
            out.mkdir(parents=True, exist_ok=True)
            _publish_files([(paths[0], data), (paths[1], markdown)], overwrite=overwrite)
            succeeded = True
        finally:
            if not succeeded:
                for directory in created_dirs:
                    try:
                        directory.rmdir()
                    except OSError:
                        break
    return {
        "output_dir": str(out.resolve().relative_to(root))
        if out.resolve().is_relative_to(root)
        else ".",
        "files": [p.name for p in paths],
    }
