# 技术设计文档 01：Ubuntu/Linux 跨设备一键下载与本地运行方案

- **文档状态**：已对齐需求，待实施（由架构设计方编写，交由实施方按本规范落地）
- **适用仓库**：`Precision_molecular_editing`
- **目标环境**：原装 Ubuntu / Linux（含普通 VPN 网络环境；**不针对原生 Windows 做兼容改造**）
- **核心目标**：让其他 Ubuntu 设备从 GitHub 克隆仓库或下载源码 ZIP 解压后，通过一条命令完成环境自检、依赖安装、Chromium 与工具链就绪、配置初始化并自动打开本地 Web 工作台（`127.0.0.1:8765`），用于独立复用与功能测试；各设备数据完全独立，不涉及跨设备同步。

---

## 一、现状审计与 Ubuntu 场景阻塞点

基于代码库核查，项目代码（`src/precision_molecular_editing/`、`scripts/`、`run.sh`）已无个人绝对路径硬编码，且原生使用 `fcntl.flock` 与 Bash，天然契合 Ubuntu。但在“新装 Ubuntu 设备一键下载运行”场景下，仍有以下 4 个实际阻塞点：

1. **安装与启动割裂，缺少统一自举入口**
   - 目前需人工依次执行 `bash scripts/setup_downloads.sh`、复制 `.env.example` 到 `.env`、运行 `./run.sh configs/downloads.json download-ui`、再手动打开浏览器。
   - `scripts/setup_downloads.sh` 每次运行都会重复执行 `pip install` 和 Chromium 启动冒烟测试，缺少基于依赖指纹的幂等快速路径。
2. **Ubuntu 原装系统缺失依赖报错不够友好**
   - 最小化或原装 Ubuntu 常缺少 `python3-venv`、`poppler-utils`（`pdftotext`/`pdftoppm`）、`tesseract-ocr` 以及 Playwright Chromium 所需的系统共享库（如 `libnss3`、`libnspr4`、`libgbm1`、`libasound2t64` 等）。目前缺少统一的分级自检命令（区分“阶段 01 必选”与“阶段 02 可选”）。
3. **端口复用与 VPN 代理提示缺失**
   - 已有实例占用 `8765` 端口时再次启动会直接报错退出，而不是探测 `/healthz` 后直接复用打开页面。
   - 目标设备使用普通 VPN（无 Fake-IP），`downloads.template.json` 默认 `allow_fake_ip_dns: false` 恰好匹配；但当系统环境变量存在 `HTTP_PROXY`/`HTTPS_PROXY` 或 `ALL_PROXY`（如 SOCKS5）时，需要清晰的启动提示（例如 Chromium 对 SOCKS5/认证代理的限制与界面代理配置方式）。
4. **“无 `.git` 的源码 ZIP 解压”兼容性未验证**
   - 其他设备若直接从 GitHub 下载 ZIP 解压运行，目录中不存在 `.git`，启动与自检脚本不得假设 `.git` 存在。

---

## 二、总体架构设计

采用 **“纯标准库 Python 自举器（唯一核心逻辑） + 极薄 `start.sh` 入口 + 可选 Docker Compose 兜底”** 的结构：

```text
Ubuntu 目标设备（git clone 或 GitHub ZIP 解压）
 ├─ 方式 A（原生一键启动）:  bash start.sh  (或 ./start.sh)
 └─ 方式 B（免系统库兜底）:  docker compose up -d
        │
        ▼ (方式 A 调用)
  scripts/bootstrap.py  [仅依赖 Python >= 3.10 标准库]
   ├─ 1. 自检 (doctor): Python版本 / python3-venv / 端口健康探测 / Chromium共享库 / Stage 02工具
   ├─ 2. 幂等环境准备: work/venv 创建与指纹校验 → pip install -e ".[downloads]"
   ├─ 3. 浏览器准备: PLAYWRIGHT_BROWSERS_PATH=work/download_browser → Chromium 校验/安装
   ├─ 4. 本地配置初始化: .env (0600, 从 .env.example) + configs/downloads.json (从 template)
   └─ 5. 启动与拉起页面: 启动 FastAPI (127.0.0.1:port) → 轮询 /healthz → xdg-open / webbrowser
```

