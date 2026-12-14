# Precision Molecular Editing（分子精准编辑文献与数据集工作台）

面向**药物分子精准编辑（DORME / EditPredict）**的一体化文献处理平台，覆盖 **「文献检索与防杂质筛选 → 原文/SI 自动切片与反应抽取 → OCSR 与大模型结构交叉比对 → 可视化审核裁决 → 防泄漏训练集导出」** 全流程。

- **严格本地运行**：服务默认仅监听 `127.0.0.1:8765`，论文 PDF、API 密钥、模型权重与 SQLite 数据全部保留在本地，不上传云端。
- **科学零编造原则**：所有结构、位点掩码、产率与阴性样本均锚定原文 PDF 物理页与字符偏移，严禁捏造未报告数值或将 `<5%` 推定为未检出。

---

## 一、快速开始（Ubuntu / Linux 一键启动）

支持 **Ubuntu 22.04 / 24.04+**（Python `>= 3.10`），无需手动配置复杂环境。

### 方式 1：Git 克隆安装为桌面软件（推荐，支持软件内一键更新）

```bash
git clone https://github.com/vincentarthurleung-rgb/Precision_molecular_editing.git
cd Precision_molecular_editing
bash start.sh --setup-only
./run.sh install-desktop
```

安装完成后**无需再开终端**：
1. 直接在 Ubuntu 桌面或应用菜单双击 **「分子精准编辑工作台」** 图标，即可弹出独立桌面软件窗口（无浏览器地址栏/标签页，关闭窗口自动优雅退出后台服务）。
2. **软件内一键更新**：当你或管理员向 GitHub 推送新代码后，在软件左侧 **「⚙ 工作空间设置 → 软件版本与在线更新」** 点击 **「检查更新 → 一键更新并重启」**，即可自动拉取最新代码并重启生效，**完整保留本地 `.env`、配置文件、下载文献与提取数据**。

> 如习惯命令行启动网页版，也可直接运行 `bash start.sh`（自动在浏览器打开 `http://127.0.0.1:8765`；纯终端用 `./start.sh --no-browser`；指定端口用 `--port 18765`；终端按 `Ctrl+C` 停止）。

### 方式 2：下载源码 ZIP 解压启动

1. 在 GitHub 页面点击 **Code → Download ZIP** 并完整解压到本地目录。
2. 进入包含 `pyproject.toml` 的目录并运行：

```bash
bash start.sh
```

> **首次启动说明**：脚本会自动创建 `work/venv`、安装基础依赖与 Playwright Chromium、初始化 `.env`（权限 `0600`）和 `configs/downloads.json`，随后在桌面浏览器自动打开 **`http://127.0.0.1:8765`**。  
> - 无图形桌面/纯终端调试：`./start.sh --no-browser`  
> - 指定其他端口：`./start.sh --port 18765`  
> - 仅安装与自检不启动：`./start.sh --setup-only`  
> - 停止服务：终端按 `Ctrl+C` 即可优雅暂停任务并退出；再次执行 `bash start.sh` 会秒级复用已有环境（若端口已在运行则直接打开网页）。

### 方式 3：Docker Compose 一键运行（免装系统库兜底）

如果本机不便安装 `python3-venv`、Chromium 系统共享库或 `poppler-utils`，可使用 Docker：

```bash
cp .env.example .env
docker compose up -d
```

启动后访问 `http://127.0.0.1:8765`（仅映射本机回环地址，数据挂载在本地 `./outputs` 与 `./configs`）。

---

## 二、进阶环境配置（启用模型抽取与 GPU 交叉比对时）

仅使用“文献检索与 PDF 下载”功能**不需要**配置模型密钥或 GPU。若要跑通 **V2 自动提取、OCSR 交叉比对与原子映射**，按以下 3 步准备：

### 1. 安装阶段 02 PDF 解析系统工具（Ubuntu）

```bash
sudo apt update && sudo apt install -y poppler-utils tesseract-ocr
```

可通过内置自检命令随时查看环境就绪状态：

```bash
./run.sh doctor
```

### 2. 配置 API 密钥（`.env`）

编辑项目根目录的 `.env`（由启动脚本自动从 `.env.example` 生成，**切勿提交到 Git**）：

```env
DEEPSEEK_API_KEY=你的DeepSeek密钥
L1_PROVIDER=deepseek
MODEL_NAME=deepseek-flash
# 如需使用外部 HTTPS 多模态视觉端点，另配：
# V2_VISION_API_KEY=你的视觉模型密钥
```

### 3. 配置独立 GPU 环境（OCSR + 原子映射）

为避免重型 PyTorch/CUDA 依赖污染轻量下载环境，建议为 OCSR（MolScribe）与原子映射（RXNMapper）建立独立 Python 3.11 环境（适配 RTX 5060 / 4080）：

```bash
python3.11 -m venv work/ml
work/ml/bin/python -m pip install -U pip
work/ml/bin/python -m pip install -e '.[ml,downloads,dev]'
```

