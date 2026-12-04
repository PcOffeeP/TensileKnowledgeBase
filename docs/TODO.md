# TensileKnowledgeBase 项目任务台账（TODO）

参考设计与边界见 [docs/DESIGN.md](DESIGN.md) 与 [AGENTS.md](../AGENTS.md)。

## 当前整体状态总览（2026-12-03 核对）

- **代码主线进度**：7-PR 垂直切片**已全部完成**（Stage 0、PR-1 至 PR-7、零残留工作流治理及文档对齐），详见 [docs/REPRODUCIBILITY.md](REPRODUCIBILITY.md)。
- **本机主库真实数据与归档进度（`var/tensile_kb.db`，`tkb audit --strict` 14/14 通过）**：
  - 实验域已入库：**8 个数据集 / 230 条 `experiment_records` / 188 组 `scalar_benchmarks`**（其中视觉 175 条 = 110 真实 + 65 Blender 合成；公开实测曲线 55 条 = 19 条 `zenodo.15462543` + 36 条 FRADDCO；`paired_self_test = 0`；标量表零串表），并已通过 `tkb report export` 生成并归档全库合规证据包与 55 条实测曲线逐文件质检表至 [docs/results/summary.md](results/summary.md) / [docs/results/summary.json](results/summary.json)。
  - 自动复核标记：**73 条 `auto_flag`**（真实视觉 61 + 合成视觉 8 + 公开曲线拟合点不足 4），`human_verdict = 0`（待人工抽检裁决）。
  - 知识域与图谱域：`knowledge_sources = 0`、`retrieval_chunks = 0`、`eval_runs = 0`、`kg_entities = 0`、`kg_assertions = 0`（代码基线均已就绪，待真实语料归集、人工审核转正及可选 `--extra rag` / `--extra kg` 实测）。

---

## 接下来（当前待办）

### 真实数据、人工审核与可选环境实测收口（跨 PR-2 至 PR-7 真实门禁）

**状态：** 进行中（实验域原始数据已入库并导出首批证据包基线；知识域与图谱域待语料与人工核验）

#### 待完成项
- [ ] **人工复核抽检（PR-2 / PR-3 后续）**：对已入库的 175 条视觉基线（61 条真实 `auto_flag`）与 55 条公开实测曲线（4 条 `curve_insufficient_fit_points`）开展人工复核抽检（记录 `human_verdict`），完成后重新运行 `tkb report export --output-dir docs/results --overwrite` 刷新证据包。
- [ ] **标准转正与 OA 文献入库（PR-4 后续）**：人工核对 [data/standards/standards_seed.yaml](../data/standards/standards_seed.yaml) 9 条标准版本/年份并填写 `reviewer`/`reviewed_at` 转正；归集 40+ 篇 OA 论文 PDF（或通过 `config/sources.local.yaml` 的 `oa_papers_extra_dirs` 只读挂载），登记 DOI/许可清单，安装 `--extra rag` 后入库并抽检三线表切块质量。
- [ ] **真实混合检索评测（PR-5 后续）**：编制 15~30 道人工黄金评测题，在真实转正标准 + 40+ 篇 OA 语料上运行真实 BGE-M3 `dense / bm25 / hybrid` 三路 `Recall@5` 评测并归档至 `docs/results/`。
- [ ] **精品图谱审核与 Neo4j 容器实测（PR-6 / PR-7 后续）**：基于 [data/kg/kg_seed.example.yaml](../data/kg/kg_seed.example.yaml) 人工逐条核对转正首批 30~50 条精品三元组（终态扩至 150~200 条），安装 `--extra kg` 并启动本地 Docker `neo4j:5.26-community` 完成真实同步、撤销回收与 `tkb kg query --backend neo4j` 联测，随后刷新 `docs/results/`。

---

## 已完成与已合并代码基线

### TKB-00 — 独立项目初始化、整体设计基线与 PR 协作流（Stage 0）

**状态：** 已完成（2026-11-28，PR #1 已合并至 `main`）

#### 目标
建立独立的 `TensileKnowledgeBase` 仓库、SQLite 唯一事实主库建表契约、Pydantic 领域模型、`tkb` CLI 自检入口、离线单元测试及 Git Worktree/PR 协作基线。

#### 当前进展
- 已完成 [docs/DESIGN.md](DESIGN.md)、[AGENTS.md](../AGENTS.md)、[README.md](../README.md)、`pyproject.toml`、`compose.yaml` 与标准摘要种子表 [data/standards/standards_seed.yaml](../data/standards/standards_seed.yaml)。
- 已合入 PR #1（`git-pr-workflow`：`scripts/sync_and_clean.sh`、PR 模板与轻量模板检查、回归测试）。

---

### PR-1（TKB-01a）— 空库契约收口、顺序迁移器、产物路径守卫、`tkb audit` 与离线 CI

