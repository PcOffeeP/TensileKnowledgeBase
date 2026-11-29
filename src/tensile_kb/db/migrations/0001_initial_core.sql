-- TensileKnowledgeBase SQLite System-of-Record Schema (v0001)
-- 通过复合 UNIQUE + 复合 FOREIGN KEY + CHECK 约束，在数据库层物理锁死：
-- 1) 模态隔离与零伪造跨模态配对；2) 禁止标准全文切片；3) 自动标记与人工结论分离；4) 图谱三层证据精确对应。

CREATE TABLE IF NOT EXISTS schema_migrations (
    version_id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(version_id)) > 0),
    ddl_sha256 TEXT NOT NULL CHECK (length(ddl_sha256) = 64 AND NOT ddl_sha256 GLOB '*[^0-9a-f]*'),
    applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS datasets (
    dataset_id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(dataset_id)) > 0),
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    data_modality TEXT NOT NULL CHECK (
        data_modality IN ('video_only', 'public_curve_only', 'paired_self_test', 'scalar_table')
    ),
    origin TEXT NOT NULL CHECK (
        origin IN ('real_experiment', 'synthetic_geometry', 'public_dataset')
    ),
    source_uri TEXT,
    source_sha256 TEXT CHECK (
        source_sha256 IS NULL
        OR (length(source_sha256) = 64 AND NOT source_sha256 GLOB '*[^0-9a-f]*')
    ),
    license_note TEXT,
    citation TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (dataset_id, data_modality),
    UNIQUE (dataset_id, data_modality, origin),
    CHECK (NOT (origin = 'synthetic_geometry' AND data_modality != 'video_only'))
);

CREATE TABLE IF NOT EXISTS ingest_batches (
    batch_id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(batch_id)) > 0),
    dataset_id TEXT NOT NULL REFERENCES datasets(dataset_id) ON DELETE RESTRICT,
    importer_version TEXT NOT NULL CHECK (length(trim(importer_version)) > 0),
    source_sha256 TEXT CHECK (
        source_sha256 IS NULL
        OR (length(source_sha256) = 64 AND NOT source_sha256 GLOB '*[^0-9a-f]*')
    ),
    row_count INTEGER NOT NULL DEFAULT 0 CHECK (row_count >= 0),
    error_count INTEGER NOT NULL DEFAULT 0 CHECK (error_count >= 0),
    status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed')),
    stats_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    finished_at TEXT,
    UNIQUE (batch_id, dataset_id)
);

CREATE TABLE IF NOT EXISTS experiment_records (
    record_id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(record_id)) > 0),
    dataset_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    source_record_id TEXT NOT NULL CHECK (length(trim(source_record_id)) > 0),
    data_modality TEXT NOT NULL CHECK (
        data_modality IN ('video_only', 'public_curve_only', 'paired_self_test')
    ),
    origin TEXT NOT NULL CHECK (
        origin IN ('real_experiment', 'synthetic_geometry', 'public_dataset')
    ),
    material_class TEXT NOT NULL CHECK (length(trim(material_class)) > 0),
    material_grade TEXT,
    standard_code TEXT,
    strain_method TEXT NOT NULL DEFAULT 'none' CHECK (
        strain_method IN ('none', 'unknown', 'dic_2d', 'extensometer', 'crosshead_displacement', 'mixed')
    ),
    auto_review_status TEXT NOT NULL DEFAULT 'unreviewed' CHECK (
        auto_review_status IN ('unreviewed', 'pass_preliminary', 'review_required')
    ),
    raw_metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    FOREIGN KEY (dataset_id, data_modality, origin)
        REFERENCES datasets(dataset_id, data_modality, origin) ON DELETE RESTRICT,
    FOREIGN KEY (batch_id, dataset_id)
        REFERENCES ingest_batches(batch_id, dataset_id) ON DELETE RESTRICT,
    UNIQUE (dataset_id, source_record_id),
    UNIQUE (record_id, data_modality),
    UNIQUE (record_id, data_modality, strain_method),
    UNIQUE (record_id, origin),
    CHECK (NOT (data_modality = 'video_only' AND strain_method NOT IN ('none', 'unknown'))),
    CHECK (NOT (data_modality IN ('public_curve_only', 'paired_self_test') AND strain_method = 'none')),
    CHECK (NOT (origin = 'synthetic_geometry' AND data_modality != 'video_only'))
);

