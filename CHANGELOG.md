# 更新日志（Changelog）

本项目版本号遵循语义化版本约定（Bug 修复 / 体验改进递增修订号 `+0.0.1`，新功能模块 / 重要流程变更递增次版本号 `+0.1.0`）。

## [0.3.30] - 2026-12-22

### 稳定性集中修复版：五组下载生命周期根因统一治理（Fixed）
- **导出落盘与任务完成状态一致性**：
  - `Store.snapshot_job_papers()` 与 `Service.export()` 在 `manifest.lock` 独占锁内以单事务快照同时生成 `manifest.json` 与 `eligible-manifest.json`（同代数据、同一时间戳），彻底消除并发导出时旧快照覆盖新清单的问题。
  - `Service._run()` 调整为先完成清单与统计落盘、再原子发布终态；任何清单或统计写入失败均将任务降级为 `failed` 并记录清晰错误（不再误报 `complete`），恢复运行后直接跳过已完整下载的论文无需重下。
- **用户控制与后台终态单事务一致性**：
  - `Service.control()` 全部操作（`pause` / `cancel` / `resume` / `continue`）统一为单个 `BEGIN IMMEDIATE` 事务，控制事件写入失败时整事务完整回滚，绝不部分生效。
  - 新增 `Service._finalize_job_status()` 在单事务内原子核对最新 `control` 意图；已结束任务（`complete` / `cancelled`）拒绝 `pause` / `cancel`（返回 HTTP `409`），未结束任务在终态提交前收到 `pause` / `cancel` 时服从最新控制意图，消除 `complete + pause/cancel` 矛盾状态。
- **并发文件保存与手动导入锁保护**：
  - `Service._save()` 改用独立唯一临时文件（含 PID 与随机后缀）原子 `os.replace` 并校验落盘 SHA256，消除多任务并发保存同内容 PDF 时的 `.part` 临时文件冲突。
  - `Service.import_file()` 与 `POST /api/import/{pid}` 接入任务级 `worker.lock` 互斥校验，后台任务持锁运行期间拒绝并发导入（HTTP `409`），锁释放后手动导入与已有下载资产完整共存。
- **资源清理独立异常隔离**：
  - `Browser.close()` 与 `Service._run()` 收尾阶段对 `browser.close()`、`net.close()`、`export()` 与 `model_usage.json` 写入分别独立异常保护，单点或组合故障均不跳过后续清理与锁释放，保留首个错误并追加清理错误摘要与 `cleanup_error` 事件。
- **模型账本与统计文件完整性容错**：
  - `downloads/agent.py` 新增 `validate_ledger_data()` 校验 `model_ledger.json` 根结构、`attempts` 列表及 `usage` 字段合法性（不修改 `model.py`、不篡改原账本、不重置预算）。
  - `Service._read_usage_file()` / `report()` 对缺失、截断、字段异常及与账本调用次数不匹配的残留历史统计文件安全降级，保证 `GET /api/jobs/{jid}` 始终可读（HTTP `200`）并在 `usage_error` 单独标记异常，绝不将未知用量伪造为零。
- **新增集中稳定性回归测试套件**：在 `tests/test_download_lifecycle_stability.py` 中覆盖全部五组根因、九项故障/并发/组合故障与中断恢复场景。

---

## [0.3.29] - 2026-12-22

### 任务初始化异常安全收口与资源清理（Fixed）
- **将 `Agent`、网络与浏览器初始化纳入 `Service._run()` 异常处理范围**：修复当模型调用账本（`agent_v1/model_ledger.json`）损坏或网络/浏览器初始化抛错时，工作进程直接退出且数据库残留 `queued` 阻塞在线更新的问题；失败时持锁写入 `failed` 状态与错误摘要、记录 `job_failed` 事件、仅关闭已创建的资源，并保留原始账本文件不变。

---

## [0.3.28] - 2026-12-22

### 统一 CLI 续跑单事务路径与前端恢复中断按钮（Fixed / Improved）
- **统一 `Service.run()` 普通续跑与显式重试到单事务 `commit_resume()`**：未传 `--retry` 时统一调用 `commit_resume(jid, "continue", settings_source=sync_cfg)`，既保证恢复已暂停任务时绝不意外重跑旧论文或消耗额外模型预算，又确保任意数据库写入异常时整事务完整回滚（不再残留 `queued` 阻塞更新）。
- **任务详情页接入「恢复中断任务」按钮**：`downloads/ui.html` 在任务状态为 `running` 时提供「恢复中断任务」按钮，直接调用 `POST /api/jobs/{jid}/recover-stale`。

---

## [0.3.27] - 2026-12-21

### CLI 显式重试入口与异常中断 running 状态安全恢复（Added / Fixed）
- **为 CLI `download-run` 新增 `--retry` 参数并复用单事务 `commit_resume()`**：在持有 `worker.lock` 后统一按网页端 `resume` 逻辑重试失败、部分完成及全部四种 `post_borderline`（`missing_paper` / `missing_si` → `queued`，`model_disabled` / `invalid_model_result` → `gate_pending`）；未传 `--retry` 时保持默认“继续下一批”行为。
- **新增 `POST /api/jobs/{jid}/recover-stale` 与 `Service.recover_stale_running()`**：在跨进程独占维护锁 `maintenance_lock()` 内核验无活跃后台线程且成功取得 `worker.lock` 后，允许人工将异常退出残留的 `running` 任务安全转为 `paused`（若仍有存活工作进程持锁则返回 HTTP `409`），从而解除对删除、清空与在线更新的阻塞而不自动误删任务。

---

## [0.3.26] - 2026-12-21

