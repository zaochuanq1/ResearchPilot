# ResearchPilot｜科研文献研究工作台

**从文献检索到证据支持的研究报告：分层工作流、逐篇分析、跨论文比较与双层审核。**

ResearchPilot 是面向桌面浏览器的本地科研工具。它围绕研究问题检索文献，由用户确认研究计划、纳入清单和解析对象，再提取方法与实验数据，生成单篇及综合报告。每个结论携带 Evidence 引用，可回到原论文页码或结构化正文位置核查。

适用于研究选题初查、实验条件梳理、多篇论文对照和文献阅读记录。研究判断和最终纳入范围由用户决定。

[操作指南](docs/USER_GUIDE.md) · [解析与检索实现](docs/PARSER_AND_RETRIEVAL.md) · [验证范围](docs/VALIDATION.md) · [第三方许可说明](THIRD_PARTY_NOTICES.md)

## 界面预览

以下是**真实前端在隔离演示环境中的运行截图**，仅使用项目生成的虚构教学数据，不包含个人研究、账号、论文原件或 API Key。截图展示交互界面，不代表演示结论经过真实模型验证。

### 科研工作台

![科研工作台：最近项目与成果](docs/images/dashboard.png)

### 新建研究与来源授权

![每次研究前选择来源并确认授权](docs/images/new-research.png)

### 报告与证据回溯

![报告与可回溯原文证据](docs/images/report-evidence.png)

## 核心能力

| 能力 | 当前实现 |
|---|---|
| 多源检索与全文获取 | OpenAlex、Crossref、DOAJ、Paper MCP、Elsevier API，以及用户授权的知网/ScienceDirect Chrome 标签页；按渠道保留失败原因 |
| 人工确认点 | 研究计划、纳入清单、解析对象分别确认；每次新研究确认来源授权，已有网站登录可复用 |
| 分层科研分析 | 外层调度多篇论文，每篇运行独立 LangGraph 子图；Paper Analysis 与 Method & Data 并行提取，再撰写单篇报告 |
| 双层 Reviewer | 单篇和综合分别审核；保留意见、轮次、失败记录，按问题目标返工 |
| 双范围 RAG | 单论文范围检索支撑逐篇分析，多论文范围检索支撑比较与综合；共享 Evidence 仓库与检索实现 |
| 检索增强 | BM25 基线、向量余弦召回、RRF 融合、可选独立 API Reranker；失败显式降级 |
| 文档与图表 | PyMuPDF 基础解析；可选 Docling、GROBID、MinerU、PaddleOCR；Qwen Vision 解释与原文证据分开标记 |
| 结果交付 | 单篇报告、比较矩阵、综合报告、审核历史、人工草稿版本和 Markdown 导出 |
| 恢复与观测 | SQLite 检查点、SSE 事件、调用耗时与 Token、逐篇状态；复用已完成角色输出 |

## 系统架构

Agent 表示职责和工作流边界，不表示每个协调节点都额外调用一次大模型。Supervisor 的调度与状态由应用控制；Research Analysis 通过 LangGraph 子图组织。当前没有独立 Research Gap 步骤，也未实现 Zotero 集成。

~~~mermaid
flowchart TD
    UI[Vue 科研工作台] --> API[FastAPI / Supervisor 调度]
    API --> Planner[Planner 研究规划]
    Planner --> PlanGate{用户确认计划}
    PlanGate --> Search[Search 检索与初筛]
    Search --> Source[来源路由 API / MCP / Browser]
    Search --> IncludeGate{用户确认纳入}
    IncludeGate --> Acquire[全文获取与验证]
    Acquire --> ParseGate{用户确认解析对象}
    ParseGate --> Parser[解析与 Evidence 索引]
    Parser --> Batch
    subgraph Research[Research Analysis 科研分析子图]
        Batch[有界逐篇调度] --> PA[Paper Analysis]
        Batch --> MD[Method and Data]
        PA --> Single[Synthesis 单篇报告]
        MD --> Single
        Single --> PR[Reviewer 单篇审核]
        PR -->|定向返工| PA
        PR -->|定向返工| MD
        PR -->|通过| Compare[Comparison 动态比较]
        Compare --> Synthesis[Synthesis 综合报告]
        Synthesis --> FR[Reviewer 综合审核]
        FR -->|定向返工| Compare
    end
    FR --> Deliver[报告 / 版本 / 引用回溯 / 导出]
    Repo[(SQLite + 原件 + Evidence)] <--> Parser
    Repo <--> Batch
    Gateway[统一 Model Gateway] <--> Batch
~~~

### 分析与审核规则

