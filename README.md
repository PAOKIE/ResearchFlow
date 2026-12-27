# ResearchFlow · 科研文献与证据工作台

ResearchFlow 是一款在本机运行的科研工作台，适合做文献调研、系统综述和 Meta 分析。你可以在一个项目里管理检索结果、筛选记录和论文全文，按实验条件比较多篇研究，并从回答中的引用跳回 PDF 原页。

例如，做传感器温度补偿综述时，可以先找出使用神经网络的论文，再对照各篇研究的温度范围、样本量和误差指标。遇到指标定义不同或实验条件不一致的情况，可以直接打开原文核实，再决定哪些结果适合放在一起比较。

## 从检索到分析

| 研究任务 | 在工作台中可以做什么 |
| --- | --- |
| 制定方案与检索 | 记录研究问题和纳排标准，从 OpenAlex、Crossref 检索文献，或导入已有的 RIS 文件。 |
| 筛选与复核 | 在筛选台账中查看题名、摘要、AI 初筛建议和原文依据，由研究者确认去留。 |
| 收集全文 | 上传 PDF、关联 Zotero 收藏夹，或按台账批量获取开放获取论文。 |
| 核对证据 | 用关键词或向量检索全文，查看回答引用的原句、论文和 PDF 页码。 |
| 提取与比较 | 从论文中提取实验条件和结果，逐项复核，在多论文对比表中检查单位与可比性。 |
| 汇总结果 | 对符合研究方案的效应量运行 Meta 分析，查看森林图、异质性和敏感性分析结果。 |

## 快速开始

以下命令适用于 macOS。建议使用 Python 3.14。体验本地全文检索无需启动 n8n、连接 Zotero 或配置模型 API 密钥。

```bash
git clone https://github.com/PAOKIE/ResearchFlow.git
cd ResearchFlow
python3 -m venv .venv-p2
.venv-p2/bin/python -m pip install -r requirements-p2.txt
.venv-p2/bin/python workbench/server.py --open
```

浏览器会打开 [本地工作台](http://127.0.0.1:8765/)。使用期间保持终端运行，完成后按 `Ctrl+C` 停止服务。

### 试一次带页码的全文问答

1. 点击「新建项目」，进入「全文证据」。
2. 在「上传 PDF 全文」中选择仓库自带的 [合成示例论文](evaluation/p2_fixtures/paper_a_mlp_bench.pdf)，保留「不关联」，点击「上传」。
3. 点击「增量建索引」。完成后，在「科研问题」中输入 **MLP 隐藏层包含多少个神经元？**，使用默认的「原文摘录」模式提问。
4. 在「证据来源」中找到第 2 页，点击「打开原页」。示例论文第 2.2 节写明，隐藏层包含 **16 个神经元**。点击「新标签打开真实 PDF」可以查看原始排版。

这篇示例论文用于演示引用定位，文中数据均为虚构。换成自己的论文后，可在「文献与检索范围」勾选要比较的文档。留空时会检索当前项目的全部已索引文献。

## 按需启用其他功能

### 向量检索

本地没有向量模型时，工作台会回退到关键词检索。需要跨语言语义检索时，在项目根目录执行以下命令下载模型，随后重启工作台并点击「重建索引」。

```bash
.venv-p2/bin/python -c "from fastembed import TextEmbedding; TextEmbedding(model_name='sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2', cache_dir='.venv-p2/models')"
```

### n8n 自动化

使用 Node.js 24 和 npm 安装项目独立的 n8n。先停止单独运行的工作台，再用统一启动器同时启动两个服务。

```bash
mkdir -p .n8n-runtime .n8n-data
npm --prefix .n8n-runtime install n8n@2.50.18
.venv-p2/bin/python start_researchflow.py --open
```

之后可在 macOS 上双击「启动ResearchFlow.command」。工作台默认使用端口 `8765`，[n8n 编辑器](http://127.0.0.1:5678/) 使用端口 `5678`。若服务无法连接，运行 `.venv-p2/bin/python start_researchflow.py --check-only` 检查端口和工作流配置。

[工作流模板](workflows/)涵盖[文献检索](docs/n8n-search-setup.md)、[初筛](docs/n8n-webhook-setup.md)、[全文同步](docs/n8n-p4-setup.md)、[索引](docs/n8n-index-setup.md)、[证据问答](docs/n8n-rag-query-setup.md)和[提取与对比](docs/n8n-p3-setup.md)。

### Zotero、语言模型与统计分析

- **Zotero**　启动桌面客户端，在高级设置中允许其他本机应用与 Zotero 通信。进入「全文证据」绑定收藏夹，再到「筛选台账」选择需要获取全文的记录。写回 Zotero 默认关闭。
- **AI 初筛与综合问答**　参照 [配置示例](.env.example) 在项目根目录创建 `.env`，填写兼容 Chat Completions 的服务地址、模型名称和密钥，重启工作台。选择「真实 AI 综合」时，先预览并确认将发送给服务商的原文片段。
- **Meta 分析**　安装 R 和 `metafor` 后，可在工作台拟合模型。也可以用 `python3 meta.py examples/meta_demo.csv --analysis demo-md --check` 检查[示例数据](examples/meta_demo.csv)的输入格式。

## 数据与备份

项目数据库和本地 PDF 保存在 `workbench/.data/`，n8n 的运行数据保存在 `.n8n-data/`。这些目录及 `.env` 都不会随 Git 同步。迁移电脑前，请停止服务并单独备份这些文件，妥善保管密钥。

联网检索、在线获取全文和外部模型调用会访问相应服务。处理未公开的研究资料时，可使用本地 PDF 和原文摘录模式。引用、筛选建议和提取结果都应由研究者核对后再用于分析。
