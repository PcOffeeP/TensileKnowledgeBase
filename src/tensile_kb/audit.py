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
from tensile_kb.domain.mechanics import (
    validate_curve_feature_params_toughness,
    validate_scalar_metrics,
)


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
    "zero_rejected_source_chunks": """SELECT 1 FROM retrieval_chunks c JOIN knowledge_sources s
        USING(source_id) WHERE s.review_status='rejected'""",
    "zero_unapproved_source_chunks": """SELECT 1 FROM retrieval_chunks c JOIN knowledge_sources s
        USING(source_id) WHERE s.review_status!='human_approved'""",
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


_PRIVATE_PATH_RE = re.compile(r"/Users/|/home/|[A-Za-z]:[/\\]+Users[/\\]+", re.IGNORECASE)
_PUBLIC_URL_RE = re.compile(
    r"(?:https?://(?:[^\s\"'`<>|，；。！？、：()（）]|[(（](?!/|[^)）]*[：:=])[^)）\s\"'`<>|，；。！？、=]*[)）])+|"
    r"external://[A-Za-z0-9][A-Za-z0-9._-]{0,63})",
    re.IGNORECASE,
)
_FILE_URI_RE = re.compile(r"(?<![A-Za-z0-9])file:/", re.IGNORECASE)
_WINDOWS_ABS_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[/\\]|\\\\[^\s/\\\"'`<>|]+\\")
_TOKEN_SPLIT_RE = re.compile(r"[\s\"'`<>|,:;，；。！？、：=]+")
_POSIX_SEG = r"[^\s/\"'`<>|,:;，；。！？()（）\[\]{}]+"
_LEFT_BOUNDARY_ABS_MULTI_RE = re.compile(
    rf"(?:^|[\s\"'`<>|,:;，；。！？、：=（(\[\{{])/(?:{_POSIX_SEG}/)+{_POSIX_SEG}"
)
_CJK_LEADIN_ABS_MULTI_RE = re.compile(
    rf"(?:(?:文件|副本|路径|地址|许可证|许可|协议)[在于见]"
    rf"|位于|保存在|存放在|见于"
    rf"|(?:^|[\s\"'`<>|,:;，；。！？、：=（(\[\{{])(?:详见|参见|请见))"
    rf"/(?:{_POSIX_SEG}/)+{_POSIX_SEG}"
)
_POSIX_ABS_ROOT_RE = re.compile(
    r"^/(?:Users|home|mnt|tmp|var|etc|opt|root|Volumes|private|data|srv|usr|bin|sbin|lib|proc|sys)(?:/|$)",
    re.IGNORECASE,
)
_INLINE_OS_ROOT_RE = re.compile(
    r"(?<![A-Za-z0-9._/-])/(?:Users|home|mnt|tmp|var|etc|opt|root|Volumes|private|proc|sys)/",
    re.IGNORECASE,
)
_FULLTEXT_TRUE_RE = re.compile(r"""["']?fulltext_allowed["']?\s*:\s*(true|1)\b""", re.IGNORECASE)
_FENCED_BLOCK_RE = re.compile(r"```([^\n`]*)\n(.*?)```", re.DOTALL)


def _strip_outer_wrappers(token: str) -> str:
    pairs = (("(", ")"), ("（", "）"), ("[", "]"), ("{", "}"))
    changed = True
    while changed and len(token) >= 2:
        changed = False
        for left, right in pairs:
            if token.startswith(left) and token.endswith(right):
                token = token[1:-1]
                changed = True
    return token.lstrip("（([{")


def _string_has_local_or_private_path(text: str) -> bool:
    if _PRIVATE_PATH_RE.search(text) is not None or _FILE_URI_RE.search(text) is not None:
        return True
    scrubbed = _PUBLIC_URL_RE.sub(" ", text)
    if (
        _WINDOWS_ABS_RE.search(scrubbed) is not None
        or _LEFT_BOUNDARY_ABS_MULTI_RE.search(scrubbed) is not None
        or _CJK_LEADIN_ABS_MULTI_RE.search(scrubbed) is not None
    ):
        return True
    for raw_token in _TOKEN_SPLIT_RE.split(scrubbed):
        if not raw_token or "/" not in raw_token:
            continue
        token = _strip_outer_wrappers(raw_token)
        if token.startswith("/"):
            parts = [p for p in token.split("/") if p]
            if len(parts) >= 2 or _POSIX_ABS_ROOT_RE.match(token) is not None:
                return True
        elif _INLINE_OS_ROOT_RE.search(token) is not None:
            return True
    return False