1. **逐篇独立**：一篇论文也可完成流程；每篇保存背景、方法、条件、数值、单位、结论和证据。
2. **先核对条件**：Comparison 使用 direct、qualified、not_comparable 标记可比范围；污染物、数据集或指标不同，不直接排名。
3. **两级审核**：单篇与综合 Reviewer 各最多三轮，初审计入。程序同时拦截越界引用、空结论和仅靠视觉估读支撑的实验数值。
4. **失败隔离**：单篇失败不清空其他论文；存在未通过论文时，用户决定是否仅使用通过部分生成报告，并记录排除范围。
5. **断点恢复**：保存角色输出、单篇报告、比较与审核检查点；显式重试保留历史。人工草稿不继承正式报告的审核通过状态。

## RAG 与 Evidence

~~~mermaid
flowchart LR
    Original[PDF / XML / HTML] --> Evidence[正文 / 表格 / 图注 / 位置]
    Evidence --> B[BM25]
    Evidence --> V[Embedding + SQLite 向量缓存]
    B --> RRF[RRF 融合]
    V --> RRF
    RRF --> Optional[可选 Reranker]
    Optional --> Scope[单篇或所选多篇范围]
    Scope --> Claim[结论携带 Evidence ID]
    Claim --> Trace[页码 / 章节 / 坐标回溯]
~~~

- PDF 正文采用版面感知、按页分组的有界切分，默认900字符、100字符重叠；字符数不等于 Token 数。
- BM25 与向量召回使用同一证据集合，以 RRF（k=60）融合；缓存包含服务、模型、维度和内容标识。
- Reranker 显式配置并授权，最多30条候选；失败保留融合顺序，Embedding 失败降级 BM25，记录实际模式。
- 原始证据标为 source；Vision 解读标为 model_interpretation 且未经人工核实，不能冒充原始测量。
- 保存 Paper ID、原件哈希、Evidence ID、页码/章节、坐标和图片标识。PDF 可打开对应页；目前不承诺原文内精确矩形高亮。

## 技术栈与目录

- **后端**：Python、FastAPI、Pydantic、LangGraph、asyncio、HTTPX、SQLite。
- **前端**：Vue 3、TypeScript、Vite，桌面浏览器优先。
- **工具与模型**：MCP Python SDK、Playwright MCP 官方 Chrome 扩展、PyMuPDF、OpenAI 兼容文本/Vision/Embedding 接口、百炼兼容 Reranker。
- **可选服务**：Docling、GROBID、MinerU、PaddleOCR，使用独立环境或服务，不随普通启动安装。

~~~text
ResearchPilot/
├─ researchpilot/
│  ├─ app.py                       # API、人工确认与运行生命周期
│  ├─ workflow.py                  # 外层调度、单篇子图与审核恢复
│  ├─ model.py / api_management.py  # 模型调用、加密配置、调用记录
│  ├─ sources.py / mcp_gateway.py / browser_files.py
│  ├─ documents.py / document_enrichment.py / parsers.py
│  ├─ chunking.py / retrieval.py / performance.py
│  ├─ storage.py / schema.py
│  └─ research_access.py / activity.py / report_export.py
├─ frontend/src/
├─ tests/                          # 隔离回归与接口合约测试
├─ examples/                       # 虚构教学 PDF 生成器
├─ optional-requirements/
├─ docs/
├─ .env.example
├─ requirements.txt
├─ start.ps1 / stop.ps1 / setup-parser.ps1
└─ data/                           # 本地生成，不提交
~~~

## 安装与启动

### 环境要求

- Windows 10/11、Python 3.11+、Node.js 22.12+、pnpm。
- 当前密钥持久化使用 Windows DPAPI；其他系统尚未适配完整密钥管理，不宣称跨平台完整可用。
- 常规流程不需要 Docker；GROBID 等工具按需部署。未配置模型可查看界面，不能执行真实研究。

~~~powershell
git clone https://github.com/zaochuanq1/ResearchPilot.git
cd ResearchPilot
Copy-Item .env.example .env
# 在 .env 或启动后的网页中填写自己的模型配置。
.\start.ps1 -Setup
~~~

-Setup 创建虚拟环境、安装Python依赖、按锁文件安装前端并构建。已配置的环境直接使用：

~~~powershell
.\start.ps1 -Background
.\start.ps1 -Status
.\stop.ps1
~~~

