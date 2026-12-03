# TensileKnowledgeBase 合规答辩证据包摘要

- **数据库审计**：`PASS`（共 12 项）
- **Schema / 环境基线**：`0001_initial_core` | Python `<3.13,>=3.11` | Neo4j `neo4j:5.26-community`
- **实验域总览**：真实视觉 `110` 条、Blender 合成视觉 `65` 条、公开实测曲线 `55` 条、同试样同步配对 `0` 条、标量基准 `188` 组
- **口径声明**：自动提醒（`auto_flag`）不等于人工裁决；横梁位移（`crosshead_displacement`）或未知应变方式所算斜率为表观斜率，不冒充标距弹性模量；受版权保护标准严禁全文解析（`fulltext_allowed = 0`）。

## 1. SQLite 主库表行数与合规审计

| 表名 | 行数 |
| --- | --- |
| datasets | 8 |
| ingest_batches | 8 |
| experiment_records | 230 |
| visual_samples | 175 |
| curve_records | 55 |
| scalar_benchmarks | 188 |
| validity_reviews | 73 |
| knowledge_sources | 0 |
| retrieval_chunks | 0 |
| eval_runs | 0 |
| kg_entities | 0 |
| kg_assertions | 0 |

| 审计项 | 结果 | 说明 |
| --- | --- | --- |
| db_exists | PASS |  |
| schema_migrations_valid | PASS |  |
| foreign_key_integrity | PASS |  |
| zero_rejected_source_chunks | PASS |  |
| zero_unapproved_source_chunks | PASS |  |
| zero_paired_self_test | PASS |  |
| zero_scalar_in_experiments | PASS |  |
| zero_synthetic_mechanics_or_kg_obs | PASS |  |
| zero_auto_flag_human_verdict | PASS |  |
| zero_standard_fulltext | PASS |  |
| zero_unapproved_source_in_approved_kg | PASS |  |
| zero_unlicensed_fulltext_sources | PASS |  |


## 2. 数据集与最新成功导入批次哈希

| 数据集 | 模态 | 来源性质 | SHA-256（前12位） | 许可说明 | 最近批次 | 行数 | 状态 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| ds_visual_real_v1 | video_only | real_experiment | c928bea3d769 | - | a544e524e83a | 110 | succeeded |
| ds_visual_synthetic_video_v1 | video_only | synthetic_geometry | a236073d548f | - | 409417dcd357 | 65 | succeeded |
| fraddco.18496443.peek | public_curve_only | public_dataset | 142f6ca66b40 | CC-BY-4.0 (Zenodo 18496443) | 523b90d1d51c | 9 | succeeded |
| fraddco.18496444.peek_cf10 | public_curve_only | public_dataset | 9b394a9c4f06 | CC-BY-4.0 (Zenodo 18496444) | ed6a6cf7017d | 9 | succeeded |
| fraddco.18496444.peek_cf20 | public_curve_only | public_dataset | db9578ec99dd | CC-BY-4.0 (Zenodo 18496444) | 1704048fdd52 | 9 | succeeded |
| fraddco.18496449.peek_gf20 | public_curve_only | public_dataset | fad12e8d7efd | CC-BY-4.0 (Zenodo 18496449) | d64d160ca933 | 9 | succeeded |
| zenodo.15462543.peek | public_curve_only | public_dataset | efdb011694fe | CC-BY-4.0 (Zenodo 15462543) | 4634527eee02 | 19 | succeeded |
| zenodo.16815549 | scalar_table | public_dataset | 3da2621a71e4 | CC-BY-4.0 (Zenodo record 16815549) | b22455574a2a | 188 | succeeded |


## 3. 有效性复核队列汇总（真实/公开与合成物理隔离）

| 队列分组 | 自动复核状态分布 | 自动提醒计数 | 人工裁决分布 | 待人工复核 |
| --- | --- | --- | --- | --- |
| real_and_public | pass_preliminary=112, review_required=53 | clamping_slip=1, curve_insufficient_fit_points=4, explosive_fracture=1, grip_region_failure=10, out_of_gauge_fracture=15, unreadable_annotation=16, video_quality_anomaly=18 | inconclusive=0, invalid=0, valid=0 | 53 |
| synthetic_geometry | pass_preliminary=57, review_required=8 | grip_region_failure=1, out_of_gauge_fracture=7 | inconclusive=0, invalid=0, valid=0 | 8 |


## 4. 公开实测曲线质检汇总与逐文件明细

