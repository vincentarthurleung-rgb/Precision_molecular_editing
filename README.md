# Precision Molecular Editing（分子精准编辑文献与数据集工作台）

面向**药物分子精准编辑（DORME / EditPredict）**的一体化本地桌面软件与数据流水线，打通 **「文献检索与防杂质筛选 → 原文/SI 自动切片与反应抽取 → OCSR 与大模型结构交叉比对 → 可视化审核裁决 → 防泄漏训练集导出」** 全流程。

- **独立桌面软件**：支持 Ubuntu 一键注册桌面图标，双击打开独立应用窗口（无浏览器地址栏/标签页），支持**软件内一键从 GitHub 在线更新**。
- **数据完全本地化**：论文 PDF、API 密钥、模型权重与 SQLite 数据库全部保留在本地，不上传云端。
- **科学零编造红线**：所有结构、位点掩码、产率与阴性样本均锚定原文 PDF 物理页与字符偏移；未报告值保持未知，严禁将 `<5%` 推定为未检出。

---

## 工作流程一览

```text
[01 检索与筛选]  OpenAlex / Crossref / EuropePMC / Scholar 多源检索
      │          ├─ 下载前：查重 + 排除综述/专利 + 摘要语义初筛
      │          └─ 下载后：Poppler 产率/SI硬体检 + 首页抽样复核（边界样本进人工确认）
      ▼
[02 提取流水线]  自动剔除 NMR 谱图页 → 切分通法/Scope/图表裁剪 PNG
      │          └─ DeepSeek 文本抽取 + 多模态视觉模型 + 本地 GPU OCSR (MolScribe)
      ▼
[03 审核与裁决]  双路一致自动放行；仅少数分歧进【结构分歧裁决】并排对比原图与双 SVG
      │          └─ 【反应级审阅台】查看高亮编辑位点、一键通过/剔除
      ▼
[04 数据集导出]  RXNMapper 原子映射 + RDKit 位点掩码与类药性质计算
                 └─ 按 Murcko 骨架 + 论文 DOI 防泄漏划分，导出 EditPredict / DrugEdit-KG 数据集
```

---

## 一、安装与启动（Ubuntu 22.04 / 24.04+）

### 方式 1：安装为 Ubuntu 桌面软件（推荐，支持软件内一键更新）

```bash
git clone https://github.com/vincentarthurleung-rgb/Precision_molecular_editing.git
cd Precision_molecular_editing
bash start.sh --setup-only
./run.sh install-desktop
```

安装完成后**无需再开终端**：
1. 在桌面或应用菜单双击 **「分子精准编辑工作台」** 图标，即可弹出独立桌面软件窗口（关闭窗口自动退出后台服务）。
2. **日常更新**：当你或管理员往 GitHub 推送新代码后，打开软件左侧 **「⚙ 工作空间设置 → 软件版本与在线更新」**，点击 **「检查更新 → 一键更新并重启」**，即可自动拉取新代码并重启生效——**本地 `.env` 密钥、`configs/` 配置、`outputs/` 文献与提取数据、`weights/` 权重 100% 保留**。

### 方式 2：命令行直接运行 / ZIP 解压运行

如果习惯命令行，或直接从 GitHub 点击 **Code → Download ZIP** 解压运行：

```bash
bash start.sh
```

常用启动参数：
- `./start.sh --no-browser`：纯终端/无桌面服务器模式（仅启动后端 `http://127.0.0.1:8765`）
- `./start.sh --port 18765`：指定监听端口（默认 `8765`）
- `./start.sh --setup-only`：仅检查并安装依赖与 Chromium，不启动服务

### 方式 3：Docker Compose 一键运行（免装系统库兜底）

```bash
cp .env.example .env
docker compose up -d
```

启动后访问 `http://127.0.0.1:8765`（仅绑定本机回环地址，数据持久化挂载在本地 `./outputs` 与 `./configs`）。

---

## 二、进阶环境配置（启用模型抽取与 GPU 交叉比对）

