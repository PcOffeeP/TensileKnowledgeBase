# TensileKnowledgeBase

面向材料拉伸试验的多源实验数据分层治理、标准摘要与开放获取（OA）文献双路混合检索（`Chroma + BM25`）及五类实体知识图谱（`Neo4j`）原型系统。

完整架构设计、SQLite 12+1 表契约与分阶段验收标准见 **[docs/DESIGN.md](docs/DESIGN.md)**；当前任务进度与下一步计划见 **[docs/TODO.md](docs/TODO.md)**；协作边界与安全红线见 **[AGENTS.md](AGENTS.md)**。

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
│   ├── eval/                      # 检索评测问题集与标准答案出处（Stage 2 填充）
│   └── raw/                       # 本地原始公开曲线与 OA 论文缓存目录（已被 Git 忽略）
├── docs/
│   ├── DESIGN.md                  # 初步整体架构设计方案与表结构契约
│   └── TODO.md                    # 阶段任务台账
├── src/tensile_kb/
│   ├── cli.py                     # `tkb` 命令行入口 (init-db / doctor / schema-info / audit / ingest / review / index / search / eval)
│   ├── audit.py                   # 只读全库不变量与 docs/results 合规审计器
│   ├── review.py                  # 只读复核队列查询（隔离合成样本）与人工裁决追加写入
│   ├── config.py                  # 配置、外部只读源与产物写路径白名单守卫
│   ├── datasets/                  # 声明式标量/曲线数据集配置契约与 CSV/XLSX 只读读取器
│   ├── curves/                    # 曲线通道单位归一化、原子落盘与描述性特征提取引擎
│   ├── knowledge/                 # 标准摘要与 OA 论文许可门禁导入、章节/三线表切块器（惰性加载 PyMuPDF）
│   ├── kg/                        # 契约、SQLite 审核投影、Neo4j 同步
│   ├── retrieval/                 # 术语保护 BM25 + Chroma/BGE-M3 双路检索、RRF 融合、原子 generation 索引与源级 Recall@5 评测
│   ├── ingest/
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

*(后续进入曲线处理、混合检索或 Neo4j 同步阶段时，可按需追加 `--extra curves`、`--extra rag`、`--extra kg`。)*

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
