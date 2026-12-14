---
description: Precision_molecular_editing 项目的发版版本号、数据集纯度、并发互斥与发布安全规范
---

# Precision_molecular_editing 工作区规范

## 1. 发布与版本号规范
- 每次向 GitHub `main` 发布更新前，**必须同步递增** `pyproject.toml` 中的 `version`：
  - Bug 修复 / 边界加固 / 小改进：递增修订号（`+0.0.1`，如 `0.1.1` → `0.1.2`）。
  - 新功能模块 / 重要流程变更：递增次版本号（`+0.1.0`，如 `0.1.x` → `0.2.0`）。
- 推送前必须通过：
  1. 回归测试：`work/venv/bin/python -m pytest -q -rs`
  2. 发布边界检查：`python3 scripts/check_publish.py`
- 如本机桌面软件正在运行且本次修改涉及运行态代码/界面，推送后应同步重启桌面端或验证 `/api/system/version` 已反映最新版本号与提交哈希。

## 2. EditPredict 数据集纯度红线
- 不得编造任何化学事实、产率、条件或分子结构；所有自动抽取产物必须保持 `curation_status = "draft"`，快速档导出必须显式标记 `authority_tier = "cross_verified_no_human_review"`。
- `primary_class` 类别硬过滤（默认仅放行 `skeletal_editing`，拦截普通 `oxidation` 等非目标反应）必须按档位（`cross-verified` / `human-reviewed`）独立持久化。
- 任何自动重编译/重导出（如结构分歧裁决、同清单重跑 `v2-run`）前必须先快照旧过滤条件；若无法可靠还原旧过滤条件，必须保持旧导出失效等待人工导出，**严禁静默导出未过滤数据集**。

## 3. 在线更新与后台任务互斥
- 在线更新、软件重启与下载/V2 提取任务派发必须共用互斥锁（`updater._LIFECYCLE_LOCK` + `work/update.lock`）；无论先启动任务再更新，还是先启动更新再提交任务，双向均须返回 HTTP `409`。

## 4. 文献下载与 OA 引擎规范
- 默认下载优先级：`OA 学术引擎 + 出版社（顺带获取免费 SI）→ Google Scholar → 非 OA 备用来源（支持多镜像顺延）→ 机构图书馆兜底`。
- OA 引擎补查必须按来源记录状态（`oa_sources`：`ok` / `no_oa` / `blocked` / `failed`），不得把失败或受阻来源误标为已完成，重试时仅补查未完成来源并保留已有链接。

## 5. 安全与密钥边界
- 严禁在输出、日志、API 响应或 Git 提交中暴露 `.env` 密钥（如 `DEEPSEEK_API_KEY`、`V2_VISION_API_KEY`、`PME_GITHUB_TOKEN`）。
- 严禁将运行期数据（`outputs/`、`data/`、`work/`、`weights/`、`.env`、`*.sqlite3`、`*.pdf`）纳入 Git 追踪。
