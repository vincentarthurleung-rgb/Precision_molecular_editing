# 技术设计文档 04：全流程一体化可视化工作台（检索 · 提取 · 审核 · 导出）

- **文档状态**：待实施（由架构设计方编写，交由实施方按本规范落地）
- **前置依赖**：Doc 01（一键运行）、Doc 02（智能检索与防杂质门禁）、Doc 03（V2 自动切片、OCSR 交叉比对与 EditPredict 导出）
- **核心目标**：消除“下载/筛选在网页端、提取/审阅/导出还要切回命令行手动改 `configs/v2.json`”的割裂体验。在现有 `127.0.0.1:8765` FastAPI 单页工作台（`downloads/web.py` + `downloads/ui.html`）之上，**零前端构建工具（保持纯原生 HTML/CSS/JS）**打通**「① 检索与筛选 → ② 提取流水线 → ③ 审核与裁决 → ④ 数据集导出」**全流程闭环。

---

## 一、信息架构与页面布局重整

保留现有清雅科研工作台视觉风格，将左侧边栏重构为**四段式主流程 + 两个支撑视图**，顶部状态栏动态显示各环节待处理红点计数（通过 `GET /api/overview` 刷新）：

```text
左侧边栏导航
 ├─ ① 检索与筛选  [默认入口，整合原"新建任务" + "任务列表" + "边界待确认"]
 │    ├─ Tab 1: 新建检索/下载任务（DOI清单 / 主题精准筛选规则）
 │    ├─ Tab 2: 下载与门禁进度（实时状态、人工过验证码入口、eligible-manifest 就绪标记）
 │    └─ Tab 3: 边界文献确认（borderline 文献卡片 + 一键放行/剔除）
 │
 ├─ ② 提取流水线  [新增核心视图，取代手动改 v2.json + 敲 CLI]
 │    ├─ 选择已通过门禁的下载任务 (自动绑定 eligible-manifest.json)
 │    ├─ 一键 [预览版式与预算 (v2-dry-run)] → 展示切片统计(通法/条目/图表/排除谱图页)
 │    ├─ 一键 [启动提取与交叉比对 (v2-run)] → 实时进度、Model/Token 消耗、OCSR/映射状态
 │    └─ 失败/未决诊断摘要 (unresolved_fields 提示)
 │
 ├─ ③ 审核与裁决  [整合原"结构分歧裁决" + 新增"反应级审阅台"]
 │    ├─ Tab 1: 结构分歧裁决 (仅少数 OCSR vs 大模型打架样本: 原图 vs 双SVG 并排裁决)
 │    └─ Tab 2: 反应级审阅台 (浏览全部抽出反应: 高亮编辑位点SVG、类别、正负样本、一键升格/剔除)
 │
 ├─ ④ 数据集导出  [新增核心视图，取代 v2-export-dataset CLI]
 │    ├─ 选择档位: [cross-verified 快速迭代] / [human-reviewed 严格发布]
 │    ├─ 附加选项: [导出 DrugEdit-KG CSV] / [导出 Parquet]
 │    ├─ 一键导出 + 统计可视化 (正负样本比、6大类分布、8:1:1 防泄漏划分计数、被拦截原因)
 │    └─ 一键下载: editpredict_dataset.jsonl / .parquet / drug_edit_kg.zip / summary.json
 │
 ├─ ▤ 文献库      [保留: 已有正文/SI PDF 管理、本地手动导入]
 └─ ⚙ 工作空间设置 [扩展: 下载/代理设置 + V2 视觉模型/OCSR权重/GPU Device/预算配置]
```

---

## 二、后端架构与 API 契约

### 1. 新增服务层：`src/precision_molecular_editing/extraction_v2/workbench.py`
为避免把过多逻辑塞进 `downloads/web.py`，新增 `V2WorkbenchService` 封装与 `ui` 的交互逻辑（复用现有 `extraction_v2/pipeline.py`、`export_editpredict.py` 与 `chemistry_ml/`）：

- **配置管理（`configs/v2.json` 安全托管）**：
  - 若 `configs/v2.json` 不存在，自动从 `configs/v2.template.json` 初始化；
  - 读取/更新时严格白名单校验可编辑字段：`model.enabled`、`model.model`、`model.max_calls`、`model.max_total_tokens`、`model.vision_endpoint`、`model.vision_model`、`device`、`molscribe_checkpoint`、`ml_service_url`、`ml_port`、`drug_edit_kg`、`parquet`。
  - **密钥安全**：前端永远不读取或提交 `DEEPSEEK_API_KEY` / `V2_VISION_API_KEY`，仅返回布尔状态 `deepseek_key_configured` 与 `vision_key_configured`。
- **异步任务调度**：
  - 在 `web.py` 共用线程池（或独立 V2 线程池 `max_workers=1`，避免同时跑多个重型 GPU 任务导致显存溢出 OOM）执行 `v2-run`；
  - 对同一个下载任务 `jid` 加 `exclusive_lock`（复用 `fcntl` 锁文件 `extraction_v2/v2.lock`），防止重复派发。
