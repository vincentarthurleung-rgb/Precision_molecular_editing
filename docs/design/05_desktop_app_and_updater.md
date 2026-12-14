# 技术设计文档 05：Ubuntu 独立桌面软件封装与软件内一键更新

- **文档状态**：待实施（由架构设计方编写，交由实施方按本规范落地）
- **前置依赖**：Doc 01（Ubuntu 一键运行）、Doc 04（四步一体化工作台界面）
- **目标环境**：原装 Ubuntu 桌面系统
- **核心目标**：
  1. 将现有 Web 工作台封装为**独立桌面软件窗口**（无浏览器地址栏/标签页，关闭窗口即优雅退出后端服务），并配备**一键注册 Ubuntu 桌面/应用菜单图标**脚本，免除每次开终端输命令。
  2. 在软件界面内提供**一键检查更新与在线更新**能力：你在本机上传新代码到 GitHub 后，其他设备在软件里点一次「检查/更新」，即可自动拉取最新代码并按需增量更新依赖、重启软件，**完整保留本地 `.env` 密钥、`configs/` 配置、`outputs/` 文献与数据、`work/` 环境和 `weights/` 权重**。

---

## 一、桌面软件窗口架构（双后端零失败设计）

在 `src/precision_molecular_editing/desktop.py` 实现独立窗口启动器，保证在任何原装 Ubuntu 上都能成功弹出“无浏览器边框的独立软件窗口”：

1. **后端进程生命周期托管**：
   - 启动 `desktop.py` 时，先探测目标端口（默认 `8765`）的 `/healthz`：
     - 若已有本服务在运行，直接复用并打开窗口；
     - 否则在子进程中拉起 `uvicorn` FastAPI 服务（绑定 `127.0.0.1:<port>`），轮询 `/healthz` 就绪（最多 30s）。
   - **退出联动**：当用户点击桌面窗口右上角 `×` 关闭窗口时，如果后端是由本次 `desktop.py` 拉起的，主进程向后端发送 `SIGTERM` 并等待其 `lifespan` 优雅收尾（暂停进行中的下载任务），然后彻底退出。
2. **双窗口后端策略（按可用性自动选择）**：
   - **后端 1（首选零额外系统依赖）：内置 Chromium `--app` 模式**
     - 直接复用项目 `work/download_browser` 中已安装的 Playwright Chromium 可执行文件，使用独立窗口数据目录 `work/desktop_profile`（**与下载任务的抓取 profile 完全隔离**），以 `--app=http://127.0.0.1:<port>`、`--class=PrecisionMolecularEditing` 参数启动。
     - 效果：无地址栏、无标签页、无书签栏，纯独立应用窗口；且与系统默认 Chrome/Firefox 完全隔离，关闭该窗口进程即返回，可精确捕获关闭事件。
   - **后端 2（可选）：`pywebview`**
     - 若用户额外安装了 `pywebview` 且系统具备可用 GTK/WebKit2 运行库，可通过 `--window-backend=pywebview` 启用原生 GTK 窗口。
   - **日志与错误弹窗**：无终端双击启动时，标准输出与错误写入 `work/desktop.log`；若启动失败，优先尝试调用系统 `zenity --error` 或 `notify-send` 弹出中文提示，避免静默闪退。

---

## 二、一键注册 Ubuntu 桌面图标与入口

1. **应用图标与启动包装**：
   - 新增简洁矢量图标 `src/precision_molecular_editing/assets/pme-icon.svg`（纳入 `pyproject.toml` package-data）。
   - 新增 `scripts/launch_desktop.sh`（可执行 `+x`）：
     - 若 `work/venv` 与 Chromium 尚未初始化，先在终端或弹窗提示下委托 `scripts/bootstrap.py --setup-only` 完成初始化；
     - 随后调用 `work/venv/bin/python -P -m precision_molecular_editing desktop` 拉起独立窗口。