> 仅使用「文献检索与 PDF 下载」**不需要**配置模型密钥或 GPU。若要运行 **02 提取流水线** 与 **OCSR/原子映射**，请完成以下 3 步：

### 1. 安装 PDF 解析系统工具

```bash
sudo apt update && sudo apt install -y poppler-utils tesseract-ocr
./run.sh doctor   # 一键检查环境、依赖、Poppler 与端口状态
```

### 2. 配置 API 密钥（`.env`）

首次运行已自动在项目根目录生成 `.env`（权限 `0600`，不会被提交到 Git）。按需填入：

```env
DEEPSEEK_API_KEY=你的DeepSeek密钥
L1_PROVIDER=deepseek
MODEL_NAME=deepseek-flash
# 如需使用外部 HTTPS 多模态视觉端点，另配：
# V2_VISION_API_KEY=你的视觉模型密钥
```

### 3. 配置独立 GPU 环境（MolScribe OCSR + RXNMapper 原子映射）

建议将重型 PyTorch/CUDA 装在独立的 Python 3.11 环境中（适配 RTX 5060 / 4080 等 NVIDIA 显卡）：

```bash
python3.11 -m venv work/ml
work/ml/bin/python -m pip install -U pip
work/ml/bin/python -m pip install -e '.[ml,downloads,dev]'
```

