Precision Molecular Editing：独立项目

Ubuntu/Linux 快速开始（Python 3.10 及以上）

用 git clone <仓库地址> 获取源码并进入项目目录，或从 GitHub 下载 ZIP，
完整解压后进入含有 pyproject.toml 的文件夹。执行

    bash start.sh

首次启动需要联网安装依赖和 Chromium。图形桌面会自动打开 http://127.0.0.1:8765 。
纯终端可用 ./start.sh --no-browser 。按 Ctrl+C 停止服务。再次启动会识别已有实例。
已有 Docker Compose 的设备也可直接执行 docker compose up -d ，再手动打开上述网址。
每台设备独立保存配置、密钥和下载数据。首次启动不需要模型密钥。
自检、代理、端口、Docker 挂载及故障处理详见 DOWNLOADS.txt 第一节。
可在主题检索中启用精准筛选，通过“边界待确认”复核证据。可抽取清单和规则详见第二节。
工作台有四个步骤，可直接在浏览器完成，无需逐批编辑 v2.json。
  01 检索与筛选 — 主题检索时启用精准筛选，完成边界确认与全文复核。
  02 提取流水线 — 选择清单就绪的任务，预览版式和预算，确认后再启动。
  03 审核与裁决 — 对照原图解决结构分歧，再按证据审阅整条反应。
  04 数据集导出 — 选择快速迭代或严格发布档，查看分组统计和下载文件。
下载不会自动触发提取。真实推理依赖、密钥与审核规则见 EXTRACTION_V2.md。

已安装环境也可使用 ./run.sh configs/downloads.json download-ui
下载模块使用说明：DOWNLOADS.txt（正文/SI获取与登记，不启动实验提取）
GitHub与Cloudflare维护部署：DEPLOYMENT.txt。远程访问使用Cloudflare Access登录保护。

以下路径均相对项目根目录。
专用代码：src/precision_molecular_editing/
复制后由本项目独立维护的工具：src/precision_molecular_editing/_vendor/
文献配置：configs/（真实配置文件，非指向其他项目的链接）
文献、缓存、ChemIR记录与待审数据库：outputs/
参考库与原始样本本地只读副本：data/reference/
运行环境和临时材料：work/
模型授权配置：本目录.env，权限0600，已加入.gitignore，不读其他项目.env。
统一入口：run.sh。没有CODE_ROOT，不扩展其他项目的Python包路径，不导入code_engine。

已有本地科学配置和原始数据时运行以下提取命令。源码包不含这些私有输入。
./run.sh configs/tempo_halogenation_2021.json workflow-dry-run
./run.sh configs/tempo_halogenation_2021.json workflow-run

其余已配置流程：configs/oxygen_insertion.json、configs/orglett.json、configs/production.json。
原有run.sh命令兼容入口会转向本项目configs/内的独立配置。

依赖Python库：httpx、jsonschema、rdkit；测试另需pytest。PDF本地解析需Poppler的pdftotext/pdftoppm，局部OCR另需已配置的Tesseract。已测试的库版本见requirements-tested.txt。继续使用现有work/venv即可，无需启动其他系统。

数据与历史：本次拆分不修改科学字段、审核状态、历史版本或模型预算。旧聊天目录的outputs/work只保留指向此项目的历史路径兼容链接，保证冻结证据、旧配置和缓存出处仍可访问；数据实际在本项目。历史审计文件记录旧来源路径，仅作为溯源，不是运行依赖。

复制清单：outputs/standalone_migration/copied_code_manifest.json。只复制实际调用的模块或函数，未复制无关的检索、发现、审核和Atlas系统。模块/函数均记录原始文件及哈希。

缓存：IncrementalModel的确切输入缓存键算法原样复制。旧ModelRunner因模块名迁移导致代码指纹变化，设置了仅对这次机械迁移精确SHA匹配的兼容声明；以后model.py任何修改均产生新策略身份，不会盲目沿用失效结果。

安全保存：.env不要提交或打包。旧版本代码、导出和迁移前配置保留在outputs/standalone_migration/before/，只作审计，不应作为日常入口运行。
