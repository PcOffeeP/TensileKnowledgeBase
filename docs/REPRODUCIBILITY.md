# TensileKnowledgeBase 干净环境重建指南与端到端核查案例

本指南说明如何在全新环境按锁定版本重建 `TensileKnowledgeBase`，并复现覆盖**测试标准判据、开放获取（OA）三线表文献、公开实测拉伸曲线复核**三类场景的端到端答辩核查案例。

---

## 1. 锁定基线与环境版本

| 组件 | 锁定口径 | 来源位置 |
| :--- | :--- | :--- |
| Python 版本 | `3.12`（契约要求 `>=3.11,<3.13`） | `.python-version` / `pyproject.toml` |
| Python 依赖锁 | 由 `uv.lock` 精确锁定 | `uv.lock` |
| SQLite 主库 Schema | `0001_initial_core`（12 张业务表 + 1 张迁移表） | `src/tensile_kb/db/migrations/0001_initial_core.sql` |
| Neo4j 容器镜像 | `neo4j:5.26-community`（锁定 minor 版本） | `compose.yaml` |
| 稠密向量模型 | 默认 `BAAI/bge-m3`（正式复现建议加 `--embedding-revision <commit_sha>`）；离线验收可用 `--dense-backend local_hash` | `src/tensile_kb/retrieval/index.py` |
| 稀疏分词与融合 | 术语保护分词器 `v2` + BM25 + RRF（`k=60`，`candidate_top_k=30`） | `src/tensile_kb/retrieval/{tokenizer,search}.py` |

> **安全边界提醒**：
> - 外部相邻仓库（`../TensileAgent-Finetune`、`../BlenderTensileVideo` 及 `config/sources.local.yaml` 中挂载的目录）**严格只读**；
> - 严禁下载或解析未获授权的 `GB/T` / `ISO` / `ASTM` 标准全文 PDF（`standard_summary` 硬锁 `fulltext_allowed = 0`）；
> - 未经人工确认，严禁运行 `docker compose down -v` 删除非空 Neo4j 数据卷；
> - 在 `work/*` 任务工作树做验证时请使用临时 `TKB_DB_PATH` 或 `bash scripts/verify_worktree.sh`，避免污染 `var/`。

---

## 2. 干净环境从零重建步骤

### 2.1 路径 A：零重依赖离线最小核验（秒级完成，与远端 `core-dev` CI 一致）

```bash
git clone https://github.com/PcOffeeP/TensileKnowledgeBase.git
cd TensileKnowledgeBase
# 建议检出明确的提交哈希或发布标签以锁定代码基线，例如：
# git checkout <commit_sha_or_tag>

# 1) 按 uv.lock 严格锁定安装核心依赖与开发测试工具（不改写锁文件）
uv sync --locked --extra dev

# 2) 一键运行零残留准入检查（ruff + pytest + 临时库 init-db / doctor / audit --strict）
bash scripts/verify_worktree.sh
```

### 2.2 路径 B：实验域重建（视觉基线 + 工艺标量表 + 公开实测曲线）

1. 安装曲线数值依赖：
   ```bash
   uv sync --locked --extra dev --extra curves
   ```
2. 按需复制本机外部源配置模板（**勿提交至 Git**）：
   ```bash
   cp config/sources.example.yaml config/sources.local.yaml
   ```
   按本机实际目录填入只读路径，并将公开曲线与标量原始数据放入 `data/raw/{public_curves,scalar_benchmarks}/`。
3. 初始化主库并依次导入（以主工作区 `var/tensile_kb.db` 为例；演示时可先 `export TKB_DB_PATH=var/demo.db`）：
   ```bash
   uv run tkb init-db
   uv run tkb ingest visual
   uv run tkb ingest scalar --config <标量映射.yaml> --file <标量文件.csv_or_xlsx>
   uv run tkb ingest curves --config <曲线映射.yaml> --input-dir <曲线目录>
   uv run tkb review list --limit 10
   uv run tkb report export --output-dir docs/results --overwrite
   uv run tkb audit --strict
   ```

### 2.3 路径 C：知识域与 Neo4j 图谱环境准备与独立投影验证