2. **一键注册脚本**：`scripts/install_desktop.py`（同时提供 `./run.sh install-desktop` 或 `bash start.sh --install-desktop` 快捷方式）
   - 自动生成标准的 FreeDesktop 文件：`~/.local/share/applications/precision-molecular-editing.desktop`：
     ```ini
     [Desktop Entry]
     Type=Application
     Name=Precision Molecular Editing
     Name[zh_CN]=分子精准编辑工作台
     Comment=Drug-Oriented Molecular Editing Literature & Dataset Workbench
     Exec=/bin/bash "<PROJECT_ROOT>/scripts/launch_desktop.sh"
     Icon=<PROJECT_ROOT>/src/precision_molecular_editing/assets/pme-icon.svg
     Terminal=false
     Categories=Science;Chemistry;Education;
     StartupWMClass=PrecisionMolecularEditing
     ```
   - 同时询问或通过 `--desktop-shortcut` 参数复制到 `~/Desktop/`（兼容中文桌面路径 `~/桌面/`，使用 `xdg-user-dir DESKTOP` 获取真实桌面目录），设置 `+x` 权限并尝试执行 `gio set ... metadata::trusted true`（若系统支持）。
   - 运行 `update-desktop-database`（若存在）刷新应用菜单。

---

## 三、软件内一键更新机制（`src/precision_molecular_editing/updater.py`）

### 1. 安全边界与基本原则（绝对不丢用户配置和数据）
- **保留区（严禁触碰）**：`.env`、`configs/*.json`（除模板外）、`outputs/`、`data/`、`work/`、`weights/`。
- **运行中任务保护**：若当前有下载任务或 V2 提取任务正在运行（`running`），**拒绝立即更新**，返回 `409 Conflict` 提示用户先暂停或等待当前任务结束。
- **只更新受控分支**：默认跟踪 `https://github.com/vincentarthurleung-rgb/Precision_molecular_editing` 的 `main` 分支（可在配置覆盖 `repo_url` / `branch`）。

### 2. 检查更新（`check_update()`）
- **Git 模式**（存在 `.git` 目录）：
  - 执行 `git fetch origin main`（超时 20s）；
  - 读取本地 `HEAD` 短哈希与 `origin/main` 短哈希，统计落后提交数 `behind_count` 及变更摘要列表 `commits`（`git log --oneline HEAD..origin/main -n 20`）；
  - 检查本地跟踪文件是否有未提交修改（`git status --porcelain --untracked-files=no`），标记 `working_tree_clean`。
- **ZIP 解压模式**（无 `.git` 目录时的兼容支持）：
  - 请求 GitHub API `https://api.github.com/repos/vincentarthurleung-rgb/Precision_molecular_editing/commits/main` 获取最新 `sha` 与提交信息，并与本地记录的 `.pme_release_sha`（或 `pyproject.toml` 版本/哈希）对比。

### 3. 执行更新（`apply_update()`）
加全局更新锁 `work/update.lock`（`fcntl` 非阻塞锁，防重复点击）：

- **Git 模式（推荐主路径）**：
  1. 确认 `working_tree_clean == True`（若用户自己改动过源码，报错提示避免冲突）。
  2. 执行 `git pull --ff-only origin main`。
- **ZIP 模式（无 `.git` 兜底路径）**：
  1. 从 GitHub 下载 `main` 分支源码 ZIP 到临时目录并解压；
  2. 按白名单/安全清单仅同步跟踪源码路径（`src/`、`scripts/`、`tests/`、`docs/`、`configs/*.template.json`、`pyproject.toml`、`*.md`、`*.txt`、`start.sh`、`Dockerfile`、`docker-compose.yml` 等），**绝不覆盖** `.env`、`configs/downloads.json`、`configs/v2.json`、`outputs/`、`data/`、`work/`、`weights/`；
  3. 写入新的 `.pme_release_sha`。
- **增量依赖刷新**：
  - 对比更新前后 `pyproject.toml` 与 `requirements-downloads-tested.txt` 指纹；
  - 若发生变化，自动在 `work/venv` 内执行 `pip install -e ".[downloads]"`（若检测到 `work/ml` 存在，提示或按配置同步刷新 `work/ml`）；若无变化则跳过 `pip`，1 秒完成。

### 4. 软件重启（`POST /api/system/restart`）
- 更新完成后，前端显示「更新成功（已同步到 `<commit>`），点击立即重启生效」；
- 点击后，后端若处于 `desktop.py` 托管模式，触发优雅关停并由启动器重新拉起新版本服务进程，前端轮询 `/healthz` 恢复后自动 `location.reload()` 刷新界面。

