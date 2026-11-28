"""Read-only checks for the SQLite ledger and publishable result artifacts."""

import csv
import io
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import yaml

from tensile_kb.config import find_project_root
from tensile_kb.db.connection import migration_scripts, sqlite_session, verify_history


@dataclass(frozen=True)
class AuditCheck:
    name: str
    passed: bool
    detail: str = ""


@dataclass
class AuditReport:
    checks: list[AuditCheck]
    unreadable_files: list[str]

    @property
    def passed(self) -> bool:
        return all(check.passed for check in self.checks)


_QUERIES = {
    "zero_paired_self_test": """SELECT 1 FROM datasets WHERE data_modality='paired_self_test'
        UNION ALL SELECT 1 FROM experiment_records WHERE data_modality='paired_self_test'""",
    "zero_scalar_in_experiments": """SELECT 1 FROM experiment_records JOIN datasets USING(dataset_id)
        WHERE datasets.data_modality='scalar_table'""",
    "zero_synthetic_mechanics_or_kg_obs": """SELECT 1 FROM curve_records JOIN experiment_records USING(record_id)
        WHERE origin='synthetic_geometry' UNION ALL SELECT 1 FROM kg_assertions JOIN experiment_records
        ON experiment_record_id=record_id WHERE assertion_kind='experimental_observation' AND origin='synthetic_geometry'""",
    "zero_auto_flag_human_verdict": """SELECT 1 FROM validity_reviews WHERE entry_kind='auto_flag'
        AND (human_verdict IS NOT NULL OR coalesce(trim(rule_version),'')='')""",
    "zero_standard_fulltext": """SELECT 1 FROM knowledge_sources WHERE source_kind='standard_summary'
        AND fulltext_allowed!=0
        UNION ALL SELECT 1 FROM retrieval_chunks
        WHERE fulltext_allowed=0 AND origin_type!='manual_summary'
        UNION ALL SELECT 1 FROM retrieval_chunks c JOIN knowledge_sources s ON s.source_id=c.source_id
        WHERE (s.source_kind='standard_summary' OR s.fulltext_allowed=0)
          AND (c.fulltext_allowed!=0 OR c.origin_type!='manual_summary')""",
    "zero_unapproved_source_in_approved_kg": """SELECT 1 FROM kg_assertions a JOIN knowledge_sources s USING(source_id)
        WHERE a.review_status='human_approved' AND s.review_status!='human_approved'""",
    "zero_unlicensed_fulltext_sources": """SELECT 1 FROM knowledge_sources WHERE fulltext_allowed=1
        AND coalesce(trim(license_note),'')=''""",
}


def _standard_fulltext(value) -> bool:
    if isinstance(value, dict):
        if "standard_summary" in value.values() and str(value.get("fulltext_allowed")).lower() in {
            "true",
            "1",
        }:
            return True
        return any(_standard_fulltext(v) for v in value.values())
    return isinstance(value, list) and any(_standard_fulltext(v) for v in value)


def _scan_results(directory: Path, unreadable: list[str]) -> AuditCheck:
    violations = []
    for path in directory.rglob("*"):
        if not path.is_file():
            continue
        rel = str(path.relative_to(directory))
        try:
            content = path.read_text("utf-8-sig")
        except (OSError, UnicodeError):
            unreadable.append(rel)
            continue
        ext = path.suffix.lower()
        if ext not in {".md", ".json", ".yaml", ".yml", ".csv", ".txt"}:
            continue
        private = re.search(r"/Users/|/home/|[A-Za-z]:[/\\]+Users[/\\]+", content, re.IGNORECASE)
        if ext in {".json", ".yaml", ".yml", ".csv"}:
            try:
                if ext == ".json":
                    data = json.loads(content)
                elif ext == ".csv":
                    data = list(csv.DictReader(io.StringIO(content)))
                else:
                    data = yaml.safe_load(content)
                forbidden = _standard_fulltext(data)
            except (ValueError, yaml.YAMLError, csv.Error, RecursionError):
                forbidden = True  # malformed structured report cannot establish compliance
        else:
            forbidden = "standard_summary" in content and re.search(
                r"""["']?fulltext_allowed["']?\s*:\s*(true|1)\b""", content, re.IGNORECASE
            )
        if private or forbidden:
            violations.append(rel)
    return AuditCheck("results_dir_compliance", not violations, ", ".join(violations))


def run_audit(
    db_path: Path, project_root: Path | None = None, *, results_dir: Path | None = None
) -> AuditReport:
    checks = [AuditCheck("db_exists", db_path.is_file())]
    if db_path.is_file():
        try:
            with sqlite_session(db_path, readonly=True) as conn:
                conn.execute("BEGIN")
                try:
                    scripts = migration_scripts()
                    checks.append(
                        AuditCheck(
                            "schema_migrations_valid", verify_history(conn, scripts) == len(scripts)
                        )
                    )
                except (RuntimeError, sqlite3.Error) as exc:
                    checks.append(AuditCheck("schema_migrations_valid", False, str(exc)))
                try:
                    fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
                    detail = ", ".join(f"{r[0]}->{r[2]}" for r in fk_rows[:5])
                    checks.append(AuditCheck("foreign_key_integrity", not fk_rows, detail))
                except sqlite3.Error as exc:
                    checks.append(AuditCheck("foreign_key_integrity", False, str(exc)))
                for name, query in _QUERIES.items():
                    try:
                        checks.append(AuditCheck(name, conn.execute(query).fetchone() is None))
                    except sqlite3.Error as exc:
                        checks.append(AuditCheck(name, False, str(exc)))
        except (RuntimeError, sqlite3.Error, OSError) as exc:
            checks.append(AuditCheck("database_readable", False, str(exc)))
    unreadable = []
    checks.append(
        _scan_results(
            results_dir or (project_root or find_project_root()) / "docs/results", unreadable
        )
    )
    return AuditReport(checks, unreadable)
