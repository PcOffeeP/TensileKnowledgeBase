# TensileKnowledgeBase 初步整体设计方案

**版本：** `v0.1.0`（初始化基线）  
**状态：** 设计定稿，已完成 Stage 0 项目骨架、SQLite 主库契约与 CLI/单测初始化；Stage 1–3 待按序实施。  
**仓库位置：** `TensileKnowledgeBase`（独立 Git / `uv` 项目）

---

## 1. 建设背景、目标与非目标

### 1.1 要解决什么问题
本项目作为北航材料科学与工程硕士课题《多材料拉伸失效数据治理与知识检索研究》的下游知识工程模块，面向材料拉伸试验中三类异构资产长期割裂的问题：
1. **实验影像标注资产**：已有 110 条真实收集拉伸视频与 65 条 Blender 参数化几何合成视频（共 175 条 28 列元数据），记录了颈缩、开裂、界面分离、未夹紧滑移及夹持根部断裂等宏观现象，但无配套试验机原始力学曲线；
2. **公开实测力学曲线与标量数据集**：已有 Zenodo 开放获取的 PEEK / PEEK-CF / GF 实测拉伸曲线（`zenodo.15462543` 与 FRADDCO 系列 `18496443 / 18496444 / 18496449`）及工艺-强度标量汇总表（`zenodo.16815549`），表头、单位、应变测量方式各异，且与上述视频**样本级配对数为 0**；
3. **测试标准与制备工艺文献**：跨金属、高分子、复合材料与先进陶瓷的拉伸标准判据及 40+ 篇开放获取（OA）工艺/表征论文分散在不同文档中，缺乏保留三线表语义的混合检索与结构化实体导航。

本项目的核心目标是：**以 SQLite 为唯一事实与溯源主库，将多源实验数据分层建库并验证曲线特征提取与异常复核标记，同时构建可从主库随时重建的“Chroma 稠密向量 + BM25 关键词”双路混合检索原型与小型 Neo4j 五类实体知识图谱索引。**

### 1.2 明确的非目标（Non-goals）
- **不伪造跨模态样本配对**：在获得真实同试样同步采集数据前，视频记录与公开曲线记录的样本级配对数严格保持为 `0`，禁止仅凭“材料大类相同”拼凑配对；
- **不把几何合成动画当物理仿真**：65 条 Blender 视频仅作为定性运动学视觉补充样本，严禁从中反推弹性模量、应力或本构参数；
- **不解析未获授权的标准全文 PDF**：受版权保护的国家标准（`GB/T`）与国际/美标（`ISO` / `ASTM`）严禁导入全文 PDF 切片，仅消费人工整理并审核的核心条款摘要 YAML；
- **不靠代码一刀切自动判废试验数据**：遇到夹持端断裂、疑似滑移或载荷异常波动时，自动规则仅生成复核标记（`validity_flag`），最终数据有效性（`valid / invalid / inconclusive`）必须由人工复核给出；
- **不做替代专家的黑盒自动失效诊断**：Neo4j 图谱仅作为挂载标准号与文献 DOI 的结构化导航索引，检索结果统一返回标准条款摘要与文献原文供研究人员核查；
- **初期不引入重型 Web 微服务或分布式集群**：聚焦本地可复现 CLI、SQLite 单文件主库、嵌入式 Chroma 与按需启动的本地 Docker Neo4j。

---

## 2. 双视角架构收敛说明（主设计与独立盲出方案融合）

本项目在立项时并行开展了独立架构推演，综合取舍如下：

