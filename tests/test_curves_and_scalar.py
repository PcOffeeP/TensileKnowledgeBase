import hashlib
import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from tensile_kb.cli import app
from tensile_kb.db.connection import sqlite_session

TEMPLATES = Path(__file__).resolve().parents[1] / "config/datasets"
SCALAR = TEMPLATES / "zenodo_16815549_scalar.example.yaml"
PEEK = TEMPLATES / "zenodo_15462543_peek_iso527.example.yaml"


def cli(*args, ok=True):
    result = CliRunner().invoke(app, list(map(str, args)))
    assert (result.exit_code == 0) == ok, (result.output, result.exception)
    return result.output


def test_templates():
    from tensile_kb.datasets.config import load_curve_dataset_config, load_scalar_dataset_config

    assert load_scalar_dataset_config(SCALAR).source_doi.endswith("16815549")
    for file in [
        PEEK,
        TEMPLATES / "rule_framework_metal_gbt228_1.yaml",
        TEMPLATES / "rule_framework_ceramic_astm_c1273.yaml",
    ]:
        cfg = load_curve_dataset_config(file)
        assert cfg.rule_status == (
            "extracted_descriptive" if file == PEEK else "rule_framework_pending_data"
        )
        for change in [{"data_modality": "paired_self_test"}, {"origin": "synthetic_geometry"}]:
            with pytest.raises(ValueError):
                type(cfg).model_validate(cfg.model_dump() | change)


def test_scalar_integer_and_source_identity(tmp_path):
    config, source, db = tmp_path / "config.yaml", tmp_path / "source.csv", tmp_path / "db"
    cfg = yaml.safe_load(SCALAR.read_bytes())
    cfg.update(
        row_id_column="id",
        process_param_columns={"cycle_count": {"source_column": "cycles", "value_type": "int"}},
    )
    config.write_text(yaml.safe_dump(cfg))
    source.write_text("id,cycles,strength\na,9007199254740993,90\n")
    args = ["ingest", "scalar", "--config", config, "--db", db, "--file"]
    cli(*args, source)
    other = tmp_path / "other.csv"
    other.write_bytes(source.read_bytes())
    cli(*args, other, ok=False)
    source.write_text("id,cycles,strength\na,9,80\na,7,85\n")
    cli(*args, source, ok=False)
    with sqlite_session(db, readonly=True) as conn:
        record = conn.execute("SELECT * FROM scalar_benchmarks").fetchone()
        assert record["benchmark_id"] == "zenodo.16815549::a"
        assert json.loads(record["process_params_json"]) == {"cycle_count": 9007199254740993}
        assert conn.execute("SELECT COUNT(*) FROM ingest_batches").fetchone()[0] == 1


def test_scalar_csv(tmp_path):
    db, source = tmp_path / "kb.db", tmp_path / "table.csv"
    source.write_text("temperature,strength,note\n350,95,样品\n", encoding="utf-8-sig")
    args = ["ingest", "scalar", "--config", SCALAR, "--file", source, "--db", db, "--json"]
    cli(*args)
    cli(*args)
    source.write_text("temperature\n3\n")
    cli(*args, ok=False)
    with sqlite_session(db, readonly=True) as c:
        row = c.execute("SELECT * FROM scalar_benchmarks").fetchone()
        assert json.loads(row["raw_row_json"])["note"] == "样品"
        assert json.loads(row["reported_metrics_json"]) == {"tensile_strength_mpa": 95}
        assert json.loads(row["process_params_json"]) == {"temperature_c": 350}
        for table, n in [("experiment_records", 0), ("curve_records", 0), ("ingest_batches", 1)]:
            assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == n
    cli("audit", "--db", db, "--strict")


