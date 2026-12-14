# 技术设计文档 03：全自动版式抽取、OCSR 结构交叉比对与 EditPredict 训练数据集基座

- **文档状态**：待实施（由架构设计方编写，交由实施方按本规范落地）
- **前置依赖**：Doc 01（Ubuntu 一键运行）、Doc 02（智能检索、精准筛选与防杂质全文复核门禁）
- **硬件目标**：本地 NVIDIA GPU 环境（开发测试 RTX 5060 / 实验主力 RTX 4080，支持 CUDA 加速与 CPU 回退）
- **核心目标**：打通 Doc 02 导出的 `eligible-manifest.json` 到 **EditPredict（图 2.2 多任务正预测模型）** 之间的全自动数据基座。实现**免手工编写单篇配置文件的自动版式切片与抽取**、**专用 OCSR + 多模态大模型结构交叉比对（零容错防位置异构）**、**原子映射与编辑位点/类别/类药性质自动标定**，以及**双档位（快速迭代 / 严格人审）防泄漏训练集导出**。

---

## 一、端到端数据流与模块全景

```text
[输入: Doc 02 导出的 eligible-manifest.json (已过滤综述/专利/纯计算/无产率)]
        │
        ▼
[1. 自动版式发现与切片 (extraction_v2/layout.py)]
  ├─ Poppler (-layout / -bbox-layout): 自动剔除 NMR 谱图页
  ├─ 章节与段落自动识别: General Procedure / Scope 段落 / Table / Scheme
  ├─ 图像区域自动裁剪 (pdftoppm): 按坐标空隙与图注锚点导出局部结构图 PNG
  └─ 同篇杂质隔离: core_skeletal_editing vs precursor_preparation / downstream
        │
        ▼
[2. 统一 V2 抽取 DAG (extraction_v2/pipeline.py)]
  ├─ 共享通法节点 (每节 1 次) + 共享图像节点 (按 PNG SHA256 去重)
  ├─ 局部实验字段节点 (投料/条件/产率/失败状态)
  └─ 本地编译为原生 ChemIR 3.0.0 (复用 upstream.py 校验)
        │
        ▼
[3. OCSR + 多模态大模型结构交叉比对 (chemistry_ml/cross_verify.py)]
  ├─ 路 A: 本地 GPU 专用 OCSR (MolScribe / DECIMER 等，独立可选 [ml] 环境)
  ├─ 路 B: 多模态大模型看图转 SMILES (ModelRunner)
  └─ RDKit 标准化 + 原文分子式/HRMS 核验:
        ├─ 一致 (cross_verified_exact) ──▶ 自动放行下游计算 (免人工)
        └─ 分歧 (structure_conflict)   ──▶ 隔离至 UI【分歧裁决】队列 (不污染位点)
        │
        ▼
[4. EditPredict 三任务监督信号标定 (chemistry_ml/annotate.py)]
  ├─ 任务 A (Site Feasibility): 本地 GPU 原子映射 (RXNMapper) + chemistry.py 守恒校验
  │                          ──▶ 编辑位点原子索引 (editable_atom_mask) + 正/负样本标签
  ├─ 任务 B (Reaction Type):   反应中心 + 条件文本 ──▶ 6大类/骨架编辑子类标签
  └─ 任务 C (Property Pred):   RDKit 物化/成药性计算 (project_inferred) + 原文实测 (observed)
        │
        ▼
[5. 双档位防泄漏导出门禁 (export_editpredict.py)]
  ├─ --tier cross-verified  (前期快速迭代默认档：交叉比对+映射全过即自动准入)
  ├─ --tier human-reviewed  (严格发布档：仅导出人工确认记录)
  └─ 按 Murcko 骨架 + 论文 DOI 分组防泄漏划分 ──▶ JSONL / Parquet + DrugEdit-KG 视图
```

---

## 二、详细模块设计

### 模块 1：通用版式发现与去手工化切片 `extraction_v2/layout.py`