### 全文待核对续跑表字段、并发新建 ID 一致性与残留 running 恢复修复（Fixed）
- **修复四种 `post_borderline` 状态网页续跑报 HTTP 500**：`downloads/store.py` 抽取共享事务方法 `Store.decide_in_tx()`，`Store.decide()` 与 `Service.commit_resume()` 共用 `triage_decisions(paper_id, status, updated_at)` 三列 `INSERT OR REPLACE` 与 `events` 写入，彻底修复 `missing_paper`、`missing_si`、`model_disabled`、`invalid_model_result` 续跑报错。
- **修复多进程并发创建相同任务返回不存在 ID**：`Service.commit_prepared_create()` 在 `expect_new=True` 下检测到另一进程已抢先写入同签名任务时抛出 `ConcurrentDuplicateJobError`，`POST /api/jobs` 中止本次派发并清理临时目录后按真实任务 ID 重试持锁复用，绝不返回无效 ID。
- **修复异常退出残留 `running` 导致重复提交不派发**：`POST /api/jobs` 改以本进程活跃 Future 与跨进程 `worker.lock` 判定任务是否真正在运行；若无存活工作进程则将残留 `running` 标记恢复为 `queued`（记录 `stale_running_recovered` 事件）并正常派发执行。

---

## [0.3.25] - 2026-12-21

### 统一新建/勾选/继续的门控派发、单事务提交与即时锁释放（Fixed）
- **统一新建与复用任务入口到门控持锁派发**：`downloads/service.py` 新增 `prepare_create()` 与单事务 `commit_prepared_create()`，`downloads/web.py` 的 `POST /api/jobs` 在写库前即预分配/获取任务 ID 并持有 `worker.lock` 通过 `dispatch_gated()` 交接给工作线程；彻底消除新建交接空窗被其他进程误删的竞争，且线程池拒绝提交时自动清理临时目录并保持数据库零记录残留。
- **单 SQLite 事务提交 `resume` / `continue` 与 `select`**：新增 `service.commit_resume()`（将控制命令、状态、论文重试标记、预算配置及控制/预算事件纳入同一 `BEGIN IMMEDIATE` 事务）并将 `service.select()` 的论文勾选与任务状态更新合并为单事务，任一步写入失败均完整回滚。
- **参数前置校验 + 排队任务同步取消释放锁**：`POST /api/jobs/{jid}/select` 在抢锁与排队前先执行 `service.validate_select()`；同时 `dispatch_gated()` 在提交阶段失败时同步调用 `fut.cancel()` 并立即释放 `worker.lock`，线程池满载时无效请求绝不会暂时占锁阻塞后续有效重试。

---

## [0.3.24] - 2026-12-21

### 统一勾选、删除、清空的任务锁互斥与派发失败零写入（Fixed）
- **候选勾选纳入 `worker.lock` 独占保护**：`downloads/web.py` 的 `POST /api/jobs/{jid}/select` 在修改勾选前校验运行态并独占获取 `worker.lock`，冲突返回 HTTP `409` 且零论文/状态改写；成功后通过门控派发持锁交接给工作线程。
- **单删与批量清空检查并持有 `worker.lock`**：`service.delete_job()` 与 `service.clear_jobs()` 通过 `_try_lock_existing_worker()` 非阻塞校验并持有目标任务锁，即便多进程并发请求落入网页派发交接窗口也会返回 HTTP `409` 阻止误删。
- **门控派发消除线程池提交失败后的脏状态**：`downloads/web.py` 新增 `dispatch_gated()`，先提交带 `threading.Event` 门控的后台任务再执行数据库提交；若 `pool.submit()` 失败，立即释放 `worker.lock` 且任务状态、暂停指令、预算配置和事件表均保持零写入。

---

## [0.3.23] - 2026-12-21

### 统一网页/CLI 任务锁交接与批量清空资产保护（Fixed）
- **网页 `resume` / `continue` 写前独占获取并交接 `worker.lock`**：`downloads/web.py` 在执行 `resume` / `continue` 前通过 `Service._acquire_worker_lock()` 非阻塞获取任务独占锁，外部进程持锁时直接返回 HTTP `409` 且零数据库/事件写入；取得锁后直接移交给后台 `Service.run(..., worker_lock=...)` 持有直至结束（`pause` 与 `cancel` 不受阻塞）。
- **普通 CLI 自动续跑同样移入 `worker.lock` 内更新配置**：`cli.py` 无 `--job-id` 路径调用 `service.create(..., update_existing=False)` 查找可复用任务，将配置同步统一交由 `service.run(..., sync_cfg=cfg)` 在取得 `worker.lock` 后执行，返回 `already_running` 时保证零预算改写与零事件写入。
- **统一批量清空与单项删除的 `include_assets` 默认保护**：`service.clear_jobs()` 与 `POST /api/jobs/clear` 将 `include_assets` 默认值收紧为 `False`（不再隐式继承 `include_extracted`），仅在明确传入 `include_assets=true` 时才移除已登记文献索引。

---

## [0.3.22] - 2026-12-21

### CLI 锁内续跑零写入、删除标志独立校验与历史匹配收紧（Fixed）
- **CLI 续跑配置同步与恢复移入 `worker.lock` 内部**：`downloads/service.py` 的 `run()` 新增 `sync_cfg` 与 `resume_if_controlled` 参数，仅在成功取得任务级独占 `worker.lock` 后才同步预算、记入 `resume_settings` 事件并清除控制标志；若任务正在运行被拒（`already_running`），数据库任务状态、暂停指令、预算与事件表均保持零写入。
- **独立执行 `include_assets` 与 `include_extracted` 删除保护**：`service.delete_job()` 与 `service.clear_jobs()` 分别独立校验 V2 目录与已登记文献资产数，显式传 `include_assets=false` 时即便 `include_extracted=true` 也严格拒绝删除文献库索引。
- **收紧历史默认配置匹配范围**：`cli.py` 在两个上限均省略时仅匹配实际发布过的默认组合 `((200, 200), (5, 20))`（不再跨代组合 `5/200` 或 `200/20`），且 `service.create()` 匹配历史默认签名时排除 `status='cancelled'` 的已取消任务。

