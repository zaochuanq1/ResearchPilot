# 解析与检索增强说明

本轮沿用现有 Agent 和研究确认点。图表补解析在用户确认解析后执行；文献库也提供单篇补解析入口。历史论文文件、已保存报告及旧 Evidence ID 保留。

## 解析工具评估

本地已验收的中文 PDF 为可提取文字的数字版。实查 PyMuPDF 1.28.2 能找到 3 张嵌入图和 6 处表格；主要缺陷是文字按行分碎、部分无边框表格最左列落在检测框外、图片未自动进入后续分析。

| 工具 | 用途 | 本轮决定 |
| --- | --- | --- |
| PyMuPDF | 页面、文字坐标、嵌入图片、矢量图及原生表格 | 复用现有安装；补充上下文段落、图注匹配、表格同行标签和增量证据 |
| Docling 2.159.2 | 版面结构、表格和 OCR 管线 | 已安装；同一真实5页PDF的 native 管线成功，增强布局/表格管线缺模型缓存而失败，未下载 |
| GROBID 0.9.1-crf | 学术结构和书目信息解析服务 | 现有 Docker 服务实测HTTP200；中文样本有章节/坐标，但未提取出表格和参考文献链接 |
| MinerU 4.5.6 | 复杂版面、公式和表格 | 现有标准模型离线实测5页成功；适配4.x接口及0～1归一化坐标，保留表格合并格和公式 |
| PaddleOCR 3.8.0 | 扫描页面 OCR 与文字定位 | 显式复用本地 medium_det/rec，PaddlePaddle3.2.0；同一PDF首页栅格图识别61行及坐标，中英文均恢复 |

完整测试记录保存在本机 `data/validation/local-tools/TEST_REPORT.md`，包括失败、耗时、资源范围和模型调用量。成功调用不等于逐字准确率达标。

## 四个独立管理入口

系统设置分为工具、API、MCP、服务四个入口。工具管理展示安装路径、版本、Python环境、模型文件及独立真实测试结果，支持配置、依赖检测和指定论文单独测试。测试会增量保存证据，保留原件及历史编号；默认不自动启用所有解析工具。Docling可选择native或增强管线。

API管理复用加密配置并展示脱敏状态和调用记录；MCP管理沿用现有连接、授权、工具发现与调用记录。服务管理只读检查Docker Desktop、Engine、GROBID和默认本地Redis端口，可查看GROBID日志。Desktop登录状态没有核验时明确标记未检查，不从Engine/容器状态推断，也不读取或清理凭据。

自动解析按已启用配置选择一个主工具：扫描页优先PaddleOCR；复杂数字版优先MinerU，普通数字版优先Docling，用户显式主工具优先。工具失败沿用已有PyMuPDF结果并记录原因，不把回退当作该工具成功。GROBID可单独测试；不让所有工具自动重复解析整篇。