| 维度 | 收敛后的统一架构决策 | 取舍依据 |
| :--- | :--- | :--- |
| **核心存储拓扑** | **SQLite 唯一事实主库 + Chroma / BM25 / Neo4j 可重建只读投影** | 避免多库双写不一致；Docker 未启动或向量模型升级时，SQLite 主库与核心测试 100% 离线可用，外部索引可随时幂等重建。 |
| **持久化与校验层** | **原生 `sqlite3`（开启外键与 WAL）+ 幂等 `schema.sql` + `Pydantic v2` 边界契约** | 数据规模在百至千级，省去 `SQLAlchemy + Alembic` 双套模型同步样板，直接在 Pydantic 与 SQLite `CHECK` 双层施加业务不变量。 |
| **曲线采样点存储** | **SQLite 存曲线元数据与提取特征 + 本地受哈希校验的规范化通道文件存点序列** | 单条 Instron 曲线含数千采样点，避免拆成数百万行 EAV 点值长表拖慢查询，同时保留时间、载荷、位移、DIC/引伸计应变完整多通道。 |
| **有效性复核机制** | **`auto_review_status`（自动标记）与 `human_verdict`（人工裁决）物理分流** | 数据库 `CHECK` 约束强制 `auto_flag` 记录的 `human_verdict` 必须为空，从表结构根源杜绝代码越权判废。 |
| **依赖分层管理** | **`pyproject.toml` 按核心层 + `curves` / `rag` / `docling` / `kg` / `dev` 分组** | 基础环境仅依赖 `pydantic`、`pyyaml`、`typer`，秒级完成初始化与契约单测；重型模型与解析库按阶段按需安装。 |

---

## 3. 总体架构与单向数据流

```mermaid
flowchart TD
    subgraph External["外部只读源（严禁反向写入）"]
        V1["真实拉伸视频表 (110条 28列 CSV)"]
        V2["Blender 几何合成表 (65条 CSV + manifest)"]
        C1["公开 PEEK/PEEK-CF 实测曲线 (Zenodo XLSX/CSV)"]
        S1["公开工艺-强度标量表 (Zenodo 188组)"]
        K1["人工整理标准条款摘要 (YAML)"]
        K2["合法开放获取 OA 论文 (40+ 篇 PDF)"]
    end

    subgraph Core["SQLite 唯一事实主库 (var/tensile_kb.db)"]
        ING["Pydantic 边界校验 + UTF-8-SIG / 单位 / 模态归一化"]
        DB_EXP["实验域：datasets / experiment_records / visual_samples / curve_records / scalar_benchmarks / validity_reviews"]
        DB_DOC["知识域：knowledge_sources / retrieval_chunks"]
        DB_KG["图谱域：kg_entities / kg_assertions (仅 human_approved 可外投)"]
    end

    subgraph Projections["可重建检索与图谱投影（随时可由主库重算）"]
        CHROMA["Chroma 稠密向量索引 (BGE-M3)"]
        BM25["BM25 关键词索引 (保护标准号/DOI/牌号)"]
        NEO["本地 Neo4j 5 图数据库 (Docker 按需启停)"]
    end

    External --> ING --> DB_EXP
    External --> ING --> DB_DOC
    DB_DOC --> DB_KG
    DB_EXP --> DB_KG
    DB_DOC --> CHROMA
    DB_DOC --> BM25
    DB_KG --> NEO
    NEO -->|"标准号 / DOI 扩展"| RRF["RRF 双路混合融合检索 + Recall@5 评测"]
    CHROMA --> RRF
    BM25 --> RRF
```

---

## 4. 数据资产分层与 SQLite 表结构设计（12 张业务表 + 1 张迁移表）

### 4.1 四类数据模态与关键枚举边界
1. **`data_modality`（数据模态）**：
   - `video_only`：仅有拉伸视频与 28 列视觉标注（如现有 110 条真实视频与 65 条合成视频）；
   - `public_curve_only`：仅有公开实测拉伸曲线（如 Zenodo PEEK / PEEK-CF 曲线集）；
   - `paired_self_test`：预留给后续实验室具备同试样同步视频与曲线的自测记录（当前库内记录数为 `0`）；
   - `scalar_table`：仅含工艺参数与标量强度指标的汇总表（如 `zenodo.16815549` 的 188 组记录，通过复合外键强制仅允许进入 `scalar_benchmarks`，禁止进入 `experiment_records` 与 `curve_records`）。