彻底替代此前每篇手写 `profiles/*.py` 和数千行 `profile.json` 的模式：

1. **输入契约**：读取 Doc 02 生成的 `eligible-manifest.json`（含 `paper.pdf`、`si.pdf`、SHA-256 及 `section_hints`）。
2. **SI 谱图自动截断（0 token）**：
   - 使用 `sources.py::parse_pdf` 解析后，自动定位 `NMR spectra` / `Copies of 1H and 13C NMR` / `Spectroscopic data` 等纯谱图起始页，之后页面标记为 `spectral_appendix_excluded`，不进入反应抽取扫描，大幅减少噪声与算力浪费。
3. **通用段落与容器自动切片**：
   - **通法区（`general_procedures`）**：识别 `General Procedure [A-Z]`、`Typical Procedure` 等标题及正文块，生成共享通法窗口。
   - **实验条目区（`scope_entries`）**：通过通用标题模式（如化合物编号 `[1-9]\d*[a-z]{0,2}` / `(\d+[a-z]{0,2})` + 反应描述起始动词/试剂量特征，停在 `1H NMR` / `HRMS` 之前）自动切分实验段落与字符偏移窗口。
   - **图表与表格区（`figure_table_windows`）**：基于 `-bbox-layout` 坐标与 `Fig.` / `Scheme` / `Table` 锚点，自动计算图文区域边界框并调用 `pdftoppm` 裁剪出清晰 PNG（300 DPI / `scale-to 3000`），记录 `image_sha256` 与 PDF 物理页码。
4. **同篇杂质隔离**：
   - 结合 Doc 02 的 `core_editing_sections` 提示与本地规则，将每个切片单元标记为 `core_skeletal_editing`、`precursor_preparation`、`downstream_derivation` 或 `control_experiment`。只有 `core_skeletal_editing`（及其显式引用的对照实验）允许进入 EditPredict 主训练数据集。

---

### 模块 2：统一 V2 抽取流水线 `extraction_v2/pipeline.py`

1. **架构收敛**：
   - 将既有 `incremental.py`（局部节点 DAG）与 `fresh_native.py`（新文献原生组装）收敛到统一 V2 执行器，**保留原有 CLI（`workflow-*`、`source-*`）100% 向后兼容**，新流程使用统一命令 `v2-run` / `v2-dry-run` / `v2-export`。
2. **节点拆解与精确缓存**：
   - 复用 `incremental_model.py::IncrementalModel` 的持久预算账本与精确内容哈希缓存机制：
     - `protocol_node`：每套通法只调用 1 次；
     - `structure_node`：按裁剪 PNG 哈希去重；
     - `experiment_node`：批量/逐条抽取投料、条件、产率与失败状态（显式保留 `<5%`、`ND`、`trace`、`not_detected`，绝不将未检测到转为 `0%` 或丢弃）。
   - 编译阶段调用 `upstream.py` 原生 `ChemIR.validate()` 验证所有导出记录符合 ChemIR v3.0.0 schema。

---

### 模块 3：专用 OCSR + 多模态大模型结构交叉比对 `chemistry_ml/`

针对 EditPredict 对位置异构“零容错”的要求，建立双路识别 + RDKit 仲裁机制：

#### 3.1 隔离的 ML 运行时设计（适配 RTX 5060 / RTX 4080）
- **环境隔离原则**：RTX 5060（Blackwell 架构）需要较新的 PyTorch + CUDA（如 PyTorch 2.7+ / CUDA 12.8+）与 `transformers` 等重型依赖。为防止污染阶段 01 轻量下载环境，在 `pyproject.toml` 新增独立可选依赖组 `[project.optional-dependencies] ml = [...]`，支持两种部署形态：
  1. **本地进程内 / 子进程 Worker（默认）**：自动探测 `torch.cuda.is_available()`（支持 `device="auto" | "cuda:0" | "cpu"`），在 GPU 上批量运行 OCSR 与原子映射。
  2. **可选本地 HTTP 微服务模式**（配置 `ml_service_url`，仅限 `127.0.0.1`）：当用户将重型 PyTorch 放在独立 Conda 环境时，主进程通过本地端口调用推理，避免环境冲突。

