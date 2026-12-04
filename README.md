# TensileKnowledgeBase

面向材料拉伸试验的多源实验数据分层治理、标准摘要与开放获取（OA）文献双路混合检索（`Chroma + BM25`）及五类实体知识图谱（`Neo4j`）原型系统。

完整架构设计、SQLite 12+1 表契约与分阶段验收标准见 **[docs/DESIGN.md](docs/DESIGN.md)**；当前任务进度与下一步计划见 **[docs/TODO.md](docs/TODO.md)**；协作边界与安全红线见 **[AGENTS.md](AGENTS.md)**。

## 当前进展概览

- **代码主线（7-PR 垂直路线已全部完成）**：已完成 Stage 0 骨架与 PR 协作流（PR #1）、PR-1 底座加固与离线 CI（PR #2）、PR-2 视觉导入与人工复核（PR #3）、PR-3 标量隔离与公开曲线特征引擎（PR #4）、PR-4 标准摘要与 OA 论文切块（PR #5）、PR-5 双路混合检索与源级 `Recall@5` 评测（PR #6）、工作树零残留自检治理（PR #7）、PR-6 五类实体图谱与 Neo4j 5.26 幂等回收同步（PR #8）、文档口径对齐（PR #9）以及 **PR-7 联合查询（`tkb kg query`）、合规答辩证据包（`tkb report export`）与干净环境重建指南**。
- **本机主库真实数据与归档进度**：`var/tensile_kb.db` 已完成实验域真实数据入库——视觉基线 **175 条**（110 真实 + 65 Blender 合成）、工艺标量表 **188 组**（`zenodo.16815549`，严格隔离在 `scalar_benchmarks`）、公开实测曲线 **55 条**（19 条 `zenodo.15462543` + 36 条 FRADDCO），累计 73 条 `auto_flag`、`paired_self_test = 0`、`human_verdict = 0`，并已通过 `tkb report export` 导出实验域合规证据包与 55 条曲线逐文件质检基线至 **[docs/results/summary.md](docs/results/summary.md)**（`tkb audit --strict` 14/14 通过）；知识域与图谱域（9 条标准人工转正、40+ 篇 OA 论文归集入库、15–30 题真实 BGE-M3 评测与 30–50→150–200 条精品三元组审核）待语料与人工核验收口。

干净环境重建步骤与三类端到端核查案例见 **[docs/REPRODUCIBILITY.md](docs/REPRODUCIBILITY.md)**。

---

## 目录结构

```text
TensileKnowledgeBase/
├── pyproject.toml                 # uv 项目配置与按阶段可选依赖组 (curves / rag / docling / kg / dev)
├── compose.yaml                   # 本地按需启动的 Neo4j 5 Community 容器配置
├── config/
│   ├── sources.example.yaml       # 外部只读数据源路径示例（本地复制为 sources.local.yaml 使用）
│   └── datasets/                  # 声明式标量表/公开曲线映射配置与金属/陶瓷规则框架 YAML
├── data/
│   ├── kg/kg_seed.example.yaml    # 36 条待核验标准断言全量快照
│   ├── standards/                 # 人工整理的标准核心判据摘要 YAML（严禁存放受版权保护的标准全文 PDF）
│   ├── eval/                      # 检索评测问题集模板（eval_set.example.yaml）与正式黄金评测集目录
│   └── raw/                       # 本地原始公开曲线与 OA 论文缓存目录（已被 Git 忽略）
├── docs/
│   ├── DESIGN.md                  # 整体架构设计方案、表结构契约与实施路线
│   ├── REPRODUCIBILITY.md         # 锁定版本的干净环境重建指南与三类端到端核查案例
│   ├── TODO.md                    # 阶段任务台账
│   └── results/                   # `tkb report export` 导出的合规答辩证据包（summary.json / summary.md）
├── src/tensile_kb/
│   ├── cli.py                     # `tkb` 命令行入口 (init-db / doctor / schema-info / audit / ingest / review / index / search / eval / kg / report)
│   ├── audit.py                   # 只读全库不变量与 docs/results 合规审计器
│   ├── report.py                  # 合规答辩证据包导出器（原子落盘、防私有路径与受限全文门禁）
│   ├── review.py                  # 只读复核队列查询（隔离合成样本）与人工裁决追加写入
│   ├── config.py                  # 配置、外部只读源与产物写路径白名单守卫
│   ├── datasets/                  # 声明式标量/曲线数据集配置契约与 CSV/XLSX 只读读取器
│   ├── curves/                    # 曲线通道单位归一化、原子落盘与描述性特征提取引擎
│   ├── knowledge/                 # 标准摘要与 OA 论文许可门禁导入、章节/三线表切块器（惰性加载 PyMuPDF）
│   ├── kg/                        # 契约、SQLite 审核投影、Neo4j 同步与图谱-检索联合查询 (query.py)
│   ├── retrieval/                 # 术语保护 BM25 + Chroma/BGE-M3 双路检索、RRF 融合、原子 generation 索引与源级 Recall@5 评测
│   ├── ingest/
│   │   ├── dataset_batch.py       # 数据集与导入批次事务登记辅助
│   │   ├── visual_csv.py          # 28 列真实/合成视觉 CSV 只读导入与 6 类自动提醒生成
│   │   ├── scalar_table.py        # 工艺-标量性能表隔离导入器（仅写 scalar_benchmarks）
│   │   └── curves.py              # 公开拉伸曲线归一化入库与复核标记生成
│   ├── domain/
│   │   ├── enums.py               # 模态、应变方式、五态视觉标签、复核状态、自动标记与证据层级
│   │   └── models.py              # Pydantic v2 领域契约与跨字段不变量校验
│   └── db/
│       ├── migrations/
│       │   └── 0001_initial_core.sql  # SQLite 唯一事实主库基线 DDL（含复合外键、CHECK 与部分唯一索引）
│       └── connection.py          # 数据库连接、顺序迁移、校验和与迁移前备份
├── scripts/
│   ├── sync_and_clean.sh          # 主线同步与已合并干净 worktree 清理（自动识别并放行 0 行空壳自检 DB）
│   ├── verify_worktree.sh         # worktree 零残留 PR 准入检查（使用临时库，不污染 var/）
│   └── compare_docling_pymupdf.py # 可选 Docling vs PyMuPDF 局部对照脚本（仅写 var/reports/）
├── tests/
│   ├── test_bootstrap_and_contracts.py
│   ├── test_migrations_and_audit.py
│   ├── test_visual_ingest_and_review.py
│   ├── test_curves_and_scalar.py
│   ├── test_sources_and_chunking.py
│   ├── test_hybrid_rag_and_eval.py
│   ├── test_kg_and_neo4j.py
│   ├── test_joint_query_and_report.py
│   └── test_pr_workflow.py
└── var/                           # 运行时主库 (tensile_kb.db) 与可重建索引目录（已被 Git 忽略）
```