---

## [0.3.21] - 2026-12-21

### 右键删除菜单捕获与防浏览器缓存修复（Fixed）
- **捕获阶段委托拦截任务行右键菜单**：`downloads/ui.html` 改用 `document.addEventListener('contextmenu', ..., true)` 捕获阶段拦截 `#job-list tbody tr[data-job-row]`，彻底阻止浏览器默认右键菜单弹出；菜单展开期间暂停 4 秒自动刷新，并在每行「查看详情 →」旁同步提供「删除」按钮。
- **前端静态资源禁缓存**：`downloads/web.py` 为 `/`、`/workbench.js`、`/workbench.css` 加上 `Cache-Control: no-store`，避免桌面端更新重启后浏览器仍加载旧版界面缓存。

---

## [0.3.20] - 2026-12-21

### CLI 续跑预算同步、单字段省略兼容与右键删除文献索引确认（Fixed）
- **修复 CLI `--job-id` 续跑静默沿用旧模型开关与预算**：`cli.py` 在按 `--job-id` 续跑时，保留任务原始输入、主题与筛选规则，并将当前配置中的运行期预算、上限及 `agent_enabled` 同步写入 `jobs.config`（记入 `resume_settings` 事件），不再在当前配置已关闭模型时静默按旧权限启动。
- **支持 CLI 配置只省略单个数量上限时的跨版本续跑**：`cli.py` 按省略字段分别组合旧默认值（`200/5` 与 `200/20`），保留用户显式填写的值；若匹配到多个历史任务则明确提示使用 `--job-id` 指定，避免重复建任务或歧义合并。
- **右键删除含已登记文献任务时显式二次确认**：`service.delete_job()`、`DELETE /api/jobs/{jid}` 与 `downloads/ui.html` 在任务已登记 PDF/SI 文献资产时先拦截并提示具体文件数量与索引去向（原文件保留在 `files/`），仅经用户显式二次确认（`include_assets=true`）后才移除任务与文献库索引。

---

## [0.3.19] - 2026-12-21

### 下载任务列表支持右键删除单项任务（Added）
- **新增单项任务删除接口 `DELETE /api/jobs/{jid}` 与 `Service.delete_job()`**：受跨进程独占维护锁 `maintenance_lock()`（`LOCK_EX`）与运行态任务保护（任务运行中或更新/CLI 持锁时返回 HTTP `409`）；先安全清理任务目录再按外键顺序删除 `triage_decisions / events / assets / papers / jobs`，I/O 异常时保留数据库登记可安全重试；若任务含 `extraction_v2` 提取数据需二次显式确认（`include_extracted=true`）。
- **下载任务列表液态玻璃右键菜单**：在「下载与门禁进度」列表中对任意任务行右键即可弹出菜单（查看任务详情 / 删除此任务），支持安全二次确认并即时刷新列表与顶部角标。

---

## [0.3.18] - 2026-12-21

### 预算一致性、CLI 续跑、不限量检索与数据库查询性能修复（Fixed）
- **修复重复提交任务沿用过期预算**：`downloads/service.py` 的 `create()` 在复用已有签名任务时，若该任务正在使用不同配置运行则返回 HTTP `409` 冲突；若空闲则立即将 `jobs.config` 同步更新为当前最新预算与模型开关（与预览完全一致），杜绝旧配置静默放开预算或开启模型。
- **修复 CLI 升级后续跑与新增 `--job-id` 参数**：`cli.py` 为 `download-run` 增加 `--job-id` 指定任务续跑；同时对配置文件中省略 `max_papers` / `max_results` 的历史配置自动无歧义匹配唯一旧默认值签名（不与显式 `0` 混并），确保跨版本升级后可平滑接续原进度。
- **修复设置页空输入误存为不限量**：`downloads/ui.html` 新增 `readNonEmptyInt()` 校验，清空数量或预算输入框点击保存时立即拦截报错并保留原配置，仅显式填写 `0` 时关闭上限。
- **移除不限量智能检索的 Scholar 50 条截断**：`downloads/discovery.py` 在 `limit=0` 不限量模式下不再对 Scholar 卡片做本地 `[:50]` 截断。
- **彻底消除大批量复核的 N+1 数据库查询瓶颈**：`downloads/store.py` 重构 `Store.paper()`（按主键直查单篇与附件，固定 2 次查询）与 `Store.papers()`（单条 JOIN 批量加载全部附件，固定 2 次查询），消除 80 篇产生 7,373 次查询的二次方退化。

---

## [0.3.17] - 2026-12-21

### 支持下载与检索完全不设上限（0 = 不限）（Improved）
- **默认取消每批下载篇数与单次检索截断上限**：`downloads/config.py` 允许 `max_papers = 0`（不拆批、一次跑完所有已选/放行论文）和 `max_results = 0`（按各学术引擎最大单页容量拉取并完整合并去重，不额外截断），并将默认值设为 `0`。
- **更新 `service.py`、`discovery.py` 与设置界面**：`preview()`、`select()`、`_run()`、`_search()` 和 `discover()` 全面兼容 `0 = 不限` 语义，并在设置页明确标注 `（0 = 不限）`，彻底避免因人工分批上限导致中断。