def _has_private_path(value, _seen: set[int] | None = None) -> bool:
    if isinstance(value, str):
        return _string_has_local_or_private_path(value)
    if isinstance(value, (dict, list)):
        seen = set() if _seen is None else _seen
        obj_id = id(value)
        if obj_id in seen:
            return False
        seen.add(obj_id)
        try:
            if isinstance(value, dict):
                return any(
                    _has_private_path(k, seen) or _has_private_path(v, seen)
                    for k, v in value.items()
                )
            return any(_has_private_path(item, seen) for item in value)
        finally:
            seen.discard(obj_id)
    return False


def _standard_fulltext(value, _seen: set[int] | None = None) -> bool:
    if isinstance(value, (dict, list)):
        seen = set() if _seen is None else _seen
        obj_id = id(value)
        if obj_id in seen:
            return True  # cyclic YAML/object graph cannot establish compliance
        seen.add(obj_id)
        try:
            if isinstance(value, dict):
                if "standard_summary" in value.values() and str(
                    value.get("fulltext_allowed")
                ).lower() in {"true", "1"}:
                    return True
                return any(_standard_fulltext(v, seen) for v in value.values())
            return any(_standard_fulltext(v, seen) for v in value)
        finally:
            seen.discard(obj_id)
    return False


def _split_md_table_row(line: str) -> list[str]:
    stripped = line.strip().removeprefix("|").removesuffix("|")
    return [cell.strip().strip("`*_ ") for cell in stripped.split("|")]


def _table_block_standard_fulltext(lines: list[str]) -> bool:
    rows = [_split_md_table_row(ln) for ln in lines]
    if len(rows) >= 2 and all(re.fullmatch(r":?-{2,}:?", c or "") for c in rows[1]):
        headers = [h.lower() for h in rows[0]]
        for data_row in rows[2:]:
            row_map = {
                headers[idx]: data_row[idx]
                for idx in range(min(len(headers), len(data_row)))
            }
            if _standard_fulltext(row_map):
                return True
    return any(
        "standard_summary" in ln and _FULLTEXT_TRUE_RE.search(ln) is not None for ln in lines
    )


def _text_block_standard_fulltext(block: str) -> bool:
    # Split Markdown table rows and correlate header/cell columns so pipe tables
    # are checked per row without cross-row false positives.
    lines = [ln for ln in block.splitlines() if ln.strip()]
    if lines and all(ln.lstrip().startswith("|") for ln in lines):
        return _table_block_standard_fulltext(lines)
    return "standard_summary" in block and _FULLTEXT_TRUE_RE.search(block) is not None


def _markdown_has_standard_fulltext(content: str) -> bool:
    outside_parts: list[str] = []
    pos = 0
    for match in _FENCED_BLOCK_RE.finditer(content):
        outside_parts.append(content[pos : match.start()])
        pos = match.end()
        lang = match.group(1).strip().lower()
        body = match.group(2)
        if lang in {"json", "yaml", "yml"}:
            try:
                parsed = json.loads(body) if lang == "json" else yaml.safe_load(body)
            except (ValueError, yaml.YAMLError, RecursionError):
                parsed = None
            if isinstance(parsed, (dict, list)):
                if _standard_fulltext(parsed):
                    return True
                continue
        for sub in re.split(r"\n\s*\n", body):
            if _text_block_standard_fulltext(sub):
                return True
    outside_parts.append(content[pos:])
    for chunk in outside_parts:
        for sub in re.split(r"\n\s*\n|^#{1,6}\s+.*$|^---+\s*$", chunk, flags=re.MULTILINE):
            if sub.strip() and _text_block_standard_fulltext(sub):
                return True
    return False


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
        private = _string_has_local_or_private_path(content)
        if ext in {".json", ".yaml", ".yml", ".csv"}:
            try:
                if ext == ".json":
                    data = json.loads(content)
                elif ext == ".csv":
                    data = list(csv.DictReader(io.StringIO(content)))
                else:
                    data = yaml.safe_load(content)
                private = private or _has_private_path(data)
                forbidden = _standard_fulltext(data)
            except (ValueError, yaml.YAMLError, csv.Error, RecursionError):
                forbidden = True  # malformed structured report cannot establish compliance
        else:
            forbidden = _markdown_has_standard_fulltext(content)
        if private or forbidden:
            violations.append(rel)
    return AuditCheck("results_dir_compliance", not violations, ", ".join(violations))


