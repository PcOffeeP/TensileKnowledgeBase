# TensileKnowledgeBase 项目协作准则（AGENTS.md）

本项目维护多材料拉伸实验的多源分层 SQLite 主库、标准摘要与开放获取（OA）文献双路混合检索原型，以及小型五类实体知识图谱索引。所有参与本项目的 Agent 必须遵守以下硬性边界。

---

## 一、项目不变量与安全红线

### 1. 外部仓库只读隔离
- 相邻仓库（如 `../TensileAgent-Finetune`、`../BlenderTensileVideo` 及 `config/sources.local.yaml` 中配置的外部文献归档目录）对本项目**严格只读**。
- 严禁向上述外部目录写入数据库、缓存、哈希清单或修改任何已有 CSV/JSON/PDF 文件；所有导入快照、SQLite 主库（`var/tensile_kb.db`）、Chroma/BM25 索引与导出报告一律存放在本仓库内部。
- 可提交至 Git 的代码与配置文件中不得硬编码个人机器私有绝对路径（统一通过 `config/sources.local.yaml` 或环境变量覆盖，默认仅保留相对路径或示例配置）。

### 2. 数据模态、应变来源与配对诚实性红线
- **模态严格分层**：必须通过 `data_modality` 显式区分 `video_only`（纯视觉样本）、`public_curve_only`（公开实测曲线）、`paired_self_test`（同试样同步采集记录）与 `scalar_table`（工艺-标量性能汇总表，如 `zenodo.16815549`）。`scalar_table` 严禁进入 `experiment_records` 或 `curve_records`。
- **零伪造配对**：在没有真实同试样同步实验依据前，视觉样本与公开曲线样本之间的配对关系必须保持为 `0`，禁止按材料名称或定性行为拼凑配对。
- **合成视频非力学仿真**：65 条 Blender 参数化几何合成视频属于定性运动学动画（`origin = 'synthetic_geometry'`），禁止将其几何伸长或设定时间当作本构应力-应变真值。
- **应变方式显式区分**：`strain_method` 必须如实标记 `dic_2d`、`extensometer`、`crosshead_displacement`、`mixed`、`unknown` 或 `none`。横梁位移（含试验机机架柔度）不得静默冒充引伸计或 DIC 测得的标距真应变。
- **多值标签无损保留**：读取 28 列视觉标注 CSV 时必须使用 `utf-8-sig` 处理 UTF-8 BOM，并严格保留 `是`、`否`、`无法判断`、`无` 与 `未标注`（原表空白）的语义区分，禁止将 `无法判断` 或空白合并为布尔 `False`。

### 3. 双层有效性复核与版权合规红线
- **禁止代码一刀切判废**：针对夹持根部断裂、未夹紧滑移或曲线载荷异常波动，自动化代码仅允许在 `validity_reviews` 中写入 `entry_kind = 'auto_flag'`（及更新 `auto_review_status = 'review_required'`）；`human_verdict`（`valid / invalid / inconclusive`）仅允许由人工复核录入。
- **标准文档版权红线**：严禁下载、保存或全文解析未获授权的国家标准（`GB/T`）及国际/美标（`ISO` / `ASTM`）PDF；测试标准侧仅允许消费 `data/standards/` 下经人工核对的标准编号、版本年份、适用范围与核心条款摘要 YAML（且 `fulltext_allowed` 恒为 `0`）。全文解析仅限合法开放获取（OA）学术论文。
- **图谱证据分层与审核门禁**：`kg_assertions` 必须区分 `standard_rule`、`literature_claim` 与 `experimental_observation` 三类证据身份并绑定对应来源 ID 与原文依据句；未经人工确认（`review_status != 'human_approved'`）的草稿断言禁止同步至 Neo4j。

---

## 二、开发验证与日常命令

- **虚拟环境与包管理**：统一使用本项目独立 `uv` 环境（Python 3.12），不混用相邻仓库虚拟环境。
- **核心准入检查**（每次提交前必跑，离线毫秒级完成，不依赖外部大模型或运行中的 Docker；在 `work/*` worktree 中统一使用临时库校验，避免残留 `var/tensile_kb.db` 阻碍合并后自动清理）：
  ```bash
  bash scripts/verify_worktree.sh
  ```
  *(上述脚本等价于 `uv run --extra dev ruff check . && uv run --extra dev pytest`，并在临时目录 `TKB_DB_PATH` 下运行 `tkb init-db`、`tkb doctor`、`tkb audit --strict` 与 `git diff --check`。若需在主工作区初始化真实主库 `var/tensile_kb.db`，再在主工作区显式执行 `uv run tkb init-db`。)*
- **Docker 与数据安全**：启动本地图数据库使用 `docker compose up -d neo4j`；未经用户明确确认，禁止执行 `docker compose down -v` 或删除非空数据目录。

---

<!-- git-pr-workflow:start -->
## Git 协作与 PR 审查流

- **主线与远程**：本仓库长期主线分支为 `main`，PR 审查远程为 `origin`（PR 流程基线 tag：`pr-workflow-baseline-20261128`）。
- **开工前置动作**：每个独立任务开始前先运行 `bash scripts/sync_and_clean.sh`（自动拉取最新 `origin/main`、同步主工作区并安全清理已合并的干净 `work/*` 残留），再显式从最新远端主线创建独立 worktree 与任务分支：
  ```bash
  git worktree add --no-track ../TensileKnowledgeBase-<线名> -b work/<线名> origin/main
  ```
  不要在主工作区切换分支，同一 worktree 内不得并行两个写入者。
- **交付与 PR**：在任务分支完成开发并跑通本项目零残留准入检查（`bash scripts/verify_worktree.sh`）后，推送 `work/<线名>` 到 `origin` 并创建指向 `main` 的 PR（`gh pr create --base main`，严格按 `.github/PULL_REQUEST_TEMPLATE.md` 填写）。
- **权限红线**：允许 Agent 推送自己的 `work/*` 任务分支并创建/更新 PR；**严禁** push `main`，**严禁**自行合并 PR，也不要本地直接合并回主线。
- **合并与自动清理**：PR 统一由用户在远端审查并通过所有 Required Status Checks 后以 **Create a merge commit** 合并（保留“任务信封”合并节点）；远程 `work/*` 分支在 PR 合并后自动删除。对已通过 Merge Commit 合入 `origin/main` 且工作树完全干净（含仅留 0 业务行空壳自检 DB 的 `var/`）的本地 `work/*` 分支及对应 worktree，已永久预授权 Agent 通过 `bash scripts/sync_and_clean.sh` 自动清理，无需逐次请示；未合并、含未提交改动、含非空 `var/` 业务数据或用途不明的分支严禁删除。
<!-- git-pr-workflow:end -->
