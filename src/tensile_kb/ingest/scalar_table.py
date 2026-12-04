from fractions import Fraction

import yaml

from tensile_kb.datasets.config import ScalarDatasetConfig
from tensile_kb.datasets.table import finite, read_rows
from tensile_kb.db.connection import init_database, sqlite_session
from tensile_kb.domain.mechanics import SCALAR_PHYSICS_RULE_VERSION
from tensile_kb.domain.models import ScalarBenchmarkContract
from tensile_kb.ingest.dataset_batch import begin_batch, digest, persist

SCALAR_IMPORTER_VERSION = f"scalar_table_v2:{SCALAR_PHYSICS_RULE_VERSION}"


def _map(row, columns):
    mapped = {}
    for key, spec in columns.items():
        value = row[spec.source_column]
        if value is None or not str(value).strip():
            if spec.required:
                raise ValueError(f"missing {spec.source_column}")
            continue
        if spec.value_type == "str":
            mapped[key] = str(value)
        elif spec.value_type == "int":
            scaled = Fraction(str(value)) * Fraction(str(spec.scale))
            if scaled.denominator != 1:
                raise ValueError(f"non-integral {key}")
            mapped[key] = scaled.numerator
        else:
            mapped[key] = finite(finite(value) * spec.scale)
    return mapped


def import_scalar_table(db_path, config, file):
    config_data = config.read_bytes()
    cfg = ScalarDatasetConfig.model_validate(yaml.safe_load(config_data))
    data = file.read_bytes()
    required = {
        v.source_column for v in [*cfg.process_param_columns.values(), *cfg.metric_columns.values()]
    }
    required.update(k for k in (cfg.material_grade_column, cfg.row_id_column) if k)
    rows = list(read_rows(data, cfg, required))
    init_database(db_path)
    with sqlite_session(db_path) as conn:
        batch, noop = begin_batch(
            conn,
            cfg,
            "scalar_table",
            SCALAR_IMPORTER_VERSION,
            file,
            digest(data),
            digest(config_data),
            len(rows),
        )
        if not noop:
            models = []
            seen = set()
            for i, row in enumerate(rows, 1):
                raw_id = row[cfg.row_id_column] if cfg.row_id_column else f"row_{i:04d}"
                ident = "" if raw_id is None else str(raw_id).strip()
                if not ident or ident in seen:
                    raise ValueError("empty or duplicate source_row_id")
                seen.add(ident)
                grade = row.get(cfg.material_grade_column)
                models.append(
                    ScalarBenchmarkContract(
                        dataset_id=cfg.dataset_id,
                        batch_id=batch,
                        source_row_id=ident,
                        benchmark_id=f"{cfg.dataset_id}::{ident}",
                        material_class=cfg.material_class,
                        material_grade=str(grade) if grade is not None else None,
                        source_doi=cfg.source_doi,
                        raw_row=row,
                        process_params=_map(row, cfg.process_param_columns),
                        reported_metrics=_map(row, cfg.metric_columns),
                    )
                )
            # Reconcile removed rows cleanly inside the single transaction:
            # positional snapshots replace cleanly; keyed snapshots prune removed IDs.
            if cfg.row_id_column is None:
                conn.execute("DELETE FROM scalar_benchmarks WHERE dataset_id=?", (cfg.dataset_id,))
            else:
                active = [m.source_row_id for m in models]
                conn.execute(
                    f"DELETE FROM scalar_benchmarks WHERE dataset_id=? "
                    f"AND source_row_id NOT IN ({','.join('?' for _ in active)})",
                    (cfg.dataset_id, *active),
                )
            for model in models:
                persist(
                    conn,
                    "scalar_benchmarks",
                    ["dataset_id", "source_row_id"],
                    model,
                    ["raw_row", "process_params", "reported_metrics"],
                )
    return {
        "batch_id": batch,
        "dataset_id": cfg.dataset_id,
        "skipped_noop": noop,
        "row_count": len(rows),
    }