#### 3.2 双路识别与交叉仲裁 (`chemistry_ml/cross_verify.py`)
1. **路 A（专用 OCSR）**：`chemistry_ml/ocsr.py`
   - 封装统一抽象接口 `OCSRBackend`（默认对接本地 GPU 可运行的开源模型如 **MolScribe**，支持扩展 **DECIMER**）。
   - 输入：裁剪的单个分子/反应局部图 PNG；输出：`raw_smiles`、置信度及原子坐标（若模型支持）。
   - 针对常见化学缩写（`Ts`、`Boc`、`Cbz`、`OMs`、`OTf`、`TBS` 等），提供确定性 RDKit 缩写展开映射表（可审计、可配置），展开后转 Canonical SMILES。
2. **路 B（多模态大模型）**：
   - 由 `extraction_v2` 的视觉/多模态节点输出候选 SMILES。
3. **三方交叉仲裁规则**：
   - 使用 RDKit 对路 A 与路 B 分别做 `Chem.MolFromSmiles` 校验，生成无手性规范 SMILES（`isomericSmiles=False`）与含手性规范 SMILES（`isomericSmiles=True`），并比对原文提取的分子式 / HRMS 精确质量（如有）。
   - **仲裁结果分级**：
     - `cross_verified_exact`：路 A 与路 B 均合法且完整规范 SMILES 一致（且不违背已知分子式/元素约束）→ **高置信自动通过，免人工审核**。
     - `cross_verified_connectivity_only`：去手性骨架连通性一致，但立体化学标记不一致 → 标记为连通性已交叉验证、手性待定（`stereo_status="pending"`）。
     - `structure_conflict`：路 A 与路 B 连通性不一致（例如环上甲基位置异构、开环/闭环差异）或任一方无法解析 → **强制隔离**，写入 `structure_conflicts.jsonl` 并渲染双方 SVG 对比图，**严禁进入原子映射与训练导出**。

---

### 模块 4：EditPredict 三任务监督信号标定 `chemistry_ml/annotate.py`

仅对结构状态为 `cross_verified_exact`（或经人工裁决确认）的反应执行下游标定，直接对齐申请书 **图 2.2**：

1. **任务 A：编辑位点可行性与正负样本（`Site Feasibility`）**
   - **原子映射**：调用可插拔原子映射器 `AtomMapperBackend`（默认集成 **RXNMapper**，本地 GPU 推理）对 `substrate >> product` 生成带原子映射号的反应 SMILES。
   - **强制守恒与几何校验**：调用现有 `chemistry.py::check_structures()` 与 `chemistry.py::mapped_graph_difference()`：
     - 校验元素守恒、无重复映射号；
     - 确定性提取反应中心：`removed_atom_maps`、`introduced_atom_maps`、`broken_bonds`、`formed_bonds`、`changed_bonds`；
     - 将底物分子按 RDKit 标准原子序号（`0..N-1`）生成 **`editable_atom_mask`（二值向量，长度等于底物重原子数）** 及 **`reaction_center_bonds`**。
   - **正/负样本标签生成**：
     - `is_positive = True`：实验已实施且目标产物明确检出（`target_status == "detected"` 或数值产率 `> 0`）；
     - `is_positive = False`（高质量负样本）：文献明确报道失败底物、未检出（`target_status == "not_detected"`）或明确记为 `0%` / `NR`（**注意**：对于 `<5%` 但未确认是否未检出的边界条目，保持 `is_positive = null` 并在训练导出时默认排除，避免噪声污染二分类边界）。

