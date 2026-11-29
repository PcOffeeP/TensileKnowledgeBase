import csv
import hashlib
import json

import pytest
from typer.testing import CliRunner

from tensile_kb.audit import run_audit
from tensile_kb.cli import app
from tensile_kb.config import load_external_sources
from tensile_kb.db.connection import init_database, list_table_counts, sqlite_session

HEADER = [
    "id",
    "video_path",
    "断裂时间点",
    "断裂模式",
    "材料类型",
    "清晰度",
    "断裂位置",
    "断裂帧数",
    "视频时长",
    "视频帧率",
    "视频总帧数",
    "has_fracture",
    "is_abnormal",
    "标注状态",
    "断裂帧_前",
    "断裂帧_后",
    "标注备注",
    "断裂状态",
    "异常_未夹紧",
    "异常_视频异常",
    "异常_爆炸性断裂",
    "现象_伸长",
    "现象_颈缩",
    "现象_开裂",
    "现象_界面分离",
    "断裂时间范围_下界",
    "断裂时间范围_上界",
    "现象_断后脱夹",
]
REAL = "ds_visual_real_v1::v"
SYN = "ds_visual_synthetic_video_v1::v"


def row(**kw):
    return dict(
        dict.fromkeys(HEADER, ""),
        **(
            {
                "id": "v",
                "video_path": "videos/v.mp4",
                "材料类型": "其他(无机非)",
                "标注备注": "项目确认材料为陶瓷",
                "断裂位置": "夹持根部",
                "标注状态": "无法判读",
                "断裂状态": "无法确定",
                "断裂模式": "无法识别",
                "异常_未夹紧": "是",
                "异常_视频异常": "是",
                "异常_爆炸性断裂": "是",
                "现象_伸长": "否",
                "现象_颈缩": "无",
                "现象_开裂": "无法判断",
                "断裂时间点": "1",
                "断裂帧_前": "无",
                "断裂时间范围_下界": "0.5",
                "断裂时间范围_上界": "1.5",
            }
            | kw
        ),
    )


def csv_file(path, rows, header=HEADER):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=header, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return path


def manifest(path, csv_path, **changes):
    data = {
        "labels": {
            "columns": HEADER,
            "sha256": hashlib.sha256(csv_path.read_bytes()).hexdigest(),
            "row_count": 1,
        },
        "member_ids": ["v"],
        "video_directory": "videos",
    }
    items = [{"id": "v", "video_path": "videos/v.mp4"}]
    for key, val in changes.items():
        if key == "items":
            items = val
        else:
            (data["labels"] if key in data["labels"] else data)[key] = val
    path.write_text(
        json.dumps(
            {
                "schema": "tensile-video-dataset/v1",
                "validation_dataset": data,
                "items": items,
            }
        )
    )
    return path


def invoke(*args):
    return CliRunner().invoke(app, list(map(str, args)))


def cli(*args):
    r = invoke(*args, "--json")
    assert r.exit_code == 0, (r.output, r.exception)
    return json.loads(r.stdout)


