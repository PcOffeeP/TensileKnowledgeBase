"""Common transaction ledger for declaratively configured datasets."""

import hashlib
import json
from uuid import uuid4

from tensile_kb.audit import _has_private_path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def upsert(conn, table, keys, values):
    # Identifiers come exclusively from contract fields and internal constants.
    columns = ",".join(values)
    update = ",".join(f"{k}=excluded.{k}" for k in values if k not in keys)
    params = ",".join("?" for _ in values)
    conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({params}) ON CONFLICT({','.join(keys)}) DO UPDATE SET {update}",
        tuple(values.values()),
    )


def persist(conn, table, keys, model, json_fields):
    row = model.model_dump(mode="json")
    if _has_private_path(row):
        raise ValueError("private path in record")
    for key in json_fields:
        value = row.pop(key)
        row[key + "_json"] = (
            None if value is None else json.dumps(value, ensure_ascii=False, allow_nan=False)
        )
    upsert(conn, table, keys, row)


def begin_batch(conn, cfg, modality, version, path, source_hash, config_hash, count, *, force=False):
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    meta = {
        "source_path_sha256": digest(str(path.resolve()).encode()),
        "config_sha256": config_hash,
    }
    existing = conn.execute(
        "SELECT * FROM datasets WHERE dataset_id=?", (cfg.dataset_id,)
    ).fetchone()
    if existing:
        old = json.loads(existing["metadata_json"])
        if (
            old.get("source_path_sha256") != meta["source_path_sha256"]
            or existing["origin"] != cfg.origin
            or existing["source_uri"] != cfg.source_uri
            or existing["data_modality"] != modality
        ):
            raise ValueError("dataset source identity changed")
        latest = conn.execute(
            "SELECT * FROM ingest_batches WHERE dataset_id=? ORDER BY rowid DESC LIMIT 1",
            (cfg.dataset_id,),
        ).fetchone()
        if (
            not force
            and latest
            and latest["status"] == "succeeded"
            and latest["importer_version"] == version
            and latest["source_sha256"] == source_hash
            and old.get("config_sha256") == config_hash
        ):
            return latest["batch_id"], True
    upsert(
        conn,
        "datasets",
        ["dataset_id"],
        {
            "dataset_id": cfg.dataset_id,
            "name": cfg.name,
            "origin": cfg.origin,
            "data_modality": modality,
            "source_uri": cfg.source_uri,
            "citation": cfg.citation,
            "license_note": cfg.license_note,
            "source_sha256": source_hash,
            "metadata_json": json.dumps(meta),
        },
    )
    batch = uuid4().hex
    conn.execute(
        "INSERT INTO ingest_batches(batch_id,dataset_id,importer_version,source_sha256,row_count,status,finished_at,stats_json) VALUES(?,?,?,?,?,'succeeded',CURRENT_TIMESTAMP,?)",
        (batch, cfg.dataset_id, version, source_hash, count, json.dumps(meta)),
    )
    return batch, False