- **编辑位点高亮 SVG 生成（RDKit `rdMolDraw2D`）**：
  - 基于底物 `substrate_smiles` 与 `editable_atom_mask`（长度为重原子数、值为 `0/1` 的掩码），使用 `rdkit.Chem.Draw.rdMolDraw2D.MolDraw2DSVG` 绘制底物结构图，并将 `editable_atom_mask[i] == 1` 的原子及相连断键用醒目颜色（如珊瑚红 `#d9483b`）高亮显示，让用户在“反应级审阅台”一眼看清模型学到的编辑位点是否准确。
- **反应级人工审阅写入（`review_record`）**：
  - 为彻底免除用户按 `EXTRACTION_V2.md` 手工编辑 `reviewed_records.jsonl` 的麻烦，当用户在界面点击 **「确认通过（升格为严格档）」** 时：
    - 后端读取当前编译产物中该 `reaction_id` 的完整 ChemIR 记录与 `annotation_sha256`；
    - 原子写入 `extraction_v2/reviewed_records.jsonl`（若已存在则按 `reaction_id` 幂等更新），自动设置 `curation_status = "reviewed"`、`extensions.editpredict.human_verified = True`、`extensions.editpredict.reviewed_annotation_sha256 = <当前sha256>`，同时保留全部原始实验字段与证据不变；
    - 若用户点击 **「标为剔除」**，记录至 `extraction_v2/human_excluded.jsonl`，导出门禁在两个档位下均自动排除该条目。

### 2. 新增 FastAPI 路由清单（挂在 `downloads/web.py`，受既有本地安全中间件保护）

| 方法与路径 | 功能说明 | 关键输入 / 输出 |
|---|---|---|
| `GET /api/overview` | 侧边栏全局红点与状态汇总 | 返回 `{running_downloads, borderline_triage, running_v2, structure_conflicts, ready_for_v2_jobs}` |
| `GET /api/v2/settings` | 读取 V2 非密钥配置与就绪状态 | 返回白名单配置 + `deepseek_key_configured` / `vision_key_configured` / `poppler_ok` / `ml_ready` |
| `PUT /api/v2/settings` | 保存 V2 全局配置到 `configs/v2.json` | 校验白名单字段与路径合法性（`molscribe_checkpoint` 须在项目目录内，禁止路径穿越） |
| `GET /api/v2/eligible-jobs` | 列出所有已通过 Doc 02 门禁的下载任务 | 返回各任务 `jid`、论文数、`eligible_manifest` 路径、当前 V2 状态（`not_started` / `dry_run_ready` / `running` / `completed` / `failed`）、已导出档位状态 |
| `POST /api/v2/jobs/{jid}/dry-run` | 对指定下载任务的 `eligible-manifest.json` 执行 `v2-dry-run` | 同步返回版式切片统计（通法/条目/图表/排除谱图页数）与预算信息 |
| `POST /api/v2/jobs/{jid}/run` | 异步启动 `v2-run`（或 `mode="export_only"` 重编译） | 返回 `{started: true, jid}`；若已在运行则返回当前状态 |
| `GET /api/v2/jobs/{jid}` | 查询 V2 任务详细进度、统计与日志 | 返回 `{status, error, layout_summary, model_usage, counts: {total, cross_verified, conflicts, mapped, positive, negative}, exports}` |
| `GET /api/v2/jobs/{jid}/records` | 分页/筛选浏览抽出的反应与标注 | 支持 `?filter=all|mapped|conflicts|reviewed|excluded&positive=all|true|false&q=...` |
| `GET /api/v2/jobs/{jid}/records/{rid}/svg` | 生成底物（带编辑位点高亮）与产物的 SVG 对比图 | 返回 `{"substrate_svg": "...", "product_svg": "..."}` |
| `POST /api/v2/jobs/{jid}/records/{rid}/review` | 反应级审阅裁决 | 接收 `{"decision": "approve"|"reject"|"reset", "note": "..."}`，更新 `reviewed_records.jsonl` / `human_excluded.jsonl` |
| `POST /api/v2/jobs/{jid}/export` | 触发训练集导出 `v2-export-dataset` | 接收 `{"tier": "cross-verified"|"human-reviewed", "drug_edit_kg": bool, "parquet": bool}`，返回 `summary.json` 与 `excluded` 统计 |
| `GET /api/v2/jobs/{jid}/download/{tier}/{artifact}` | 下载导出产物 | `artifact` 白名单：`dataset_jsonl` / `dataset_parquet` / `summary_json` / `excluded_jsonl` / `kg_zip`（动态内存打包 `nodes.csv` + `edges.csv`） |

---

## 三、前端交互细节设计（`downloads/ui.html`）

1. **防误操作与预算保护**：
   - 在点击 **「启动提取 (`v2-run`)」** 前，界面要求先展示或提示用户确认当前剩余模型调用预算与 `model.enabled` 状态；运行时自动每 3 秒轮询 `GET /api/v2/jobs/{jid}`，展示当前进展与 token 消耗。
