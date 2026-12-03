"""Exact macro recall over unique source documents, not chunks."""

import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated
from uuid import uuid4

import yaml
from pydantic import Field, field_validator

from tensile_kb.config import assert_writable_artifact_path, find_project_root
from tensile_kb.db.connection import sqlite_session
from tensile_kb.domain.enums import ChunkOriginType, KnowledgeSourceKind
from tensile_kb.domain.models import ContractBase

from .search import MODES, Retriever

Nonempty = Annotated[str, Field(min_length=1)]


class EvalQuestionContract(ContractBase):
    question_id: Nonempty
    query: Nonempty
    gold_source_ids: list[Nonempty] = Field(min_length=1)
    material_class: str | None = None
    source_kind: KnowledgeSourceKind | None = None
    origin_type: ChunkOriginType | None = None
    notes: str | None = None

    @field_validator("gold_source_ids")
    @classmethod
    def distinct_gold(cls, ids):
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate gold source ID")
        return ids


class EvalSetContract(ContractBase):
    eval_set_version: Nonempty
    questions: list[EvalQuestionContract] = Field(min_length=1)

    @field_validator("questions")
    @classmethod
    def distinct_questions(cls, qs):
        if len({q.question_id for q in qs}) != len(qs):
            raise ValueError("duplicate question ID")
        return qs


def _validate_export_target(
    path,
    *,
    project_root=None,
    overwrite=False,
    protected_paths=(),
):
    root = (project_root or find_project_root()).resolve()
    raw = Path(path).expanduser()
    kind = "results" if raw.resolve().is_relative_to(root / "docs/results") else "report"
    resolved = assert_writable_artifact_path(raw, kind=kind, project_root=root)
    if (
        resolved.is_relative_to(root)
        and kind == "report"
        and not resolved.is_relative_to(root / "var/reports")
    ):
        raise PermissionError("reports must reside in docs/results or var/reports")
    if resolved.is_dir():
        raise IsADirectoryError(f"export target is a directory: {resolved}")
    if resolved.suffix not in {".json", ".md"}:
        raise ValueError("report must use .json or .md")
    for protected in protected_paths:
        if protected is None:
            continue
        p_resolved = Path(protected).expanduser().resolve()
        same = resolved == p_resolved or (
            resolved.exists() and p_resolved.exists() and resolved.samefile(p_resolved)
        )
        if same:
            raise ValueError("export path cannot overwrite input eval_set or database")
    if resolved.exists() and not overwrite:
        raise FileExistsError(f"export target already exists (use overwrite=True): {resolved}")
    return resolved


