# 技术设计文档 02：智能文献检索、精准筛选与防杂质全文复核系统

- **文档状态**：待实施（由架构设计方编写，交由实施方按本规范落地）
- **前置依赖**：Doc 01（Ubuntu 一键运行方案已由 GPT 实施验收）
- **核心目标**：解决“手动挑选论文效率低”与“综述、专利、纯计算、无具体产率、非目标反应等杂质污染模型训练集”两大痛点。在**下载前**实现多源检索与精准自动初筛，在**下载后、抽取前**建立全文与 SI 防杂质复核门禁，做到**高置信论文全自动放行、边界样本进人工确认清单、杂质一票否决拦截**。

---

## 一、总体业务流程与双漏斗架构

在现有 `downloads/`（阶段 01）与后续反应抽取（阶段 02）之间，插入**两级精准筛选与复核漏斗**：

```text
[用户输入研究意图: 如 "分子骨架编辑, C-N / C-O 键编辑, 排除综述/专利/无产率"]
        │
        ▼
[漏斗 1：下载前精准检索与初筛 (Pre-Download Triage)]
  ├─ 1A 多源学术检索: OpenAlex + Crossref + EuropePMC (优先API/带摘要) + Google Scholar (补充)
  ├─ 1B 确定性硬过滤 (0 token):
  │     ├─ 与本地 acquisition.sqlite3 & 参考库 reactions.sqlite3 按 DOI 查重
  │     ├─ 专利一票否决 (DOI/URL/元数据type/专利号特征)
  │     └─ 综述/社论/书籍章节硬排除
  └─ 1C 语义初筛 (Title + Abstract, ModelRunner):
        ├─ auto_approve (高置信一手骨架编辑实验) ──▶ 自动勾选下载
        ├─ borderline   (摘要信息不足/疑似边缘)    ──▶ 进入 UI【边界样本确认清单】
        └─ reject       (综述/纯计算/非目标转化)   ──▶ 拦截归档，不下载
        │
        ▼ (下载正文 PDF + SI PDF，并完成现有 identity_check)
[漏斗 2：下载后全文防杂质复核门禁 (Post-Download Eligibility Gate)]
  ├─ 2A 文档与实验信号硬体检 (0 token, 基于 Poppler parse_pdf):
  │     ├─ 完整性: 正文 PDF + 至少 1 份可解析文本的 SI PDF
  │     ├─ 产率硬门槛: 排除 NMR 谱图页后，必须检出具体数值产率信号 (% + 反应上下文)
  │     └─ 合成实验信号: 检出 mmol / mg / General procedure / Table 等实验证据
  └─ 2B 低成本全文抽样复核 (仅正文前2页 + SI前3页, ModelRunner):
        ├─ 核实主反应确属目标骨架编辑 (如 C-N / C-O)，而非外围修饰/标题党
        └─ 预标定同篇内部层级边界 (核心编辑章节 vs 前体制备/下游衍生)
        │
        ▼
  ┌── 通过 (high + 硬体检全过) ──▶ eligible_for_extraction (自动放行进入阶段02队列)
  ├── 边界 (borderline)          ──▶ UI【边界样本确认清单】(附原文摘要/产率片段/PDF页链接)
  └── 拒绝 (reject)              ──▶ rejected_post_download (保留文件与原因，禁止进入训练集)
```

---

## 二、核心数据结构：`TriageProfile` 与状态机

### 1. 检索与筛选配置契约（`TriageProfile`）
在 `downloads/config.py` 中允许任务携带可选 `triage` 配置块（未启用时保持现有 `papers`/`topic` 行为 100% 向后兼容）：

```json
{
  "enabled": true,
  "target_domain": "molecular_skeletal_editing",
  "target_bond_edits": ["C-N", "C-O"],
  "intent_description": "围绕C-N或C-O键断裂/重排/单原子置换的分子骨架编辑一手合成实验论文",
  "exclude_types": ["review", "perspective", "patent", "computational_only", "editorial", "book_chapter"],
  "require_concrete_yield": true,
  "require_si_pdf": true,
  "auto_approve_high_confidence": true,
  "dedup_against_reference_db": true,
  "reference_db_path": "data/reference/reactions.sqlite3"
}
```