> **前置依赖说明**：`tkb kg sync-neo4j` 需读取已初始化的 SQLite 主库。若复用主工作区 `var/tensile_kb.db`，请先完成路径 B（至少执行 `uv run tkb init-db`）；若在**全新空克隆**中独立验证 Neo4j 投影，请按下方独立演示库步骤完整初始化并导入已审核夹具（完整联合查询流程见[案例 1](#案例-1测试标准判据与知识图谱联合核查gbt-2281-夹持根部断裂)）。

```bash
# 1) 按锁文件安装混合检索（PyMuPDF / BM25 / Chroma / BGE-M3）与 Neo4j 驱动
uv sync --locked --extra dev --extra curves --extra rag --extra kg

# 2) 启动锁定版本的本地 Neo4j 5.26 容器并等待 healthcheck 就绪（生产/共享环境请通过环境变量另设密码）
docker compose up -d --wait neo4j

# 3) 在全新空克隆中独立初始化演示库并投影至独立命名空间（不污染默认主库）
export TKB_DB_PATH=var/neo4j_demo.db
uv run tkb init-db
uv run tkb ingest standards --file <人工转正标准摘要.yaml>
uv run tkb kg import --file <人工转正图谱快照.yaml>
uv run tkb kg sync-neo4j --namespace neo4j_demo --json
unset TKB_DB_PATH
```

---

## 3. 三类端到端答辩核查案例

> 以下三类案例的完整代码路径均已在 `tests/test_joint_query_and_report.py` 中离线机械回归验证（无外部网络、无未授权标准 PDF 依赖）。实际演示可在独立临时库运行，不改动主库数据。

### 案例 1：测试标准判据与知识图谱联合核查（`GB/T 228.1` 夹持根部断裂）

- **核查目标**：验证自然语言问句触发“图谱一跳找标准号与判据 → 双路混合检索回查标准摘要”，显式标注 `backend=sqlite|neo4j` 且绝不静默降级，同时确保受版权保护标准 `fulltext_allowed = 0`。
- **操作链路**（前提：已准备人工核对转正后的标准摘要 YAML 与图谱断言快照 YAML）：
  ```bash
  export TKB_DB_PATH=var/case1_demo.db
  uv run tkb init-db
  uv run tkb ingest standards --file <人工转正标准摘要.yaml>
  uv run tkb kg import --file <人工转正图谱快照.yaml>
  uv run tkb index build --index-dir var/indexes_case1 --dense-backend local_hash

  # 1) SQLite 离线后端联合查询
  uv run tkb kg query "请说明 GB/T 228.1 夹持根部断裂有效性判据" \
    --backend sqlite --index-dir var/indexes_case1 --kg-sources-only --json

  # 2) Neo4j 后端联合查询（先同步再查；若未同步、容器离线或撤审后未重同步，直接报错不回退 SQLite）
  uv run tkb kg sync-neo4j --namespace case1_demo
  uv run tkb kg query "请说明 GB/T 228.1 夹持根部断裂有效性判据" \
    --backend neo4j --namespace case1_demo --index-dir var/indexes_case1 --kg-sources-only --json
  ```
- **预期核查要点**：
  - 返回 JSON 显式包含 `backend: "sqlite"` 或 `backend: "neo4j"`、`kg_expanded: true`、`matched_entities` 与 `clue_standard_codes`（含 `GB/T 228.1`）；
  - 每条检索命中均标明 `kg_supported: true`、`supporting_assertion_ids`、`fulltext_allowed: 0` 与 `origin_type: "manual_summary"`；
  - 若某标准或断言在 SQLite 中被撤销审核而未重跑 `tkb kg sync-neo4j`，`--backend neo4j` 会因 `TKBSyncState.snapshot_sha256` 校验不一致立即报错中止，不会静默降级或泄露已撤销断言。

### 案例 2：OA 论文三线表切块、联合检索与源文档级 `Recall@5` 评测

- **核查目标**：验证带许可依据的开放获取（OA）论文经 PyMuPDF 切出带页码的 `parsed_table` 三线表块，可被图谱文献断言精确定位并经 `tkb kg query` 回查，同时通过 `tkb eval run` 产出可复算分子/分母的源级 `Recall@5` 成绩且导出时不泄露原始查询或正文。
- **操作链路**：
  ```bash
  export TKB_DB_PATH=var/case2_demo.db
  uv run tkb init-db
  uv run tkb ingest papers --manifest <OA许可清单.yaml> --papers-dir data/raw/oa_papers
  uv run tkb kg import --file <含文献断言图谱快照.yaml>
  uv run tkb index build --index-dir var/indexes_case2 --dense-backend chroma_bge_m3 \
    --embedding-revision <BGE_M3_COMMIT_SHA>

  # 1) 图谱驱动回查三线表切片（按需加 --origin-type parsed_table 聚焦表格块）
  uv run tkb kg query "PEEK 拉伸强度" --index-dir var/indexes_case2 --kg-sources-only --origin-type parsed_table --json

  # 2) 运行三路对照 Recall@5 评测并导出合规答辩证据包
  uv run tkb eval run --eval-set <黄金评测集.yaml> --index-dir var/indexes_case2 --json
  uv run tkb report export --index-dir var/indexes_case2 --output-dir var/reports/case2 --overwrite
  ```
- **预期核查要点**：
  - `--kg-sources-only` 仅限定图谱关联的 `clue_source_ids` 范围，不保证绑定表格必然排进默认前 5；演示三线表核查时建议配合 `--origin-type parsed_table`，并结合每条命中的 `matched_via_kg_chunk: true`、`doi` 与 `page_no` 精确核对图谱断言绑定的三线表切片；
  - `summary.json` / `summary.md` 仅包含 `run_id`、`eval_set_version`、三路宏平均 `Recall@5` 及逐题 `numerator / denominator`、`gold_exceeds_top_k` 与 `theoretical_max_recall`，绝不含 `query`、`notes` 或论文原文。

### 案例 3：视觉基线、实测曲线特征提取、人工复核闭环与证据包审计

- **核查目标**：验证多源实验模态物理隔离（`paired_self_test = 0`、`scalar_table` 独立落表）、横梁位移曲线强制标注表观斜率、自动提醒与人工裁决双层分流，以及合规证据包一键导出与静态审计。
- **操作链路**：
  ```bash
  # 在主工作区已入库 175 视觉 + 188 标量 + 55 公开实测曲线基础上：
  uv run tkb review list --limit 10
  uv run tkb review show <record_id>

  # 人工显式录入裁决（追加保留历史，绝不覆盖 auto_flag；对合成几何视频录入会被直接拒绝）
  uv run tkb review decide <record_id> \
    --verdict invalid \
    --reviewer "<复核人>" \
    --rationale "<复核依据>"

  # 导出合规答辩证据包至受 Git 追踪的 docs/results/ 并运行严格审计
  uv run tkb report export --output-dir docs/results --overwrite
  uv run tkb audit --strict
  ```
- **预期核查要点**：
  - `docs/results/summary.json` 与 `docs/results/summary.md` 完整记录 12 张表行数、8 个数据集批次 SHA-256、真/合复核队列隔离统计、55 条公开实测曲线的逐文件质检指标（含 `strain_method`、`slope_is_apparent_crosshead`、斜率、$R^2$、峰值应力与 `auto_flags`，不含 `normalized_channels_path` 等本机路径）；
  - `uv run tkb audit --strict` 输出 **14/14 PASS**（含 `results_dir_compliance` 与 `results_readable`）。

---

## 4. 当前已归档实测基线与后续人工收口边界

- **已落地并归档至 `docs/results/`**：实验域全部真实数据（110 真实视觉 + 65 Blender 合成视觉 + 188 组 `zenodo.16815549` 标量表 + 55 条 Zenodo/FRADDCO 公开实测曲线），经 `tkb report export` 导出的最新基线见 [docs/results/summary.md](results/summary.md) 与 [docs/results/summary.json](results/summary.json)。
- **待后续独立人工门禁收口**：9 条标准摘要人工转正、40+ 篇 OA 论文归集入库、15–30 题真实 BGE-M3 三路评测、30–50→150–200 条精品三元组人工审核与本地 Docker Neo4j 5.26 实测联调，以及视觉/曲线人工复核抽检；完成任一阶段后执行 `uv run tkb report export --output-dir docs/results --overwrite && uv run tkb audit --strict` 即可幂等刷新证据包。