访问[本地工作台](http://127.0.0.1:8766)。重复启动复用已确认的本项目实例；停止只影响该应用，保留检查点，不关闭 Chrome 或 Docker。

如果本机策略阻止脚本，可手动执行等价步骤，不必修改全局策略：

~~~powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
pnpm.cmd --dir frontend install --frozen-lockfile
pnpm.cmd --dir frontend build
.\.venv\Scripts\python.exe -m researchpilot
~~~

前端开发：pnpm.cmd --dir frontend dev，Vite 将 /api 转发到8766后端。

### 模型与 API 配置

| 用途 | 配置 |
|---|---|
| 文本模型 | API管理的文本模型区域，填写HTTPS Base URL、实际模型ID与Key；要求兼容 /chat/completions 和JSON对象输出 |
| Qwen Vision | 独立Vision配置，支持图片与文字；地域地址和模型ID以控制台实际可用项为准 |
| Embedding | 独立兼容 /embeddings 服务；未配置使用BM25；曾实测 text-embedding-v4、1024维 |
| Reranker | 独立用途和Key，兼容 /reranks；新研究确认配置版本，不自动复制其他模型密钥 |
| 文献来源API | 文献来源页面配置；Elsevier Key仅能访问已授权内容，不能代替学校订阅 |

连接测试、研究分析、Vision、Embedding和Reranker可能产生费用，需用户配置并确认发送范围。网页保存的模型/来源Key使用DPAPI加密；.env 是用户自行维护的明文文件，必须留在本机。HTTP MCP令牌目前只存内存，重启需重填。具体环境变量见 [.env.example](.env.example)。

### MCP 与浏览器

- **Paper Search MCP**：独立部署 [openags/paper-search-mcp](https://github.com/openags/paper-search-mcp)。在MCP管理填写自己的命令/目录或HTTP服务，发现工具后显式启用；本仓库不打包第三方源码、环境或模型。
- **Browser MCP**：[Microsoft Playwright MCP](https://github.com/microsoft/playwright-mcp) 的 --extension --browser chrome 模式与[官方扩展](https://github.com/microsoft/playwright/tree/main/packages/extension)。用户手动登录并选择学术标签页；不接收学校密码、不导出Cookie、不自动处理验证码。
- **每次新研究**：选择来源→登录/连接检测→确认本次来源授权；凭证15分钟内有效、提交一次失效，已有网站登录可以复用。
- 全文先复用本地，再尝试开放来源/Paper MCP、Elsevier API，必要时使用授权标签页。完整PDF/XML/HTML均可，只有摘要/元数据不算全文，不绕过平台权限。

### 虚构样本体验

~~~powershell
.\.venv\Scripts\python.exe examples\create_sample.py
~~~

导入生成的 data/demo/synthetic-A.pdf 与 synthetic-B.pdf，再新建本地研究。数据明确为虚构；执行完整模型分析仍需自己的API配置，并可能产生费用。

## 测试与实际验证

~~~powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
pnpm.cmd --dir frontend build
~~~

最新本地检查：**89项后端测试通过，前端类型检查及生产构建通过**。测试使用临时数据库、确定性模型替身和MockTransport，验证证据边界、恢复、并发合并与接口协议，不等同于真实平台权限或模型质量测评。

既有开发记录另有真实知网单篇和三篇ANN研究，完成全文、解析、两级审核及引用回溯。详见[验证范围](docs/VALIDATION.md)。公开仓库不提供用户论文、数据库、真实API响应或私有报告。

## 已知限制与后续方向

- Browser依赖网站结构、登录与机构权限。新增知网书目字段适配尚待新一轮真实检索；ScienceDirect/Elsevier的真实机构全文权限未验收。
- Docling native已测，增强管线在原环境缺模型缓存；MinerU、OCR、表格和公式仅有少量样本验证，不保证跨页表格与复杂公式正确。
- 混合检索评测只覆盖单论文12道开发题；Reranker仅有合成文本连通性实测，没有真实论文质量基线。
- 并行速度对照使用人为等待的替身模型，不是真实API性能指标。用户本人完整新研究验收尚待完成。
- 当前为本地单用户工具，没有公网多租户隔离、账号体系和生产级任务队列。
- 后续优先独立论文集检索评价、真实故障恢复验证和解析质量抽查，保持证据回溯及人工确认。

## 许可与公开范围

本项目采用 [GNU AGPL v3（AGPL-3.0-only）](LICENSE)，版权声明见 [NOTICE](NOTICE)。仓库公开项目源码、无密钥配置示例、测试及合成演示素材，不分发第三方模型权重、论文全文或浏览器资料。依赖继续遵守各自许可；尤其PyMuPDF为AGPL-3.0或商业双重许可，详见[第三方许可说明](THIRD_PARTY_NOTICES.md)。修改、分发及对外提供网络服务时请遵守AGPL要求。