1. 按本机 NVIDIA 驱动安装兼容版本的 `torch` 与 `torchvision`。
2. 下载可信的 [MolScribe 权重](https://github.com/thomas0809/MolScribe) 放入 `weights/` 目录（例如 `weights/molscribe.pth`）。
3. **两种运行方式二选一**：
   - **隔离推理服务模式（推荐）**：在独立终端启动本地推理服务（仅监听 `127.0.0.1:8766`），主工作台照常使用 `bash start.sh`：
     ```bash
     cp configs/v2.template.json configs/v2.json
     PME_PYTHON=work/ml/bin/python ./run.sh configs/v2.json v2-ml-serve
     ```
   - **进程内模式**：直接使用 ML 环境拉起工作台：
     ```bash
     PME_PYTHON=work/ml/bin/python ./run.sh configs/downloads.json download-ui
     ```

---

## 三、网页端完整使用指南（4 步完成全流程）

打开 `http://127.0.0.1:8765` 后，按左侧边栏从上到下依次操作即可：

### 第一步：检索与筛选（`01 检索与筛选`）
1. **新建任务**：
   - **论文清单模式**：每行粘贴 DOI、论文标题或出版社链接，可先点「预览范围」检查去重与预算（不联网、不花 token）。
   - **主题检索模式**：输入研究主题（如 `skeletal editing nitrogen insertion`），展开**「精准筛选与防杂质规则」**：
     - 填写目标编辑类型（如 `C-N`, `C-O`）；
     - 勾选「自动放行高置信」、「排除综述/专利/纯计算」、「必须含具体产率与 SI」。
2. **下载与门禁**：
   - 系统会通过 OpenAlex / Crossref / EuropePMC / Scholar 检索并做摘要初筛，高置信自动下载正文 PDF 与 SI；
   - 下载完成后自动过 **Poppler 产率/实验体检 + 首页/SI 抽样复核**，通过的论文进入 `eligible-manifest.json`。
3. **边界待确认**：
   - 摘要或产率信号处于模糊地带的论文会进入「边界待确认」标签页，附带原文摘录、产率片段与 PDF 链接，人工一键点 **放行** 或 **剔除**。
   - 如遇网站验证码，可在任务操作记录点击「打开独立浏览器，人工处理」，或在「文献库」手动导入本地 PDF。

### 第二步：提取流水线（`02 提取流水线`）
1. 在列表中选择一个已产出 `eligible-manifest.json` 的任务。
2. 先点 **「预览版式与预算（`v2-dry-run`）」**：检查自动识别出的通法数、Scope 实验条目数、裁剪图像数、已剔除的末尾 NMR 谱图页数，以及模型调用预算预估（0 模型消耗）。
3. 确认无误后，点 **「启动提取与交叉比对（`v2-run`）」**：
   - 自动抽取通法、实验投料/条件/产率/失败样本；
   - 并行调用 **专用 OCSR** 与 **多模态大模型** 做结构交叉比对，完全一致的自动进入 RXNMapper 原子映射与 RDKit 位点/性质标定。

### 第三步：审核与裁决（`03 审核与裁决`）
1. **结构分歧裁决**：仅少量 OCSR 与大模型打架的样本会出现在这里。页面并排展示 **原图裁剪 PNG ↔ OCSR 结构 SVG ↔ 大模型结构 SVG**，支持一键采信其中一方、手动修正 SMILES 或剔除，裁决后自动重映射并重编译。
2. **反应级审阅台**：
   - 按筛选条件浏览抽出的全部反应，每条展示**高亮编辑位点原子的底物/产物 SVG**、编辑类别（6 大类/子类）、正/负样本标签与产率、以及计算性质变化。
   - 若准备导出**严格发布档**，可在此一键点击 **「确认通过」**（自动写入带校验指纹的 `reviewed_records.jsonl`，不修改原始参考库）或 **「剔除」**。

### 第四步：数据集导出（`04 数据集导出`）
1. 选择导出档位：
   - **`cross-verified`（前期快速迭代档）**：放行“全文复核通过 + 核心骨架编辑单元 + 结构交叉比对一致 + 原子映射守恒通过 + 明确正/负标签”的样本（标记为 `cross_verified_no_human_review`）。
   - **`human-reviewed`（严格发布档）**：仅导出经「反应级审阅台」人工确认通过的记录。
2. 按需勾选导出 `DrugEdit-KG`（`nodes.csv` / `edges.csv`）或 `Parquet`。
3. 点击导出后，页面直接展示总样本数、正/负样本比、6 大类分布、按 **底物 Murcko 骨架 + 论文 DOI** 分组的 `8:1:1` 防泄漏划分统计及被拦截明细，并在页面直接点击下载 `editpredict_dataset.jsonl` 等文件。

> 在左侧 **「⚙ 设置」** 中，可统一配置代理（普通 VPN 可直接走系统环境代理或在此填写本地 HTTP 代理；如使用 Clash/Mihomo 等 Fake-IP 网络可开启兼容 `198.18.0.0/15`）、视觉模型端点、OCSR 权重路径、GPU `device`（`auto` / `cuda:0` / `cpu`）与每批调用/Token 预算上限。

---

## 四、命令行进阶与开发验证

除网页端外，所有核心环节均支持通过 `./run.sh` 在命令行执行：

```bash
# 环境与依赖自检
./run.sh doctor

# 仅运行下载工作台
./run.sh configs/downloads.json download-ui

# 命令行执行 V2 预览、提取与导出
./run.sh configs/v2.json v2-dry-run
./run.sh configs/v2.json v2-run
./run.sh configs/v2.json v2-export-dataset --tier cross-verified
```

开发与发布前校验：

```bash
# 发布边界检查（确保不含密钥、PDF、SQLite 等运行数据）
python3 scripts/check_publish.py

# 运行离线回归测试
work/venv/bin/python -m pytest -q -rs
```

---

## 五、更多参考文档

- [DOWNLOADS.txt](DOWNLOADS.txt)：阶段 01 下载模块边界、代理与人工接管细节
- [EXTRACTION_V2.md](EXTRACTION_V2.md)：阶段 02 V2 抽取、OCSR/映射配置与两档准入完整规范
- [DEPLOYMENT.txt](DEPLOYMENT.txt)：可选 Cloudflare Access 远程保护部署说明
- `docs/design/`：架构演进与各阶段技术设计文档（`01`–`04`）