2. **`strain_method`（应变测量方式）**：
   - `dic_2d`（二维数字图像相关）、`extensometer`（接触/视频引伸计）、`crosshead_displacement`（横梁位移或横梁换算名义应变，含机架柔度，提取斜率时必须显式标记 `slope_is_apparent_crosshead=1`，禁止冒充引伸计真模量）、`mixed`、`unknown`、`none`。
3. **视觉五态与数值空值状态无损保留**：
   - 异常与现象列严格区分 `是`、`否`、`无`、`无法判断` 与 `未标注`（原表空白）五态语义；数值型时间与帧号列配套 `*_status`（`present` / `无` / `未标注`），避免将未断裂的 `'无'` 与无法判读的空白 `''` 混淆为同一种 `NULL`。

### 4.2 SQLite 主库表清单（12 张业务表 + 1 张 `schema_migrations`，定义于 `src/tensile_kb/db/schema.sql`）

| 域 | 表名 | 核心职责与跨表复合外键 / `CHECK` 硬约束 |
| :--- | :--- | :--- |
| **系统与溯源** | `schema_migrations` | 记录已应用的 SQL Schema 版本与时间戳。 |
| | `datasets` | 注册数据来源、模态、原始性质（`real_experiment` / `synthetic_geometry` / `public_dataset`）、SHA-256 与许可信息；复合唯一键锁死 `(dataset_id, data_modality, origin)`。 |
| | `ingest_batches` | 记录每次导入批次的解析器版本、输入哈希、成功行数与错误计数；复合唯一键锁死 `(batch_id, dataset_id)`。 |
| **实验与复核** | `experiment_records` | 视觉样本与时序曲线的统一主索引表；复合外键绑定 `(dataset_id, data_modality, origin)` 与 `(batch_id, dataset_id)`，物理拦截 `scalar_table` 串表。 |
| | `visual_samples` | `1:1` 存储五类 11 字段标签、帧率/时长、断裂前后帧状态与原始 28 列 JSON；复合外键限定仅可关联 `video_only` 或 `paired_self_test` 记录。 |
| | `curve_records` | 存储公开/自测曲线元数据、通道路径、应变方式及线性段斜率、峰值应力、突降计数；复合外键绑定 `(record_id, data_modality, strain_method)`，物理阻止 `video_only` 或几何合成动画挂接曲线。 |
| | `scalar_benchmarks` | 独立存储 `zenodo.16815549` 等工艺参数-标量力学指标表，复合外键强制仅接受 `data_modality='scalar_table'` 数据集。 |
| | `validity_reviews` | 统一记录自动复核标记（`entry_kind='auto_flag'`，强制 `human_verdict IS NULL`）与人工审查结论（`entry_kind='human_verdict'`，要求非空 `reviewer` 与 `valid/invalid/inconclusive`）。 |
| **文献与检索** | `knowledge_sources` | 注册人工标准条款摘要（`standard_summary`）与开放获取论文（`oa_paper`）；强制 `standard_summary` 的 `fulltext_allowed = 0` 且 DOI 统一小写规范化。 |
| | `retrieval_chunks` | 存储标准摘要块、OA 论文正文块与独立三线表块；复合外键绑定 `(source_id, fulltext_allowed)` 并强制 `fulltext_allowed = 0` 时仅允许写入 `manual_summary`。 |
| | `eval_runs` | 归档检索评测运行配置、评测题数、稠密/稀疏/混合三路 `Recall@5` 与逐题明细 JSON。 |
| **知识图谱** | `kg_entities` | 存储五类规范化领域实体（`material_process`、`specimen_standard`、`curve_feature`、`visual_phenomenon`、`failure_criterion`）及同义词别名列表。 |
| | `kg_assertions` | 存储主体-谓词-客体三元组；复合外键与互斥 `CHECK` 强制 `standard_rule` 仅指 `standard_summary`、`literature_claim` 仅指 `oa_paper`、`experimental_observation` 仅指非合成实验记录，且仅 `human_approved` 可外投 Neo4j。 |