@pytest.mark.curves
def test_curve_review_and_rollback(tmp_path):
    pytest.importorskip("numpy")
    db, inputs, outputs = tmp_path / "kb.db", tmp_path / "inputs", tmp_path / "channels"
    inputs.mkdir()
    source = inputs / "x.csv"
    data = "strain,stress\n.0005,2\n.001,4\n.0015,6\n.002,8\n.0025,10\n.01,80\n.02,61\n.03,95\n.04,50\n"
    source.write_text(data)
    args = [
        "ingest",
        "curves",
        "--config",
        PEEK,
        "--input-dir",
        inputs,
        "--channels-dir",
        outputs,
        "--db",
        db,
    ]
    assert not json.loads(cli(*args))["skipped_noop"]
    assert json.loads(cli(*args))["skipped_noop"]
    with sqlite_session(db, readonly=True) as c:
        r = c.execute("SELECT * FROM curve_records").fetchone()
        assert r["linear_slope_mpa"] == pytest.approx(4000)
        assert r["linear_r2"] > 0.9999 and r["slope_point_count"] == 5
        assert r["peak_stress_mpa"] == 95 and r["load_drop_count"] == 2
        assert r["max_drop_ratio"] == pytest.approx(45 / 95)
        details = json.loads(r["feature_params_json"])
        assert details["pre_peak_drop_count"] == details["post_peak_drop_count"] == 1
        assert details["max_pre_peak_drop_ratio"] == pytest.approx(0.2)
        assert r["rule_status"] == "extracted_descriptive"
        path = Path(r["normalized_channels_path"])
        assert not path.is_absolute()
        assert (
            hashlib.sha256((tmp_path / path).read_bytes()).hexdigest()
            == r["normalized_channels_sha256"]
        )
        assert (
            c.execute("SELECT flag_code FROM validity_reviews").fetchone()[0]
            == "curve_pre_peak_load_drop"
        )
    cli(
        "review",
        "decide",
        r["record_id"],
        "--verdict",
        "valid",
        "--reviewer",
        "A",
        "--rationale",
        "checked",
        "--db",
        db,
    )
    with sqlite_session(db, readonly=True) as c:
        human = c.execute(
            "SELECT review_id FROM validity_reviews WHERE entry_kind='human_verdict'"
        ).fetchone()[0]
    # Re-importing the SAME curve file with updated extraction config preserves human verdict & reconciles auto-flags.
    relaxed_cfg_path = tmp_path / "relaxed_peek.yaml"
    relaxed_cfg = yaml.safe_load(PEEK.read_bytes())
    relaxed_cfg["extraction"]["pre_peak_slip_drop_ratio"] = 0.50
    relaxed_cfg_path.write_text(yaml.safe_dump(relaxed_cfg))
    relaxed_args = [
        "ingest",
        "curves",
        "--config",
        relaxed_cfg_path,
        "--input-dir",
        inputs,
        "--channels-dir",
        outputs,
        "--db",
        db,
    ]
    cli(*relaxed_args)
    with sqlite_session(db, readonly=True) as c:
        assert [x[0] for x in c.execute("SELECT review_id FROM validity_reviews")] == [human]
    # Overwriting the reviewed curve file's raw content must fail closed so old verdict never applies to new data.
    source.write_text(data.replace(".02,61", ".02,85").replace(".03,95", ".03,96"))
    cli(*relaxed_args, ok=False)
    # Restoring original bytes and testing DB-trigger rollback leaves normalized outputs clean.
    source.write_text(data)
    with sqlite_session(db) as c:
        assert c.execute("SELECT peak_stress_mpa FROM curve_records").fetchone()[0] == 95
        c.execute(
            "CREATE TRIGGER reject BEFORE INSERT ON curve_records BEGIN SELECT RAISE(ABORT,'fail'); END"
        )
    before = {p: p.read_bytes() for p in outputs.rglob("*.csv")}
    (inputs / "another.csv").write_text(data)
    cli(*relaxed_args, ok=False)
    assert {p: p.read_bytes() for p in outputs.rglob("*.csv")} == before
    scalar = tmp_path / "scalar.csv"
    scalar.write_text("temperature,strength\n350,95\n")
    cli("ingest", "scalar", "--config", SCALAR, "--file", scalar, "--db", db)
    cli("audit", "--strict", "--db", db)