---

## [0.3.16] - 2026-12-16

### 修复外周筛选、审阅依据和历史任务清理

- 外周自动放行必须有外周命中证据。旧清单缺少该证据时暂停提取，在任务详情点击「继续并转入待审核」后可逐篇核对。保留人工裁决与原判定。
- 高级设置、方向选项和自动检索词同步更新。启用精准筛选时拒绝空键及不属于所选方向的键型，保留手写关键词。
- EditPredict 选样和哈希使用同一份审阅文件内容。导出期间审阅依据发生变化时停止发布。按档核对摘要，单档字段异常不影响另一档。
- 默认清空历史时保留已保存文献或进入 V2 的任务。清理失败时保留任务登记并提示重试。清理期间提交 V2 任务返回 409。

---

## [0.3.15] - 2026-12-16

### 外周编辑两级筛选、审阅依据校验、清空任务保护与单档容错修复（Fixed）
- **打通外周精准编辑两级筛选逻辑**：`downloads/triage.py` 与 `eligibility/gate.py` 根据 `target_domain == "peripheral_molecular_editing"` 自动切换外周精准编辑提示词、`peripheral_editing_match` 结构化字段与 `target_match()` 判定规则，杜绝“选外周编辑却按骨架编辑标准审核”的错配；前端手动修改高级设置目标键时同步更新胶囊选中态。
- **导出摘要绑定并校验人工审阅输入文件**：`export_editpredict.py` 将 `human_excluded.jsonl`（两档）与 `reviewed_records.jsonl`（人工审核档）的存在性、SHA256 与大小写入 `summary.json["review_inputs"]`；`workbench.exports()` 与 `download()` 实时核对，审阅依据缺失或变更时立即失效并返回 HTTP `404`。
- **修复「清空历史任务」外键报错、跨进程互斥与提取资料保护**：
  - `updater.py` 新增独占维护锁 `maintenance_lock()`（`LOCK_EX`），与外部 CLI 提取/下载、更新及重启严格双向互斥（冲突返回 HTTP `409`）。
  - `service.clear_jobs()` 按外键依赖顺序先删 `triage_decisions` 再删 `events` / `assets` / `papers` / `jobs`，彻底修复含筛选记录时清空报 HTTP `500` 的问题；默认自动保护已含 `extraction_v2` 提取/审阅/导出数据的任务并仅按已登记任务 ID 精准清理目录，同时保留全部批量上限放开配置。
- **隔离单档损坏 `summary.json`**：`workbench.exports()` 逐档捕获 `summary.json` 读取与 JSON 解析异常，一档摘要损坏不再影响另一档展示与下载。

---

## [0.3.14] - 2026-12-16

### 放开批量上限、漏斗统计与一键清空历史任务（Improved）
- **全面放开下载数量与模型预算上限**：`downloads/config.py` 将可调上限提升至每批最多 `10,000` 篇、单次检索最多 `5,000` 篇、模型调用最多 `1,000,000` 次、Token 上限 `10^10`，默认起始配置提升至 `200 / 200 / 5,000 / 50,000,000`；`downloads/discovery.py` 自动按各学术引擎单页接口上限（OpenAlex 200 / Crossref 1000 / Europe PMC 1000 / Semantic Scholar 100）安全适配，不再因拉高候选数触发 400 错误。
- **新增「清空历史任务」一键清理能力**：新增 `POST /api/jobs/clear` 与 `Service.clear_jobs()`（受更新锁与运行态任务保护，任务运行或更新期间返回 HTTP `409`），在「下载与门禁进度」列表顶部提供 **「清空历史任务」** 按钮，可一键清理旧测试任务与残留名单，不影响模型配置与图书馆账号。
- **强化任务详情页四项漏斗统计**：详情页顶部清晰展示「检索候选总数 / 通过门禁（可提取）/ 需人工审核·处理 / 直接拦截·剔除（Pass）」四项核心指标，方便第一步快速验收一个小方向的筛选漏斗。

---

## [0.3.13] - 2026-12-16

### 分子编辑方向强绑定联动优化（Fixed）
- **将“编辑大类”与“具体键编辑方向”严格绑定**：修复旧版可将“骨架/外周编辑”与任意键拆开自由错配的问题。选中 **骨架编辑（内周）** 时仅展示绑定的骨架方向（`骨架 C–O`、`骨架 C–N`、`骨架 C–C`、`骨架 C–S`），选中 **外周精准编辑** 时展示绑定的外周方向（`外周 C–H`、`外周 C–F`、`外周 C–Cl`、`外周 C–O`、`外周 C–N`）；切换大类自动切换至对应绑定子项，且始终至少保留 1 个有效绑定方向，杜绝化学语义错配。

---

## [0.3.12] - 2026-12-16

### 主题检索快捷编辑类型选择与主题持久记忆（Improved）
- **一键选择分子编辑方向**：在「主题检索」顶部新增通用胶囊选择器，支持切换 **编辑范围**（`骨架编辑（内周）` / `外周精准编辑`）与多选 **目标键**（`C–O`、`C–N`、`C–C`、`C–F`、`C–Cl`、`C–S`、`C–H`），点选后自动同步填充「研究主题或关键词」、「研究领域」、「目标键编辑」与「筛选目标」。
- **主题自动持久记忆与一键清空重写**：当前编辑或生成的主题自动保存在本机，下次打开桌面软件直接沿用无需重复填写；需要换方向时，点击上方胶囊即可切换，或点击输入框右上角「清空重写」重新编辑。

---

## [0.3.11] - 2026-12-16

