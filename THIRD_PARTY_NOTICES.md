# 第三方依赖与素材说明

本仓库不附带第三方库源码、二进制、模型权重、用户论文或浏览器扩展安装包。依赖由用户安装，各自许可和版权声明以对应版本的上游发布物为准。

## 应用依赖

| 组件 | 许可 | 在项目中的用途 |
|---|---|---|
| FastAPI / Pydantic / LangGraph / MCP Python SDK | MIT | Web API、结构校验、工作流和MCP协议 |
| HTTPX / Uvicorn / python-dotenv | BSD-3-Clause | HTTP客户端、服务启动和环境配置 |
| python-multipart / Playwright | Apache-2.0 | 文件上传、受控浏览器操作 |
| PyMuPDF | AGPL-3.0 或 Artifex 商业许可 | PDF读取、文本/图片/表格与位置提取 |
| Vue / Vite / vue-tsc | MIT | 前端界面、构建与类型检查 |
| TypeScript | Apache-2.0 | 前端类型系统 |

**PyMuPDF不是宽松许可依赖。** 当前仓库仅声明安装依赖，没有重新分发该库。将本项目与PyMuPDF组合使用、修改、对外提供网络服务或再分发时，应评估AGPL要求；若不能满足，应向Artifex确认合适的商业授权。公开GitHub仓库本身不代替许可合规判断。

官方说明：[PyMuPDF许可](https://pymupdf.readthedocs.io/en/latest/about.html#license-and-copyright)、[Artifex许可](https://artifex.com/licensing/)。

## 可选工具与外部服务

- Docling、GROBID、MinerU、PaddleOCR、Paper Search MCP和Microsoft Playwright MCP由用户独立安装；各代码许可、模型许可、外部数据条款需分别检查，不能从代码许可推断模型或论文可再分发。
- 模型API、OpenAlex、Crossref、DOAJ、Elsevier和知网遵循服务商授权、配额与数据使用规则。网站访问和学校订阅不自动授予公开上传全文的权利。
- 仓库的optional-requirements仅声明依赖，没有包含解析模型文件；用户下载的模型留在本机。

## 演示素材

- docs/images中的截图来自本项目隔离演示环境，内容由examples/create_sample.py及合成演示记录产生。
- 演示文字和数值明确为虚构，不包含外部论文图表、人物照片、账号或真实研究结果。
- 界面图标使用项目内SVG路径；未打包商业图标库或外部字体。字体由操作系统提供。

本项目源代码采用GNU AGPL v3（AGPL-3.0-only），完整文本见[LICENSE](LICENSE)，项目版权声明见[NOTICE](NOTICE)。第三方依赖保留各自许可；未明确授权的第三方内容不在本次公开范围内。