def test_workflow(tmp_path):
    db = tmp_path / "kb.db"
    real = tmp_path / "real.csv"
    syn = tmp_path / "syn.csv"
    rows = [row(), row(id="w", 断裂位置="标距外非根部", 材料类型="其他(编织结构)")]
    csv_file(real, rows)
    csv_file(syn, [row()])
    m = manifest(tmp_path / "manifest.json", syn)
    ingest = [
        "ingest",
        "visual",
        "--db",
        db,
        "--real-csv",
        real,
        "--synthetic-csv",
        syn,
        "--synthetic-manifest",
        m,
    ]
    cli(*ingest)
    counts = list_table_counts(db)
    cli(*ingest)
    assert counts == list_table_counts(db)
    listing = ["review", "list", "--db", db]
    show = ["review", "show", REAL, "--db", db]
    assert cli(*listing)["real_public_count"] == 2 and len(cli(*listing)["records"]) == 2
    assert cli(*listing, "--include-synthetic")["synthetic_count"] == 1
    detail = cli(*show)
    v = detail["visual_sample"]
    assert detail["human_verdicts"] == []
    assert [
        v[k]
        for k in (
            "anomaly_unclamped",
            "phenom_elongation",
            "phenom_necking",
            "phenom_cracking",
            "phenom_debonding",
        )
    ] == ["是", "否", "无", "无法判断", "未标注"]
    assert [
        v[k]
        for k in (
            "fracture_time_status",
            "frame_before_status",
            "frame_after_status",
            "time_bound_lower_s",
            "time_bound_upper_s",
        )
    ] == ["present", "无", "未标注", 0.5, 1.5]
    assert json.loads(v["raw_row_json"]) == rows[0]
    assert detail["record"]["material_class"] == "其他(无机非)"
    synthetic = cli("review", "show", SYN, "--db", db)["record"]
    assert synthetic["material_class"] == "陶瓷"
    assert json.loads(synthetic["raw_metadata_json"]) == {
        "source_material_class": "其他(无机非)",
        "material_class_mapping_rule": "synthetic_manifest_confirmed_ceramic",
    }
    assert v["fracture_state"] == v["fracture_mode"] == "无法判断"
    with sqlite_session(db, readonly=True) as conn:
        assert {r[0] for r in conn.execute("SELECT source_uri FROM datasets")} == {
            "external://real_visual_csv",
            "external://synthetic_visual_csv",
        }
    codes = {f for r in cli(*listing)["records"] for f in r["auto_flags"]}
    assert codes == {
        "clamping_slip",
        "grip_region_failure",
        "video_quality_anomaly",
        "out_of_gauge_fracture",
        "explosive_fracture",
        "unreadable_annotation",
    }
    decide = ["--db", db, "--reviewer", "tester", "--rationale", "checked"]
    assert invoke("review", "decide", SYN, *decide, "--verdict", "valid").exit_code != 0
    for reviewer, rationale in [(" ", "checked"), ("tester", " ")]:
        assert (
            invoke(
                "review",
                "decide",
                REAL,
                "--db",
                db,
                "--verdict",
                "valid",
                "--reviewer",
                reviewer,
                "--rationale",
                rationale,
            ).exit_code
            != 0
        )
    for verdict in ["invalid", "valid"]:
        cli("review", "decide", REAL, *decide, "--verdict", verdict)
    before = cli(*show)["human_verdicts"]
    assert [r["review_id"] for r in before] == [f"human::{REAL}::0001", f"human::{REAL}::0002"]
    rows[0].update(异常_未夹紧="否", 材料类型="金属")
    csv_file(real, rows)
    cli(*ingest)
    detail = cli(*show)
    assert detail["human_verdicts"] == before and detail["effective_human_verdict"] == "valid"
    assert (
        detail["record"]["material_class"] == "金属"
        and detail["visual_sample"]["anomaly_unclamped"] == "否"
    )
    assert "clamping_slip" not in [r["flag_code"] for r in detail["auto_flags"]]
    assert len(cli(*listing, "--pending-human")["records"]) == 1
    assert cli("audit", "--db", db, "--strict")["passed"]


@pytest.mark.parametrize(
    "bad", ["enum", "duplicate", "header", "frames", "empty_id", "duplicate_header"]
)
def test_bad_csv(tmp_path, bad):
    db = tmp_path / "kb.db"
    init_database(db)
    second = row(id="w")
    header = HEADER
    if bad == "enum":
        second["异常_未夹紧"] = "maybe"
    if bad == "duplicate":
        second["id"] = " v "
    if bad == "empty_id":
        second["id"] = " "
    if bad == "header":
        header = HEADER[:-1]
    if bad == "duplicate_header":
        header = HEADER + ["id"]
    if bad == "frames":
        second.update(断裂帧_前="4", 断裂帧_后="3")
    p = csv_file(tmp_path / "bad.csv", [row(), second], header)
    assert (
        invoke("ingest", "visual", "--source", "real", "--db", db, "--real-csv", p).exit_code != 0
    )
    assert not any(v for k, v in list_table_counts(db).items() if k != "schema_migrations")


