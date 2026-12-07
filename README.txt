Precision Molecular Editing：独立项目

新增论文下载工作台：./run.sh configs/downloads.json download-ui
本地页面：http://127.0.0.1:8765
下载模块使用说明：DOWNLOADS.txt（正文/SI获取与登记，不启动实验提取）
GitHub与Cloudflare维护部署：DEPLOYMENT.txt。远程访问使用Cloudflare Access登录保护。

主目录：/home/vincent/project/Precision_molecular_editing
专用代码：src/precision_molecular_editing/
复制后由本项目独立维护的工具：src/precision_molecular_editing/_vendor/
文献配置：configs/（真实配置文件，非指向其他项目的链接）
文献、缓存、ChemIR记录与待审数据库：outputs/
参考库与原始样本本地只读副本：data/reference/
运行环境和临时材料：work/
模型授权配置：本目录.env，权限0600，已加入.gitignore，不读其他项目.env。
统一入口：run.sh。没有CODE_ROOT，不扩展其他项目的Python包路径，不导入code_engine。

运行：
cd /home/vincent/project/Precision_molecular_editing
./run.sh configs/tempo_halogenation_2021.json workflow-dry-run
./run.sh configs/tempo_halogenation_2021.json workflow-run

其余已配置流程：configs/oxygen_insertion.json、configs/orglett.json、configs/production.json。
原有run.sh命令兼容入口会转向本项目configs/内的独立配置。

依赖Python库：httpx、jsonschema、rdkit；测试另需pytest。PDF本地解析需Poppler的pdftotext/pdftoppm，局部OCR另需已配置的Tesseract。已测试的库版本见requirements-tested.txt。继续使用现有work/venv即可，无需启动其他系统。

数据与历史：本次拆分不修改科学字段、审核状态、历史版本或模型预算。旧聊天目录的outputs/work只保留指向此项目的历史路径兼容链接，保证冻结证据、旧配置和缓存出处仍可访问；数据实际在本项目。历史审计文件记录旧来源路径，仅作为溯源，不是运行依赖。

复制清单：outputs/standalone_migration/copied_code_manifest.json。只复制实际调用的模块或函数，未复制无关的检索、发现、审核和Atlas系统。模块/函数均记录原始文件及哈希。

缓存：IncrementalModel的确切输入缓存键算法原样复制。旧ModelRunner因模块名迁移导致代码指纹变化，设置了仅对这次机械迁移精确SHA匹配的兼容声明；以后model.py任何修改均产生新策略身份，不会盲目沿用失效结果。

安全保存：.env不要提交或打包。旧版本代码、导出和迁移前配置保留在outputs/standalone_migration/before/，只作审计，不应作为日常入口运行。