@pytest.mark.curves
@pytest.mark.parametrize(
    "template,mode",
    [
        ("rule_framework_metal_gbt228_1.yaml", "crosshead"),
        ("rule_framework_ceramic_astm_c1273.yaml", "framework"),
        (PEEK.name, "load_only"),
    ],
)
def test_curve_modes(tmp_path, template, mode):
    pytest.importorskip("numpy")
    cfg = yaml.safe_load((TEMPLATES / template).read_bytes())
    db, config, inputs = tmp_path / "db", tmp_path / "config.yaml", tmp_path / "inputs"
    inputs.mkdir()
    data = "strain,stress\n.0005,2\n.0006,2.4\n.0007,2.8\n.0008,3.2\n.0009,3.6\n"
    if mode == "crosshead":
        cfg["strain_method"] = "crosshead_displacement"
    if mode == "load_only":
        cfg.update(
            columns={"load_n": {"source_column": "force", "unit": "kN"}},
            stress_convention="load_only",
        )
        data = "force\n1\n2\n1\n"
    config.write_text(yaml.safe_dump(cfg))
    (inputs / "test.csv").write_text(data)
    cli(
        "ingest",
        "curves",
        "--config",
        config,
        "--input-dir",
        inputs,
        "--channels-dir",
        tmp_path / "out",
        "--db",
        db,
    )
    with sqlite_session(db, readonly=True) as conn:
        r = conn.execute("SELECT * FROM curve_records").fetchone()
        if mode == "load_only":
            assert r["linear_slope_mpa"] is None and r["peak_stress_mpa"] is None
            assert r["load_drop_count"] == 1 and r["max_drop_ratio"] == 0.5
            assert json.loads(r["feature_params_json"])["peak_load_n"] == 2000
        else:
            assert r["slope_is_apparent_crosshead"] == (mode == "crosshead")
            assert r["linear_slope_mpa"] == pytest.approx(4000)
            assert r["rule_status"] == "rule_framework_pending_data"


@pytest.mark.curves
def test_derived_stress_uses_only_configured_pre_peak_fit_window(tmp_path):
    pytest.importorskip("numpy")
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    db, config = tmp_path / "db", tmp_path / "config.yaml"
    cfg = yaml.safe_load(PEEK.read_bytes())
    cfg.update(
        columns={
            "load_n": {"source_column": "kN", "unit": "kN"},
            "strain": {"source_column": "extension", "unit": "percent"},
        },
        cross_section_area_mm2=10,
    )
    cfg["extraction"]["min_fit_points"] = 3
    config.write_text(yaml.safe_dump(cfg))
    # Three in-window points before the maximum, and one after it that must not enter OLS.
    (inputs / "test.csv").write_text(
        "extension,kN\n0,0\n.05,.01\n.10,.03\n.15,.02\n.3,.04\n.20,.01\n\n"
    )
    cli(
        "ingest",
        "curves",
        "--config",
        config,
        "--input-dir",
        inputs,
        "--channels-dir",
        tmp_path / "out",
        "--db",
        db,
    )
    with sqlite_session(db, readonly=True) as conn:
        r = conn.execute("SELECT * FROM curve_records").fetchone()
        assert r["linear_slope_mpa"] == pytest.approx(1000)
        assert r["linear_r2"] == pytest.approx(0.25)
        assert r["slope_point_count"] == 3 and r["point_count"] == 6
        assert r["peak_stress_mpa"] == 4 and r["strain_at_peak"] == pytest.approx(0.003)
        assert {row[0] for row in conn.execute("SELECT flag_code FROM validity_reviews")} == {
            "curve_low_linear_r2",
            "curve_pre_peak_load_drop",
        }


