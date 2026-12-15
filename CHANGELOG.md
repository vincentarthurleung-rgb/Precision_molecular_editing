# 更新日志（Changelog）

本项目版本号遵循语义化版本约定（Bug 修复 / 体验改进递增修订号 `+0.0.1`，新功能模块 / 重要流程变更递增次版本号 `+0.1.0`）。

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