---

## 四、新增 API 与前端 UI 入口

### 1. 后端接口（挂在 `downloads/web.py`）
- `GET /api/system/version`：返回当前本地版本/commit、`install_mode`（`git` / `zip`）、`desktop_mode`（是否处于独立窗口）。
- `POST /api/system/check-update`：检查 GitHub 是否有新版本，返回 `{has_update, current_sha, remote_sha, behind_count, commits, can_auto_update, block_reason}`。
- `POST /api/system/update`：执行安全更新，返回实时步骤日志与 `restart_required: true`。
- `POST /api/system/restart`：仅在本地单机安全模式下可用，触发进程优雅重启。

### 2. 前端界面集成（`downloads/ui.html` + `workbench.js`）
- **左下角侧边栏底部**（`sidebar-foot`）与 **「⚙ 工作空间设置」** 页新增 **「软件版本与更新」** 卡片：
  - 显示当前版本号 / commit 短码；
  - 点击 **「检查更新」** 展示最新提交说明（例如更新了哪几个模块）；
  - 有新版本时高亮 **「一键更新并重启」** 按钮（按钮点击后显示更新进度与日志，完成后自动重连刷新）。
- 存在更新时，侧边栏底部展示一个小提示徽标，提醒用户有新版本可一键升级。

---

## 五、文件变更清单（供 GPT 实施索引）

| 操作 | 文件路径 | 职责摘要 |
|---|---|---|
| 新增 | `src/precision_molecular_editing/assets/pme-icon.svg` | 桌面应用矢量图标 |
| 新增 | `src/precision_molecular_editing/desktop.py` | 托管后端生命周期 + Chromium `--app` / `pywebview` 独立窗口与重启循环 |
| 新增 | `src/precision_molecular_editing/updater.py` | Git `pull --ff-only` & ZIP 安全白名单更新、依赖指纹增量刷新、运行中任务防冲突锁 |
| 新增 | `scripts/launch_desktop.sh`、`scripts/install_desktop.py` | 无终端桌面拉起脚本与 Ubuntu `.desktop` 快捷方式一键注册器 |
| 修改 | `src/precision_molecular_editing/cli.py` | 新增 `desktop` 与 `install-desktop` 子命令 |
| 修改 | `src/precision_molecular_editing/downloads/web.py`、`ui.html`、`workbench.js` | 新增 `/api/system/*` 版本检查/更新/重启接口及界面更新卡片 |
| 修改 | `pyproject.toml`、`scripts/check_wheel.py`、`README.md` | 将图标纳入包数据；在 README 补充桌面软件图标注册与软件内更新说明 |
| 新增 | `tests/test_desktop_and_updater.py` | 离线测试：`.desktop` 生成路径、模拟 Git/ZIP 更新绝不覆盖 `.env`/`outputs`/`configs`、运行中任务拦截更新、重启信号与端口托管 |

---

## 六、验收标准（Acceptance Criteria）

GPT 实施完成后，必须满足以下全部验收项：

1. **桌面封装与图标注册验证**：
   - `scripts/install_desktop.py` 能正确生成 `.desktop` 文件（含正确绝对路径、`Terminal=false`、`StartupWMClass` 与图标路径）。
   - `desktop.py`（通过 Mock 窗口进程测试）能正确拉起/复用 `/healthz`，并在窗口进程退出时向子进程发送终止信号优雅退出。
2. **安全更新验证（核心防丢数据测试）**：
   - 模拟 Git 仓库更新（local bare remote）和模拟 ZIP 解压更新：更新后源码文件更新为新版，但预置的 `.env`、`configs/downloads.json`、`configs/v2.json`、`outputs/downloads/test.pdf`、`weights/molscribe.pth` **100% 原样保留**。
   - 当存在 `running` 状态的下载或 V2 提取任务时，`POST /api/system/update` 明确拒绝（`409`）并提示先暂停/等待完成。
   - 本地源码有未提交脏改动时，Git 更新安全拒绝而不强行覆盖。
3. **回归与边界检查**：
   - 全量 `pytest -q -rs` 通过；
   - `python3 scripts/check_publish.py` 通过；
   - `python3 -m build && python3 scripts/check_wheel.py` 通过。
