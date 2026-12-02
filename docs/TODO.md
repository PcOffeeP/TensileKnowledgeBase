# TensileKnowledgeBase 项目任务台账（TODO）

参考设计与边界见 [docs/DESIGN.md](DESIGN.md) 与 [AGENTS.md](../AGENTS.md)。

---

## 当前完成

### TKB-00 — 独立项目初始化、整体设计基线与 PR 协作流（Stage 0）

**状态：** 已完成（2026-11-28）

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

## 接下来（按 7-PR 垂直切片推进）

### PR-2（TKB-01b）— 视觉 175 条基线幂等导入与人工复核闭环

**状态：** 已完成（2026-11-29，PR #3 已合并至 `main`；主库已正式入库 175 条视觉基线）

#### 目标
将 110 条真实 + 65 条 Blender 几何合成视觉标注只读导入 SQLite，并跑通 6 类自动提醒与人工复核 CLI 闭环。

#### 关键改动
- [x] 实现 `ingest/visual_csv.py`（`utf-8-sig` 按列名校验、Blender `manifest.json` 哈希/行数/列/成员路径校验、整批事务与 `ON CONFLICT DO UPDATE` 禁 `INSERT OR REPLACE`、合成 4 条陶瓷显式映射与真实 3 条无备注样本保留原分类、6 类 `auto_flag` 与失效标记清理）。
- [x] 实现 `review.py` 与 `tkb review list | show | decide`（默认隔离合成视频、人工裁决追加保留历史且最新生效、拒绝向合成动画写实验有效性裁决）。

#### 完成标准
- [x] 合成 fixture 单测与本机 175 条真实验收全绿（真实 110 + 合成 65、配对=0、零越权写 `human_verdict`、重导无操作且变更重导不抹除既有人工裁决）。

---

### PR-3（TKB-01c）— 标量表隔离导入与公开实测曲线特征引擎

**状态：** 已合并代码基线（2026-11-29，PR #4 已合并至 `main`；真实 Zenodo 原始文件下载入库待数据就绪）

#### 目标
完成 188 组工艺标量表隔离导入能力，以及公开 PEEK / PEEK-CF 实测曲线的声明式导入、规范化通道原子落盘、可复算特征提取与金属/陶瓷规则框架。

#### 关键改动
- [x] 实现声明式数据集配置契约（`src/tensile_kb/datasets/`）及 4 份模板 YAML（含金属 `GB/T 228.1` 与陶瓷 `ASTM C1273` 的 `rule_framework_pending_data` 规则框架、Zenodo `16815549` 与 `15462543` 示例映射）。
- [x] 实现 `ingest/scalar_table.py`（CSV/XLSX 只读解析、保留 `raw_row_json`、严格隔离至 `scalar_benchmarks`）与 `curves/{channels,extract}.py` + `ingest/curves.py`（单位归一化、原子落盘与 SHA-256、限定峰前应变窗口 OLS 斜率、峰值应力、离散载荷突降、3 类曲线 `auto_flag` 及受保护曲线防篡改守卫）。
- [x] 接入 `tkb ingest scalar` / `tkb ingest curves` CLI，按惰性导入严格隔离可选依赖，补齐 `core-dev` 与 `curves-dev` 双层回归测试。
- [ ] 待下载 Zenodo `15462543`、FRADDCO `18496443 / 18496444 / 18496449` 实测曲线与 `16815549` 标量表至 `data/raw/` 后，核对原始表头并执行真实数据验收导入。

#### 完成标准
- [x] 合成夹具在 `core-dev`（无 numpy/openpyxl）与 `curves-dev` 双环境下全绿；`crosshead`/`load_only`/标量零串表/人工裁决与 KG 引用保护/回滚零孤立文件验证通过。
- [ ] 真实 Zenodo 188 组标量与 30~50 条 PEEK/PEEK-CF 实测曲线下载就绪后完成真实验收导入。

---

### PR-4（TKB-02a）— 标准摘要转正入库与 OA 论文解析切块

**状态：** 已合并代码基线（2026-11-30，PR #5 已合并至 `main`；9 条标准人工转正与 40+ 篇 OA 文献入库待数据就绪）

#### 目标
完成标准摘要合规导入（硬锁 `fulltext_allowed=0`）、OA 论文许可清单门禁及 `PyMuPDF` 正文/三线表切块器，并为后续 9 条标准人工转正与 40+ 篇 OA 论文真实验收提供完整链路。

#### 关键改动
- [x] 实现 `knowledge/sources.py` 与 `OAPaperEntryContract`/`OAPaperManifestContract`（标准硬锁 `fulltext_allowed=0`、无许可零文件 I/O、OA 许可与便携相对路径门禁、`oa_papers_extra_dirs` 多目录只读查找、事务内核对与 KG 引用保护、正式语料入口 `fetch_formal_retrieval_chunks` 与审计隔离）。
- [x] 实现 `knowledge/chunking.py`（纯 Python 章节/窗口切块与惰性加载 `PyMuPDF` 解析分离，支持双栏阅读顺序、线条与 `booktabs` 细矩形及 4+ 线表格、多行表题/表注与折行单元格合并）及可选局部对照脚本 `scripts/compare_docling_pymupdf.py`。
- [x] 接入 `tkb ingest standards` / `tkb ingest papers` CLI，补充 `audit.py` 的 `zero_rejected_source_chunks` / `zero_unapproved_source_chunks` 审计项与 `config/datasets/oa_papers_manifest.example.yaml` 模板，补齐 `core-dev` 与 `@pytest.mark.rag`（PyMuPDF 真实合成 PDF）回归测试。
- [ ] 人工核对 `data/standards/standards_seed.yaml` 版本/年份并填写 `reviewer`/`reviewed_at` 转正；归集 40+ 篇 OA 论文 PDF（支持 `oa_papers_extra_dirs` 只读挂载）并登记 DOI/许可清单后执行真实验收与三线表人工抽检。

