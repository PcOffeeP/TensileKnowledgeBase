"""项目根锚定、写路径安全边界与外部只读源配置解析."""

from __future__ import annotations

import os
import tempfile
import tomllib
from pathlib import Path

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
    """解析并规范化 SQLite 主库路径（支持环境变量 TKB_DB_PATH 覆盖）."""
    root = (project_root or find_project_root()).expanduser().resolve()
    raw = os.environ.get("TKB_DB_PATH", "var/tensile_kb.db")
    p = Path(raw).expanduser()
    return p.resolve() if p.is_absolute() else (root / p).resolve()


def _allowed_temp_roots() -> tuple[Path, ...]:
    roots = {
        Path(tempfile.gettempdir()).expanduser().resolve(),
        Path("/tmp").resolve(),
        Path("/var/folders").resolve(),
    }
    return tuple(roots)


def assert_writable_db_path(db_path: Path, project_root: Path | None = None) -> Path:
    """强制校验写库路径仅允许落在本项目根目录内或系统临时目录（严防跨目录污染相邻只读仓库）."""
    root = (project_root or find_project_root()).expanduser().resolve()
    resolved = db_path.expanduser().resolve()

    # 显式拦截任何落入本项目外部只读源或其父级相邻仓库的路径
    for src_path in load_external_sources(root).values():
        src_resolved = src_path.expanduser().resolve()
        if not src_resolved.is_relative_to(root):
            # 若外部源位于同级工作区（如 ../BlenderTensileVideo/...），锁定整个相邻仓库根
            guard_root = src_resolved
            if root.parent in src_resolved.parents:
                rel_parts = src_resolved.relative_to(root.parent).parts
                if rel_parts:
                    guard_root = (root.parent / rel_parts[0]).resolve()
            if resolved == guard_root or resolved.is_relative_to(guard_root):
                raise PermissionError(
                    f"拒绝写入外部只读源或相邻仓库路径: {resolved} (受保护根: {guard_root})"
                )

    if resolved.is_relative_to(root):
        return resolved
    if any(resolved.is_relative_to(tmp_root) for tmp_root in _allowed_temp_roots()):
        return resolved

    raise PermissionError(
        f"拒绝向本项目与系统临时目录之外写入 SQLite 数据库: {resolved} (项目根: {root})"
    )


def load_external_sources(project_root: Path | None = None) -> dict[str, Path]:
    """加载外部数据源路径映射（优先读取 gitignored 的 config/sources.local.yaml）."""
    root = (project_root or find_project_root()).expanduser().resolve()
    merged = dict(DEFAULT_EXTERNAL_SOURCES)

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
        for k, v in ext.items():
            if not isinstance(v, str) or not v.strip():
                raise ValueError(f"`external_sources.{k}` 必须为非空路径字符串: {cfg_path}")
            merged[str(k)] = v.strip()

    resolved: dict[str, Path] = {}
    for key, path_str in merged.items():
        p = Path(path_str).expanduser()
        resolved[key] = p.resolve() if p.is_absolute() else (root / p).resolve()
    return resolved
