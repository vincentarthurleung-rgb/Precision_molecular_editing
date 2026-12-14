# 从放行清单到 EditPredict

在 Linux 项目根目录运行。下载和筛选结束后，V2 只读取 Doc 02 生成的 `eligible-manifest.json`。每批任务使用一份配置，无需编写单篇 profile。V2 不向原 ChemIR 数据库写入记录，也不会自动启动训练。

## 在浏览器完成全流程

从项目根目录运行 `bash start.sh`，打开 [本地工作台](http://127.0.0.1:8765)。工作台首次启动会从模板初始化缺失的 `configs/v2.json`，不会覆盖已有配置。每次在界面选择下载任务，服务端自动定位该任务的放行清单和审核副本，无需手改清单路径。下文的命令行操作仍然可用。

1. **检索与筛选**　新建任务时选择“主题检索”，展开精准筛选规则并启用两级复核。在“下载与门禁进度”查看下载状态、接管受阻浏览器，在“边界文献确认”核对需要人工判断的论文。常规下载或导入 PDF 不会自动产生放行资格。点击“清单就绪 → 提取”即可切换任务。
2. **工作空间设置**　在“V2 提取与推理”核对密钥、Poppler、ML 与 Parquet 状态，填写文本模型、图像模型端点和名称，选择设备、权重或本地 ML 服务，保存独立的提取预算。界面不接收密钥。密钥写入项目本地 `.env` 后须重启服务。ML 就绪只表示发现依赖和权重文件或本地健康检查通过，实际推理仍取决于模型、设备与驱动兼容性。具体安装见第 2 节。
3. **提取流水线**　选择任务，点击“预览版式与预算”。离线预览不会产生模型费用。检查剩余调用次数与 token 后，启用提取模型并确认“启动提取与交叉比对”。同一任务有独占锁，重型任务排队执行。运行期间每 3 秒刷新节点、用量与状态。超过预算时在设置中调整上限再启动，已完成的模型节点可复用。仅需根据现有状态重新生成记录时用“仅重新编译”。
4. **审核与裁决**　“结构分歧裁决”可按任务筛选。解决分歧后自动重新编译。“反应级审阅台”可按正负标签、审核状态、DOI 或结构搜索。点反应 ID 或结构图查看高亮位点、引文、投料、条件和映射，点击页码打开对应 PDF。珊瑚红对应底物的编辑位点与反应中心键。请在核对完整实验依据后再点“通过”。结构裁决不会自动通过整条反应。
5. **数据集导出**　选择快速迭代或严格发布档，可附加 KG 和 Parquet。点击“导出数据集”查看正负样本、类别分布、划分和拦截原因。可下载 JSONL、统计、拦截记录，以及所选的 Parquet 和 KG ZIP。严格档可能为零条，请先检查拦截原因。

“通过”只生成任务目录内的 `reviewed_records.jsonl` 副本。“剔除”写入 `human_excluded.jsonl` 并拦截两个档位，“重置”撤销反应级的人工判断。历史备注记录在 `review_history.jsonl`。审阅改变后，旧导出失效，需要重新导出。审批绑定当前标注指纹，重新提取后发生变化的记录须重新核对。只读参考库和原始草稿不受影响。界面和默认 CLI 导出都识别该任务的审核副本，CLI 显式指定 `reviewed_records` 时仍可使用独立审核文件。

## 1. 命令行检查范围

先按 [下载说明](DOWNLOADS.txt) 准备工作台，确保本机有 Poppler 的 `pdftotext` 与 `pdftoppm`。在已开启精准筛选的任务中完成全文复核。

```bash
cp -n configs/v2.template.json configs/v2.json
find outputs/downloads/jobs -name eligible-manifest.json
```

将 `configs/v2.json` 中的 `manifest` 改为相应任务的清单路径。相对路径按命令执行目录解释。配置、文献、权重和结果均应留在本地。

```bash
./run.sh configs/v2.json v2-dry-run
```

这一步核对放行状态、附件身份、SHA-256 和章节提示。仅在清单旁的 `extraction_v2/` 下生成解析缓存、`layout.json` 和 `images/`，不调用模型。检查通法、条目、图表及谱图排除计数。物理页码从 1 起，字符区间左闭右开，基于 Poppler 的 layout 文本。若谱图标题位于页面中间，保留标题前的实验文字。目录、纯谱图区段不发给模型。

## 2. 选择模型和运行环境

- 文本模型复用项目 DeepSeek 客户端。在本地 `.env` 设置 `DEEPSEEK_API_KEY`，在配置的 `model.model` 填入可用模型名。
- 有图像节点时，需明确填写 `model.vision_endpoint` 和 `model.vision_model`。使用支持图像、JSON 输出和 Chat Completions 的完整端点，如 `http://127.0.0.1:8000/v1/chat/completions`。本机端点不附密钥。外部 HTTPS 端点只读取独立的 `V2_VISION_API_KEY`，不会转发 DeepSeek 密钥。启用后会向所选服务发送局部原文或裁剪图，请先确认资料允许发送。
- 专用 OCSR 与原子映射默认进程内运行。推荐使用单独的 Python 3.11 环境。示例使用已安装的 Python 3.11，若使用 Conda 可直接替换解释器路径。

```bash
python3.11 -m venv work/ml
work/ml/bin/python -m pip install -U pip
work/ml/bin/python -m pip install -e '.[ml,downloads,dev]'
```

在该环境按本机驱动选择兼容的 PyTorch 和 torchvision。配置 `device` 为 `auto`、`cpu` 或 `cuda:0`。自动模式在 CUDA 不可用时选 CPU。明确要求 CUDA 时不可用会报错。将可信的 [MolScribe 权重](https://github.com/thomas0809/MolScribe) 放在 `weights/`，填写 `molscribe_checkpoint`。不要使用来源不明的权重。可设置 `abbreviations` 追加或覆盖单连接点缩写，连接到片段的首个原子。内置 Ts、Boc、Cbz、OMs、OTf、TBS。映射使用 [RXNMapper](https://github.com/rxn4chemistry/rxnmapper)。

如需让普通工作台也能在裁决时重新映射，推荐启动隔离服务。将配置中的 `ml_service_url` 设为 `http://127.0.0.1:8766`，使端口与 `ml_port` 一致。在单独终端保持以下命令运行。

```bash
PME_PYTHON=work/ml/bin/python ./run.sh configs/v2.json v2-ml-serve
```

服务只监听 127.0.0.1，拒绝浏览器跨域请求。若使用进程内模式，保持 `ml_service_url` 为空，对 `v2-run` 及需要映射的 `download-ui` 命令也加上 `PME_PYTHON=work/ml/bin/python`。

## 3. 抽取、复核和导出

模型、权重与额度确认就绪后，设置 `model.enabled` 为 true。模板默认关闭，每个任务的持久预算为 10 次调用和 30,000 tokens，实际需要量随论文而变。

```bash
./run.sh configs/v2.json v2-run
./run.sh configs/v2.json v2-export
./run.sh configs/v2.json v2-export-dataset --tier cross-verified
./run.sh configs/downloads.json download-ui
```

- `v2-run` 对相同通法和图片去重，绑定同篇论文内唯一匹配的底物和产物标签，逐条调用原生 ChemIR 3.0.0 校验器。成功后已生成 `chemir.jsonl` 和 `annotations.jsonl`。`v2-export` 用保存的状态重新编译，不重复调用文本与视觉模型。重新编译会清除过期的两档导出文件，随后按需重新导出。
- `model_usage.json` 记录调用、命中、服务端报告用量与缺失用量。`model/ledger.json` 保留预算预留。预算耗尽后可在同一配置中提高上限，再次执行 `v2-run`。未结算请求会阻止重复计费，须先核对服务端和本地回执。不要直接删除账本。
- 查看 `unresolved_fields.jsonl` 了解证据校验失败原因。`structure_conflicts.jsonl` 仅列出结构冲突。打开工作台的“结构分歧裁决”，比对原图和两张 SVG，可采信任一结果、手填或剔除。图像和清单须仍可核验，手填结构仍须通过分子式、质量检查。成功后更新 `state.json` 中的审计记录、重新编译并刷新已导出的档位。自动重映射使用运行任务时保存的 ML 配置。
- 仅两路完全一致或人工裁决通过的底物与产物才送入映射。单纯手性分歧保留为 pending，暂不进入冲突面板和训练集。精确质量核对容差为 5 ppm，除原文中性质量外，还支持明确标记的单一 [M+H]+、[M+Na]+、[M-H]- 实测值。无法确定图文关系、缺少结构、映射不完整、重复编号或同号元素不守恒的条目不生成有效掩码。
- 数值为正和明确检出支持正例。明确的 ND、NR、0% 或未检出支持负例。仅有 trace 或 <5% 的条目保留原文，不推定检出或未检出。负例的目标编辑只在预测标注中表达，原生记录不会把未检出目标登记为观测产物。位点掩码按导出的底物 SMILES 重原子顺序，从 0 开始。分类是规则推断，依据不足的类别保持空值。实测性质和 RDKit 计算结果分开保存。

## 4. 严格人审档与使用边界

快速档要求论文通过复核、DOI 存在、条目属于核心章节或显式关联的对照、结构确认、映射通过、正负标签明确。快速档的权威标记为 `cross_verified_no_human_review`，始终为 draft。结构裁决只解决结构问题。

若不用工作台审批，严格档也支持配置 `reviewed_records` 指向独立 JSONL。审核人员须核对原文、结构、实验和标注后，在单独的 ChemIR 记录副本中设置 `curation_status` 为 `reviewed`，将 `extensions.editpredict.human_verified` 设为 true，并在同一扩展中用 `reviewed_annotation_sha256` 记录已核对的 `annotation_sha256`。保留原始实验字段和证据不变。未经确认、未提供记录或指纹不匹配时严格档不收录。该文件依赖受控的人工审核流程，指纹用于检测内容变化，不验证审核人身份。

```bash
./run.sh configs/v2.json v2-export-dataset --tier human-reviewed
```

两个档位分别写入 `extraction_v2/cross-verified/` 和 `extraction_v2/human-reviewed/`。查看 `summary.json`、`excluded.jsonl` 和 `editpredict_dataset.jsonl`。将 `drug_edit_kg` 设为 true 可生成 `drug_edit_kg_export/{nodes,edges}.csv`。使用 Parquet 时在执行导出的环境安装 `pip install -e '.[parquet]'` 并配置 `parquet` 为 true。

同一批次同一档位内按 DOI 与底物 Murcko 骨架的传递关联整组划分，目标比例 8∶1∶1。无环底物同组。小批次可能没有验证集或测试集。跨批次合并时需对全体样本重新分组，不可直接拼接已有划分。训练前按任务筛选标签，避免把产物、产率、结局或证据文字误用作预测输入。

版式识别是启发式的。扫描 PDF、跨页断句、仅图像中出现的实验、无编号结构和同号多图都可能漏提或需要检查。请在批量使用前核对版式窗口与原图。需要验证真实权重时，可在独立环境显式运行以下测试。

```bash
PME_TEST_MOLSCRIBE_CHECKPOINT=weights/molscribe.pth work/ml/bin/python -m pytest -q tests/test_extraction_v2_and_export.py -k optional_real_models
```