**状态：** 已完成（2026-11-29，PR #2 已合并至 `main`）

#### 目标
趁 12 张业务表为 0 行一次性收口底层 DDL 与 Pydantic 契约缺口，补齐顺序化迁移、产物写路径白名单、只读全库合规审计与远端离线测试 CI。

#### 关键改动
- [x] 将唯一 DDL 基线收口至 `src/tensile_kb/db/migrations/0001_initial_core.sql`，补齐 4 表契约：`validity_reviews`（`rule_version`、部分唯一索引与 `ON DELETE RESTRICT`）、`curve_records`（通道哈希、拟合点数、联动约束、可空 `load_drop_count` 与 `extracted_descriptive` 默认状态）、`scalar_benchmarks`（`raw_row_json`）、`knowledge_sources`（`reviewer`/`reviewed_at` 与 `license_note` 绑定）；实现顺序迁移器（SHA-256 校验、旧 2 列空库安全重建、非空增量迁移前自动备份）。
- [x] 对齐 Pydantic 契约与 `VisualAutoFlagCode`（6 类视觉自动提醒），为 `standards_seed.yaml` 全部 9 条标准补齐四位 `year`。
- [x] 泛化 `assert_writable_artifact_path`（运行时产物限 `var/`，`report export` 白名单 `docs/results/`，只读保护扩展至 `oa_papers_extra_dirs`），实现 `src/tensile_kb/audit.py` 与 `tkb audit --strict/--json`。
- [x] 启用严格 pytest markers 并新增 `.github/workflows/pr-checks.yml`（`core-dev` + `curves-dev` + `ruff`），同步更新 `README.md` / `docs/DESIGN.md` / `docs/TODO.md`。

---

### PR-2（TKB-01b）— 视觉 175 条基线幂等导入与人工复核闭环

**状态：** 已完成（2026-11-29，PR #3 已合并至 `main`；本机主库已正式入库 175 条视觉基线）

#### 目标
将 110 条真实 + 65 条 Blender 几何合成视觉标注只读导入 SQLite，并跑通 6 类自动提醒与人工复核 CLI 闭环。

#### 关键改动
- [x] 实现 `ingest/visual_csv.py`（`utf-8-sig` 按列名校验、Blender `manifest.json` 哈希/行数/列/成员路径校验、整批事务与 `ON CONFLICT DO UPDATE` 禁 `INSERT OR REPLACE`、合成 4 条陶瓷显式映射与真实 3 条无备注样本保留原分类、6 类 `auto_flag` 与失效标记清理）。
- [x] 实现 `review.py` 与 `tkb review list | show | decide`（默认隔离合成视频、人工裁决追加保留历史且最新生效、拒绝向合成动画写实验有效性裁决）。

#### 完成标准
- [x] 合成 fixture 单测与本机 175 条真实验收全绿（真实 110 + 合成 65、配对=0、69 条 `auto_flag`[真实 61 + 合成 8]、零越权写 `human_verdict`、重导无操作且变更重导不抹除既有人工裁决）。

---

### PR-3（TKB-01c）— 标量表隔离导入与公开实测曲线特征引擎

**状态：** 已合并代码基线并完成本机真实数据入库（2026-11-29，PR #4 已合并至 `main`；2026-12-02 已入库 188 组标量 + 55 条公开实测曲线）

#### 目标
完成 188 组工艺标量表隔离导入能力，以及公开 PEEK / PEEK-CF 实测曲线的声明式导入、规范化通道原子落盘、可复算特征提取与金属/陶瓷规则框架。

#### 关键改动
- [x] 实现声明式数据集配置契约（`src/tensile_kb/datasets/`）及 4 份模板 YAML（含金属 `GB/T 228.1` 与陶瓷 `ASTM C1273` 的 `rule_framework_pending_data` 规则框架、Zenodo `16815549` 与 `15462543` 示例映射）。
- [x] 实现 `ingest/scalar_table.py`（CSV/XLSX 只读解析、保留 `raw_row_json`、严格隔离至 `scalar_benchmarks`）与 `curves/{channels,extract}.py` + `ingest/curves.py`（单位归一化、原子落盘与 SHA-256、限定峰前应变窗口 OLS 斜率、峰值应力、离散载荷突降、3 类曲线 `auto_flag` 及受保护曲线防篡改守卫）。
- [x] 接入 `tkb ingest scalar` / `tkb ingest curves` CLI，按惰性导入严格隔离可选依赖，补齐 `core-dev` 与 `curves-dev` 双层回归测试。
- [x] 已下载并完成本机主库真实数据入库：`zenodo.16815549` 标量表 **188 组**（`scalar_benchmarks`，0 串表）；公开实测曲线 **55 条**（`zenodo.15462543.peek` 19 条 `crosshead_displacement` + FRADDCO `18496443/18496444/18496449` PEEK/PEEK-CF10/PEEK-CF20/PEEK-GF20 各 9 条共 36 条 `strain_method=unknown`；51 条算出表观线性斜率，4 条因拟合点不足自动写入 `curve_insufficient_fit_points` 提醒）。