---

## 快速开始

### 1. 初始化虚拟环境（核心层 + 开发测试）

```bash
cd TensileKnowledgeBase
uv sync --extra dev
```

*(按需启用曲线处理、混合检索或 Neo4j 同步能力时，可追加 `--extra curves`、`--extra rag`、`--extra kg`。)*

### 2. 初始化 SQLite 唯一事实主库、导入视觉基线、复核与审计

```bash
uv run tkb init-db
uv run tkb ingest visual
uv run tkb ingest standards
uv run tkb schema-info
uv run tkb review list --limit 10
uv run tkb doctor
uv run tkb audit --strict
```

**图谱快速开始**（示例全部为草稿；建议在独立演示库运行）：

```bash
export TKB_DB_PATH=var/kg_demo.db
uv run tkb ingest standards --include-draft
uv run tkb kg import --file data/kg/kg_seed.example.yaml
uv run tkb kg expand "GB/T 228.1" --json
uv run tkb kg sync-neo4j --dry-run --json
# 人工审核转正并构建索引后，可执行图谱-检索联合查询（显式指定 backend，绝不静默降级）
# uv run tkb kg query "GB/T 228.1 夹持根部断裂" --backend sqlite --json
# 导出合规答辩证据包至 docs/results/（完整重建步骤与三类核查案例见 docs/REPRODUCIBILITY.md）
# uv run tkb report export --output-dir docs/results --overwrite
# 可选：启动本地容器后执行真实投影（生产环境请另设密码）
docker compose up -d neo4j
uv run --extra kg tkb kg sync-neo4j --namespace kg_demo
unset TKB_DB_PATH
```

导入是全量对账，不是追加。草稿示例的查询和投影均为空；标准摘要与对应断言经人工分别审核后才可见。同步回收指定 namespace 中不再获准的节点，无须删除数据卷。

*(注：`tkb ingest standards` 默认按 `data/standards/standards_seed.yaml` 执行全量对账而非增量追加；若使用独立人工转正清单，请始终显式传 `--file <清单.yaml>`。具备许可的 OA 论文清单参考 `config/datasets/oa_papers_manifest.example.yaml`，装好 `--extra rag` 后运行 `uv run tkb ingest papers --manifest <清单.yaml>` 即可完成正文与三线表切片入库；随后可通过 `tkb index build`、`tkb search`、`tkb eval run --eval-set data/eval/eval_set.example.yaml` 与 `tkb eval show` 完成混合检索与源文档级 `Recall@5` 评测。)*

### 3. 运行离线契约、迁移与审计测试

```bash
uv run --extra dev pytest
uv run --extra dev ruff check .
```