---

## 三、详细模块设计与接口契约

### 模块 1：环境自检子命令 `precision_molecular_editing doctor`

1. **CLI 改造**：修改 `src/precision_molecular_editing/cli.py`
   - 保留原有 `python -m precision_molecular_editing --config <path> <command>` 全部调用方式**100% 向后兼容**。
   - 调整 `--config` 参数为对 `doctor` 子命令非必填，支持：`python -m precision_molecular_editing doctor [--json] [--port 8765]`；若同时传入 `--config`，则顺带校验该配置文件。
2. **检查项与输出契约**：
   - `python`：版本号是否 `>= 3.10`、`venv`/`ensurepip` 模块是否可用。
   - `packages`：探测 `httpx`、`jsonschema`、`rdkit`、`fastapi`、`uvicorn`、`playwright`、`pypdf`、`bs4`、`jwt` 是否可导入及版本号。
   - `chromium`：检查 `PLAYWRIGHT_BROWSERS_PATH`（默认 `<project>/work/download_browser`）下 Chromium 二进制是否存在；可选检查是否能正常启动（若缺系统 `.so` 库，明确归类为 `missing_system_libs` 并给出 `playwright install-deps chromium` 修复命令）。
   - `stage2_tools`：探测 `shutil.which("pdftotext")`、`shutil.which("pdftoppm")`、`shutil.which("tesseract")`。**缺失时仅标记警告（`optional_for_download_required_for_extraction`），不阻断阶段 01 启动**，同时给出 Ubuntu 安装提示（`sudo apt install -y poppler-utils tesseract-ocr`）。
   - `network_env`：读取环境变量 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` / `NO_PROXY` 是否存在（仅报告代理类型与是否存在，**若代理 URL 含凭据则脱敏掩码，严禁明文打印账号密码**）。
   - `config_and_secrets`：检查 `.env` 存在性及权限（是否为 `0600`）、`DEEPSEEK_API_KEY` 是否已配置（仅输出布尔值，严禁打印密钥）、`configs/downloads.json` 是否存在且通过 `downloads.config.load()` 校验。
   - `port_status`：探测 `127.0.0.1:<port>`：
     - 请求 `GET /healthz` 返回 `{"status": "ok", "service": "precision-molecular-editing"}` → `pme_running`；
     - 端口被占用但非本服务 → `occupied_by_other`；
     - 空闲 → `free`。
3. **退出码**：阶段 01 必需项（Python、核心包、Chromium 可用性）全部就绪返回 `0`，否则返回 `1`。

---

### 模块 2：一键自举启动器 `scripts/bootstrap.py` 与 `start.sh`

1. **新增文件**：
   - `scripts/bootstrap.py`（仅使用 Python 标准库）
   - `start.sh`（可执行权限 `+x`，Ubuntu 一键入口）
2. **改造文件**：
   - `scripts/setup_downloads.sh`：改为委托调用 `python3 "$PROJECT_ROOT/scripts/bootstrap.py" --setup-only "$@"`，保持既有命令向后兼容。
3. **`scripts/bootstrap.py` 参数与执行状态机**：
   - **参数**：
     - `--config <path>`：默认 `<project>/configs/downloads.json`
     - `--port <int>`：可选，覆盖配置中的端口（默认 `8765`）
     - `--setup-only`：仅完成环境安装、配置初始化与自检，不拉起服务和浏览器
     - `--no-browser`：启动服务但不自动打开浏览器（适用于纯终端/无桌面测试）
     - `--reinstall`：忽略本地安装指纹，强制重建/重装依赖与校验浏览器
   - **幂等步骤**：
     1. **定位项目根目录**：从 `scripts/bootstrap.py` 上溯定位并验证 `pyproject.toml` 存在，**不依赖 `.git` 目录**。校验 `python3 >= 3.10`。
     2. **配置与密钥初始化**：
        - 若 `.env` 不存在，从 `.env.example` 复制并设置权限 `0o600`；
        - 若 `configs/downloads.json` 不存在，从 `configs/downloads.template.json` 复制（保持 `allow_fake_ip_dns: false`，适配普通 VPN 环境）。
     3. **快速端口复用检测**：
        - 若未传 `--setup-only`，先探测目标端口 `GET http://127.0.0.1:<port>/healthz`。
        - 若已返回 `precision-molecular-editing`，直接打印运行中提示，按需打开浏览器后正常退出（`0`），避免重复启动冲突。
        - 若被其他进程占用，报错提示用户改用 `--port <其他端口>`。
     4. **虚拟环境与包安装（指纹幂等）**：
        - 目标路径 `<project>/work/venv`。
        - 计算指纹 `stamp = sha256(pyproject.toml + requirements-downloads-tested.txt + sys.version)`，保存至 `work/venv/.pme_install_stamp`。
        - 若 venv 不存在、指纹变化、核心模块导入探针失败或指定 `--reinstall`：
          - 执行 `python3 -m venv work/venv`（若因 Ubuntu 缺少 `python3-venv` 失败，打印明确命令：`sudo apt update && sudo apt install -y python3-venv` 并退出）。
          - 执行 `work/venv/bin/python -m pip install -e ".[downloads]"`。
        - 指纹一致且探针通过时跳过 `pip`，实现秒级启动。
     5. **Playwright Chromium 准备（指纹幂等）**：
        - 固定 `PLAYWRIGHT_BROWSERS_PATH=<project>/work/download_browser`。
        - 若缺少浏览器二进制或指定 `--reinstall`，执行 `work/venv/bin/python -m playwright install chromium`。
        - 运行一次轻量 headless 启动冒烟测试；若因 Ubuntu 缺失系统共享库（如 `libnss3`、`libgbm1`）失败，捕获具体错误并清晰打印修复命令：`sudo work/venv/bin/python -m playwright install-deps chromium`（或提示使用 Docker 方案），**绝不私自调用 `sudo` 修改系统**。
     6. **VPN / 代理环境友好提示**：
        - 检测当前环境 `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`：若存在，提示当前网络请求将遵循系统代理（注意：`downloads/net.py` 中的 `httpx` 默认读取标准环境代理，但 Playwright 浏览器如需显式代理，建议在界面“设置 -> HTTP(S) 代理”中填入不含账号密码的本地 HTTP 代理地址，如 `http://127.0.0.1:7890`）。
     7. **启动服务与打开浏览器**：
        - 启动 `work/venv/bin/python -P -m precision_molecular_editing --config <cfg> download-ui [--port <port>]`（设置 `PME_PROJECT_ROOT=<project>`、`PYTHONNOUSERSITE=1`）。
        - 轮询 `/healthz`（最多 30s）；就绪后若未传 `--no-browser` 且存在图形环境（`DISPLAY` 或 `WAYLAND_DISPLAY`），调用 `webbrowser.open(f"http://127.0.0.1:{port}")`。
        - 阻塞等待子进程并转发 `SIGINT`/`SIGTERM`，确保 `Ctrl+C` 时优雅暂停运行中任务。