### 2. 论文生命周期状态扩展（`papers.triage_status`）
在 `downloads/store.py` 的 `papers` 数据模型中增加或结构化维护 `triage` 字段（存于 `papers.data["triage"]` 并建索引字段或轻量表 `triage_decisions`）：
- **下载前状态**：`pre_auto_approved` | `pre_borderline` | `pre_rejected` | `already_collected`
- **下载后复核状态**：`eligible_for_extraction` | `post_borderline` | `post_rejected`
- **人工裁决状态**：`human_approved` | `human_rejected`

**关键不变量**：`human_approved` 仅代表用户确认“该论文符合选题范围、允许进入抽取流程”，**绝不等于** ChemIR `curation_status = "reviewed"` 或化学结构已确认。

---

## 三、详细模块设计

### 模块 1：多源学术元数据检索器 `downloads/discovery.py`

1. **为什么不能只靠 Google Scholar**：
   - Scholar 易触发验证码（此前实测已出现），且结果卡片只有极短摘要碎片，缺乏稳定的 `type`（综述/专利/期刊论文）元数据。
2. **新增开放学术 API 检索源**（全部通过 `downloads/net.py` 的 `Network` 实例发起，遵守 `public_url()` SSRF 防护与限速）：
   - **OpenAlex**（`https://api.openalex.org/works?search=...`）：获取 `doi`、`title`、`abstract_inverted_index`（还原完整摘要）、`type`（如 `article` vs `review`）、`publication_year`、`primary_location`、`open_access`。
   - **Crossref**（`https://api.crossref.org/works?query.bibliographic=...`）：获取 `DOI`、`type`（`journal-article`、`posted-content` 等）、`abstract`、`title`、`author`、`link`。
   - **EuropePMC**（`https://www.ebi.ac.uk/europepmc/webservices/rest/search?query=...&format=json`）：补充生物/药物化学及 OA 全文 PMCID 信息。
   - **Google Scholar**（现有 `browser.py`）：作为补充来源保留，当开放 API 已取回足够候选或 Scholar 触发验证码时优雅降级，不阻断整体流程。
3. **跨源归一化与去重**：
   - 优先以规范化 `doi`（小写）去重，无 DOI 时以归一化标题去重，合并各源返回的 `abstract` 和 `type` 元数据，保留原始来源列表 `discovery_sources`。

---

### 模块 2：下载前初筛引擎 `downloads/triage.py`

#### 2.1 第一步：确定性硬过滤（0 token 消耗）
对每篇候选文献依次执行以下硬规则（命中即拦截，记录结构化 `rejection_code`）：
1. **已入库精确查重（`already_collected`）**：
   - 检查 `acquisition.sqlite3` 中是否已有相同 DOI 且已完成或已明确拒绝的记录；
   - 若配置了只读参考库 `reference_db_path`（如 `data/reference/reactions.sqlite3`）且文件存在，以只读模式查询 `reactions` 表中是否已存在该 DOI（通过 `record_json` 或 `paper_key` 元数据索引），命中则直接跳过。
2. **专利一票否决（`reject_patent`）**：
   - URL 命中专利域名（`patents.google.com`、`worldwide.espacenet.com`、`patentscope.wipo.int`、`uspto.gov`）；
   - 元数据 `type` 为 `patent`；
   - 标题/编号匹配典型专利号格式（如 `\b(?:WO|US|EP|CN|JP)\s*\d{4,}[A-Z]\d?\b`）。
3. **综述/非一手实验文献拦截（`reject_review_or_non_article`）**：
   - 元数据 `type` 属于 `review`、`book-chapter`、`editorial`、`erratum`、`letter`、`correction`；
   - 标题包含强综述特征词（如 `\b(?:review|minireview|perspective|highlights?|account|recent advances|progress in|overview)\b`，大小写不敏感）。