### 检索与筛选交互体验升级（Improved）
- **一体化快捷能力开关与前置校验**：在「检索与筛选 → 新建任务」卡片内集成 **AI 智能筛选**、**机构图书馆兜底** 与 **两级精准筛选** 便携开关，与「工作空间设置」双向同步持久化；若后端密钥或图书馆账号尚未在设置中配置好，开启时自动拦截并弹出提示与「前往配置 →」直达按钮，详细参数仍保留在设置页。
- **研究领域与筛选规则默认记忆**：默认启用 `molecular_skeletal_editing` 研究领域与两级精准筛选，新增「设为默认 / 恢复默认」按钮并本地持久化，切换不同键编辑方向（`C-O`、`C-N`、`C-F`、`C-S` 等）后下次打开自动沿用。
- **空输入即时红框高亮与自动聚焦**：点击「检索候选论文 →」或「创建下载任务 →」时若未填写主题或论文清单，立即在输入框下方显示明确红色提示、红框高亮并自动聚焦输入框，消除“点击没反应”的困惑。

---

## [0.3.10] - 2026-12-16

### 导出事务提交、成品完整性与放行清单一致性校验（Fixed）
- **为每档每次导出绑定唯一事务编号 `export_id`**：`export_editpredict.py` 在 `summary.json` 中写入 `export_id`，`extraction_v2/pipeline.py` 在显式导出与结构裁决自动重导出后将 `export_id` 持久化提交到 `state.json` 的 `exports_by_tier[tier]`；`workbench.exports()` 与 `workbench.download()` 严格校验 `summary.json` 的 `export_id` 与 `state.json` 已提交记录一致，未提交（如写入 `state.json` 失败导致 HTTP 500）的新文件绝不对外可见或允许下载。
- **逐文件登记并校验成品 SHA256 哈希、大小与样本行数**：`export_editpredict.py` 将 `editpredict_dataset.jsonl`、`excluded.jsonl`、`editpredict_dataset.parquet` 及 `drug_edit_kg_export/{nodes.csv,edges.csv}` 的 `sha256` 与字节大小写入 `summary.json["artifact_hashes"]`；列表与下载前逐文件核对实时哈希、大小和 JSONL 实际行数，模拟文件混放或损坏时立即隐藏该档并拒绝下载（HTTP `404`）。
- **下载前联动校验放行清单与来源 PDF 完整性**：`workbench.exports()` 实时通过 `layout.manifest_papers()` 与 `state.manifest_hash` 核对当前 `eligible-manifest.json` 范围及所有已登记来源 PDF 的 SHA256，论文撤回或来源文件被替换后旧导出包立即失效（HTTP `404`）。

---

## [0.3.9] - 2026-12-16

### 导出编译版本绑定、队列优先级与重启标记二进制校验修复（Fixed）
- **绑定导出产物与编译版本标识，彻底阻断重编译失败后下载旧数据集**：`extraction_v2/pipeline.py` 每次编译（以及 `workbench.review_record()` 变更人工审阅状态）生成独立 `compile_id`，`export_editpredict.py` 将 `compile_id` 与 `compiled_hashes` 写入 `summary.json`；`workbench.exports()` 与 `workbench.download()` 共用严格一致性校验（磁盘 `chemir.jsonl`/`annotations.jsonl` 实时哈希、未失效状态、`summary.json` 的 `compile_id` 与 `compiled_hashes` 全部一致才可见并允许下载），无论 `state.json` 写入失败还是清理旧摘要失败，旧数据集均立刻隐藏并返回 HTTP `404`。
- **修复交替点击“重试未完成”与“继续下一批”时的下载顺序**：`downloads/service.py` 在 `continue` 时保留已有论文的 `retry_requested` 标记，并持久记录 `attempted_once`；队列排序严格确保从未尝试过的论文优先于任何已尝试/重试论文（严格 `A → B → C → A`）。
- **二进制安全校验桌面重启标记**：`desktop.py` 的 `is_valid_restart_marker()` 改用 `read_bytes()` 直接比对 ASCII 令牌字节，损坏的非 UTF-8 文件不会抛出 `UnicodeDecodeError` 或中断桌面重启监视线程。

---

## [0.3.8] - 2026-12-15

### 事务一致性、分批下载队列与原子重启标记修复（Fixed）
- **先持久化过滤/失效状态再删除旧摘要，杜绝连续写入失败导致过滤回退**：`extraction_v2/pipeline.py` 的 `compile_state()` 调整为先原子写入 `state.json` 再调用 `invalidate()` 清除旧两档摘要；`resolve()` 在修改结构裁决状态和触发编译前，先将 `_apply_tier_snapshot()` 校验后的过滤/失效状态持久化到 `state.json`（不提前写入未编译的结构裁决），确保即使连续跨请求写入失败也不会丢失过滤冲突证据。
- **拆分“继续下一批”与“重试未完成”，彻底消除分批队列饥饿**：`downloads/service.py`、`downloads/web.py` 与 `downloads/ui.html` 新增独立的 `continue` 动作（「继续下一批」不重置 `partial` / `failed` / `blocked` 等历史记录，直接推进后续从未尝试过的排队论文），同时在 `_run()` 中强制优先派发未尝试论文，再处理显式标记 `retry_requested` 的重试论文，确保 `max_papers=1` 时也不会反复卡在第一篇。
- **桌面重启标记改用同目录临时文件原子发布并校验内容**：`downloads/web.py` 先将完整标记令牌写入同目录临时文件并 `fsync`，再通过 `os.replace()` 原子发布，任何中途异常均清理临时文件与目标标记并确认无残留后才释放独占锁；`desktop.py` 的 `watch_restarts()` 同步校验 `is_valid_restart_marker()`，空文件或半写入文件绝不会触发意外重启。