4. **端口覆盖支持**：
   - 在 `src/precision_molecular_editing/cli.py` 与 `downloads/web.py` 的 `serve(path, port=None, host="127.0.0.1")` 中增加可选 `--port` 支持（仅覆盖监听端口，仍严格绑定 `127.0.0.1`）。

---

### 模块 3：Docker Compose 一键运行包（Ubuntu 无 sudo 装系统库时的兜底方案）

为解决部分 Ubuntu 环境不便安装系统共享库或 `poppler-utils`/`tesseract-ocr` 的情况，提供标准化容器方案：

1. **新增文件**：`Dockerfile`、`docker-compose.yml`、`.dockerignore`
2. **镜像规范**：
   - 基于 `python:3.12-slim`，安装 `poppler-utils`、`tesseract-ocr`、`tesseract-ocr-eng`，执行 `pip install --no-cache-dir -e ".[downloads]"` 与 `playwright install --with-deps chromium`。
   - **安全端口边界**：`docker-compose.yml` 仅映射 `127.0.0.1:8765:8765`；`web.py` 中间件仅在显式环境变量（如 `PME_CONTAINER_HOST=1`）时允许来自本机映射的 `127.0.0.1` / `localhost` 访问，严禁对外暴露无认证端口。
   - **卷挂载**：`./outputs:/app/outputs`、`./configs:/app/configs`、`./.env:/app/.env`。
   - **边界声明**：容器内默认无图形桌面，遇到验证码时通过 UI“导入正文 / 导入 SI”上传本地文件。

