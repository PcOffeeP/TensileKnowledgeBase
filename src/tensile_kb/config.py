"""项目根锚定、写路径安全边界与外部只读源配置解析."""

from __future__ import annotations

import os
import tempfile
import tomllib
from pathlib import Path
from typing import Literal

import yaml

EXPECTED_PROJECT_NAME = "tensile-kb"
PACKAGE_PROJECT_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_EXTERNAL_SOURCES: dict[str, str] = {
    "real_visual_csv": "../TensileAgent-Finetune/data/annotation-table-full.csv",
    "synthetic_visual_csv": "../BlenderTensileVideo/datasets/video-V1/labels.csv",
    "synthetic_manifest_json": "../BlenderTensileVideo/datasets/video-V1/manifest.json",
    "public_curves_dir": "data/raw/public_curves",
    "scalar_benchmarks_dir": "data/raw/scalar_benchmarks",
    "oa_papers_dir": "data/raw/oa_papers",
}


def _is_tensile_kb_root(candidate: Path) -> bool:
    pyproject = candidate / "pyproject.toml"
    if not pyproject.is_file():
        return False
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False
    project = data.get("project")
    return isinstance(project, dict) and project.get("name") == EXPECTED_PROJECT_NAME


def find_project_root(start: Path | None = None) -> Path:
    """定位 tensile-kb 仓库根目录；若从其他仓库目录跨目录调用则安全回退到包所属根."""
    cur = (start or Path.cwd()).expanduser().resolve()
    for candidate in (cur, *cur.parents):
        if _is_tensile_kb_root(candidate):
            return candidate
    if _is_tensile_kb_root(PACKAGE_PROJECT_ROOT):
        return PACKAGE_PROJECT_ROOT
    raise RuntimeError(f"无法定位 {EXPECTED_PROJECT_NAME} 项目根目录")


def resolve_db_path(project_root: Path | None = None) -> Path:
    """解析 SQLite 主库路径（支持环境变量 TKB_DB_PATH 覆盖，保留原始路径组件供写路径守卫按文件系统语义校验）."""
    root = (project_root or find_project_root()).expanduser().resolve()
    raw = os.environ.get("TKB_DB_PATH", "var/tensile_kb.db")
    p = Path(raw).expanduser()
    return p if p.is_absolute() else (root / p)


def _allowed_temp_roots() -> tuple[Path, ...]:
    roots = {
        Path(tempfile.gettempdir()).expanduser().resolve(),
        Path("/tmp").resolve(),
        Path("/var/folders").resolve(),
    }
    return tuple(roots)


ArtifactKind = Literal["db", "normalized_channels", "index", "report", "results"]


def _traverses_root(raw_abs: Path, root: Path) -> bool:
    """Check whether any filesystem prefix along raw_abs resolves inside project root."""
    cur = Path(raw_abs.anchor)
    for part in raw_abs.parts[1:]:
        cur = cur / part
        if cur.resolve().is_relative_to(root):
            return True
    return False


def assert_writable_artifact_path(
    target: Path, *, kind: ArtifactKind = "db", project_root: Path | None = None
) -> Path:
    root = (project_root or find_project_root()).expanduser().resolve()
    raw = target.expanduser()
    raw_abs = raw if raw.is_absolute() else (Path.cwd() / raw)
    resolved = raw_abs.resolve()
    protected = [
        root.parent / "TensileAgent-Finetune", root.parent / "BlenderTensileVideo",
        *load_external_sources(root).values(), *load_extra_oa_paper_dirs(root),
    ]
    for source in protected:
        if not source.is_relative_to(root) and root.parent in source.parents:
            source = root.parent / source.relative_to(root.parent).parts[0]
        if resolved.is_relative_to(source.resolve()):
            raise PermissionError(f"Read-only source: {source}")
    if kind not in {"db", "normalized_channels", "index", "report", "results"}:
        raise ValueError(f"Unknown artifact kind: {kind}")
    if _traverses_root(raw_abs, root) or resolved.is_relative_to(root):
        allowed = root / ("docs/results" if kind == "results" else "var")
        if allowed not in resolved.parents:
            raise PermissionError(f"{kind} artifacts must reside under {allowed}")
    elif not any(tmp in resolved.parents for tmp in _allowed_temp_roots()):
        raise PermissionError(f"Outside project and temporary directories: {resolved}")
    return resolved


def assert_writable_db_path(db_path: Path, project_root: Path | None = None) -> Path:
    return assert_writable_artifact_path(db_path, kind="db", project_root=project_root)


def _source_config(root: Path) -> dict:
    cfg_rel = os.environ.get("TKB_SOURCES_CONFIG", "config/sources.local.yaml")
    cfg_path = Path(cfg_rel).expanduser()
    if not cfg_path.is_absolute():
        cfg_path = (root / cfg_path).resolve()

    if cfg_path.is_file():
        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict):
            raise ValueError(f"配置文件顶层必须为键值映射 (YAML mapping): {cfg_path}")
        ext = loaded.get("external_sources", {})
        if ext is None:
            ext = {}
        if not isinstance(ext, dict):
            raise ValueError(f"`external_sources` 字段必须为键值映射: {cfg_path}")
        return ext
    return {}


def load_external_sources(project_root: Path | None = None) -> dict[str, Path]:
    root = (project_root or find_project_root()).expanduser().resolve()
    merged = dict(DEFAULT_EXTERNAL_SOURCES)
    for key, value in _source_config(root).items():
        if key == "oa_papers_extra_dirs":
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"external_sources.{key} must be a non-empty path")
        merged[key] = value.strip()
    return {key: (root / Path(value).expanduser()).resolve() for key, value in merged.items()}


def load_extra_oa_paper_dirs(project_root: Path | None = None) -> list[Path]:
    root = (project_root or find_project_root()).expanduser().resolve()
    raw = _source_config(root).get("oa_papers_extra_dirs")
    paths = [] if raw is None else raw
    if not isinstance(paths, list) or any(not isinstance(p, str) or not p.strip() for p in paths):
        raise ValueError("oa_papers_extra_dirs must be a list of non-empty paths")
    return [(root / Path(p.strip()).expanduser()).resolve() for p in paths]