CREATE TABLE IF NOT EXISTS visual_samples (
    record_id TEXT PRIMARY KEY NOT NULL,
    data_modality TEXT NOT NULL DEFAULT 'video_only' CHECK (
        data_modality IN ('video_only', 'paired_self_test')
    ),
    video_rel_path TEXT NOT NULL CHECK (length(trim(video_rel_path)) > 0),
    resolution TEXT,
    duration_s REAL CHECK (duration_s IS NULL OR duration_s > 0.0),
    fps REAL CHECK (fps IS NULL OR fps > 0.0),
    total_frames INTEGER CHECK (total_frames IS NULL OR total_frames >= 1),
    annotation_status TEXT NOT NULL CHECK (length(trim(annotation_status)) > 0),
    fracture_state TEXT NOT NULL CHECK (
        fracture_state IN ('未断裂', '发生断裂', '已断裂', '无法判断', '未标注')
    ),
    fracture_mode TEXT NOT NULL CHECK (
        fracture_mode IN ('脆性断裂', '韧性断裂', '半脆半韧断裂', '无', '无法判断', '未标注')
    ),
    fracture_location TEXT NOT NULL CHECK (
        fracture_location IN ('标距内', '标距外非根部', '夹持根部', '无', '无法判断', '未标注')
    ),
    fracture_time_status TEXT NOT NULL DEFAULT '未标注' CHECK (
        fracture_time_status IN ('present', '无', '未标注')
    ),
    fracture_time_s REAL CHECK (fracture_time_s IS NULL OR fracture_time_s >= 0.0),
    frame_before_status TEXT NOT NULL DEFAULT '未标注' CHECK (
        frame_before_status IN ('present', '无', '未标注')
    ),
    fracture_frame_before INTEGER CHECK (fracture_frame_before IS NULL OR fracture_frame_before >= 0),
    frame_after_status TEXT NOT NULL DEFAULT '未标注' CHECK (
        frame_after_status IN ('present', '无', '未标注')
    ),
    fracture_frame_after INTEGER CHECK (fracture_frame_after IS NULL OR fracture_frame_after >= 0),
    time_bound_lower_s REAL CHECK (time_bound_lower_s IS NULL OR time_bound_lower_s >= 0.0),
    time_bound_upper_s REAL CHECK (time_bound_upper_s IS NULL OR time_bound_upper_s >= 0.0),
    anomaly_unclamped TEXT NOT NULL CHECK (anomaly_unclamped IN ('是', '否', '无', '无法判断', '未标注')),
    anomaly_video TEXT NOT NULL CHECK (anomaly_video IN ('是', '否', '无', '无法判断', '未标注')),
    anomaly_explosive TEXT NOT NULL CHECK (anomaly_explosive IN ('是', '否', '无', '无法判断', '未标注')),
    phenom_elongation TEXT NOT NULL CHECK (phenom_elongation IN ('是', '否', '无', '无法判断', '未标注')),
    phenom_necking TEXT NOT NULL CHECK (phenom_necking IN ('是', '否', '无', '无法判断', '未标注')),
    phenom_cracking TEXT NOT NULL CHECK (phenom_cracking IN ('是', '否', '无', '无法判断', '未标注')),
    phenom_debonding TEXT NOT NULL CHECK (phenom_debonding IN ('是', '否', '无', '无法判断', '未标注')),
    phenom_post_slip TEXT NOT NULL CHECK (phenom_post_slip IN ('是', '否', '无', '无法判断', '未标注')),
    annotation_note TEXT,
    raw_row_json TEXT NOT NULL CHECK (length(trim(raw_row_json)) > 0),
    FOREIGN KEY (record_id, data_modality)
        REFERENCES experiment_records(record_id, data_modality) ON DELETE CASCADE,
    CHECK (
        (fracture_time_status = 'present' AND fracture_time_s IS NOT NULL)
        OR (fracture_time_status IN ('无', '未标注') AND fracture_time_s IS NULL)
    ),
    CHECK (
        (frame_before_status = 'present' AND fracture_frame_before IS NOT NULL)
        OR (frame_before_status IN ('无', '未标注') AND fracture_frame_before IS NULL)
    ),
    CHECK (
        (frame_after_status = 'present' AND fracture_frame_after IS NOT NULL)
        OR (frame_after_status IN ('无', '未标注') AND fracture_frame_after IS NULL)
    ),
    CHECK (
        fracture_frame_before IS NULL
        OR fracture_frame_after IS NULL
        OR fracture_frame_before < fracture_frame_after
    ),
    CHECK (
        time_bound_lower_s IS NULL
        OR time_bound_upper_s IS NULL
        OR time_bound_lower_s < time_bound_upper_s
    )
);