---

## [0.3.7] - 2026-12-15

### 跨版本数据纯度、异常恢复与分批下载修复（Fixed）
- **禁止将历史空过滤条件自动推断为取消过滤**：`export_editpredict.py` 在显式不限类别导出时同步向 `summary.json` 写入 `allowed_primary_classes_unfiltered: true`；`extraction_v2/pipeline.py` 的 `_snapshot_tier_exports()` 仅接受同一档位有明确 `allowed_primary_classes_unfiltered: true` 标记的放宽记录，遇到历史空数组、仅剩摘要的无过滤记录或冲突配置时一律保持该档失效等待人工确认。
- **修复导出中断后审阅重置丢失过滤冲突证据**：`extraction_v2/workbench.py` 的 `review_record()` 在删除两档 `summary.json` 前先调用 `pipeline._apply_tier_snapshot(root, state)` 并持久化 `state.json`，确保中断产生的过滤冲突被固化为 `invalidated_tiers`，后续裁决不会误重导出非目标反应。
- **修复桌面重启中途失败后独占锁未释放**：`downloads/web.py` 的 `POST /api/system/restart` 将标记写入与退出计时器纳入统一异常回滚块，失败时清理半写入标记并调用 `updater.clear_restarting(PROJECT)` 释放独占锁，不再导致服务持续返回 409。
- **修复分批下载到达上限后误报“当前没有待处理问题”**：`downloads/ui.html` 新增 `paperDeferredByBatch()`，当任务处于 `batch_limit` 状态时准确统计并展示剩余排队论文，显示「继续下一批」与「调整批次上限」行动卡片，并将其纳入「需处理 / 待审核」筛选。
- **CLI 下载被更新锁拒绝前零数据库初始化**：将 `cli.py` 中 `Service(cfg)` 初始化移入 `updater.operation_lock()` 内部，确保更新期间拒绝 CLI 下载时不会提前创建目录或 `acquisition.sqlite3`。

---

## [0.3.6] - 2026-12-15

### 并发、CLI 一致性与详情页修复（Fixed）
- **统一共享默认类别过滤策略**：在 `export_editpredict.resolve_allowed_classes()` 统一处理默认类别过滤，CLI 与网页端完全一致；对旧版残留的 `allowed_primary_classes = []`（无显式 `allowed_primary_classes_unfiltered: true` 标记）自动收紧为 `["skeletal_editing"]`，杜绝 CLI 使用旧配置时混入普通氧化反应。
- **彻底消除 V2 重跑与并发导出/审阅/裁决死锁**：`web.py` 中 V2 同步接口改用 `operation_lock`（不持全局 `_LIFECYCLE_LOCK` 阻塞等待任务锁），且 `workbench.export`、`workbench.review_record`、`pipeline.resolve` 对任务级 `v2.lock` 全部采用非阻塞模式（`blocking=False`），任务忙时立即返回 HTTP `409`。
- **补齐 CLI 下载与跨进程桌面重启互斥**：CLI `download-run` 与 `Service.run` 纳入项目级 `operation_lock` 共享锁（更新期间拒绝创建任务，零数据库写入）；桌面 `POST /api/system/restart` 申请并持久保持项目级独占锁 `LOCK_EX` 直至旧进程退出，彻底实现独立 CLI 进程与桌面重启双向互斥。
- **修复任务详情页遗漏待处理状态**：统一 `paperNeedsAction()` 状态集合，将 `failed`、`partial`、`waiting_model`、`unavailable`、`budget_stopped`、`batch_limit` 全部纳入诊断待办卡片与「需处理 / 待审核」筛选，不再误报“当前没有待处理问题”。

---

## [0.3.5] - 2026-12-15

### 界面与交互优化（Improved）
- **独立任务详情页**：点击「下载任务 → 查看详情」改为进入独立任务详情子页（自动隐藏任务列表，顶部提供「← 返回任务列表」及紧凑任务控制栏），不再把详情堆在列表下方。
- **问题诊断与待办行动卡片**：详情页顶部以 4 项核心指标 + 大白话诊断卡片直接告知当前问题与待审核事项（边界文献审核数与直达按钮、身份冲突拦截提示、下载受阻人工处理/图书馆配置入口、已通过门禁直达提取入口）。
- **论文处理明细筛选与日志折叠**：提供「全部 / 需处理 / 已通过 / 已拦截」胶囊过滤，每篇论文直接展示一句中文结论，原始 JSON 技术日志收拢至底部折叠区。

---

## [0.3.4] - 2026-12-15

### 升级兼容与并发边界加固（Fixed）
- **旧版配置升级自动收紧过滤**：从 `v0.3.0` 升级保留的旧 `configs/v2.json`（默认 `allowed_primary_classes = []` 且无显式放宽标记）在加载与省略类别导出时自动安全收紧为 `["skeletal_editing"]`，防止旧安装误导出普通氧化反应。
- **连续结构裁决与重编译失效持久化**：`resolve()` 与 `v2-export` 统一通过 `_apply_tier_snapshot()` 校验并持久化 `state.exports_by_tier` 与 `state.invalidated_tiers`；发生过滤冲突或缺失时彻底清除脏条目并持久保持该档失效，连续多次裁决也不会错误重导出，仅在人工重新确认导出后解除。
- **统一项目级读写锁顺序与 CLI 互斥**：引入 `updater.task_admission_lock` 与 `updater.operation_lock`（统一先取 `work/update.lock` 共享/独占文件锁，再取进程内 `_LIFECYCLE_LOCK`），彻底消除任务写入与派发之间的 409 竞争窗口；将 CLI `pipeline.run` / `resolve` 纳入同一项目级读写锁，实现 CLI 与网页更新双向互斥。
- **补齐文件导入/预览互斥与 OA 重复链接状态**：更新期间拦截 `/api/import/{pid}` 与 `/api/v2/jobs/{jid}/dry-run`（返回 HTTP `409`）；多 OA 来源发现相同 PDF 链接时各自准确记为 `ok`，下载队列仍去重保留一份。