#### 完成标准
- [x] 合成夹具在 `core-dev`（无 numpy/openpyxl）与 `curves-dev` 双环境下全绿；`crosshead`/`load_only`/标量零串表/人工裁决与 KG 引用保护/回滚零孤立文件验证通过。
- [x] 本机主库完成 188 组标量与 55 条公开实测曲线入库且 `tkb audit --strict` 14/14 全绿。
- [x] 通过 `tkb report export` 生成并归档 55 条实测曲线逐文件质检明细至 `docs/results/summary.{json,md}`。
- [ ] 完成复核队列人工抽检裁决（当前 `human_verdict = 0`）。

---

### PR-4（TKB-02a）— 标准摘要转正入库与 OA 论文解析切块

**状态：** 已合并代码基线（2026-11-30，PR #5 已合并至 `main`；9 条标准人工转正与 40+ 篇 OA 文献入库待数据就绪）

#### 目标
完成标准摘要合规导入（硬锁 `fulltext_allowed=0`）、OA 论文许可清单门禁及 `PyMuPDF` 正文/三线表切块器，并为后续 9 条标准人工转正与 40+ 篇 OA 论文真实验收提供完整链路。

#### 关键改动
- [x] 实现 `knowledge/sources.py` 与 `OAPaperEntryContract`/`OAPaperManifestContract`（标准硬锁 `fulltext_allowed=0`、无许可零文件 I/O、OA 许可与便携相对路径门禁、`oa_papers_extra_dirs` 多目录只读查找、事务内核对与 KG 引用保护、正式语料入口 `fetch_formal_retrieval_chunks` 与审计隔离）。
- [x] 实现 `knowledge/chunking.py`（纯 Python 章节/窗口切块与惰性加载 `PyMuPDF` 解析分离，支持双栏阅读顺序、线条与 `booktabs` 细矩形及 4+ 线表格、多行表题/表注与折行单元格合并）及可选局部对照脚本 `scripts/compare_docling_pymupdf.py`。
- [x] 接入 `tkb ingest standards` / `tkb ingest papers` CLI，补充 `audit.py` 的 `zero_rejected_source_chunks` / `zero_unapproved_source_chunks` 审计项与 `config/datasets/oa_papers_manifest.example.yaml` 模板，补齐 `core-dev` 与 `@pytest.mark.rag`（PyMuPDF 真实合成 PDF）回归测试。

#### 完成标准
- [x] 离线单测与合成两页 PDF（含复杂三线表与双栏）验证全绿：正式语料零 draft/rejected、无许可零文件读取、KG 引用防降级/防替换、`tkb audit --strict` 全绿。
- [ ] 9 条标准人工转正与 40+ 篇真实 OA 文献清单就绪后完成真实语料入库与三线表抽检。

---

### PR-5（TKB-02b）— Chroma + BM25 RRF 双路混合检索与 Recall@5 评测

**状态：** 已合并代码基线（2026-11-30，PR #6 已合并至 `main`；真实语料 BGE-M3 评测另行验收）

#### 目标
构建 `Chroma (BGE-M3) + BM25` 双路混合检索原型，并在 15~30 道人工核验问题集上产出可精确复算的源文档级 `Recall@5`。

#### 关键改动
- [x] 实现术语保护分词器（`retrieval/tokenizer.py`，完整保护 `GB/T 228.1`、`ASTM D3039/D3039M`、`ISO 527-2`、`PEEK-CF20`、`Rp0.2`、`2D-DIC` 与 DOI，支持惰性 `jieba` 与内置离线分词）。
- [x] 实现不可变 generation 索引与原子 `current.json` 指针切换（`retrieval/index.py`、`retrieval/dense.py`：支持 `chroma_bge_m3` 仅存向量与元数据，以及零外部依赖 `local_hash` 离线后端；查询/评测强制核验 SQLite 语料指纹防陈旧）。
- [x] 实现双路检索与 RRF (`k=60`) 融合及确定性 `chunk_id` 决胜（`retrieval/search.py`）、源文档级 `Recall@5` 评测器与 `eval_runs` 落库及 `docs/results/` 合规导出（`retrieval/eval.py`、`data/eval/eval_set.example.yaml`），接入 `tkb index build|status`、`tkb search`、`tkb eval run|show`。

#### 完成标准
- [x] 离线单测用轻量 `local_hash` 向量与 mock Chroma 适配器全绿，验证源级去重、`gold>5` 理论上限披露、失效题/草稿索引拦阻、陈旧索引拦阻与导出审计全绿。
- [ ] 真实 40+ OA 语料输出逐题可复算分子/分母的三路 `Recall@5` 报告。