CREATE TABLE IF NOT EXISTS curve_records (
    curve_id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(curve_id)) > 0),
    record_id TEXT NOT NULL UNIQUE,
    data_modality TEXT NOT NULL CHECK (
        data_modality IN ('public_curve_only', 'paired_self_test')
    ),
    source_file_rel TEXT NOT NULL CHECK (length(trim(source_file_rel)) > 0),
    source_sheet TEXT,
    file_sha256 TEXT NOT NULL CHECK (
        length(file_sha256) = 64 AND NOT file_sha256 GLOB '*[^0-9a-f]*'
    ),
    point_count INTEGER NOT NULL CHECK (point_count >= 2),
    stress_convention TEXT NOT NULL CHECK (
        stress_convention IN ('engineering', 'true', 'load_only', 'unknown')
    ),
    strain_method TEXT NOT NULL CHECK (
        strain_method IN ('dic_2d', 'extensometer', 'crosshead_displacement', 'mixed', 'unknown')
    ),
    slope_is_apparent_crosshead INTEGER NOT NULL DEFAULT 0 CHECK (slope_is_apparent_crosshead IN (0, 1)),
    normalized_channels_path TEXT,
    normalized_channels_sha256 TEXT CHECK (normalized_channels_sha256 IS NULL OR
        (length(normalized_channels_sha256) = 64 AND NOT normalized_channels_sha256 GLOB '*[^0-9a-f]*')),
    slope_point_count INTEGER CHECK (slope_point_count IS NULL OR slope_point_count >= 2),
    linear_slope_mpa REAL,
    linear_r2 REAL CHECK (linear_r2 IS NULL OR (linear_r2 >= 0.0 AND linear_r2 <= 1.0)),
    slope_strain_range_json TEXT,
    peak_stress_mpa REAL,
    strain_at_peak REAL,
    load_drop_count INTEGER CHECK (load_drop_count IS NULL OR load_drop_count >= 0),
    max_drop_ratio REAL CHECK (max_drop_ratio IS NULL OR (max_drop_ratio >= 0.0 AND max_drop_ratio <= 1.0)),
    extractor_version TEXT NOT NULL CHECK (length(trim(extractor_version)) > 0),
    feature_params_json TEXT NOT NULL DEFAULT '{}',
    rule_status TEXT NOT NULL DEFAULT 'extracted_descriptive' CHECK (
        rule_status IN ('extracted_descriptive', 'verified_empirical', 'rule_framework_pending_data')
    ),
    CHECK ((normalized_channels_path IS NULL AND normalized_channels_sha256 IS NULL) OR
           (normalized_channels_path IS NOT NULL AND length(trim(normalized_channels_path)) > 0 AND normalized_channels_sha256 IS NOT NULL)),
    CHECK (linear_slope_mpa IS NULL OR (linear_r2 IS NOT NULL AND slope_strain_range_json IS NOT NULL
           AND length(trim(slope_strain_range_json)) > 0 AND slope_point_count IS NOT NULL
           AND normalized_channels_path IS NOT NULL AND normalized_channels_sha256 IS NOT NULL)),
    CHECK (max_drop_ratio IS NULL OR (load_drop_count IS NOT NULL AND load_drop_count > 0)),
    FOREIGN KEY (record_id, data_modality, strain_method)
        REFERENCES experiment_records(record_id, data_modality, strain_method) ON DELETE CASCADE,
    CHECK (
        NOT (
            stress_convention = 'load_only'
            AND (linear_slope_mpa IS NOT NULL OR peak_stress_mpa IS NOT NULL)
        )
    ),
    CHECK (
        NOT (
            strain_method IN ('crosshead_displacement', 'unknown')
            AND linear_slope_mpa IS NOT NULL
            AND slope_is_apparent_crosshead = 0
        )
    ),
    CHECK (
        NOT (
            strain_method IN ('dic_2d', 'extensometer')
            AND slope_is_apparent_crosshead = 1
        )
    )
);