2. **任务 B：精准编辑类别标定（`Reaction Type Prediction`）**
   - 基于 `net_edits`（如环大小变化、杂原子插入/置换、断键成键模式）与原文条件/试剂关键词，生成两级分类标签：
     - `primary_class`（对齐申请书 6 大类）：`skeletal_editing`、`halogenation`、`oxidation`、`amination_nitration`、`ch_activation`、`macrocyclization`；
     - `sub_class`（细分编辑类型）：如 `single_atom_swap_C_to_N`、`single_atom_swap_O_to_N`、`nitrogen_insertion`、`oxygen_insertion`、`ring_expansion`、`ring_contraction`、`ch_halogenation` 等。

3. **任务 C：类药性质标定（`Property Prediction`）**
   - 原文或关联库若有实测活性/ADME，保留在 `observed_properties`（`claim.kind = "observed"`）；
   - 使用 RDKit 对底物和产物分别确定性计算基础类药理化参数（`MolLogP`、`MolWt`、`TPSA`、`HBD`、`HBA`、`NumRotatableBonds`、`RingCount`、`QED`），计算差值 `delta_properties`（编辑前后变化量），全部显式标记 `source: "rdkit_computed_project_inferred"`。

---

### 模块 5：双档位防泄漏导出门禁与极简分歧裁决 UI

#### 5.1 双档位导出门禁 `export_editpredict.py`
命令：`./run.sh <config> v2-export-dataset --tier <cross-verified|human-reviewed>`

| 导出档位 | 准入条件 | 适用阶段 | 权威标记 (`authority_tier`) |
|---|---|---|---|
| `cross-verified`（**前期快速迭代默认**） | Doc 02 复核通过 + 核心编辑单元 + `cross_verified_exact` + 原子映射守恒校验通过 + 有明确正/负样本标签 | 搭建 EditPredict 基座与快速训练迭代 | `cross_verified_no_human_review` |
| `human-reviewed`（**严格发布档**） | 满足上述全部条件 + `curation_status == "reviewed"` 且 `human_verified == true` | 正式论文发表 / DrugEdit-KG 定版发布 | `human_reviewed` |

- **防泄漏数据集划分（Data Splitting）**：
  - 支持按 **底物 Murcko 骨架（`rdkit.Chem.Scaffolds.MurckoScaffold`）+ 论文 DOI** 进行分组划分（`train` / `val` / `test`，默认 `8:1:1`），确保同一篇论文或同一核心药物骨架不会跨集合泄漏。
- **导出格式**：
  - `editpredict_dataset.jsonl`（与 `editpredict_dataset.parquet` 可选），每条样本包含：`sample_id`、`paper_doi`、`reaction_id`、`authority_tier`、`split`、`substrate_smiles`、`product_smiles`、`mapped_reaction_smiles`、`editable_atom_mask`、`net_edits`、`primary_class`、`sub_class`、`is_positive`、`yield_percent`、`substrate_properties`、`product_properties`、`delta_properties`、`provenance`（精确页码/窗口哈希）。
  - 同步生成可选 `drug_edit_kg_export/`（`nodes.csv`、`edges.csv`），预留给课题组 Neo4j 知识图谱导入。

#### 5.2 极简分歧裁决 UI（仅处理少数冲突，不增加人工负担）
- 在 `downloads/web.py` 和 `ui.html` 新增轻量 **“结构分歧裁决”** 面板（仅展示 `structure_conflict` 样本）：
  - 并排显示：**原文裁剪 PNG** vs **OCSR 识别结构（RDKit SVG）** vs **大模型识别结构（RDKit SVG）**；
  - 提供一键选择（采信 A / 采信 B / 手填修正 SMILES / 标为不可用剔除），裁决后自动触发该条目的原子映射与可导出状态更新，保留审计记录。

---

## 三、不变性与科学边界约束