@pytest.mark.parametrize(
    "changes",
    [
        {"sha256": "f" * 64},
        {"row_count": 2},
        {"columns": HEADER[::-1]},
        {"member_ids": ["wrong"]},
        {"video_directory": "wrong"},
        {"items": [{"id": "v", "video_path": "videos/tampered.mp4"}]},
    ],
)
def test_bad_manifest(tmp_path, changes):
    db = tmp_path / "kb.db"
    init_database(db)
    p = csv_file(tmp_path / "syn.csv", [row()])
    m = manifest(tmp_path / "manifest.json", p, **changes)
    assert (
        invoke(
            "ingest",
            "visual",
            "--source",
            "synthetic",
            "--db",
            db,
            "--synthetic-csv",
            p,
            "--synthetic-manifest",
            m,
        ).exit_code
        != 0
    )
    assert not any(v for k, v in list_table_counts(db).items() if k != "schema_migrations")


def test_write_commands_guard_symlink_escape(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "var").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname="tensile-kb"\n')
    monkeypatch.chdir(root)
    target = tmp_path / "review.db"
    source = csv_file(tmp_path / "test.csv", [row()])
    ingest = ["ingest", "visual", "--source", "real", "--real-csv", source]
    cli(*ingest, "--db", target)
    link = root / "var" / "linked.db"
    link.symlink_to(target)
    assert invoke(*ingest, "--db", link).exit_code != 0
    assert (
        invoke(
            "review",
            "decide",
            REAL,
            "--reviewer",
            "tester",
            "--rationale",
            "checked",
            "--verdict",
            "valid",
            "--db",
            link,
        ).exit_code
        != 0
    )
    assert cli("review", "show", REAL, "--db", target)["human_verdicts"] == []


def test_transaction_rollback_after_first_row(tmp_path):
    db = tmp_path / "kb.db"
    init_database(db)
    with sqlite_session(db) as conn:
        conn.execute(
            "CREATE TRIGGER fail_second BEFORE INSERT ON visual_samples WHEN NEW.record_id='ds_visual_real_v1::w' BEGIN SELECT RAISE(ABORT,'fixture rejection'); END"
        )
    source = csv_file(tmp_path / "test.csv", [row(), row(id="w")])
    result = invoke("ingest", "visual", "--source", "real", "--real-csv", source, "--db", db)
    assert result.exit_code != 0 and "fixture rejection" in result.output
    assert not any(v for k, v in list_table_counts(db).items() if k != "schema_migrations")


def test_exact_material_and_private_path_rejection(tmp_path):
    db = tmp_path / "kb.db"
    source = csv_file(tmp_path / "test.csv", [row(材料类型=" 金属 ")])
    ingest = ["ingest", "visual", "--db", db, "--source", "real", "--real-csv", source]
    cli(*ingest)
    record = cli("review", "show", REAL, "--db", db)["record"]
    assert (
        record["material_class"]
        == json.loads(record["raw_metadata_json"])["source_material_class"]
        == " 金属 "
    )
    csv_file(source, [row(标注备注="source: /home/tester/video.mp4")])
    assert invoke(*ingest).exit_code != 0
    assert list_table_counts(db)["ingest_batches"] == 1


def test_reimport_reverted_csv_snapshot_is_not_skipped(tmp_path):
    db = tmp_path / "revert.db"
    source = tmp_path / "real.csv"
    ingest = ["ingest", "visual", "--db", db, "--source", "real", "--real-csv", source]

    v1 = [row(材料类型="金属", 视频时长="   ")]
    v2 = [row(材料类型="高分子", 视频时长="10.5")]

    csv_file(source, v1)
    assert not cli(*ingest)[0]["skipped_noop"]
    assert cli("review", "show", REAL, "--db", db)["record"]["material_class"] == "金属"

    csv_file(source, v2)
    assert not cli(*ingest)[0]["skipped_noop"]
    assert cli("review", "show", REAL, "--db", db)["record"]["material_class"] == "高分子"

    # Reverting back to v1 content must re-apply v1 instead of treating prior batch as no-op.
    csv_file(source, v1)
    assert not cli(*ingest)[0]["skipped_noop"]
    assert cli("review", "show", REAL, "--db", db)["record"]["material_class"] == "金属"