| 数据集 | 曲线数 | 算出斜率数 | 表观斜率数 | 带自动提醒数 | 应变方式 | 规则状态 |
| --- | --- | --- | --- | --- | --- | --- |
| fraddco.18496443.peek | 9 | 9 | 9 | 0 | unknown=9 | extracted_descriptive=9 |
| fraddco.18496444.peek_cf10 | 9 | 9 | 9 | 0 | unknown=9 | extracted_descriptive=9 |
| fraddco.18496444.peek_cf20 | 9 | 9 | 9 | 0 | unknown=9 | extracted_descriptive=9 |
| fraddco.18496449.peek_gf20 | 9 | 9 | 9 | 0 | unknown=9 | extracted_descriptive=9 |
| zenodo.15462543.peek | 19 | 15 | 15 | 4 | crosshead_displacement=19 | extracted_descriptive=19 |

| record_id | dataset_id | source_file_rel | 点数 | 应变方式 | 表观斜率 | 斜率(MPa) | R² | 峰值应力(MPa) | 载荷突降 | 自动提醒 | 人工裁决 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| fraddco.18496443.peek::0-90_1.csv | fraddco.18496443.peek | 0-90_1.csv | 176 | unknown | 是 | 3433 | 0.9994 | 62.67 | 0 | - | - |
| fraddco.18496443.peek::0-90_2.csv | fraddco.18496443.peek | 0-90_2.csv | 220 | unknown | 是 | 3666 | 0.9984 | 62.45 | 0 | - | - |
| fraddco.18496443.peek::0-90_3.csv | fraddco.18496443.peek | 0-90_3.csv | 120 | unknown | 是 | 2573 | 1 | 64.39 | 0 | - | - |
| fraddco.18496443.peek::30-60_1.csv | fraddco.18496443.peek | 30-60_1.csv | 278 | unknown | 是 | 2204 | 0.9997 | 61.96 | 0 | - | - |
| fraddco.18496443.peek::30-60_2.csv | fraddco.18496443.peek | 30-60_2.csv | 269 | unknown | 是 | 2155 | 0.9998 | 62.22 | 1 | - | - |
| fraddco.18496443.peek::30-60_3.csv | fraddco.18496443.peek | 30-60_3.csv | 255 | unknown | 是 | 2318 | 1 | 59.84 | 1 | - | - |
| fraddco.18496443.peek::45-45_1.csv | fraddco.18496443.peek | 45-45_1.csv | 327 | unknown | 是 | 3258 | 0.9994 | 60.39 | 1 | - | - |
| fraddco.18496443.peek::45-45_2.csv | fraddco.18496443.peek | 45-45_2.csv | 424 | unknown | 是 | 2492 | 0.9997 | 59.21 | 2 | - | - |
| fraddco.18496443.peek::45-45_3.csv | fraddco.18496443.peek | 45-45_3.csv | 433 | unknown | 是 | 2425 | 0.9997 | 59.11 | 1 | - | - |
| fraddco.18496444.peek_cf10::0-90_1.csv | fraddco.18496444.peek_cf10 | 0-90_1.csv | 90 | unknown | 是 | 6713 | 0.9995 | 63.11 | 0 | - | - |
| fraddco.18496444.peek_cf10::0-90_2.csv | fraddco.18496444.peek_cf10 | 0-90_2.csv | 141 | unknown | 是 | 3930 | 0.9998 | 55.27 | 0 | - | - |
| fraddco.18496444.peek_cf10::0-90_3.csv | fraddco.18496444.peek_cf10 | 0-90_3.csv | 139 | unknown | 是 | 4341 | 0.9998 | 60.02 | 0 | - | - |
| fraddco.18496444.peek_cf10::30-60_1.csv | fraddco.18496444.peek_cf10 | 30-60_1.csv | 151 | unknown | 是 | 4451 | 0.9974 | 52.47 | 0 | - | - |
| fraddco.18496444.peek_cf10::30-60_2.csv | fraddco.18496444.peek_cf10 | 30-60_2.csv | 188 | unknown | 是 | 4808 | 0.9997 | 49.81 | 0 | - | - |
| fraddco.18496444.peek_cf10::30-60_3.csv | fraddco.18496444.peek_cf10 | 30-60_3.csv | 159 | unknown | 是 | 3422 | 0.9986 | 53.38 | 0 | - | - |
| fraddco.18496444.peek_cf10::45-45_1.csv | fraddco.18496444.peek_cf10 | 45-45_1.csv | 296 | unknown | 是 | 4243 | 0.9995 | 46.96 | 0 | - | - |
| fraddco.18496444.peek_cf10::45-45_2.csv | fraddco.18496444.peek_cf10 | 45-45_2.csv | 284 | unknown | 是 | 2997 | 0.9999 | 42.8 | 0 | - | - |
| fraddco.18496444.peek_cf10::45-45_3.csv | fraddco.18496444.peek_cf10 | 45-45_3.csv | 291 | unknown | 是 | 3248 | 1 | 48.82 | 0 | - | - |
| fraddco.18496444.peek_cf20::0-90_1.csv | fraddco.18496444.peek_cf20 | 0-90_1.csv | 160 | unknown | 是 | 6774 | 1 | 78.6 | 0 | - | - |
| fraddco.18496444.peek_cf20::0-90_2.csv | fraddco.18496444.peek_cf20 | 0-90_2.csv | 137 | unknown | 是 | 9133 | 0.9997 | 77.51 | 0 | - | - |
| fraddco.18496444.peek_cf20::0-90_3.csv | fraddco.18496444.peek_cf20 | 0-90_3.csv | 120 | unknown | 是 | 6578 | 0.9988 | 77.03 | 0 | - | - |
| fraddco.18496444.peek_cf20::30-60_1.csv | fraddco.18496444.peek_cf20 | 30-60_1.csv | 147 | unknown | 是 | 4921 | 0.9999 | 30.99 | 0 | - | - |
| fraddco.18496444.peek_cf20::30-60_2.csv | fraddco.18496444.peek_cf20 | 30-60_2.csv | 147 | unknown | 是 | 2750 | 0.9996 | 32.25 | 0 | - | - |
| fraddco.18496444.peek_cf20::30-60_3.csv | fraddco.18496444.peek_cf20 | 30-60_3.csv | 101 | unknown | 是 | 2830 | 0.9997 | 32.64 | 0 | - | - |
| fraddco.18496444.peek_cf20::45-45_1.csv | fraddco.18496444.peek_cf20 | 45-45_1.csv | 128 | unknown | 是 | 6564 | 0.9997 | 64.18 | 0 | - | - |
| fraddco.18496444.peek_cf20::45-45_2.csv | fraddco.18496444.peek_cf20 | 45-45_2.csv | 64 | unknown | 是 | 5921 | 0.9999 | 65.25 | 0 | - | - |
| fraddco.18496444.peek_cf20::45-45_3.csv | fraddco.18496444.peek_cf20 | 45-45_3.csv | 82 | unknown | 是 | 5766 | 0.9999 | 66.68 | 0 | - | - |
| fraddco.18496449.peek_gf20::0-90_1.csv | fraddco.18496449.peek_gf20 | 0-90_1.csv | 72 | unknown | 是 | 5968 | 0.9994 | 65.22 | 0 | - | - |
| fraddco.18496449.peek_gf20::0-90_2.csv | fraddco.18496449.peek_gf20 | 0-90_2.csv | 76 | unknown | 是 | 4296 | 0.9999 | 66.67 | 0 | - | - |
| fraddco.18496449.peek_gf20::0-90_3.csv | fraddco.18496449.peek_gf20 | 0-90_3.csv | 101 | unknown | 是 | 3884 | 0.9999 | 59.63 | 0 | - | - |
| fraddco.18496449.peek_gf20::30-60_1.csv | fraddco.18496449.peek_gf20 | 30-60_1.csv | 110 | unknown | 是 | 3957 | 0.9989 | 37.53 | 0 | - | - |
| fraddco.18496449.peek_gf20::30-60_2.csv | fraddco.18496449.peek_gf20 | 30-60_2.csv | 100 | unknown | 是 | 4067 | 0.9993 | 41.68 | 0 | - | - |
| fraddco.18496449.peek_gf20::30-60_3.csv | fraddco.18496449.peek_gf20 | 30-60_3.csv | 81 | unknown | 是 | 2654 | 0.9999 | 42.01 | 0 | - | - |
| fraddco.18496449.peek_gf20::45-45_1.csv | fraddco.18496449.peek_gf20 | 45-45_1.csv | 69 | unknown | 是 | 2847 | 0.9997 | 32.12 | 0 | - | - |
| fraddco.18496449.peek_gf20::45-45_2.csv | fraddco.18496449.peek_gf20 | 45-45_2.csv | 111 | unknown | 是 | 3165 | 0.9996 | 35.1 | 1 | - | - |
| fraddco.18496449.peek_gf20::45-45_3.csv | fraddco.18496449.peek_gf20 | 45-45_3.csv | 126 | unknown | 是 | 2911 | 0.9999 | 36.17 | 1 | - | - |
| zenodo.15462543.peek::PEEK_10_1.csv | zenodo.15462543.peek | PEEK_10_1.csv | 1052 | crosshead_displacement | 是 | 2396 | 1 | 75.6 | 1 | - | - |
| zenodo.15462543.peek::PEEK_10_2.csv | zenodo.15462543.peek | PEEK_10_2.csv | 1035 | crosshead_displacement | 是 | 2162 | 1 | 76.71 | 1 | - | - |
| zenodo.15462543.peek::PEEK_10_3.csv | zenodo.15462543.peek | PEEK_10_3.csv | 964 | crosshead_displacement | 是 | 2515 | 1 | 79.69 | 1 | - | - |
| zenodo.15462543.peek::PEEK_10_4.csv | zenodo.15462543.peek | PEEK_10_4.csv | 1028 | crosshead_displacement | 是 | 2478 | 1 | 75.96 | 1 | - | - |
| zenodo.15462543.peek::PEEK_10_5.csv | zenodo.15462543.peek | PEEK_10_5.csv | 962 | crosshead_displacement | 是 | 2505 | 1 | 78.47 | 1 | - | - |
| zenodo.15462543.peek::PEEK_11_1.csv | zenodo.15462543.peek | PEEK_11_1.csv | 803 | crosshead_displacement | 是 | 2591 | 1 | 77.35 | 1 | - | - |
| zenodo.15462543.peek::PEEK_11_2.csv | zenodo.15462543.peek | PEEK_11_2.csv | 1110 | crosshead_displacement | 是 | 2579 | 1 | 77.73 | 2 | - | - |
| zenodo.15462543.peek::PEEK_11_3.csv | zenodo.15462543.peek | PEEK_11_3.csv | 907 | crosshead_displacement | 是 | 2629 | 1 | 80 | 1 | - | - |
| zenodo.15462543.peek::PEEK_11_4.csv | zenodo.15462543.peek | PEEK_11_4.csv | 802 | crosshead_displacement | 是 | 2673 | 1 | 84.58 | 1 | - | - |
| zenodo.15462543.peek::PEEK_11_5.csv | zenodo.15462543.peek | PEEK_11_5.csv | 929 | crosshead_displacement | 是 | 2576 | 1 | 77.38 | 1 | - | - |
| zenodo.15462543.peek::PEEK_13_1.csv | zenodo.15462543.peek | PEEK_13_1.csv | 707 | crosshead_displacement | 是 | 2365 | 1 | 69.59 | 1 | - | - |
| zenodo.15462543.peek::PEEK_13_2.csv | zenodo.15462543.peek | PEEK_13_2.csv | 780 | crosshead_displacement | 是 | 2316 | 1 | 68.85 | 1 | - | - |
| zenodo.15462543.peek::PEEK_13_3.csv | zenodo.15462543.peek | PEEK_13_3.csv | 808 | crosshead_displacement | 是 | 2536 | 1 | 76.97 | 1 | - | - |
| zenodo.15462543.peek::PEEK_13_4.csv | zenodo.15462543.peek | PEEK_13_4.csv | 740 | crosshead_displacement | 是 | 2487 | 1 | 74.5 | 1 | - | - |
| zenodo.15462543.peek::PEEK_13_5.csv | zenodo.15462543.peek | PEEK_13_5.csv | 787 | crosshead_displacement | 是 | 2289 | 0.9999 | 68.11 | 1 | - | - |
| zenodo.15462543.peek::PEEK_14_2.csv | zenodo.15462543.peek | PEEK_14_2.csv | 245 | crosshead_displacement | 否 | - | - | 66.52 | 1 | curve_insufficient_fit_points | - |
| zenodo.15462543.peek::PEEK_14_3.csv | zenodo.15462543.peek | PEEK_14_3.csv | 152 | crosshead_displacement | 否 | - | - | 68.98 | 1 | curve_insufficient_fit_points | - |
| zenodo.15462543.peek::PEEK_14_4.csv | zenodo.15462543.peek | PEEK_14_4.csv | 312 | crosshead_displacement | 否 | - | - | 68.51 | 1 | curve_insufficient_fit_points | - |
| zenodo.15462543.peek::PEEK_14_5.csv | zenodo.15462543.peek | PEEK_14_5.csv | 399 | crosshead_displacement | 否 | - | - | 71.52 | 1 | curve_insufficient_fit_points | - |


## 5. 标量基准表汇总（独立于 experiment_records）

| 数据集 | 材料类别 | 条数 |
| --- | --- | --- |
| zenodo.16815549 | 高分子 | 188 |


## 6. 知识源、活跃检索索引与 Recall@K 评测

- 标准摘要允许全文数量（应恒为 0）：`0`

_无记录_

_无记录_

### 活跃检索索引

_尚未构建索引_

### 最新评测结果

_尚未运行评测_


## 7. 知识图谱审核统计与双层审核案例

| 实体类别 | 数量 |
| --- | --- |
| material_process | 0 |
| specimen_standard | 0 |
| curve_feature | 0 |
| visual_phenomenon | 0 |
| failure_criterion | 0 |

_无记录_

- 双层审核有效快照计数：`assertions=0, entities=0, experiment_records=0, sources=0`

_无记录_