#### 2.2 第二步：基于标题与摘要的语义初筛（`ModelRunner`）
对通过硬过滤且有标题/摘要的候选，调用 `ModelRunner`（复用现有持久账本、`max_retries=0`、保守 token 预留）：
- **输入**：`TriageProfile`（目标域、目标键编辑类型 `C-N`/`C-O`、排除项）+ 论文的 `{work_key, doi, title, abstract, venue}`（无摘要时明确传入 `abstract: null`，严禁模型脑补摘要）。
- **强制输出 JSON Schema**：
  ```json
  {
    "is_primary_experimental": true,
    "is_review_or_patent": false,
    "is_computational_only": false,
    "skeletal_editing_match": "exact | possible | none",
    "bond_edit_types": ["C-N"],
    "decision": "auto_approve | borderline | reject",
    "confidence": 0.92,
    "evidence_quotes": ["...必须为标题或摘要原文精确子串..."],
    "reason": "简明事实依据"
  }
  ```
- **防幻觉程序校验（`guard_triage_result`）**：
  - 校验 `evidence_quotes` 中的每一条引用都必须是输入 `title + " " + abstract` 经空白归一化后的**真实子串**；若引用捏造，直接降级为 `borderline` 并标记 `unverified_quote_fallback`。
  - 若 `abstract` 缺失且仅凭标题无法确认是否属于实验研究，**禁止给出 `auto_approve`**，强制降为 `borderline`。
- **路由结果**：
  - `auto_approve`（且 `auto_approve_high_confidence=true`）→ 自动置 `selected=1` 进入下载队列；
  - `borderline` → 置 `selected=0`，状态 `pre_borderline`，进入 UI【边界样本确认清单】；
  - `reject` → 置 `selected=0`，状态 `pre_rejected`。

---

### 模块 3：下载后全文防杂质复核门禁 `eligibility/gate.py`

论文正文 PDF 与 SI 文件下载并通过 `identity_check()` 后，在进入任何全篇反应抽取前，必须通过本门禁：

#### 3.1 第一步：确定性全文与产率硬体检（0 token，基于 Poppler `parse_pdf`）
调用现有 `sources.py::parse_pdf` 解析正文与 SI，在**剔除 SI 末尾 NMR/HRMS 纯谱图页**（参考 `catalog.py` 对 `NMR spectra` 起始页的识别）后，执行 3 项硬检查：
1. **文档完整性检查**：
   - 必须有可读文本的正文 PDF（有效字符页占比达标，非加密/纯扫描乱码）；
   - 若 `require_si_pdf=true`，必须至少有 1 份通过身份核对且可解析的 SI PDF（仅有正文无 SI 时，若正文自身无详细投料表格，标为 `post_borderline` 或 `post_rejected: missing_si`）。
2. **具体数值产率硬检查（落实“排除无具体产率论文”）**：
   - 使用正则扫描正文前部（不含参考文献）与 SI 非谱图页，统计**有效反应产率信号**：
     - 匹配 `(\d{1,3}(?:\.\d+)?)\s*%` 且上下文窗口（前后 120 字符）包含产率/分离/核磁语境词（`yield`, `afforded`, `obtained`, `isolated`, `NMR`, `GC`, `HPLC`, `conversion`, `Table`, `Scheme`, `Fig`）；
     - **显式排除非产率百分比**：排除 `mol%`、`wt%`、`v/v%`、`ee%`、`dr`、`purity`、`selectivity`、`confidence`、`%RSD` 等干扰项。
   - **判定规则**：
     - 若正文与 SI 检出的有效产率信号总数为 `0` → **一票拦截为 `post_rejected`（原因：`no_concrete_yield_reported`）**；
     - 若文本处于扫描图表格中（存在大量 `Table`/`Scheme`/`Fig` 但纯文本 `%` 信号极少 `< 3` 处）→ 标为 `yield_signal_uncertain_needs_check`，交由下一步抽样复核或进入 `post_borderline`，避免误杀纯图片表格的高质量论文。