def test_reimport_rejects_video_path_replacement_for_same_id(tmp_path):
    db = tmp_path / "conflict.db"
    source = tmp_path / "real.csv"
    ingest = ["ingest", "visual", "--db", db, "--source", "real", "--real-csv", source]

    csv_file(source, [row(id="v", video_path="run-a/v.mp4")])
    cli(*ingest)
    cli(
        "review",
        "decide",
        REAL,
        "--db",
        db,
        "--verdict",
        "valid",
        "--reviewer",
        "tester",
        "--rationale",
        "verified run-a",
    )

    # Replacing video_path under the same record ID must fail atomically so old verdict never binds to new video.
    csv_file(source, [row(id="v", video_path="run-b/v.mp4", 材料类型="金属")])
    res = invoke(*ingest)
    assert res.exit_code != 0
    assert "Sample identity conflict" in res.output
    detail = cli("review", "show", REAL, "--db", db)
    assert detail["visual_sample"]["video_rel_path"] == "run-a/v.mp4"
    assert detail["effective_human_verdict"] == "valid"


def test_effective_verdict_uses_monotonic_sequence_not_wall_clock(tmp_path):
    db = tmp_path / "clock.db"
    source = tmp_path / "real.csv"
    csv_file(source, [row()])
    cli("ingest", "visual", "--db", db, "--source", "real", "--real-csv", source)

    decide = ["review", "decide", REAL, "--db", db, "--reviewer", "tester", "--rationale", "check"]
    cli(*decide, "--verdict", "valid")
    # Simulate clock skew where the earlier verdict has a future created_at timestamp.
    with sqlite_session(db) as conn:
        conn.execute(
            "UPDATE validity_reviews SET created_at='2099-01-01T00:00:00Z' "
            "WHERE review_id=?",
            (f"human::{REAL}::0001",),
        )
    cli(*decide, "--verdict", "invalid")

    show = cli("review", "show", REAL, "--db", db)
    listing = cli("review", "list", "--db", db)
    assert show["effective_human_verdict"] == "invalid"
    assert [v["human_verdict"] for v in show["human_verdicts"]] == ["valid", "invalid"]
    assert listing["records"][0]["effective_human_verdict"] == "invalid"


def test_reimport_rejects_different_source_csv_with_same_id_and_rel_path(tmp_path):
    db = tmp_path / "source_bind.db"
    dir_a = tmp_path / "source_a"
    dir_b = tmp_path / "source_b"
    dir_a.mkdir()
    dir_b.mkdir()
    csv_a = csv_file(dir_a / "real.csv", [row(id="v", video_path="data/videos/v.mp4", 材料类型="金属")])
    csv_b = csv_file(dir_b / "real.csv", [row(id="v", video_path="data/videos/v.mp4", 材料类型="高分子")])

    cli("ingest", "visual", "--db", db, "--source", "real", "--real-csv", csv_a)
    cli(
        "review",
        "decide",
        REAL,
        "--db",
        db,
        "--verdict",
        "valid",
        "--reviewer",
        "tester",
        "--rationale",
        "verified source A",
    )

    res = invoke("ingest", "visual", "--db", db, "--source", "real", "--real-csv", csv_b)
    assert res.exit_code != 0
    assert "Source path mismatch" in res.output
    detail = cli("review", "show", REAL, "--db", db)
    assert detail["record"]["material_class"] == "金属"
    assert detail["effective_human_verdict"] == "valid"