---

## 5. 三大核心模块详细设计

### 5.1 模块 A：多源实验数据导入、曲线特征提取与复核标记
1. **视觉 CSV 只读导入器（`ingest/visual_csv.py`，Stage 1 实现）**：
   - 以 `utf-8-sig` 读取 `annotation-table-full.csv`（110 条）与 `BlenderTensileVideo/datasets/video-V1/labels.csv`（65 条，同步校验同目录 `manifest.json` 哈希）；
   - 自动触发基础复核标记：当 `异常_未夹紧 = '是'` 生成 `clamping_slip` 复核标记；当 `断裂位置 = '夹持根部'` 生成 `grip_region_failure` 复核标记；当 `异常_视频异常 = '是'` 生成 `video_quality_anomaly` 复核标记，同时将 `experiment_records.auto_review_status` 置为 `review_required`。
2. **公开拉伸曲线特征提取器（`curves/`，Stage 1 实现）**：
   - 采用**按数据集 YAML 声明列映射与单位**的白名单机制（拒绝盲猜未知 Excel 表头），精选 `zenodo.15462543`（ISO 527-2 纯 PEEK）与 `zenodo.18496443 / 18496444 / 18496449`（ASTM D638 纯 PEEK / PEEK-CF10 / CF20 / GF20）中格式清晰的 30~50 条实测曲线入库验证；
   - 提取特征保存完整可复算上下文：线性段斜率（记录拟合应变区间、样本点数、$R^2$，并根据 `strain_method` 区分引伸计/DIC 模量与含机架柔度的横梁表观斜率）、峰值应力 $\sigma_{\max}$ 及对应位置、峰值前后载荷突降事件；
   - 金属（`GB/T 228.1`）与常温先进陶瓷（`ASTM C1273`）在缺乏本地实测曲线阶段，通过标准驱动规则配置标记为 `rule_framework_pending_data`，仅在单测合成夹具上验证代码通路，不混充实测结论。

### 5.2 模块 B：标准摘要与 OA 论文双路混合检索及评测
1. **输入治理**：
   - `data/standards/standards_seed.yaml` 人工维护标准编号、版本年份、适用试样范围与核心试验有效性判据摘要；
   - OA 论文通过 `PyMuPDF`（基线）与可选 `Docling`（复杂多栏与三线表对照）解析，正文按标题层级切块，三线参数表携带表题与表注独立成块，统一写入 `retrieval_chunks`。
2. **双路召回与 RRF 融合**：
   - 稠密路：`BAAI/bge-m3` 编码写入本地 `var/chroma/`（仅存 `chunk_id`、向量与过滤元数据 `source_kind / material_class / standard_code`）；
   - 稀疏路：基于 `jieba` + 正则保护器（保留 `GB/T 228.1`、`ASTM D3039`、`PEEK-CF20`、`DOI` 等复合词不被切碎）构建 `rank_bm25` 索引；
   - 融合层：采用倒数秩融合（Reciprocal Rank Fusion, $k=60$）合并两路 Top-$N$ 候选，回查 SQLite 返回完整原文/摘要、页码与审核状态。
3. **评测口径**：
   - 在 `data/eval/` 维护人工核验的领域评测问题集（15~30 条，覆盖标准适用边界、PEEK-CF 工艺-孔隙-强度关系、曲线异常复核判据）；检索时两路各取 Top-$N$（如 $N=30$）检索块经 RRF 融合排序后，按 `source_id` 保留最高排名去重聚合为源文档级序列，取前 5 个源文档计算 `dense-only`、`bm25-only`、`hybrid` 三组对照的宏平均 `Recall@5`（确保分子分母清晰可复算，避免单篇长论文的多个切片挤占 Top-5 名额）。

