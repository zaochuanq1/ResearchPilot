# ResearchPilot

ResearchPilot 是本地科研文献工作台。输入研究问题，选择已有 PDF 或外部文献来源，工作流会逐篇提取实验信息、核查原文、比较已通过审核的论文，并生成带出处的综合报告。

## 快速开始

需要 Python 3.11+、Node.js 22.12+ 和 pnpm。运行以下命令安装依赖、构建工作台并启动本地服务：

```powershell
Copy-Item .env.example .env
# 编辑 .env，填写 OpenAI 兼容模型的地址、名称和所需凭据。
.\start.ps1 -Setup
```

访问 `http://127.0.0.1:8766`。已有依赖和前端构建时运行 `./start.ps1`。后端入口也可以用 `python -m researchpilot`。开发前端时运行 `pnpm --dir frontend dev`，Vite 会将 `/api` 转发给本地后端。

模型须支持兼容的 `POST /chat/completions` 和 JSON 对象输出。可将模型服务配置为本地地址。若使用远程模型，所选论文的相关片段和研究问题会发给该模型服务。可选语义检索支持兼容的 `/embeddings` 接口，不配置时使用 BM25。

已有 llama.cpp 与 GGUF 权重时，可让启动脚本同时管理本机模型服务：

```powershell
.\start.ps1 -LlamaServer 'C:\path\llama-server.exe' -ModelPath 'C:\path\model.gguf'
```

启动脚本默认用 CPU。若 llama.cpp 支持显卡推理，可先运行 `llama-server.exe --list-devices`，再按设备名追加 `-ModelDevice Vulkan0 -GpuLayers 99`。

## 从现有 PDF 开始

构建完成后，可导入已有 PDF，勾选论文，填入研究问题并开始。证据按钮对应可打开的原始 PDF 页码。没有可提取文字的扫描件会提示先 OCR。

生成两份无真实数据的演示样本：

```powershell
.\.venv\Scripts\python.exe examples\create_sample.py
```

上传 `data/demo/synthetic-A.pdf` 和 `data/demo/synthetic-B.pdf`，例如提问「比较两种 pH 下的腐殖酸去除率，并说明能否判断 pH 的因果影响」。样本为虚构示例，不应用作科研结论。

## 工作流

```mermaid
flowchart TD
  S[Supervisor] --> P[Planner]
  P --> F[Search 与 PDF 索引]
  F --> A[Research Analysis 单篇子图]
  A --> R[独立 Reviewer · 单篇]
  R -->|有问题且还有返工次数| A
  R -->|审核通过的论文| C[Comparison / Research Gap / Synthesis]
  C --> T[独立 Reviewer · 综合]
  T -->|问题定位到对应角色| C
  T -->|通过或记录失败| E[Supervisor 汇总]
```

每篇分析保留实验编号、条件、数值、单位及相关原文。系统逐级记录审核结果，并检查引用编号是否属于当前证据集合。最终报告可以导出 Markdown。任务、文献、原文索引和审核记录存储于本地 `data/`，服务重启时保留已写入的中间结果。中断的研究可以复用条件重跑。

| 文献来源 | 接入方式 |
| --- | --- |
| OpenAlex | API，支持设置 `RESEARCHPILOT_OPENALEX_KEY` |
| ScienceDirect | Elsevier Search API，或通过 Playwright 读取公开搜索结果。网页方式需运行 `.\.venv\Scripts\python.exe -m playwright install chromium` |
| 中国知网 | 可配置具备访问权限的外部 MCP 检索服务，也可导入自行获取的 PDF |

MCP 接入使用 Streamable HTTP。配置 `RESEARCHPILOT_MCP_URL`、`RESEARCHPILOT_MCP_TOOL` 和 `RESEARCHPILOT_MCP_SOURCE`。工具参数为 `query` 和 `limit`，返回 `papers` 列表，条目支持 `id`、`title`、`doi`、`authors`、`year`、`abstract` 和 `url`。应用会先发现工具，再调用配置的工具。

自动下载仅尝试白名单学术来源提供的开放 PDF。仅有元数据或全文获取失败的结果保留在检索记录中。ScienceDirect API 权限和知网 MCP 实际接入需要对应账号及服务，浏览器通道依赖页面结构与访问状态。

已实测本机 OpenAlex 检索和 OSTI 开放 PDF 导入。MCP 的工具发现和调用使用独立本地测试服务验证。本次 ScienceDirect 网页检索返回 HTTP 403，可配置具备权限的官方 API 或自行导入 PDF。

## 本地验证

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
pnpm --dir frontend build
```

自动化后端检查使用确定性模型替身，覆盖证据范围隔离、错误数据返工、无效引用与空结果拦截、仅元数据、中断保留和 DOI 去重。模型生成与审核仍可能出错，正式引用前应核对原文。

可配置项见 `.env.example`。环境配置、用户论文、私有任务数据和模型权重都不进入版本控制。