---

## [0.3.3] - 2026-12-15

### 排版与审美精修（Polished）
- **去双侧栏与去套娃重构**：取消二级侧边栏，升级为顶部液态玻璃胶囊分段（`提取模型` / `筛选模型` / `下载与浏览器` / `机构图书馆` / `系统与更新`），每页单层通透玻璃容器 + 极细 1px 分割线排版，零内层套娃边框。
- **对齐与视觉平衡**：主卡片与顶部概览条左右边缘严丝合缝对齐；多模态视觉模型与预算升级为等宽三列对齐，消除换行空洞；修复左侧主导航 `.nav.active:hover` 在悬停时的对比度丢失问题。

---

## [0.3.2] - 2026-12-15

### 界面与体验优化（Improved）
- **设置中心全面重塑**：重构「工作空间设置」为左侧粘性分组导航 + 右侧聚焦工作区（`模型与接口` / `下载与浏览器` / `机构图书馆` / `系统与更新`），彻底消除杂乱堆叠感。
- **统一液态玻璃表单规范**：所有设置项采用统一的标题栏、分区子卡、两列等宽栅格与现代拨动开关（Toggle Switch）；补齐密码输入框液态玻璃样式与禁用态视觉区分，并将低频的本地 GPU / ML 推理与默认导出项收拢至可折叠进阶面板。

---

## [0.3.1] - 2026-12-15

### 安全与纯度加固（Security & Fixed）
- **模型凭据与官方端点强绑定**：内置厂商（DeepSeek / OpenAI / Google Gemini / 硅基流动）密钥严格绑定各自官方端点，拒绝将官方密钥发往自定义非官方地址；前端切换服务商时自动清空并锁定旧 API 地址，中转站统一走「自定义 OpenAI 兼容 / 中转站」及专用密钥。
- **图书馆自动登录精确 HTTPS 来源校验**：将 `authserver.shzu.edu.cn` / `ds.carsi.edu.cn` / `lib.shzu.edu.cn` 从主机名后缀判断升级为精确 HTTPS origin 校验，填写账号、密码及提交前逐次复核来源，来源漂移立即中止并提示人工处理；`.env` 临时文件改为创建即 `0600` 权限并在异常时自动清理。
- **EditPredict 默认类别硬过滤与缺失配置保护**：服务端及模板默认启用 `allowed_primary_classes = ["skeletal_editing"]`（仅当显式传入空列表 `[]` 时解除过滤）；自动重导出快照 `_snapshot_tier_exports` 逐档验证过滤条件，缺失或冲突时拒绝静默导出未过滤数据集。
- **模型缓存与调用账本端点隔离**：下载 Agent、语义初筛与 V2 `IncrementalModel` 将规范化后的实际自定义端点纳入缓存键与调用账本，彻底消除同名模型切换不同端点时的缓存串用。
- **全局在线更新/重启互斥锁**：`resume`、`select`、`triage/resolve`、`v2/review`、`v2/export`、`v2/conflicts/resolve` 均在写入前统一校验互斥锁并返回 HTTP `409`（保证数据库与文件零变更）；`restart` 接受后即置为待重启态，持续拦截后续写操作。
- **下载可靠性与通用化学键型匹配**：
  - 图书馆兜底发现的正文与 SI 子链接在 `AccessBlocked` 时自动复用已登录浏览器会话（不再依赖任务级 `manual_ready` 标记）；
  - OA 引擎（OpenAlex / Unpaywall / EuropePMC / Semantic Scholar）返回错误 JSON、结构异常或 DOI 不符时准确标记为 `failed` 以便后续补查；
  - `target_match()` 升级为通用化学键型归一化正则匹配（支持 `C-O`、`C-N`、`C-F`、`C-Cl`、`C-S`、`C-C` 等任意内周/外周编辑键型，防 `C-C` 误配 `C-Cl`），并新增同标题双语/多版本文献去重。

---

## [0.3.0] - 2026-12-15

### 新增（Added）
- **共享持久化正式版 Chrome 与可选 CDP 接管模式**（[browser.py](src/precision_molecular_editing/downloads/browser.py)）：
  - 下载浏览器默认优先使用本机正式版 Google Chrome 并共享持久化会话目录 `work/library_profile`，跨任务自动复用学校图书馆/出版社登录态；
  - 支持填写本机 CDP 调试地址（`browser_cdp_url`，如 `http://127.0.0.1:9222`），通过 `connect_over_cdp` 复用已打开的 Chrome/BrowserOS 登录会话并在后台独立新标签页抓论文（仅关闭新建标签页，不干扰正常浏览）。
- **第 4 级兜底：石河子大学图书馆（CARSI 联邦认证）**（[library.py](src/precision_molecular_editing/downloads/library.py)）：
  - 当 OA 学术引擎/出版社、Google Scholar 与非 OA 备用来源未拿齐正文或 SI 时，自动触发第 4 级机构图书馆兜底；
  - 支持 `lib.shzu.edu.cn` → CARSI (`ds.carsi.edu.cn`) → 石河子大学统一身份认证（`authserver.shzu.edu.cn`）登录流程，并勾选 7 天免登录；若触发动态滑块验证（`#sliderCaptchaDiv`），立即暂停交由人工处理（不绕过验证码）。
  - 设置页新增「石河子大学图书馆 / CARSI 校外访问」卡片与「打开图书馆登录窗口」按钮；账号密码通过专用接口仅安全写入项目本地 `.env`（`0600` 权限），绝不写入 `configs/downloads.json` 或 Git，界面不回显明文密码，并纳入全局异常脱敏列表。