### 5.3 模块 C：五类实体知识图谱与 Neo4j 结构化索引
1. **实体与断言模型**：
   - 五类实体严格对齐领域概念：`material_process`（材料与工艺参数）、`specimen_standard`（试样装夹规范）、`curve_feature`（曲线形态特征）、`visual_phenomenon`（宏观变形现象）、`failure_criterion`（断裂模式与复核判据）；
   - 在 Neo4j 中采用**可回溯断言节点模式** `(s:Entity)<-[:SUBJECT]-(a:Assertion)-[:OBJECT]->(o:Entity)` 并连接 `(a)-[:SUPPORTED_BY]->(src:Source)`，天然支持同一实体对存在多篇文献或标准条款的不同限定条件描述。
2. **双模运行保障**：
   - 所有经人工抽检确认（`review_status = 'human_approved'`，目标规模 150~200 条精品三元组）的断言主存于 SQLite `kg_assertions`；
   - 当本地 Docker `neo4j` 容器运行时，`tkb sync-neo4j` 幂等同步全图；当 Docker 未启动时，仍可通过 SQLite 图查询接口执行一跳关联扩展并衔接双路混合检索。

---

## 6. 分阶段实施路线图与验收标准

| 阶段 | 核心任务 | 客观验收判据 |
| :--- | :--- | :--- |
| **Stage 0（本轮已完成）**<br>项目骨架与契约初始化 | 建立独立仓库、`pyproject.toml`、`compose.yaml`、SQLite 12+1 表 DDL、Pydantic 领域模型、`tkb` CLI（`init-db` / `doctor` / `schema-info`）与离线契约单测。 | `uv run pytest` 全绿；`uv run tkb init-db` 建表成功且外键与 `CHECK` 约束生效；`uv run tkb doctor` 准确识别外部只读源状态且对相邻仓库 0 修改。 |
| **Stage 1（P0 · 约 2 天）**<br>视觉基线导入与公开曲线特征验证 | 实现 110+65 条视觉 CSV 只读导入器、188 组标量表隔离导入器，以及 30~50 条公开 PEEK/PEEK-CF 实测曲线解析、特征提取与自动复核标记生成。 | 库内视觉记录 = 175 条、列校验错误 = 0、实测配对 = 0；公开曲线斜率/峰值/突降提取通过合成曲线回归测试与人工抽检；自动标记 0 越权写入 `human_verdict`。 |
| **Stage 2（P1 · 约 1.5 天）**<br>标准摘要与 OA 论文混合检索及评测 | 完善核准版标准条款摘要 YAML，解析 40+ 篇合法 OA 论文入库，构建 Chroma + BM25 RRF 混合检索，建立 15~30 条黄金评测题并运行评测。 | 标准源 `fulltext_allowed` 全为 `0`；输出可复现的 `dense / bm25 / hybrid` 对照表及 `Recall@5` 真实分母与得分。 |
| **Stage 3（P2 · 约 1 天）**<br>小型高质量图谱与联合检索 | 整理并人工逐条核验 150~200 条带原文句与 DOI/标准号的三元组入库，联调本地 Docker Neo4j 同步与“图谱索引扩展 + 原文片段召回”查询命令。 | `kg_assertions` 中进入 Neo4j 的记录 100% 为 `human_approved` 且具备非空证据句；导出本体结构图与端到端检索核查示例。 |

---

## 7. 待用户在后续推进中拍板的 2 个轻量事项
1. **公开曲线首批下载存放位置**：建议统一放入本项目 `data/raw/public_curves/`（已被 `.gitignore` 忽略），按 Zenodo 记录号分建子目录（`zenodo_15462543/`、`zenodo_18496443_44_49/`）。
2. **OA 论文增补目录**：本机已有研究归档目录中的 14 篇表征/基准 PDF（通过 `config/sources.local.yaml` 指向），后续按中期调研核实 DOI 增补的 26+ 篇 PEEK-CF 开放获取论文建议放入本项目 `data/raw/oa_papers/` 统一管理，避免改动外部研究归档结构。