1. **权威不混淆**：`--tier cross-verified` 导出的记录在数据库与训练集中**绝对不得**伪装为 `curation_status = "reviewed"` 或 `human_verified = true`，必须明确标为 `cross_verified_no_human_review`。
2. **原子映射零静默回退**：若原子映射器未覆盖全部重原子、元素不守恒或存在多个映射冲突，`mapping.status` 保持 `unavailable`、`net_edits` 保持 `[]`，该样本自动被导出门禁拦截，绝不产出错误位点掩码。
3. **模型与算力隔离**：OCSR 与 RXNMapper 的权重加载与 GPU 推理只在 `[ml]` 可选依赖或本地推理服务启用时运行；未安装 GPU 环境时，核心下载/筛选与离线单元测试必须仍能正常通过。

---

## 四、文件变更清单（供 GPT 实施索引）

| 操作 | 文件路径 | 职责摘要 |
|---|---|---|
| 修改 | `pyproject.toml` | 新增 `[project.optional-dependencies] ml`（OCSR/原子映射可选依赖）与 `pyarrow`（可选 Parquet 导出） |
| 新增 | `src/precision_molecular_editing/extraction_v2/__init__.py`、`layout.py` | 吃进 `eligible-manifest.json`，自动排除 NMR 谱图页、切分通法/条目/图表裁剪 PNG |
| 新增 | `src/precision_molecular_editing/extraction_v2/pipeline.py` | 统一 V2 抽取 DAG 与原生 ChemIR 3.0.0 编译（兼容旧流程） |
| 新增 | `src/precision_molecular_editing/chemistry_ml/__init__.py`、`ocsr.py`、`cross_verify.py` | 可插拔本地 GPU OCSR（MolScribe/DECIMER）+ 大模型双路交叉比对与仲裁 |
| 新增 | `src/precision_molecular_editing/chemistry_ml/annotate.py` | 可插拔原子映射（RXNMapper）+ `chemistry.py` 守恒校验 + 编辑位点掩码/类别/RDKit性质标定 |
| 新增 | `src/precision_molecular_editing/export_editpredict.py` | 双档位导出门禁（`cross-verified` / `human-reviewed`）、Murcko/DOI 防泄漏划分与 JSONL/Parquet 导出 |
| 修改 | `src/precision_molecular_editing/cli.py` | 新增 `v2-run`、`v2-dry-run`、`v2-export-dataset` 子命令 |
| 修改 | `src/precision_molecular_editing/downloads/web.py`、`ui.html` | 新增仅针对 `structure_conflict` 的极简结构分歧裁决接口与视图 |
| 新增 | `tests/test_extraction_v2_and_export.py` | 离线 Mock 测试：版式切片去谱图页、OCSR/大模型一致放行与异构拦截、原子映射位点掩码、双档位门禁与 Murcko 防泄漏划分 |

---

## 五、验收标准（Acceptance Criteria）

GPT 实施完成后，必须满足以下全部验收项：

1. **离线单元测试（通过 Mock OCSR / Mock AtomMapper / Mock LLM，可在无 GPU CI 环境跑通）**：
   - 自动切片能正确跳过 `NMR spectra` 附录页，切出通法与实验段落并裁剪局部区域。
   - **交叉比对拦截验证**：给定“大模型把环甲基画错位置 vs OCSR 正确结构”的样本，准确判定为 `structure_conflict` 并阻断原子映射与训练导出；给定双方一致的样本，自动标为 `cross_verified_exact` 并放行。
   - **原子映射与位点掩码验证**：验证生成的 `editable_atom_mask` 长度与底物重原子数一致、索引准确指向反应断键/成键原子；映射元素不守恒时自动拦截。
   - **双档位导出与防泄漏验证**：`--tier cross-verified` 导出包含交叉一致样本且标记 `cross_verified_no_human_review`；`--tier human-reviewed` 严格过滤未人审样本；相同 Murcko 骨架或相同 DOI 不会同时出现在 `train` 和 `test` 集中。
2. **既有回归与边界**：
   - 全量 `pytest -q -rs` 通过（未安装 `[ml]` 的环境优雅跳过真实 GPU 权重推理测试）；
   - `python scripts/check_publish.py` 通过（模型权重文件与运行数据均不进 Git）。