---

## [0.2.0] - 2026-12-15

### 新增（Added）
- **多厂商 OpenAI 兼容模型接入与自由选型**：
  - 文本模型客户端工厂升级为通用 OpenAI Chat Completions 兼容协议，内置 **DeepSeek**、**OpenAI**、**Google Gemini**、**硅基流动（SiliconFlow）** 以及 **自定义 OpenAI 兼容 / 中转站 / 本机服务（Ollama / vLLM）** 预设。
  - 支持自由选择常用推荐模型或手动输入任意模型 ID；自定义 API 地址自动规范化（填 `https://.../v1` 或完整 `/chat/completions` 均可），并支持本机 `127.0.0.1` / `localhost` 免密钥调用。
- **下载筛选 Agent 与 V2 文本抽取完全独立配置**：
  - 设置页「V2 提取与推理」与「下载筛选模型与预算」分别提供独立的服务商下拉、自定义 API 地址与模型选择器，互不覆盖。
  - 界面动态提示当前所选服务商对应的 `.env` 密钥变量名（`DEEPSEEK_API_KEY` / `OPENAI_API_KEY` / `GEMINI_API_KEY` / `SILICONFLOW_API_KEY` / `LLM_API_KEY`）及就绪状态，密钥严格保留在本地 `.env` 且纳入异常脱敏范围。
- **桌面窗口高分屏缩放选项**：支持通过 `PME_DEVICE_SCALE_FACTOR` 环境变量向 Chromium 应用窗口传入 `--force-device-scale-factor`。

---

## [0.1.3] - 2026-12-15

### 修复（Fixed）
- **桌面窗口浏览器选择优先级**：修复已安装系统正式版 Google Chrome 时仍优先启动 Playwright 测试版 Chromium（Chrome for Testing）的问题。现在按 `PME_DESKTOP_BROWSER` 环境变量 → 系统正式版浏览器（`google-chrome-stable` / `google-chrome` / `chromium` / `chromium-browser`）→ 项目内置 Playwright Chromium 顺序查找；后台文献抓取仍独立使用 Playwright，互不干扰。
- **设置页在线更新交互与反馈**：
  - 点击「检查更新」与「立即更新并重启」时立即展示加载中状态与提示文案，避免连接 GitHub 期间界面看似卡死；
  - 检查完成后自动刷新当前版本号与提交信息，错误时在页面结果区明确展示原因。
- **更新超时友好报错**：`_git()` 与 ZIP HTTP 下载捕获超时及网络异常并转换为可读的中文提示（HTTP 400），不再因 `TimeoutExpired` 返回裸 HTTP 500。
- **更新后重启重连竞争**：`/healthz` 与 `/api/system/restart` 引入进程级 `boot_id`，前端在重启等待阶段仅在检测到新实例 `boot_id` 就绪后才刷新页面，避免命中正在退出的旧进程导致白屏或连接拒绝。

### 改进（Changed）
- ZIP 在线更新安全文件清单新增 `CHANGELOG.md` 与 `AGENTS.md`。

---

## [0.1.2] - 2026-12-14

### 新增与改进（Added & Changed）
- 新增项目级工作区规范 `AGENTS.md`，固化发版版本号递增、EditPredict 数据集纯度红线、在线更新与任务双向互斥、OA 下载引擎状态追踪与发布密钥安全边界。

---

## [0.1.1] - 2026-12-14

### 修复（Fixed）
- **EditPredict 数据集类别过滤防泄漏**：在 `compile_state()` 清理旧状态前快照各导出档位（`cross-verified` / `human-reviewed`）的 `allowed_primary_classes`；旧版本任务升级或同清单重跑 `v2-run` 后，若无法可靠还原旧过滤条件则保持导出失效等待人工导出，严禁静默导出未过滤数据集。
- **在线更新与后台任务双向互斥**：通过 `_LIFECYCLE_LOCK` + `work/update.lock` 实现双向 HTTP `409` 拦截（先启任务再更新、先启更新再提交下载或 V2 提取均安全互斥）。
- **OA 多引擎来源状态追踪与旧任务迁移**：按来源（OpenAlex / Unpaywall / EuropePMC / Semantic Scholar）记录 `ok` / `no_oa` / `blocked` / `failed`，重试仅补查未完成来源并兼容旧任务记录迁移。
- **CLI 与私仓 ZIP 更新认证**：补齐 `run.sh` 单参数分发（`doctor` / `install-desktop` / `desktop`）；支持 `PME_GITHUB_TOKEN` / `GITHUB_TOKEN` 用于私有仓库 ZIP 更新鉴权。

---

## [0.1.0] - 2026-12-14

### 新增（Added）
- **Ubuntu 独立桌面软件与在线更新**：新增 `desktop` 窗口宿主、`.desktop` 桌面图标一键注册脚本及 Git/ZIP 双模式在线更新器。
- **OA 学术引擎优先下载流水线**：默认采用「OA 学术引擎 + 出版社（顺带获取 SI）→ Google Scholar → 非 OA 备用来源（支持多镜像顺延）」顺序，接入 Semantic Scholar 与增强 OpenAlex OA 链接提取。
- **EditPredict 导出硬过滤与工作台界面**：支持 `primary_class` 反应类别导出硬过滤（默认仅放行 `skeletal_editing`），并新增支持记忆偏好的深浅色液态玻璃主题界面。