2. **结构分歧裁决与反应审阅体验**：
   - 在**结构分歧裁决**页直接复用既有 `/api/v2/conflicts` 接口，新增任务下拉筛选，并列渲染裁剪原图与 OCSR/大模型 SVG，裁决完一条自动跳下一条，并提示“已自动重编译”。
   - 在**反应级审阅台**采用紧凑表格 + 展开详情抽屉：一行内展示反应 ID、高亮位点底物→产物微缩 SVG、编辑类别（`primary_class / sub_class`）、正负标签与产率（`+ 88%` / `- not_detected`）、交叉比对状态、人审状态，右侧直接放「通过 / 剔除」按钮。
3. **导出面板与实时反馈**：
   - 导出后直接在页面渲染统计卡片（总导出数、正样本数、负样本数、`train / val / test` 切分分布、被拦截原因汇总），下方直接提供点击下载按钮，无需去服务器上翻 `outputs/downloads/jobs/...` 目录。
4. **安全与 CSP 约束**：
   - 继续保持 `web.py` 的 `Content-Security-Policy`（允许本域 SVG 或 `data:image/svg+xml` / `img-src 'self' data:`，若使用 `<img src="data:image/svg+xml;utf8,...">` 或受控 JSON 转安全 `<img>` 标签渲染 RDKit SVG，**严禁将未经净化的外部字符串直接 `innerHTML` 注入 DOM**）。
   - 所有跨站写请求继续由既有 `Origin` / `Sec-Fetch-Site` 中间件拦截。

---

## 四、不变性与向后兼容约束

1. **CLI 100% 兼容**：所有既有 CLI 命令（`download-ui`、`v2-dry-run`、`v2-run`、`v2-export`、`v2-export-dataset`、`doctor` 等）行为完全不变，Web 端只是对同一套核心函数的可视化封装。
2. **权威边界不越界**：
   - 界面「反应级审阅台」的“确认通过”按钮只写入该 V2 任务输出目录下的 `reviewed_records.jsonl`，**绝不修改原始只读参考库 `data/reference/reactions.sqlite3`**。
   - 导出 `cross-verified` 档依然严格保留 `authority_tier: "cross_verified_no_human_review"`，绝不伪造人审状态。
3. **单机本地安全**：服务继续默认仅监听 `127.0.0.1:8765`；`ml_service_url` 仅允许回环地址（`127.0.0.1` / `localhost`）。

---

## 五、文件变更清单（供 GPT 实施索引）

| 操作 | 文件路径 | 职责摘要 |
|---|---|---|
| 新增 | `src/precision_molecular_editing/extraction_v2/workbench.py` | 封装 V2 配置读写、任务锁与状态汇总、RDKit 高亮位点 SVG、反应审阅写入 `reviewed_records.jsonl`、KG ZIP 打包 |
| 修改 | `src/precision_molecular_editing/downloads/web.py` | 新增 `/api/overview` 及 `/api/v2/*` 全套检索/提取/审阅/导出路由与并发调度 |
| 修改 | `src/precision_molecular_editing/downloads/ui.html` | 重构为四段式一体化工作台（检索筛选 / 提取流水线 / 审核裁决 / 数据集导出 + 文献库 + 设置） |
| 修改 | `EXTRACTION_V2.md`、`README.txt` | 补充纯界面完成全流程的使用说明 |
| 新增 | `tests/test_workbench_ui.py` | 离线测试：V2 设置读写校验（拒绝对外传密钥与路径穿越）、`v2-dry-run`/`v2-run` API 触发、位点高亮 SVG 生成、反应审阅写入严格档、双档位界面导出与安全下载 |

---

## 六、验收标准（Acceptance Criteria）

GPT 实施完成后，必须满足以下全部验收项：

1. **端到端 API 与界面流程测试（`tests/test_workbench_ui.py`）**：
   - `/api/overview` 正确聚合下载、边界确认、V2 提取、结构分歧计数。
   - 通过 `POST /api/v2/jobs/{jid}/dry-run` 与 `run`（Mock 模型与 OCSR）能从界面路由完整跑通 V2 抽取，并可轮询到完成状态。
   - `GET /api/v2/jobs/{jid}/records/{rid}/svg` 返回合法 SVG 字符串，且在 `editable_atom_mask` 有激活位点时包含高亮标记。
   - `POST /api/v2/jobs/{jid}/records/{rid}/review` 点选 `approve` 后，随后调用 `POST /api/v2/jobs/{jid}/export`（`tier="human-reviewed"`）能成功导出该条记录；点选 `reject` 后两档均被排除。
   - `GET /api/v2/jobs/{jid}/download/...` 拒绝路径穿越与非法文件名；`PUT /api/v2/settings` 拒绝写入密钥字段或越界路径。
2. **既有回归与发布边界**：
   - 全量 `pytest -q -rs` 通过；
   - `python scripts/check_publish.py` 通过；
   - 使用 Playwright 无头浏览器或 TestClient 对 `ui.html` 做基本加载与 JS 语法检查，确保四个主视图切换无前端运行时报错。