@pytest.mark.curves
def test_xlsx_tables(tmp_path):
    pytest.importorskip("numpy")
    xl = pytest.importorskip("openpyxl")
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    db = tmp_path / "db"
    for template, rows in [
        (SCALAR, [["temperature", "strength"], [350, 95]]),
        (PEEK, [["strain", "stress"], [0.001, 4], [0.002, 8]]),
    ]:
        cfg = yaml.safe_load(template.read_bytes())
        cfg.update(file_format="xlsx", sheet_name="values", header_row=1)
        book = xl.Workbook()
        sheet = book.create_sheet("values")
        for row in [["intro"], *rows]:
            sheet.append(row)
        source = (tmp_path if template == SCALAR else inputs) / "source.xlsx"
        book.save(source)
        if template == SCALAR:
            args = ["scalar", "--file", source]
        else:
            cfg["file_glob"] = "*.xlsx"
            args = ["curves", "--input-dir", inputs, "--channels-dir", tmp_path / "out"]
        config = tmp_path / "config.yaml"
        config.write_text(yaml.safe_dump(cfg))
        cli("ingest", *args, "--config", config, "--db", db)
    with sqlite_session(db, readonly=True) as c:
        assert json.loads(
            c.execute("SELECT raw_row_json FROM scalar_benchmarks").fetchone()[0]
        ) == {"temperature": 350, "strength": 95}
        assert c.execute("SELECT peak_stress_mpa FROM curve_records").fetchone()[0] == 8
        assert (
            c.execute("SELECT flag_code FROM validity_reviews").fetchone()[0]
            == "curve_insufficient_fit_points"
        )


@pytest.mark.curves
def test_post_fracture_negative_undershoot_and_zero_strain_variance(tmp_path):
    pytest.importorskip("numpy")
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    db = tmp_path / "db"
    # Post-fracture load cell undershoot with repeated sub-zero ringing must clamp to 0 before
    # drop thresholding (exact 1 drop with ratio 1.0, never a bogus 2nd zero-ratio drop),
    # and identical strain values inside the fit window must flag insufficient fit points.
    (inputs / "ringing.csv").write_text(
        "strain,stress\n"
        "0.001,10\n0.001,20\n0.001,30\n0.001,40\n0.001,50\n"
        "0.02,100\n0.025,-2\n0.026,-1\n0.027,-8\n0.028,-1\n"
    )
    cli(
        "ingest",
        "curves",
        "--config",
        PEEK,
        "--input-dir",
        inputs,
        "--channels-dir",
        tmp_path / "out",
        "--db",
        db,
    )
    with sqlite_session(db, readonly=True) as conn:
        r = conn.execute("SELECT * FROM curve_records").fetchone()
        assert r["linear_slope_mpa"] is None
        assert r["load_drop_count"] == 1
        assert r["max_drop_ratio"] == pytest.approx(1.0)
        assert json.loads(r["feature_params_json"])["slope_skip_reason"] == "zero_strain_variance"
        assert {x[0] for x in conn.execute("SELECT flag_code FROM validity_reviews")} == {
            "curve_insufficient_fit_points"
        }


def test_scalar_snapshot_reimport_prunes_deleted_rows(tmp_path):
    db, source = tmp_path / "scalar_prune.db", tmp_path / "table.csv"
    source.write_text("temperature,strength\n350,90\n380,95\n", encoding="utf-8-sig")
    args = ["ingest", "scalar", "--config", SCALAR, "--file", source, "--db", db]
    cli(*args)
    # Delete first row and re-import: must keep exact 1 row (380/95), zero stale duplicate row_0002.
    source.write_text("temperature,strength\n380,95\n", encoding="utf-8-sig")
    cli(*args)
    with sqlite_session(db, readonly=True) as conn:
        rows = conn.execute(
            "SELECT source_row_id, process_params_json FROM scalar_benchmarks ORDER BY source_row_id"
        ).fetchall()
        assert len(rows) == 1
        assert json.loads(rows[0]["process_params_json"]) == {"temperature_c": 380}


def test_curve_config_rejects_true_stress_from_constant_area_and_load_only_with_stress():
    from tensile_kb.datasets.config import CurveDatasetConfig

    base = yaml.safe_load(PEEK.read_bytes())
    # True stress cannot be derived from constant initial cross_section_area_mm2.
    with pytest.raises(ValueError, match="engineering"):
        CurveDatasetConfig.model_validate(
            base
            | {
                "stress_convention": "true",
                "columns": {"load_n": {"source_column": "load", "unit": "N"}},
                "cross_section_area_mm2": 10.0,
            }
        )
    # load_only forbids mapping stress_mpa.
    with pytest.raises(ValueError, match="load_only"):
        CurveDatasetConfig.model_validate(
            base
            | {
                "stress_convention": "load_only",
                "columns": {
                    "load_n": {"source_column": "load", "unit": "N"},
                    "stress_mpa": {"source_column": "stress", "unit": "MPa"},
                },
            }
        )


