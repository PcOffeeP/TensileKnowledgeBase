# TensileKnowledgeBase 项目任务台账（TODO）

参考设计与边界见 [docs/DESIGN.md](DESIGN.md) 与 [AGENTS.md](../AGENTS.md)。

---

## 当前完成

### TKB-00 — 独立项目初始化与整体设计基线（Stage 0）

**状态：** 已完成（2026-11-28）

#### 目标
建立独立的 `TensileKnowledgeBase` 仓库、初步整体设计方案、SQLite 唯一事实主库建表 DDL、Pydantic 领域契约、`tkb` CLI 自检入口与离线单元测试。

#### 当前进展
- 已完成 [docs/DESIGN.md](DESIGN.md)、[AGENTS.md](../AGENTS.md)、[README.md](../README.md)、`pyproject.toml`、`compose.yaml` 与标准摘要种子模板 [data/standards/standards_seed.yaml](../data/standards/standards_seed.yaml)。
- 已实现 `src/tensile_kb/` 核心枚举、Pydantic 契约、SQLite 12+1 表幂等初始化（含外键与 `CHECK` 约束）及 `tkb init-db / schema-info / doctor` 命令，并通过 `pytest` 离线验证。

---

## 接下来（按序推进）

### TKB-01 — 视觉 175 条基线只读导入与公开实测曲线特征验证（Stage 1 / P0）

**状态：** 待处理

#### 目标
把相邻仓库现有的 175 条视觉样本元数据（110 条真实 + 65 条几何合成）与 188 组工艺标量表分层导入 SQLite 主库，并在 30~50 条格式清晰的公开 PEEK / PEEK-CF 实测拉伸曲线上跑通特征提取与异常复核标记（`validity_flag`）。

#### 下一步
- [ ] 下载 Zenodo `10.5281/zenodo.15462543` 与 FRADDCO `18496443 / 18496444 / 18496449` 原始曲线文件及 `16815549` 标量表至 `data/raw/`。
- [ ] 实现 `ingest/visual_csv.py`（`utf-8-sig` 只读导入 + `manifest.json` 哈希记录 + 未夹紧/夹持根部自动复核标记生成）。
- [ ] 实现按数据集 YAML 配置驱动的公开曲线导入器与 `curves/extract.py`（线性段斜率、峰值应力、载荷突降提取，保留金属 `GB/T 228.1` 与陶瓷 `ASTM C1273` 标准规则框架）。

#### 完成标准
- [ ] SQLite 库内视觉样本 = 175 条（真实 110 + 合成 65），样本级曲线配对 = 0 条，`scalar_benchmarks` 与 `curve_records` 零串表。
- [ ] 30~50 条公开实测曲线成功提取特征并落库，自动规则仅写 `auto_flag`、零越权写 `human_verdict`，回归单测全绿。

---

### TKB-02 — 标准条款摘要与 40+ 篇 OA 论文双路混合检索及评测（Stage 2 / P1）

**状态：** 待处理

#### 目标
完善经人工核对的拉伸标准核心判据摘要 YAML，解析 40+ 篇合法开放获取（OA）论文正文与三线表，构建 `Chroma (BGE-M3) + BM25` 双路 RRF 混合检索原型，并在自建领域问题集上产出真实可复算的 `Recall@5`。

#### 下一步
- [ ] 人工核对并转正 `data/standards/standards_seed.yaml` 中的国标/ISO/ASTM 版本号与核心判据摘要；归集 40+ 篇 OA 论文 PDF 至本地只读目录并建立 DOI/许可清单。
- [ ] 实现 `PyMuPDF`（及可选 `Docling` 对照）解析分块器、`Chroma` 向量索引器与保护标准号/牌号的 `BM25` 索引器。
- [ ] 编写并人工核验 15~30 条领域评测问题与 gold 来源清单（`data/eval/`），运行 `dense / bm25 / hybrid` 对照评测并归档至 `eval_runs`。

#### 完成标准
- [ ] 所有标准源 `fulltext_allowed = 0`；检索返回完整来源标题、标准号/DOI、页码与原文摘要，评测分子分母可精确复算。

---

### TKB-03 — 五类实体小型知识图谱与 Neo4j 结构化索引联调（Stage 3 / P2）

**状态：** 待处理

#### 目标
围绕五类领域实体抽取并逐条人工核验 150~200 条带原文句与标准号/DOI 的三元组存入 SQLite 主库，实现本地 Docker Neo4j 幂等同步与“图谱索引定位 + 双路检索返回原文”联合查询。

#### 下一步
- [ ] 定义规范谓词词表与同义词消歧表，整理并人工审核 150~200 条三元组入库（`review_status = 'human_approved'`）。
- [ ] 实现 Neo4j 断言节点同步器（`tkb sync-neo4j`）与离线/在线兼容的查询扩展接口，导出图谱可视化截图与核查示例。

#### 完成标准
- [ ] 进入 Neo4j 的断言 100% 为 `human_approved` 且具备非空原文依据句与合法来源绑定。