1. 按本机 NVIDIA 驱动安装兼容版本的 `torch` 与 `torchvision`。
2. 下载可信的 [MolScribe 权重](https://github.com/thomas0809/MolScribe) 放入 `weights/`（例如 `weights/molscribe.pth`）。
3. **启动方式二选一**：
   - **隔离推理服务（推荐）**：在单独终端启动 ML 服务（仅监听 `127.0.0.1:8766`），桌面图标照常使用：
     ```bash
     cp configs/v2.template.json configs/v2.json
     PME_PYTHON=work/ml/bin/python ./run.sh configs/v2.json v2-ml-serve
     ```
   - **进程内模式**：直接在工作台的「⚙ 工作空间设置 → V2 提取与推理」把 `本地 ML 服务地址` 留空，并用 ML 环境拉起界面：
     ```bash
     PME_PYTHON=work/ml/bin/python ./run.sh configs/downloads.json desktop
     ```

---

## 三、软件界面使用指南（4 步完成全流程）

打开软件后，按左侧边栏 `01 → 04` 依次操作：

### `01 检索与筛选`
- **论文清单**：每行输入 DOI、完整标题或链接；可先点「预览范围」查看去重与预算（不联网、不耗费模型额度）。
- **主题检索（推荐）**：输入主题关键词，展开 **「精准筛选与防杂质规则」**：
  - 填写目标编辑类型（如 `C-N, C-O`）；
  - 勾选「自动放行高置信」、「排除综述与专利」、「必须有具体产率」、「必须有 SI PDF」。
- **边界文献确认**：摘要或产率信号处于模糊地带的论文会进入 **「边界文献确认」** 标签页，展示原文摘录、产率片段与 PDF 页链接，人工一键 **放行** 或 **剔除**。

### `02 提取流水线`
1. 在顶部下拉框选择已通过门禁（产出 `eligible-manifest.json`）的下载任务。
2. 先点 **「预览版式与预算」**：查看自动切出的通法数、Scope 实验条目数、裁剪图像数、自动剔除的 NMR 谱图页数及预算上界（0 模型消耗）。
3. 确认后点 **「启动提取与交叉比对」**：自动完成实验信息抽取、OCSR 与视觉模型双路识别、原子映射与位点/性质标定。

### `03 审核与裁决`
- **结构分歧裁决**：仅 OCSR 与视觉模型不一致的少数样本会列在这里。并排查看 **原图裁剪 PNG ↔ A·OCSR SVG ↔ B·多模态模型 SVG**，一键采信、手改 SMILES 或剔除，系统自动重映射并重编译。
- **反应级审阅台**：浏览全部抽出的反应，支持按状态/正负样本筛选；直观查看**高亮编辑位点原子的底物/产物 SVG**、编辑类别、正负样本与产率，点击 **「通过」**（自动写入严格发布档所需的 `reviewed_records.jsonl`）或 **「剔除」**。

### `04 数据集导出`
1. 选择导出档位：
   - **`cross-verified`（快速迭代档）**：放行“全文复核通过 + 核心编辑单元 + 结构交叉一致 + 原子映射校验通过 + 明确正/负标签”的样本（标注 `cross_verified_no_human_review`）。
   - **`human-reviewed`（严格发布档）**：仅导出经「反应级审阅台」人工确认通过的记录。
2. 按需勾选 `DrugEdit-KG CSV`（`nodes.csv` / `edges.csv`）或 `Parquet`。
3. 点击 **「导出数据集」** 后，直接在界面查看正负样本比、类别分布、`8:1:1`（按底物 Murcko 骨架 + 论文 DOI 分组）划分统计及被拦截原因，并一键下载结果文件。

<details>
<summary>点击查看：导出样本 <code>editpredict_dataset.jsonl</code> 核心字段示例</summary>

```json
{
  "sample_id": "...",
  "paper_doi": "10.1038/s41467-021-24174-w",
  "reaction_id": "...",
  "authority_tier": "cross_verified_no_human_review",
  "split": "train",
  "substrate_smiles": "...",
  "product_smiles": "...",
  "mapped_reaction_smiles": "...",
  "editable_atom_mask": [0, 0, 1, 1, 0],
  "net_edits": [{"broken_bonds": [...], "formed_bonds": [...]}],
  "primary_class": "skeletal_editing",
  "sub_class": "nitrogen_insertion",
  "is_positive": true,
  "yield_percent": 88.0,
  "substrate_properties": {"MolLogP": 2.41, "TPSA": 46.5, "...": "..."},
  "product_properties": {"MolLogP": 2.15, "TPSA": 58.9, "...": "..."},
  "delta_properties": {"MolLogP": -0.26, "TPSA": 12.4, "...": "..."}
}
```

</details>

---

## 四、常见问题排查（Ubuntu）

- **1. 提示缺少 `python3-venv`**：
  ```bash
  sudo apt update && sudo apt install -y python3-venv
  ```
- **2. Playwright Chromium 启动报缺 `.so` 共享库（如 `libnss3`、`libgbm1`）**：
  ```bash
  sudo work/venv/bin/python -m playwright install-deps chromium
  ```
- **3. 使用 VPN / 代理无法联网下载文献**：
  - 普通 VPN / 系统 HTTP 代理：直接运行即可，如需浏览器显式走代理，在软件 **「⚙ 工作空间设置 → HTTP(S) 代理」** 填入本地代理地址（如 `http://127.0.0.1:7890`）。
  - 若使用 TUN / Fake-IP 代理（DNS 解析为 `198.18.x.x`）：在设置中勾选 **「兼容代理 Fake-IP DNS」**。
- **4. 网页下载遇到验证码 / 登录墙**：
  - 在「下载与门禁进度」展开操作记录，点击 **「打开独立浏览器，人工处理」** 完成验证并关闭弹窗后点「继续／重试」；或直接在「文献库」手动上传本地 PDF。

---

## 五、命令行与开发测试

```bash
./run.sh doctor                                        # 环境自检
./run.sh install-desktop                               # 注册桌面图标
./run.sh configs/v2.json v2-dry-run                    # V2 版式与预算预览
./run.sh configs/v2.json v2-run                        # V2 提取与交叉比对
./run.sh configs/v2.json v2-export-dataset --tier cross-verified

python3 scripts/check_publish.py                       # 发布边界检查
work/venv/bin/python -m pytest -q -rs                  # 运行离线回归测试
```

更多细节文档：
- [DOWNLOADS.txt](DOWNLOADS.txt)（阶段 01 获取边界与人工接管）
- [EXTRACTION_V2.md](EXTRACTION_V2.md)（阶段 02 抽取、OCSR/映射与双档位完整规范）
- `docs/design/`（架构设计与演进文档 `01`–`05`）