@pytest.mark.curves
def test_load_drop_prefers_load_channel_and_collision_free_artifacts_and_missing_rebuild(tmp_path):
    pytest.importorskip("numpy")
    inputs, outputs, db, config = (
        tmp_path / "inputs",
        tmp_path / "out",
        tmp_path / "kb.db",
        tmp_path / "cfg.yaml",
    )
    inputs.mkdir()
    cfg = yaml.safe_load(PEEK.read_bytes())
    cfg.update(
        stress_convention="true",
        file_glob="*",
        columns={
            "load_n": {"source_column": "load", "unit": "N"},
            "stress_mpa": {"source_column": "stress", "unit": "MPa"},
        },
        extraction={"strain_range": None},
    )
    config.write_text(yaml.safe_dump(cfg))

    # Load drops 25/110 = 22.7% pre-peak while true stress rises monotonically: must detect load drop!
    (inputs / "sample.csv").write_text("load,stress\n100,50\n75,55\n110,90\n")
    (inputs / "sample.txt").write_text("load,stress\n50,25\n80,40\n")
    (inputs / "sample.csv.txt").write_text("load,stress\n60,30\n90,45\n")

    args = [
        "ingest",
        "curves",
        "--config",
        config,
        "--input-dir",
        inputs,
        "--channels-dir",
        outputs,
        "--db",
        db,
    ]
    cli(*args)
    with sqlite_session(db, readonly=True) as conn:
        rows = conn.execute(
            "SELECT record_id, source_file_rel, normalized_channels_path, normalized_channels_sha256, "
            "load_drop_count, feature_params_json FROM curve_records ORDER BY source_file_rel"
        ).fetchall()
        assert len(rows) == 3
        paths = [r["normalized_channels_path"] for r in rows]
        assert len(set(paths)) == 3  # zero filename collisions across sample.csv / sample.txt / sample.csv.txt
        for r in rows:
            actual = hashlib.sha256((tmp_path / r["normalized_channels_path"]).read_bytes()).hexdigest()
            assert actual == r["normalized_channels_sha256"]
        sample_csv_row = next(r for r in rows if r["source_file_rel"] == "sample.csv")
        assert sample_csv_row["load_drop_count"] == 1
        assert json.loads(sample_csv_row["feature_params_json"])["load_drop_channel"] == "load_n"
        flags = [
            f[0]
            for f in conn.execute(
                "SELECT flag_code FROM validity_reviews WHERE record_id=?",
                (sample_csv_row["record_id"],),
            )
        ]
        assert "curve_pre_peak_load_drop" in flags

        # Truncating/corrupting one normalized artifact must also trigger rebuild rather than skipped_noop.
        (tmp_path / sample_csv_row["normalized_channels_path"]).write_text("corrupted")
    rebuild = json.loads(cli(*args))
    assert not rebuild["skipped_noop"]
    with sqlite_session(db, readonly=True) as conn:
        rebuilt_path, rebuilt_sha = conn.execute(
            "SELECT normalized_channels_path, normalized_channels_sha256 "
            "FROM curve_records WHERE source_file_rel='sample.csv'"
        ).fetchone()
        assert hashlib.sha256((tmp_path / rebuilt_path).read_bytes()).hexdigest() == rebuilt_sha