CREATE TABLE IF NOT EXISTS scalar_benchmarks (
    benchmark_id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(benchmark_id)) > 0),
    dataset_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    data_modality TEXT NOT NULL DEFAULT 'scalar_table' CHECK (data_modality = 'scalar_table'),
    source_row_id TEXT NOT NULL CHECK (length(trim(source_row_id)) > 0),
    material_class TEXT NOT NULL CHECK (length(trim(material_class)) > 0),
    material_grade TEXT,
    process_params_json TEXT NOT NULL CHECK (length(trim(process_params_json)) > 0),
    raw_row_json TEXT NOT NULL CHECK (length(trim(raw_row_json)) > 0),
    reported_metrics_json TEXT NOT NULL CHECK (length(trim(reported_metrics_json)) > 0),
    source_doi TEXT CHECK (source_doi IS NULL OR (length(trim(source_doi)) > 0 AND source_doi = lower(trim(source_doi)))),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    FOREIGN KEY (dataset_id, data_modality)
        REFERENCES datasets(dataset_id, data_modality) ON DELETE RESTRICT,
    FOREIGN KEY (batch_id, dataset_id)
        REFERENCES ingest_batches(batch_id, dataset_id) ON DELETE RESTRICT,
    UNIQUE (dataset_id, source_row_id)
);