def test_ingest_rejects_synthetic_real_crossover_and_non_finite_floats(tmp_path):
    db = tmp_path / "crossover.db"
    syn_dir = tmp_path / "blender_pack"
    syn_dir.mkdir()
    syn_csv = csv_file(syn_dir / "labels.csv", [row()])
    manifest(syn_dir / "manifest.json", syn_csv)

    # Passing a synthetic CSV (accompanied by manifest.json) into --real-csv must fail.
    res_cross = invoke("ingest", "visual", "--db", db, "--source", "real", "--real-csv", syn_csv)
    assert res_cross.exit_code != 0
    assert "synthetic visual dataset" in res_cross.output
    assert not any(v for k, v in list_table_counts(db).items() if k != "schema_migrations")

    # Configured sibling synthetic CSV passed into --real-csv (if present) must also fail.
    known = load_external_sources()
    if known["synthetic_visual_csv"].is_file():
        res_real_syn = invoke(
            "ingest",
            "visual",
            "--db",
            db,
            "--source",
            "real",
            "--real-csv",
            known["synthetic_visual_csv"],
        )
        assert res_real_syn.exit_code != 0
        assert not any(v for k, v in list_table_counts(db).items() if k != "schema_migrations")

    # Custom-named manifest passed with --synthetic-manifest must also block real crossover & dual ingest.
    custom_dir = tmp_path / "custom_syn"
    custom_dir.mkdir()
    custom_csv = csv_file(custom_dir / "pack.csv", [row()])
    custom_manifest = manifest(custom_dir / "pack.json", custom_csv)
    res_dual = invoke(
        "ingest",
        "visual",
        "--db",
        db,
        "--real-csv",
        custom_csv,
        "--synthetic-csv",
        custom_csv,
        "--synthetic-manifest",
        custom_manifest,
    )
    assert res_dual.exit_code != 0
    assert not any(v for k, v in list_table_counts(db).items() if k != "schema_migrations")

    res_custom_real = invoke(
        "ingest",
        "visual",
        "--db",
        db,
        "--source",
        "real",
        "--real-csv",
        custom_csv,
        "--synthetic-manifest",
        custom_manifest,
    )
    assert res_custom_real.exit_code != 0
    assert not any(v for k, v in list_table_counts(db).items() if k != "schema_migrations")

    # Malformed CSV quoting (csv.Error) must return clean CLI error without traceback.
    malformed = tmp_path / "malformed.csv"
    malformed.write_text('id,video_path\n"unclosed,videos/v.mp4\n', encoding="utf-8")
    res_csv_err = invoke("ingest", "visual", "--db", db, "--source", "real", "--real-csv", malformed)
    assert res_csv_err.exit_code == 1
    assert "Error:" in res_csv_err.output

    # Non-finite floats (inf / nan) must be rejected so JSON output stays strictly valid.
    for bad_row in [
        row(视频时长="inf"),
        row(断裂时间点="nan"),
        row(断裂时间范围_下界="inf", 断裂时间范围_上界="inf"),
    ]:
        bad_csv = csv_file(tmp_path / "bad_float.csv", [bad_row])
        res_inf = invoke("ingest", "visual", "--db", db, "--source", "real", "--real-csv", bad_csv)
        assert res_inf.exit_code != 0
    assert not any(v for k, v in list_table_counts(db).items() if k != "schema_migrations")


def test_sibling_acceptance(tmp_path):
    paths = load_external_sources()
    if not all(paths[k].is_file() for k in ["real_visual_csv", "synthetic_visual_csv"]):
        pytest.skip("sibling CSVs unavailable")
    db = tmp_path / "real_accept.db"
    args = ["ingest", "visual", "--db", db]
    cli(*args)
    counts = list_table_counts(db)
    assert (
        counts["experiment_records"] == counts["visual_samples"] == 175
        and counts["curve_records"] == 0
    )
    assert counts["validity_reviews"] == 69
    with sqlite_session(db, readonly=True) as conn:

        def query(sql):
            return [tuple(r) for r in conn.execute(sql)]

        assert query(
            "SELECT origin,count(*) FROM experiment_records GROUP BY origin ORDER BY origin"
        ) == [("real_experiment", 110), ("synthetic_geometry", 65)]
        assert query(
            "SELECT origin,count(*) FROM experiment_records WHERE auto_review_status='review_required' GROUP BY origin ORDER BY origin"
        ) == [("real_experiment", 49), ("synthetic_geometry", 8)]
        assert query(
            "SELECT origin,count(*) FROM validity_reviews JOIN experiment_records USING(record_id) WHERE entry_kind='auto_flag' AND human_verdict IS NULL GROUP BY origin ORDER BY origin"
        ) == [("real_experiment", 61), ("synthetic_geometry", 8)]
        assert query(
            "SELECT count(*) FROM experiment_records WHERE origin='synthetic_geometry' AND material_class='陶瓷'"
        ) == [(4,)]
        assert query(
            "SELECT material_class FROM experiment_records WHERE source_record_id IN ('video_0050','video_0015','video_0082') ORDER BY source_record_id"
        ) == [("其他(编织结构)",), ("其他(无机非)",), ("其他(编织结构)",)]
        assert query(
            "SELECT count(*) FROM experiment_records WHERE data_modality='paired_self_test'"
        ) == [(0,)]
    assert all(r["skipped_noop"] for r in cli(*args))
    assert counts == list_table_counts(db)
    assert run_audit(db).passed