---

### 工程治理 — worktree 零残留准入检查与空壳自检 DB 自动清理

**状态：** 已完成（2026-11-30，PR #7 已合并至 `main`）

#### 关键改动
- [x] 新增 `scripts/verify_worktree.sh`（使用独立临时 `TKB_DB_PATH` 执行 `ruff`、`pytest`、`init-db`、`doctor`、`audit --strict` 与 `git diff --check`，退出自动销毁，确保任务 worktree 零 `var/` 残留）。
- [x] 升级 `scripts/sync_and_clean.sh` 自动识别并仅安全放行 0 业务行空壳自检 DB，补充 `tests/test_pr_workflow.py` 12 项回归测试。

---

### PR-6（TKB-03a）— 五类实体图谱与 Neo4j 幂等回收同步

**状态：** 已合并代码基线（2026-12-02，PR #8 已合并至 `main`；待真实三元组人工审核及本地 Neo4j 容器联测）

#### 目标
沉淀双层 `human_approved` 领域三元组（先 30~50 条精品跑通全链路，再扩至 150~200 条），实现 SQLite 离线一跳与本地 Docker Neo4j 幂等同步及撤销回收。

#### 关键改动
- [x] 定义五类实体规范谓词、同义词消歧、属性键校验与 qualifier 契约（`kg/schema.py`），并提供首批 36 条待核验标准断言种子快照（`data/kg/kg_seed.example.yaml`），严禁 YAML 重复键与 merge key。
- [x] 实现 SQLite 全量对账导入与单读事务离线一跳（`kg/store.py`），强制断言与引用来源/实验内容 SHA-256 双层门禁，拒绝 `synthetic_geometry` 进入 `experimental_observation`。
- [x] 锁定 `compose.yaml` 中 Neo4j minor 版本（`5.26-community`），实现 `kg/neo4j_sync.py` 与 `tkb kg import | expand | sync-neo4j`（单属性 `uid` 唯一约束、托管边标记、并发 `TKBSyncState` 写锁与 epoch 校验、撤销审核后命名空间内安全回收而不伤外部关系）。

#### 完成标准
- [x] 离线单测与高保真有状态模拟驱动全绿（`tests/test_kg_and_neo4j.py` 43 项用例）：双层 `human_approved` 门禁生效、重复同步计数一致、撤销审核后命名空间内自动回收、零顶层 `neo4j` 依赖。
- [ ] 真实人工转正三元组入库后，完成本地 Docker Neo4j 5.26 实测同步与撤销回收验证。

---

### PR-7（TKB-03b）— 联合查询、合规答辩证据包与干净环境重建指南

**状态：** 代码与实验域证据包基线已完成（2026-12-03，`work/tkb-03b-joint-query-and-pack` 待合并）

#### 目标
打通“图谱一跳找线索 → 双路检索回查原文”联合查询，并导出合规可复现的答辩证据包与干净环境重建指南。

#### 关键改动
- [x] 实现 `kg/query.py` 与 `tkb kg query`（自然语言与别名边界匹配、图谱一跳线索驱动 `dense / bm25 / hybrid` 检索、`kg_sources_only` 过滤与逐命中断言溯源；显式标注 `backend=sqlite|neo4j`，Neo4j 端校验 `TKBSyncState.snapshot_sha256` 与托管图一致性，严禁静默降级）。
- [x] 实现 `report.py` 与 `tkb report export`（单只读事务导出 `summary.json` + 表格化 `summary.md` 至白名单 `docs/results/` 或 `var/reports/`，覆盖 12 表统计、批次哈希、真/合复核隔离、实测曲线逐文件质检、标量隔离、知识源/索引/`Recall@5` 安全指标与双层审核图谱案例，写入前强制拦截私有路径与受限标准全文）。
- [x] 编写锁版重建指南与三类端到端答辩核查案例 [docs/REPRODUCIBILITY.md](REPRODUCIBILITY.md)，并基于本机已入库实验域主库生成首批合规证据包 [docs/results/summary.md](results/summary.md) / [docs/results/summary.json](results/summary.json)。
- [x] 新增 `tests/test_joint_query_and_report.py` 离线回归测试，覆盖两类后端、不静默降级反例、文件防覆盖/回滚与合规防泄漏门禁，以及标准、OA 三线表、实测曲线复核三类端到端案例。

#### 完成标准
- [x] `bash scripts/verify_worktree.sh` 全绿（零 `var/` 残留），`tkb audit --strict` 对全库与 `docs/results/` 全绿。
- [ ] 知识域与图谱域真实语料人工转正后，重新运行 `tkb report export --output-dir docs/results --overwrite` 刷新终态答辩证据包。