def _format_audit_samples(samples: list[str], total: int) -> str:
    if not samples:
        return ""
    suffix = f" (+{total - len(samples)} more)" if total > len(samples) else ""
    return "; ".join(samples) + suffix


def _scalar_physics_checks(conn) -> list[AuditCheck]:
    error_samples: list[str] = []
    warning_samples: list[str] = []
    error_total = 0
    warning_total = 0
    try:
        cursor = conn.execute(
            "SELECT benchmark_id, material_class, process_params_json, reported_metrics_json "
            "FROM scalar_benchmarks ORDER BY benchmark_id"
        )
        for row in cursor:
            bid, material_class, raw_proc_json, raw_json = row[0], row[1], row[2], row[3]
            try:
                metrics = json.loads(raw_json)
                if not isinstance(metrics, dict):
                    raise TypeError("reported_metrics_json must be a JSON object")
                proc = json.loads(raw_proc_json) if raw_proc_json else None
                if proc is not None and not isinstance(proc, dict):
                    proc = None
            except (ValueError, TypeError) as exc:
                error_total += 1
                if len(error_samples) < 5:
                    error_samples.append(f"{bid}: invalid reported_metrics_json ({exc})")
                continue
            report = validate_scalar_metrics(
                metrics, material_class=material_class, process_params=proc
            )
            for err in report.errors:
                error_total += 1
                if len(error_samples) < 5:
                    error_samples.append(f"{bid}: {err.code}")
            for warn in report.warnings:
                warning_total += 1
                if len(warning_samples) < 5:
                    warning_samples.append(f"{bid}: {warn.code}")
    except sqlite3.Error as exc:
        return [
            AuditCheck("scalar_physics_constraints", False, str(exc)),
            AuditCheck("scalar_physics_soft_warnings", True, ""),
        ]
    return [
        AuditCheck(
            "scalar_physics_constraints",
            error_total == 0,
            _format_audit_samples(error_samples, error_total),
        ),
        AuditCheck(
            "scalar_physics_soft_warnings",
            True,
            _format_audit_samples(warning_samples, warning_total),
        ),
    ]


def _curve_toughness_check(conn) -> AuditCheck:
    samples: list[str] = []
    total = 0
    try:
        cursor = conn.execute(
            "SELECT curve_id, stress_convention, strain_method, peak_stress_mpa, feature_params_json "
            "FROM curve_records ORDER BY curve_id"
        )
        for row in cursor:
            cid, stress_conv, strain_method, peak_stress, raw_json = (
                row[0],
                row[1],
                row[2],
                row[3],
                row[4],
            )
            try:
                params = json.loads(raw_json)
                if not isinstance(params, dict):
                    raise TypeError("feature_params_json must be a JSON object")
            except (ValueError, TypeError) as exc:
                total += 1
                if len(samples) < 5:
                    samples.append(f"{cid}: invalid feature_params_json ({exc})")
                continue
            for msg in validate_curve_feature_params_toughness(
                stress_conv, params, peak_stress_mpa=peak_stress, strain_method=strain_method
            ):
                total += 1
                if len(samples) < 5:
                    samples.append(f"{cid}: {msg}")
    except sqlite3.Error as exc:
        return AuditCheck("curve_toughness_bounds", False, str(exc))
    return AuditCheck("curve_toughness_bounds", total == 0, _format_audit_samples(samples, total))


def database_checks(conn):
    checks = []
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
    checks.extend(_scalar_physics_checks(conn))
    checks.append(_curve_toughness_check(conn))
    return checks


def run_audit(
    db_path: Path, project_root: Path | None = None, *, results_dir: Path | None = None
) -> AuditReport:
    checks = [AuditCheck("db_exists", db_path.is_file())]
    if db_path.is_file():
        try:
            with sqlite_session(db_path, readonly=True) as conn:
                conn.execute("BEGIN")
                checks.extend(database_checks(conn))
        except (RuntimeError, sqlite3.Error, OSError) as exc:
            checks.append(AuditCheck("database_readable", False, str(exc)))
    unreadable = []
    checks.append(
        _scan_results(
            results_dir or (project_root or find_project_root()) / "docs/results", unreadable
        )
    )
    return AuditReport(checks, unreadable)