---

## 四、不变性约束与安全红线

1. **发布边界**：所有新增文件必须通过 `python scripts/check_publish.py` 检查，不得将 `.env`、`*.sqlite3`、`*.pdf`、`outputs/`、`work/`、`data/` 纳入 Git 跟踪。
2. **保留现有能力**：不删改 `downloads/access.py`（Cloudflare Access 校验）、不修改 `model.py`（保持 `_policy_sources/relocation.json` 策略指纹不变）、不修改 `downloads/net.py` 的 `public_url()` SSRF 防护与 `allow_fake_ip_dns` 默认 `false` 策略。
3. **文件锁保持原生**：因目标设备已确定为 Ubuntu/Linux，保持现有 `fcntl.flock` 实现不变，避免引入跨平台锁复杂度与额外回归风险。

---

## 五、文件变更清单（供 GPT 实施索引）

| 操作 | 文件路径 | 职责摘要 |
|---|---|---|
| 修改 | `src/precision_molecular_editing/cli.py` | 新增免 `--config` 的 `doctor` 子命令；`download-ui` 支持 `--port` |
| 修改 | `src/precision_molecular_editing/downloads/web.py` | `serve()` 支持可选 `port` 参数及受控容器本地监听开关 |
| 新增 | `scripts/bootstrap.py` | 纯标准库一键自检、幂等 venv/依赖/Chromium 准备、配置初始化、端口复用探测与启动 |
| 新增 | `start.sh` | Ubuntu/Linux 一键启动脚本（调用 `scripts/bootstrap.py`） |
| 修改 | `scripts/setup_downloads.sh` | 委托 `scripts/bootstrap.py --setup-only` 保持向后兼容 |
| 新增 | `Dockerfile`、`docker-compose.yml`、`.dockerignore` | 可选零系统依赖容器化一键包 |
| 修改 | `README.txt`、`DOWNLOADS.txt` | 补充其他 Ubuntu 设备通过 `git clone` / `ZIP` / `Docker` 一键运行说明 |
| 新增 | `tests/test_portable_runtime.py` | 覆盖 `doctor`、`bootstrap.py` 幂等指纹、无 `.git` 运行与端口复用探测测试 |

---

## 六、验收标准（Acceptance Criteria）

1. **自动化测试**：
   - `tests/test_portable_runtime.py` 覆盖：`doctor --json` 在缺失可选二进制（Poppler/Tesseract）时正常返回且不泄露环境变量密钥；`bootstrap.py` 在无 `.git` 临时目录中幂等检查及二次命中指纹跳过重装；端口已存在 `/healthz` 时正确识别并跳过重复拉起。
   - 全量 `pytest -q -rs` 通过，无新增失败或跳过退化。
2. **发布与打包校验**：
   - `python scripts/check_publish.py` 通过。
   - `python -m build && python scripts/check_wheel.py` 通过。
   - `.github/workflows/ci.yml` 全部步骤通过。
3. **干净目录端到端验证**：
   - 在无 `.git`、无 `work/`、无 `.env` 的干净目录执行 `./start.sh --no-browser`，验证自动创建 `work/venv`、初始化 `.env` 与 `configs/downloads.json`、`/healthz` 返回 200，二次执行秒级复用。