CREATE TABLE IF NOT EXISTS validity_reviews (
    review_id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(review_id)) > 0),
    record_id TEXT NOT NULL REFERENCES experiment_records(record_id) ON DELETE RESTRICT,
    entry_kind TEXT NOT NULL CHECK (entry_kind IN ('auto_flag', 'human_verdict')),
    flag_code TEXT,
    rule_version TEXT,
    human_verdict TEXT CHECK (human_verdict IS NULL OR human_verdict IN ('valid', 'invalid', 'inconclusive')),
    reviewer TEXT,
    rationale TEXT NOT NULL CHECK (length(trim(rationale)) > 0),
    evidence_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (
        (entry_kind = 'auto_flag' AND flag_code IS NOT NULL AND length(trim(flag_code)) > 0 AND rule_version IS NOT NULL AND length(trim(rule_version)) > 0 AND human_verdict IS NULL)
        OR (
            entry_kind = 'human_verdict'
            AND rule_version IS NULL
            AND human_verdict IS NOT NULL
            AND reviewer IS NOT NULL
            AND length(trim(reviewer)) > 0
        )
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_validity_auto_flag
    ON validity_reviews(record_id, flag_code, rule_version) WHERE entry_kind = 'auto_flag';

CREATE TABLE IF NOT EXISTS knowledge_sources (
    source_id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(source_id)) > 0),
    source_kind TEXT NOT NULL CHECK (source_kind IN ('standard_summary', 'oa_paper')),
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    standard_code TEXT,
    standard_version TEXT,
    doi TEXT UNIQUE CHECK (doi IS NULL OR (length(trim(doi)) > 0 AND doi = lower(trim(doi)))),
    year INTEGER CHECK (year IS NULL OR (year >= 1900 AND year <= 2100)),
    license_note TEXT,
    fulltext_allowed INTEGER NOT NULL DEFAULT 0 CHECK (fulltext_allowed IN (0, 1)),
    reviewer TEXT,
    reviewed_at TEXT,
    local_rel_path TEXT,
    file_sha256 TEXT CHECK (
        file_sha256 IS NULL
        OR (length(file_sha256) = 64 AND NOT file_sha256 GLOB '*[^0-9a-f]*')
    ),
    review_status TEXT NOT NULL DEFAULT 'draft_unverified' CHECK (
        review_status IN ('draft_unverified', 'human_approved', 'rejected')
    ),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (NOT (review_status = 'human_approved' AND (reviewer IS NULL OR length(trim(reviewer)) = 0
           OR reviewed_at IS NULL OR length(trim(reviewed_at)) = 0))),
    CHECK (NOT (fulltext_allowed = 1 AND (license_note IS NULL OR length(trim(license_note)) = 0))),
    UNIQUE (source_id, source_kind),
    UNIQUE (source_id, fulltext_allowed),
    CHECK (NOT (source_kind = 'standard_summary' AND fulltext_allowed = 1)),
    CHECK (
        (
            source_kind = 'standard_summary'
            AND standard_code IS NOT NULL
            AND length(trim(standard_code)) > 0
            AND standard_version IS NOT NULL
            AND length(trim(standard_version)) > 0
        )
        OR (source_kind = 'oa_paper' AND doi IS NOT NULL)
    )
);

CREATE TABLE IF NOT EXISTS retrieval_chunks (
    chunk_id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(chunk_id)) > 0),
    source_id TEXT NOT NULL,
    fulltext_allowed INTEGER NOT NULL DEFAULT 0 CHECK (fulltext_allowed IN (0, 1)),
    chunk_index INTEGER NOT NULL CHECK (chunk_index >= 0),
    origin_type TEXT NOT NULL CHECK (
        origin_type IN ('parsed_text', 'parsed_table', 'manual_summary')
    ),
    section_path TEXT,
    page_no INTEGER CHECK (page_no IS NULL OR page_no >= 1),
    content TEXT NOT NULL CHECK (length(trim(content)) > 0),
    content_sha256 TEXT NOT NULL CHECK (
        length(content_sha256) = 64 AND NOT content_sha256 GLOB '*[^0-9a-f]*'
    ),
    material_class TEXT,
    chunker_version TEXT NOT NULL CHECK (length(trim(chunker_version)) > 0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    FOREIGN KEY (source_id, fulltext_allowed)
        REFERENCES knowledge_sources(source_id, fulltext_allowed) ON DELETE CASCADE,
    UNIQUE (source_id, chunk_index, chunker_version),
    CHECK (NOT (fulltext_allowed = 0 AND origin_type != 'manual_summary'))
);