3. **一手合成实验证据信号检查**：
   - 检查 SI 或正文是否出现实验投料与操作信号（`\b(?:mmol|µmol|umol|mg|mL)\b`、`General procedure`、`Typical procedure`、`charged`、`stirred`、`irradiated`）。全篇零实验信号（高度疑似纯综述/纯 DFT 计算）→ 拦截为 `post_rejected`（`non_experimental_content`）。

#### 3.2 第二步：低成本全文首页 + SI 目录抽样语义复核（`ModelRunner`）
对通过硬体检的文献，仅提取：
- 正文第 1–2 页文本（标题、摘要、引言核心段与 Scheme 1 说明）；
- SI 前 3 页文本（目录、通法标题列表、主要底物章节标题）。

构造有界请求调用一次 `ModelRunner`（严格复用缓存键 `sha256(paper_p1_2 + si_p1_3 + profile)`），输出严格 JSON：
1. **主题真实性复核**：确认正文主反应确实属于 `TriageProfile` 目标（如 `C-N` / `C-O` 分子骨架编辑），区分“真正的骨架重排/单原子置换/插环缩环”与“普通外围官能团修饰”；
2. **具体产率与可抽取性确认**：结合抽取文本确认存在明确产率与实验条件；
3. **同篇内部杂质章节预标定（为 Doc 03 自动切片铺路）**：
   - `core_editing_sections`：核心骨架编辑反应所在的章节/标题线索；
   - `non_core_sections`：前体制备（`precursor_preparation`）、下游衍生（`downstream_derivation`）、纯机理/谱图页线索。
4. **最终门禁路由**：
   - 若硬体检全过 **且** 模型判定 `decision == "approve"`（`confidence >= 0.85`）→ 状态置为 **`eligible_for_extraction`**（高置信自动放行）；
   - 若出现“硬体检通过但模型怀疑非骨架编辑”，或“模型认为高度相关但正文/SI 仅图片表格缺文本产率信号”→ 状态置为 **`post_borderline`**，进入 UI【边界样本确认清单】；
   - 若模型判定明确跑偏/纯综述/纯计算/无产率 → 状态置为 **`post_rejected`**。

---

## 四、持久化、API 与 Web UI 改造

### 1. API 契约（挂在 `downloads/web.py`，受既有本地安全中间件保护）
- `POST /api/jobs`：扩展支持可选 `"triage": { ...TriageProfile... }`。
- `GET /api/triage/borderline?job_id=<optional>`：返回所有处于 `pre_borderline` 或 `post_borderline` 的样本列表，包含：
  - `paper_id`, `doi`, `title`, `triage_stage`, `reason`, `evidence_quotes`, `yield_signal_hits`（命中的具体产率片段与页码）, `missing_checks`, 以及可点击的 PDF 文件链接（`/api/files/{aid}`）。
- `POST /api/triage/{pid}/resolve`：接收 `{"action": "approve" | "reject", "note": "..."}`：
  - 若当前为 `pre_borderline` 且 `approve` → 置为 `human_approved`、`selected=1`、`status="queued"`，并可立即触发任务继续下载；
  - 若当前为 `post_borderline` 且 `approve` → 置为 `eligible_for_extraction`（带 `human_triage_override: true` 审计事件）；
  - 若 `reject` → 置为 `human_rejected` 并记录事件。
- `GET /api/jobs/{jid}/eligible-manifest`：导出仅包含通过复核门禁（`eligible_for_extraction`）的论文的标准化清单（格式兼容 `pme.acquisition.v1` 并附带 `triage_report` 与 `section_hints`），作为后续 Doc 03 全自动抽取流水线的唯一合法输入。

### 2. Web UI 改造（`downloads/ui.html`）
- **“新建任务”页面**：在“主题检索”模式增加可折叠的**“精准筛选与防杂质规则”**面板（默认预填分子骨架编辑 / 成键类型标签如 `C-N`, `C-O` / 勾选“自动放行高置信”、“排除综述与专利”、“必须有具体产率”）。
- **新增“边界待确认”视图（或标签页）**：
  - 集中展示需要用户拍板的 `borderline` 论文卡片：左边显示系统犹豫原因与摘录的原文/产率命中片段，右边提供一键 **「放行（下载/进入抽取）」** 与 **「剔除（标记杂质）」** 按钮。
  - **已自动放行**与**已自动拦截**的论文在任务详情页分栏展示统计计数与拦截理由，方便随时抽查模型筛选质量。