参考官方文档：[PyMuPDF 表格](https://pymupdf.readthedocs.io/en/latest/classes/page/tables.html)、[Docling 安装](https://docling-project.github.io/docling/getting_started/installation/)、[Docling 模型](https://docling-project.github.io/docling/faq/)、[GROBID 部署](https://grobid.readthedocs.io/en/latest/Grobid-docker/)、[MinerU](https://opendatalab.github.io/MinerU/quick_start/)、[PaddleOCR](https://www.paddleocr.ai/main/en/version3.x/installation.html)。

## Evidence 的来源边界

- 原始文字、表格单元格、图注为 `origin=source`。
- 视觉模型解读为 `origin=model_interpretation`，`verified=false`；引用弹窗明确标识并展示对应原图。
- 保存 Paper ID、原件 SHA-256（Document ID）、页码、坐标、图片 ID、图号和 Evidence ID。图号无法可靠匹配时保留缺项，不猜测。
- 表格保留原始单元格、空/合并单元格、表头和上下文。框外同行文字按原位置单独保存，不凭空补单元格。当前不声称解决所有跨页表格或复杂多层表头。
- 数值实验若只引用模型解读，程序 Reviewer 会退回；图中视觉估读不能作为原始测量值。
- 原文片段不会被新段落重编号。检索在有增强段落/表格的页面使用更完整的表示，原编号继续可回溯。
- 同一原件的图表提取和已完成的 Vision 分析可复用；失败项可单独重试。同一进程同一篇论文的并发补解析串行执行。

## PDF 正文切分参数（版面感知）

默认 `RESEARCHPILOT_CHUNK_SIZE=900`、`RESEARCHPILOT_CHUNK_OVERLAP=100`，在项目 `.env` 或进程环境变量中设置，重启生效；`GET /api/health` 的 `pdf_text_chunking` 返回实际设置。单位为 Python 字符（不是 token），Size 50–4000，Overlap 必须非负且小于 Size。无效配置在启动时明确报错。

- 原始 PyMuPDF Block 与增强正文使用相同的有界切分器：优先选靠近长度限制的句末/换行，其次空白，无法识别边界时硬切；每两个窗口严格重复指定字符数，不丢弃内部字符。即使单个 Block 超长，也不会突破 Size。
- 增强正文先按页、列和几何连续区域组合原始块，遇到可靠章节标题或垂直间距超过 20 时停止合并；重叠只发生在同组窗口内，不跨页/列/章节/明显空隙。证据 bbox 取实际相交原始 Block 的覆盖区域（非字符级精确框），记录 group、char_start、char_end、size、overlap 及策略版本。
- 不调整独立表格、Vision、XML/HTML 或可选解析器的专有切分方式。已有增强结果在下次解析/补解析时只重新生成正文窗口，沿用表格/图片资产；旧 Evidence ID、原文及坐标仍可直接引用，旧窗口标记 superseded，不进入新检索。新策略 ID 包含参数版本；相同策略复用缓存。没有启动时批量重建或付费 Embedding。

## Embedding 与混合检索

通过既有 API Management 增加 `purpose=embedding`，沿用 Windows DPAPI 加密存储、启停编辑删除及调用记录。与 Vision 配置相互独立。默认实验模型 `text-embedding-v4`、1024 维；接口地域和权限以用户实际服务为准。没有安装本地向量模型或新向量数据库。

- 使用 OpenAI 兼容 `/embeddings`，批次最多 10 条，验证索引顺序、数量、维度、有限数值和非零向量。
- SQLite 持久化向量，缓存标识包含端点、模型和维度；内容改变时清除该条旧向量。中断后仅补缺失项。
- BM25 与余弦向量召回使用同一论文范围与同一证据集，以 RRF（k=60）融合。保留显式 `keyword` 基线。
- 外部向量调用失败时降级到 `keyword_fallback`，响应和记录说明实际模式；不将降级结果当作混合成功。
- `/api/retrieval/search` 返回证据与检索诊断；支持独立 Reranker（下述显式启用）。

### Reranker（二阶段重排序）

新增独立 `purpose=reranker` API 配置，不覆盖文本、Vision 或 Embedding 设置。API Management 中选择 Reranker、模型 ID、当前地域 `/reranks` 兼容 Base URL 与 Key，然后测试。支持百炼 `qwen3-rerank` 或 `qwen3.7-text-rerank` 的扁平兼容请求与结果索引/相关性分数协议：[官方接口](https://help.aliyun.com/zh/model-studio/text-rerank-api)。`gte-rerank-v2` 原生 DashScope 协议不同，本次未接入；不要把普通文本模型、Embedding 或错误的兼容地址当作重排序器。此功能不自动复制其他模型密钥，不自动产生新付费调用。

- 查询先按同一 Evidence 语料 BM25 与向量召回，再 RRF（k=60），候选上限 30；重排序只接收查询及该范围内候选 `Fragment.text`，按本地索引映射回原 Evidence，最后取所需 Top-K；不改原文、坐标、ID 或模型解释属性。
- API 方式 `keyword`（本地基线）、`hybrid`（RRF 基线）、`hybrid_rerank`（显式调用）分别保留。研究任务仅当新建时用户确认当前已启用、已测试的 Reranker revision 才自动使用；旧任务或改配置后的恢复不自动把资料发往新服务。
- 每次查询最多一次重排序调用，无盲目重试，30个候选和100000个计入重复查询的字符为本地请求上限（不代表 Token 限额）；输入过大、超时、服务错误或索引/分数无效均保留 RRF 顺序并记录 `hybrid_rerank_fallback`。Embedding 失败仍降级 BM25，不冒充重排序完成。
- 返回 `rerank_candidate_ids`、`rerank_scores`、`rerank_status` 与实际检索模式；API Management 记录实际请求用量和失败类型，不保存原文、密钥或第三方错误消息。分数仅用于本次候选相对排序，不代表证据正确性。Reviewer 约束不变。
- 协议和完整检索流程使用隔离库 + MockTransport 验收。2026-12-28 20:48 经用户明确授权复用同一百炼工作空间的加密密钥，qwen3-rerank 对两条合成文本完成一次真实调用（HTTP 200、排序正确、66 total_tokens、1.469秒），当前已启用且通过连接检测；尚未测量真实论文的重排序命中率或成本基线。

### 已完成的真实实验

2026-12-28，用户授权复用本地加密百炼 Key。2 条真实测试返回 1024 维向量，HTTP 200，供应商返回总用量 15 tokens。

在昨天已验收的同一篇真实论文上，按原始表格位置标注 12 道问题（含术语改写），在增强后相同证据集比较：

| 方法 | Hit@5 | MRR@10 |
| --- | --- | --- |
| BM25 | 7/12（58.33%） | 0.4299 |
| BM25 + 向量 + RRF | 8/12（66.67%） | 0.5321 |

全部混合请求实际使用外部 Embedding，未发生降级。实验包含缓存构建和真实查询；这只是单论文、小规模开发验证，不能外推为通用检索性能。标注与结果保存在本地忽略目录 `data/hybrid_benchmark.json`，第一轮切片缺陷结果也保留。未将用户论文内容、证据文本或私有端点上传 Git。

## Elsevier API 验证边界

接口按官方 [ScienceDirect Search](https://dev.elsevier.com/documentation/ScienceDirectSearchAPI.wadl) 和 [Article Retrieval](https://dev.elsevier.com/documentation/ArticleRetrievalAPI.wadl) 实现：检索、DOI/PII 元数据、已有授权范围内的完整 XML 获取。摘要/元数据不足以被标记为全文。Key 放请求头，权限失败保留明确失败状态。

本轮代码合约测试覆盖正确端点、年份、元数据、完整 XML、摘要拒绝和 403。**这些为替身测试，不代表真实 Elsevier 权限已验证。当前本机 Elsevier Key 未配置，学校机构浏览器登录和真实全文访问等待用户后续测试。** Chrome 授权标签页操作、学校登录由用户控制；不自动使用独立 Chromium，也不绕过访问限制。

## 有界并行、Agent 检查点与定向修订

- `RESEARCHPILOT_PAPER_CONCURRENCY=2`（允许1–2），`RESEARCHPILOT_TEXT_CONCURRENCY=4`（允许1–4），可在 `.env` 设置，重启读取。`/api/health` 暴露执行策略。浏览器检索/全文获取、可选解析器、Vision 和共享 Retriever 的外部 Embedding/Reranker 查询仍按原串行边界运行，不并发争用授权标签页或解析器。单研究应用级互斥保持不变。
- LangGraph 外层调度 paper_batch，每篇独立 single 子图（prepare → analysis → synthesis → Reviewer → finish）；最多两个子图并行，同时最多四个单篇文本模型调用。SQLite BEGIN IMMEDIATE 按论文原子合并检查点、审计与结果，按用户选定的 parse_paper_ids 顺序汇总，全部执行结果收齐后才进入原有 partial-confirmation / comparison / synthesis。
- 成功的 Paper Analysis、Method & Data 输出各自立刻持久化，任务失败、取消、重启后仅执行缺失角色；单篇报告或 Reviewer 调用失败保留该阶段之前的结果，重试不重新生成它们。原文证据ID及内容指纹缓存保证复用同一证据，真的缺失/变化才重建。综合报告重试也复用完整已核实证据清单，避免再调用 Embedding/Reranker。旧检查点可从原始ID恢复引用；已通过论文不重解析。
- 单篇 Reviewer 采用明确字段目标 `paper_analysis.<field>`、`method_data.<field>`、`single_report.<field>`，缺失/歧义目标仍保守重跑两分析角色，明确单篇报告字段仅修报告，明确实验字段只修 Method & Data，再更新报告。精确字段修改通过程序合并保留未指明顶层字段；跨字段影响或泛化目标采用完整修订。每次仍进行完整独立审核，三次审核上限不变。科学审核退回与执行失败区分并保存历史，显式重试只处理失败论文。综合比较重试可接收 prior_comparison。
- `model_start/model_call` 以任务局部 paper_id 关联论文和角色，活动页展示每篇检查点和已保存角色；`paper_worker_elapsed/paper_batch_elapsed` 记录耗时和执行策略，不把累加模型耗时当实际 wall time。
- 68项后端回归（含7项专项：并行合并顺序、角色执行失败、取消重启、Reviewer失败、定向字段修复、综合证据复用、并发状态）与前端构建通过。三篇替身模型、每单篇模型调用人为等待0.35s，批次耗时3.782→2.579秒，单篇文本并发峰值2→4、论文峰值1→2，16次替身模型调用不变，3篇均通过。这是机制测试而非真实 API 性能基线；真实研究速度和费用仍待用户自主验收。