@pytest.mark.curves
def test_removed_curve_reconciliation_and_trailing_whitespace_rejection(tmp_path):
    pytest.importorskip("numpy")
    inputs, outputs, db, config = (
        tmp_path / "inputs",
        tmp_path / "out",
        tmp_path / "kb.db",
        tmp_path / "cfg.yaml",
    )
    inputs.mkdir()
    cfg = yaml.safe_load(PEEK.read_bytes())
    cfg["file_glob"] = "*"
    config.write_text(yaml.safe_dump(cfg))

    curve_data = "strain,stress\n.0005,2\n.001,4\n.0015,6\n.002,8\n.0025,10\n.02,90\n"
    (inputs / "a.csv").write_text(curve_data)
    (inputs / "b.csv").write_text(curve_data)
    args = [
        "ingest",
        "curves",
        "--config",
        config,
        "--input-dir",
        inputs,
        "--channels-dir",
        outputs,
        "--db",
        db,
    ]
    cli(*args)
    # Remove unreviewed b.csv: re-import reconciles it cleanly and subsequent rerun is no-op.
    (inputs / "b.csv").unlink()
    cli(*args)
    with sqlite_session(db, readonly=True) as conn:
        assert [r[0] for r in conn.execute("SELECT source_file_rel FROM curve_records")] == ["a.csv"]
    assert json.loads(cli(*args))["skipped_noop"]

    # Human-reviewed curve cannot be silently removed on re-import.
    cli(
        "review",
        "decide",
        "zenodo.15462543::a.csv",
        "--verdict",
        "valid",
        "--reviewer",
        "tester",
        "--rationale",
        "verified",
        "--db",
        db,
    )
    (inputs / "c.csv").write_text(curve_data)
    (inputs / "a.csv").unlink()
    cli(*args, ok=False)
    with sqlite_session(db, readonly=True) as conn:
        assert [r[0] for r in conn.execute("SELECT source_file_rel FROM curve_records")] == ["a.csv"]

    # Trailing-whitespace filename must be rejected rather than colliding after Pydantic strip.
    (inputs / "a.csv").write_text(curve_data)
    (inputs / "a.csv ").write_text(curve_data)
    cli(*args, ok=False)