---

## 五、不变性与成本/安全约束

1. **成本安全**：
   - 下载前初筛和下载后抽样复核**共用** `ModelRunner` 持久预算体系（`max_calls`、`max_total_tokens`、`max_retries=0`、精确内容哈希缓存）。
   - 确定性硬过滤（DOI 查重、专利/综述规则、Poppler 产率/实验信号扫描）必须在调用模型**之前**执行，最大限度节省 token。
2. **禁止捏造**：
   - 缺失摘要或扫描 PDF 无法提取文本时，绝不编造内容或默认放行，一律走 `borderline` 交由人工确认或排除。
3. **发布与数据边界**：
   - 不将本地 `reactions.sqlite3` 路径硬编码进源码；`reference_db_path` 通过配置传入，未提供或不存在时优雅跳过库查重并在报告中标注 `reference_db_dedup: "skipped_not_configured"`。

---

## 六、文件变更清单（供 GPT 实施索引）

| 操作 | 文件路径 | 职责摘要 |
|---|---|---|
| 新增 | `src/precision_molecular_editing/downloads/discovery.py` | OpenAlex / Crossref / EuropePMC 多源学术元数据检索与跨源去重 |
| 新增 | `src/precision_molecular_editing/downloads/triage.py` | 下载前硬过滤（查重/专利/综述）与摘要语义初筛（含子串防幻觉校验） |
| 新增 | `src/precision_molecular_editing/eligibility/__init__.py`、`gate.py` | 下载后 Poppler 产率/实验硬体检 + 首页/SI目录抽样复核门禁 |
| 修改 | `src/precision_molecular_editing/downloads/config.py` | 支持可选 `triage` 配置校验与默认值 |
| 修改 | `src/precision_molecular_editing/downloads/service.py` | 串联 `discovery -> triage -> download -> eligibility gate` 与 `eligible-manifest` 导出 |
| 修改 | `src/precision_molecular_editing/downloads/web.py` | 新增 `/api/triage/borderline`、`/api/triage/{pid}/resolve`、`/api/jobs/{jid}/eligible-manifest` |
| 修改 | `src/precision_molecular_editing/downloads/ui.html` | 增加精准筛选配置面板与【边界样本确认】交互视图 |
| 新增 | `tests/test_smart_triage.py` | 覆盖专利/综述/无产率一票否决、参考库查重、伪造引用拦截、高置信自动放行与边界样本人工裁决 |

---

## 七、验收标准（Acceptance Criteria）

GPT 实施完成后，必须满足以下全部验收项：

1. **单元测试（纯离线 Mock，不依赖真实外网与付费 API）**：
   - 专利（DOI/URL/专利号）、综述（Crossref/OpenAlex `type=review` 或标题综述词）、纯计算（无实验信号）、无具体产率（全文及 SI 均无有效产率 `%`）四类杂质均被**100% 自动拦截**并给出准确 `rejection_code`。
   - 与本地 `acquisition.sqlite3` 及测试构造的 `reactions.sqlite3` 中已有 DOI 命中时，准确标记 `already_collected` 不重复下载。
   - 模型返回的 `evidence_quotes` 若不是输入文本真实子串，自动被 `guard_triage_result` 降级为 `borderline`。
   - 高置信样本自动进入 `eligible_for_extraction` 并出现在 `eligible-manifest`；`borderline` 样本通过 `/api/triage/{pid}/resolve` 人工 `approve` 后进入队列，`reject` 后被隔离。
   - 未开启 `triage` 的传统模式与既有 `tests/test_downloads.py` 全部保持通过。
2. **边界与回归**：
   - 全量 `pytest -q -rs` 通过；`python scripts/check_publish.py` 通过。