def _write_report_file(path: Path, text: str, *, overwrite: bool) -> None:
    tmp = None
    try:
        with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(text)
        if overwrite:
            os.replace(tmp, path)
        else:
            os.link(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def run_eval(
    db_path,
    eval_set,
    index_dir=None,
    *,
    top_k=5,
    project_root=None,
    embedder=None,
    export=None,
    overwrite=False,
):
    if top_k < 1:
        raise ValueError("top_k must be positive")
    eval_set_path = None
    if isinstance(eval_set, (str, Path)):
        eval_set_path = Path(eval_set)
        eval_set = yaml.safe_load(eval_set_path.read_text("utf-8"))
    spec = EvalSetContract.model_validate(eval_set)
    export_target = (
        _validate_export_target(
            export,
            project_root=project_root,
            overwrite=overwrite,
            protected_paths=(db_path, eval_set_path),
        )
        if export is not None
        else None
    )

    # Perform all inference and scoring under a read-only SQLite snapshot so concurrent
    # writers (ingest/review) are never blocked while the embedding model runs.
    with sqlite_session(db_path, readonly=True) as conn:
        conn.execute("BEGIN")
        engine = Retriever(conn, index_dir, project_root, embedder, formal_only=True)
        m = engine.manifest
        missing = {i for q in spec.questions for i in q.gold_source_ids} - set(m["source_ids"])
        if missing:
            raise ValueError(f"missing gold sources: {sorted(missing)}")
        details = []
        for q in spec.questions:
            filters = q.model_dump(
                include={"material_class", "source_kind", "origin_type"}, exclude_none=True
            )
            ranked = engine.ranked(
                q.query,
                filters,
                m["candidate_top_k"],
                mode="all",
                min_unique_sources=top_k,
            )
            count = len(q.gold_source_ids)
            item = {
                "question_id": q.question_id,
                "query": q.query,
                "gold_source_ids": q.gold_source_ids,
                "gold_count": count,
                "gold_exceeds_top_k": count > top_k,
                "theoretical_max_recall": min(top_k, count) / count,
            }
            for mode, rows in ranked.items():
                ids = list(dict.fromkeys(r["source_id"] for r in rows))[:top_k]
                hits = [i for i in ids if i in q.gold_source_ids]
                item[mode] = {
                    "retrieved_source_ids": ids,
                    "hits": hits,
                    "numerator": len(hits),
                    "denominator": count,
                    "recall_at_k": len(hits) / count,
                }
            details.append(item)

    scores = {
        mode + "_recall_at_k": sum(q[mode]["recall_at_k"] for q in details) / len(details)
        for mode in MODES
    }
    config = {
        k: m[k]
        for k in (
            "generation_id",
            "corpus_sha256",
            "dense_backend",
            "embedding_model",
            "embedding_revision",
            "tokenizer_backend",
            "tokenizer_version",
            "rrf_k",
            "candidate_top_k",
        )
    }
    run = dict(
        run_id=uuid4().hex,
        eval_set_version=spec.eval_set_version,
        question_count=len(details),
        top_k=top_k,
        **scores,
    )
    with sqlite_session(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """INSERT INTO eval_runs(run_id,eval_set_version,question_count,top_k,dense_recall_at_k,bm25_recall_at_k,hybrid_recall_at_k,config_json,per_question_json)
                     VALUES(:run_id,:eval_set_version,:question_count,:top_k,:dense_recall_at_k,:bm25_recall_at_k,:hybrid_recall_at_k,:config,:details)""",
            {**run, "config": json.dumps(config), "details": json.dumps(details)},
        )
    report = {**run, **config, "per_question": details}
    if export_target is not None:
        export_eval_report(
            report,
            export,
            project_root=project_root,
            overwrite=overwrite,
            protected_paths=(db_path, eval_set_path),
        )
    return report


def show_eval_run(db_path, run_id=None):
    with sqlite_session(db_path, readonly=True) as conn:
        row = conn.execute(
            "SELECT * FROM eval_runs WHERE ? IS NULL OR run_id=? ORDER BY rowid DESC LIMIT 1",
            (run_id, run_id),
        ).fetchone()
    if row is None:
        raise LookupError("evaluation run not found")
    run = dict(row)
    run.pop("created_at")
    run.update(json.loads(run.pop("config_json")))
    run["per_question"] = json.loads(run.pop("per_question_json"))
    return run


def _recall(value):
    value = float(value)
    if not 0 <= value <= 1:
        raise ValueError("invalid recall metric")
    return value


def safe_eval_summary(run):
    summary = {k: run[k] for k in ("run_id", "eval_set_version", "generation_id", "corpus_sha256")}
    summary["top_k"] = int(run["top_k"])
    for mode in MODES:
        key = mode + "_recall_at_k"
        summary[key] = _recall(run[key])
    summary["per_question"] = []
    for q in run["per_question"]:
        count = int(q["gold_count"])
        item = {
            "question_id": q["question_id"],
            "gold_count": count,
            "gold_exceeds_top_k": count > summary["top_k"],
            "theoretical_max_recall": _recall(q["theoretical_max_recall"]),
        }
        for m in MODES:
            item[m] = {k: int(q[m][k]) for k in ("numerator", "denominator")}
        summary["per_question"].append(item)
    ids = [summary[k] for k in ("run_id", "eval_set_version", "generation_id", "corpus_sha256")] + [
        q["question_id"] for q in summary["per_question"]
    ]
    if any(not re.fullmatch(r"[\w.-]{1,128}", s) for s in ids):
        raise ValueError("report identifiers must be publication safe")
    return summary


def export_eval_report(run, path, *, project_root=None, overwrite=False, protected_paths=()):
    """Export only identifiers and numeric metrics; never query, notes, or retrieved text."""
    path = _validate_export_target(
        path, project_root=project_root, overwrite=overwrite, protected_paths=protected_paths
    )
    summary = safe_eval_summary(run)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == ".json":
        _write_report_file(path, json.dumps(summary, ensure_ascii=False, indent=2), overwrite=overwrite)
    elif path.suffix == ".md":
        lines = [f"- {k}: {v}" for k, v in summary.items() if k != "per_question"]
        lines.extend(
            [
                "",
                "| question_id | dense | bm25 | hybrid | theoretical_max_recall |",
                "|---|---|---|---|---|",
            ]
        )
        for q in summary["per_question"]:
            fractions = [f"{q[m]['numerator']}/{q[m]['denominator']}" for m in MODES]
            lines.append(
                "| "
                + " | ".join([q["question_id"], *fractions, str(q["theoretical_max_recall"])])
                + " |"
            )
        _write_report_file(path, "\n".join(lines) + "\n", overwrite=overwrite)
    else:
        raise ValueError("report must use .json or .md")
    return path