@pytest.mark.curves
def test_xlsx_truncated_dimension_tag_reads_all_rows(tmp_path):
    import zipfile

    xl = pytest.importorskip("openpyxl")
    source = tmp_path / "truncated_dim.xlsx"
    book = xl.Workbook()
    ws = book.active
    ws.append(["temperature", "strength"])
    ws.append([350, 90])
    ws.append([380, 95])
    book.save(source)

    # Rewrite worksheet XML dimension from A1:B3 to A1:B2 to simulate corrupt sheet dimension metadata.
    patched = tmp_path / "patched.xlsx"
    with zipfile.ZipFile(source, "r") as zin, zipfile.ZipFile(patched, "w") as zout:
        for item in zin.infolist():
            raw = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                raw = raw.replace(b'ref="A1:B3"', b'ref="A1:B2"')
            zout.writestr(item, raw)

    cfg = yaml.safe_load(SCALAR.read_bytes())
    cfg["file_format"] = "xlsx"
    cfg_path = tmp_path / "scalar_xlsx.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg))
    db = tmp_path / "xlsx_dim.db"
    cli("ingest", "scalar", "--config", cfg_path, "--file", patched, "--db", db)
    with sqlite_session(db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM scalar_benchmarks").fetchone()[0] == 2


@pytest.mark.curves
def test_xlsx_short_optional_row_padding_and_uncached_formula_rejection(tmp_path):
    xl = pytest.importorskip("openpyxl")
    cfg = yaml.safe_load(SCALAR.read_bytes())
    cfg["file_format"] = "xlsx"
    cfg["process_param_columns"]["note_opt"] = {
        "source_column": "note",
        "value_type": "str",
        "required": False,
    }
    cfg_path = tmp_path / "scalar_opt.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg))
    db = tmp_path / "opt.db"

    # Row 1 has 3 cells, Row 2 omits trailing optional 'note' cell (only 2 cells written in XML).
    source = tmp_path / "short_row.xlsx"
    book = xl.Workbook()
    ws = book.active
    ws.append(["temperature", "strength", "note"])
    ws.append([350, 90, "ok"])
    ws.append([380, 95])
    book.save(source)
    cli("ingest", "scalar", "--config", cfg_path, "--file", source, "--db", db)
    with sqlite_session(db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM scalar_benchmarks").fetchone()[0] == 2

    # Replacing row 2 with uncached formulas (standard or ArrayFormula) must fail closed.
    book2 = xl.Workbook()
    ws2 = book2.active
    ws2.append(["temperature", "strength", "note"])
    ws2.append([350, 90, "ok"])
    ws2.append(["=350+30", "=90+5"])
    book2.save(source)
    cli("ingest", "scalar", "--config", cfg_path, "--file", source, "--db", db, ok=False)

    from openpyxl.worksheet.formula import ArrayFormula

    book3 = xl.Workbook()
    ws3 = book3.active
    ws3.append(["temperature", "strength", "note"])
    ws3.append([350, 90, "ok"])
    ws3["A3"] = ArrayFormula("A3", "=SUM(350,30)")
    ws3["B3"] = 95
    book3.save(source)
    cli("ingest", "scalar", "--config", cfg_path, "--file", source, "--db", db, ok=False)
    with sqlite_session(db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM scalar_benchmarks").fetchone()[0] == 2


@pytest.mark.curves
def test_kg_bound_curve_and_same_xlsx_sheet_switch_are_protected(tmp_path):
    pytest.importorskip("numpy")
    xl = pytest.importorskip("openpyxl")
    inputs, outputs, db, config = (
        tmp_path / "inputs",
        tmp_path / "out",
        tmp_path / "kb.db",
        tmp_path / "cfg.yaml",
    )
    inputs.mkdir()
    wb = xl.Workbook()
    s1 = wb.active
    s1.title = "Sheet1"
    s1.append(["strain", "stress"])
    for eps, sig in [(0.0005, 2), (0.001, 4), (0.0015, 6), (0.002, 8), (0.0025, 10), (0.02, 90)]:
        s1.append([eps, sig])
    s2 = wb.create_sheet("Sheet2")
    s2.append(["strain", "stress"])
    for eps, sig in [(0.0005, 5), (0.001, 10), (0.0015, 15), (0.002, 20), (0.0025, 25), (0.02, 200)]:
        s2.append([eps, sig])
    xlsx_path = inputs / "specimen.xlsx"
    wb.save(xlsx_path)

    cfg = yaml.safe_load(PEEK.read_bytes())
    cfg.update(file_format="xlsx", file_glob="*.xlsx", sheet_name="Sheet1")
    config.write_text(yaml.safe_dump(cfg))
    args = [
        "ingest",
        "curves",
        "--config",
        config,
        "--input-dir",
        inputs,
        "--channels-dir",
        outputs,
        "--db",
        db,
    ]
    cli(*args)

    # Bind a KG experimental_observation WITHOUT any human_verdict.
    rid = "zenodo.15462543::specimen.xlsx"
    with sqlite_session(db) as conn:
        conn.execute(
            "INSERT INTO kg_entities(entity_id, category, canonical_name) "
            "VALUES ('e_mat', 'material_process', 'PEEK'), ('e_feat', 'curve_feature', 'peak_stress')"
        )
        conn.execute(
            "INSERT INTO kg_assertions("
            "assertion_id, subject_id, predicate, object_id, assertion_kind, "
            "experiment_record_id, record_origin, evidence_locator, evidence_quote, "
            "review_status, reviewer"
            ") VALUES ("
            "'a1', 'e_mat', 'exhibits', 'e_feat', 'experimental_observation', "
            "?, 'public_dataset', 'Sheet1', 'peak=90 MPa', 'human_approved', 'tester'"
            ")",
            (rid,),
        )

    # 1) Switching sheet_name inside the SAME XLSX file (identical file_sha256) must fail closed.
    cfg["sheet_name"] = "Sheet2"
    config.write_text(yaml.safe_dump(cfg))
    cli(*args, ok=False)
    with sqlite_session(db, readonly=True) as conn:
        sheet, peak = conn.execute(
            "SELECT source_sheet, peak_stress_mpa FROM curve_records WHERE record_id=?", (rid,)
        ).fetchone()
        assert sheet == "Sheet1"
        assert peak == pytest.approx(90.0)

    # 2) Same sheet_name + same bytes with tweaked extraction config still re-extracts cleanly.
    cfg["sheet_name"] = "Sheet1"
    cfg["extraction"] = {"strain_range": [0.0005, 0.002]}
    config.write_text(yaml.safe_dump(cfg))
    cli(*args)

    # 3) Replacing source bytes on a KG-bound curve (without human_verdict) must also fail closed.
    wb2 = xl.Workbook()
    ws = wb2.active
    ws.title = "Sheet1"
    ws.append(["strain", "stress"])
    for eps, sig in [(0.0005, 9), (0.001, 18), (0.0015, 27), (0.002, 36), (0.0025, 45), (0.02, 300)]:
        ws.append([eps, sig])
    wb2.save(xlsx_path)
    cli(*args, ok=False)
    with sqlite_session(db, readonly=True) as conn:
        peak = conn.execute(
            "SELECT peak_stress_mpa FROM curve_records WHERE record_id=?", (rid,)
        ).fetchone()[0]
        assert peak == pytest.approx(90.0)


@pytest.mark.curves
def test_protected_curve_blocks_normalization_config_mutation_same_bytes(tmp_path):
    pytest.importorskip("numpy")
    inputs, outputs, db, config = (
        tmp_path / "inputs",
        tmp_path / "out",
        tmp_path / "kb.db",
        tmp_path / "cfg.yaml",
    )
    inputs.mkdir()
    (inputs / "load_curve.csv").write_text(
        "strain,load\n0.0005,20\n0.001,40\n0.0015,60\n0.002,80\n0.0025,100\n0.02,900\n"
    )
    cfg = yaml.safe_load(PEEK.read_bytes())
    cfg.update(
        stress_convention="engineering",
        cross_section_area_mm2=10.0,
        columns={
            "strain": {"source_column": "strain", "unit": "ratio"},
            "load_n": {"source_column": "load", "unit": "N"},
        },
    )
    config.write_text(yaml.safe_dump(cfg))
    args = [
        "ingest",
        "curves",
        "--config",
        config,
        "--input-dir",
        inputs,
        "--channels-dir",
        outputs,
        "--db",
        db,
    ]
    cli(*args)
    rid = "zenodo.15462543::load_curve.csv"
    with sqlite_session(db, readonly=True) as conn:
        assert conn.execute(
            "SELECT peak_stress_mpa FROM curve_records WHERE record_id=?", (rid,)
        ).fetchone()[0] == pytest.approx(90.0)

    # Record a human verdict locking this curve's normalized data semantics.
    cli(
        "review",
        "decide",
        rid,
        "--verdict",
        "valid",
        "--reviewer",
        "tester",
        "--rationale",
        "90 MPa verified",
        "--db",
        db,
    )

    # Same raw bytes, changing cross_section_area_mm2 from 10 -> 20 (90 MPa -> 45 MPa) must fail closed.
    cfg["cross_section_area_mm2"] = 20.0
    config.write_text(yaml.safe_dump(cfg))
    cli(*args, ok=False)
    with sqlite_session(db, readonly=True) as conn:
        assert conn.execute(
            "SELECT peak_stress_mpa FROM curve_records WHERE record_id=?", (rid,)
        ).fetchone()[0] == pytest.approx(90.0)

    # Same raw bytes and area, changing strain_method must fail closed.
    orig_strain_method = cfg["strain_method"]
    cfg["cross_section_area_mm2"] = 10.0
    cfg["strain_method"] = (
        "crosshead_displacement" if orig_strain_method != "crosshead_displacement" else "extensometer"
    )
    config.write_text(yaml.safe_dump(cfg))
    cli(*args, ok=False)

    # Restoring area + strain_method and changing only extraction.strain_range must succeed.
    cfg["strain_method"] = orig_strain_method
    cfg["extraction"] = {"strain_range": [0.0005, 0.002]}
    config.write_text(yaml.safe_dump(cfg))
    cli(*args)
    with sqlite_session(db, readonly=True) as conn:
        assert conn.execute(
            "SELECT peak_stress_mpa FROM curve_records WHERE record_id=?", (rid,)
        ).fetchone()[0] == pytest.approx(90.0)
        assert conn.execute(
            "SELECT COUNT(*) FROM validity_reviews WHERE record_id=? AND entry_kind='human_verdict'",
            (rid,),
        ).fetchone()[0] == 1