#### 完成标准
- [x] 离线单测与合成两页 PDF（含复杂三线表与双栏）验证全绿：正式语料零 draft/rejected、无许可零文件读取、KG 引用防降级/防替换、`tkb audit --strict` 全绿。
- [ ] 9 条标准人工转正与 40+ 篇真实 OA 文献清单就绪后完成真实语料入库与三线表抽检。

---

### PR-5（TKB-02b）— Chroma + BM25 RRF 双路混合检索与 Recall@5 评测

**状态：** 已完成（PR-5 已合并；真实语料评测另行验收）

#### 目标
构建 `Chroma (BGE-M3) + BM25` 双路混合检索原型，并在 15~30 道人工核验问题集上产出可精确复算的源文档级 `Recall@5`。

#### 关键改动
- [x] 实现术语保护分词器（`retrieval/tokenizer.py`，完整保护 `GB/T 228.1`、`ASTM D3039/D3039M`、`ISO 527-2`、`PEEK-CF20`、`Rp0.2`、`2D-DIC` 与 DOI，支持惰性 `jieba` 与内置离线分词）。
- [x] 实现不可变 generation 索引与原子 `current.json` 指针切换（`retrieval/index.py`、`retrieval/dense.py`：支持 `chroma_bge_m3` 仅存向量与元数据，以及零外部依赖 `local_hash` 离线后端；查询/评测强制核验 SQLite 语料指纹防陈旧）。
- [x] 实现双路检索与 RRF (`k=60`) 融合及确定性 `chunk_id` 决胜（`retrieval/search.py`）、源文档级 `Recall@5` 评测器与 `eval_runs` 落库及 `docs/results/` 合规导出（`retrieval/eval.py`、`data/eval/eval_set.example.yaml`），接入 `tkb index build|status`、`tkb search`、`tkb eval run|show`。
- [ ] 待真实 9 条转正标准 + 40+ 篇 OA 文献入库及 15~30 道人工黄金评测题就绪后，运行真实 BGE-M3 对照评测并归档至 `docs/results/`。

#### 完成标准
- [x] 离线单测用轻量 `local_hash` 向量与 mock Chroma 适配器全绿，验证源级去重、`gold>5` 理论上限披露、失效题/草稿索引拦阻、陈旧索引拦阻与导出审计全绿。
- [ ] 真实 40+ OA 语料输出逐题可复算分子/分母的三路 `Recall@5` 报告。

---

### PR-6（TKB-03a）— 五类实体图谱与 Neo4j 幂等回收同步

**状态：** 代码基线就绪；待真实数据人工审核及可选 Neo4j 容器联测。

#### 目标
沉淀双层 `human_approved` 领域三元组（先 30~50 条精品跑通全链路，再扩至 150~200 条），实现 SQLite 离线一跳与本地 Docker Neo4j 幂等同步及撤销回收。

#### 下一步
- [x] 定义规范谓词、同义词消歧与 qualifier 契约，并提供首批 36 条待核验精品种子模板（`data/kg/kg_seed.example.yaml`）。
- [x] 锁定 `compose.yaml` 中 Neo4j minor 版本（`5.26-community`），实现 `tkb kg import`、`tkb kg expand` 与 `tkb kg sync-neo4j`（含撤销审核后的过期节点回收）。
- [ ] 人工核对转正标准摘要与首批 30~50 条精品三元组（终态扩至 150~200 条），并完成本地 Docker Neo4j 容器实测。

#### 完成标准
- [x] 离线单测与高保真有状态模拟驱动全绿：双层 `human_approved` 门禁生效、重复同步计数一致、撤销审核后命名空间内自动回收、零顶层 `neo4j` 依赖。
- [ ] 真实人工转正三元组入库后，完成本地 Docker Neo4j 5.26 实测同步与撤销回收验证。

---

### PR-7（TKB-03b）— 联合查询与可复现答辩证据包

**状态：** 待处理

#### 目标
打通“图谱一跳找线索 → 双路检索回查原文”联合查询，并导出合规可复现的答辩证据包。

#### 下一步
- [ ] 实现 `tkb kg query`（显式标注 `backend=neo4j|sqlite`）与 `tkb report export`（输出至 `docs/results/`）。
- [ ] 编写干净环境重建指南与覆盖标准、OA、实测曲线复核的端到端核查案例。

#### 完成标准
- [ ] `tkb audit --strict` 对全库与 `docs/results/` 全绿；干净环境按文档可复现全部展示案例。
