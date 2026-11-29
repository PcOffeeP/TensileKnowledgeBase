import csv
import hashlib
import io
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from tensile_kb.config import assert_writable_artifact_path
from tensile_kb.datasets.table import finite, read_rows

UNITS = {
    "time_s": {"s": 1, "ms": 0.001, "min": 60},
    "load_n": {"N": 1, "kN": 1000},
    "displacement_mm": {"mm": 1, "m": 1000, "um": 0.001},
    "strain": {"ratio": 1, "mm_per_mm": 1, "percent": 0.01, "%": 0.01},
    "stress_mpa": {"MPa": 1, "Pa": 1e-6, "kPa": 0.001, "GPa": 1000},
}


def normalize_channels(data, cfg):
    columns = {}
    for key, units in UNITS.items():
        if spec := getattr(cfg.columns, key):
            if spec.unit not in units:
                raise ValueError(f"unsupported {key} unit: {spec.unit}")
            columns[key] = (spec.source_column, units[spec.unit])
    rows = []
    for source in read_rows(data, cfg, [name for name, _ in columns.values()]):
        row = {key: finite(finite(source[name]) * scale) for key, (name, scale) in columns.items()}
        if (
            "stress_mpa" not in row
            and cfg.cross_section_area_mm2
            and cfg.stress_convention == "engineering"
        ):
            row["stress_mpa"] = finite(row["load_n"] / cfg.cross_section_area_mm2)
        rows.append(row)
    if len(rows) < 2:
        raise ValueError("curve requires at least two points")
    return rows


def render_normalized_channels_bytes(rows) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=list(UNITS))
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8")


def write_normalized_channels_atomic(
    target_path: Path, rows, *, project_root=None, payload: bytes | None = None
) -> tuple[Path, str]:
    resolved = assert_writable_artifact_path(
        target_path, kind="normalized_channels", project_root=project_root
    )
    data = payload if payload is not None else render_normalized_channels_bytes(rows)
    checksum = hashlib.sha256(data).hexdigest()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=resolved.parent, delete=False, mode="wb") as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            os.replace(tmp, resolved)
        finally:
            tmp.unlink(missing_ok=True)
    return resolved, checksum