CREATE TABLE IF NOT EXISTS eval_runs (
    run_id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(run_id)) > 0),
    eval_set_version TEXT NOT NULL CHECK (length(trim(eval_set_version)) > 0),
    question_count INTEGER NOT NULL CHECK (question_count > 0),
    top_k INTEGER NOT NULL DEFAULT 5 CHECK (top_k > 0),
    dense_recall_at_k REAL CHECK (dense_recall_at_k IS NULL OR (dense_recall_at_k >= 0.0 AND dense_recall_at_k <= 1.0)),
    bm25_recall_at_k REAL CHECK (bm25_recall_at_k IS NULL OR (bm25_recall_at_k >= 0.0 AND bm25_recall_at_k <= 1.0)),
    hybrid_recall_at_k REAL CHECK (hybrid_recall_at_k IS NULL OR (hybrid_recall_at_k >= 0.0 AND hybrid_recall_at_k <= 1.0)),
    config_json TEXT NOT NULL DEFAULT '{}',
    per_question_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS kg_entities (
    entity_id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(entity_id)) > 0),
    category TEXT NOT NULL CHECK (
        category IN (
            'material_process',
            'specimen_standard',
            'curve_feature',
            'visual_phenomenon',
            'failure_criterion'
        )
    ),
    canonical_name TEXT NOT NULL CHECK (length(trim(canonical_name)) > 0),
    aliases_json TEXT NOT NULL DEFAULT '[]',
    properties_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (category, canonical_name)
);

CREATE TABLE IF NOT EXISTS kg_assertions (
    assertion_id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(assertion_id)) > 0),
    subject_id TEXT NOT NULL REFERENCES kg_entities(entity_id) ON DELETE RESTRICT,
    predicate TEXT NOT NULL CHECK (length(trim(predicate)) > 0),
    object_id TEXT NOT NULL REFERENCES kg_entities(entity_id) ON DELETE RESTRICT,
    assertion_kind TEXT NOT NULL CHECK (
        assertion_kind IN ('standard_rule', 'literature_claim', 'experimental_observation')
    ),
    source_id TEXT,
    source_kind TEXT CHECK (source_kind IS NULL OR source_kind IN ('standard_summary', 'oa_paper')),
    experiment_record_id TEXT,
    record_origin TEXT CHECK (record_origin IS NULL OR record_origin IN ('real_experiment', 'public_dataset')),
    evidence_locator TEXT NOT NULL CHECK (length(trim(evidence_locator)) > 0),
    evidence_quote TEXT NOT NULL CHECK (length(trim(evidence_quote)) > 0),
    qualifiers_json TEXT NOT NULL DEFAULT '{}',
    review_status TEXT NOT NULL DEFAULT 'draft_unverified' CHECK (
        review_status IN ('draft_unverified', 'human_approved', 'rejected')
    ),
    reviewer TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    FOREIGN KEY (source_id, source_kind)
        REFERENCES knowledge_sources(source_id, source_kind) ON DELETE RESTRICT,
    FOREIGN KEY (experiment_record_id, record_origin)
        REFERENCES experiment_records(record_id, origin) ON DELETE RESTRICT,
    CHECK (
        (
            assertion_kind = 'standard_rule'
            AND source_id IS NOT NULL
            AND source_kind = 'standard_summary'
            AND experiment_record_id IS NULL
            AND record_origin IS NULL
        )
        OR (
            assertion_kind = 'literature_claim'
            AND source_id IS NOT NULL
            AND source_kind = 'oa_paper'
            AND experiment_record_id IS NULL
            AND record_origin IS NULL
        )
        OR (
            assertion_kind = 'experimental_observation'
            AND experiment_record_id IS NOT NULL
            AND record_origin IN ('real_experiment', 'public_dataset')
            AND source_id IS NULL
            AND source_kind IS NULL
        )
    ),
    CHECK (
        NOT (review_status = 'human_approved' AND (reviewer IS NULL OR length(trim(reviewer)) = 0))
    )
);

CREATE INDEX IF NOT EXISTS idx_experiment_modality ON experiment_records(data_modality, material_class);
CREATE INDEX IF NOT EXISTS idx_validity_record ON validity_reviews(record_id, entry_kind);
CREATE INDEX IF NOT EXISTS idx_chunks_source ON retrieval_chunks(source_id, origin_type);
CREATE INDEX IF NOT EXISTS idx_kg_assertions_status ON kg_assertions(review_status, assertion_kind);
