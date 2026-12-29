import asyncio
import json
import logging
import os
from uuid import uuid4
from uuid import UUID
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
import httpx

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .documents import MAX_PDF_BYTES, PDFError, save_pdf
from .model import ModelError, ResearchModel
from .mcp_gateway import MCPConnection, MCPGateway, browser_mode
from .retrieval import Retriever
from .schema import Paper, PaperSelection, Plan, StudyRequest, SearchProvider, now, Comparison, Report, Audit
from .settings import MODEL_PRESETS, Settings, connection_url
from .sources import ToolRouter, source_modes, SourceUnavailable
from .storage import Store
from .workflow import StudyWorkflow
from .api_management import APIConnection, APIManagement
from .chunking import ChunkPolicy
from .performance import ExecutionPolicy, model_paper_id
from .documents import connection_test_image, analyze_figure
from .document_enrichment import enrich_pdf
from .parsers import ParserGateway, ParserConfiguration, Engine
from .local_services import service_status,service_logs,tool_inventory
from .research_access import ResearchAccess
from .activity import activity
from .report_export import full_markdown

WAITING = {"waiting_plan", "waiting_papers", "waiting_parse", "waiting_review"}
TERMINAL = {"approved", "review_failed", "needs_full_text", "no_relevant_papers", "sources_unavailable", "error", "cancelled", "interrupted"}
log = logging.getLogger(__name__)


class ModelConnection(BaseModel):
    provider: Literal["deepseek", "openai", "compatible"]
    base_url: str = ""
    model: str = ""
    api_key: SecretStr = SecretStr("")


class SourceConnection(BaseModel):
    provider: Literal["sciencedirect", "cnki", "openalex"]
    url: str = ""
    tool: str = ""
    token: SecretStr = SecretStr("")


class ConnectionCheck(BaseModel):
    ok: bool


class MCPToolToggle(BaseModel):
    name: str
    enabled: bool


class MCPServerToggle(BaseModel):
    enabled: bool


class BrowserLogin(BaseModel):
    provider: Literal["sciencedirect", "cnki"]


class FigureRequest(BaseModel):
    connection_id: str
    page: int = Field(ge=1)
    bbox: tuple[float, float, float, float] | None = None


class EnrichmentRequest(BaseModel):
    connection_id: str | None = None
    analyze_figures: bool = True


class RetrievalRequest(BaseModel):
    query: str = Field(min_length=1,max_length=4000)
    paper_ids: list[str] = Field(min_length=1,max_length=12)
    mode: Literal['keyword','hybrid','hybrid_rerank'] = 'hybrid'
    limit: int = Field(default=10,ge=1,le=30)


class ParserRequest(BaseModel):
    engine: Engine
    pages: list[int] | None = Field(default=None,max_length=250)


class ToolTestRequest(BaseModel):
    paper_id: str


class SourceInitialization(BaseModel):
    provider: SearchProvider
    open_login: bool = True


class ReportDraft(BaseModel):
    content: str = Field(min_length=1, max_length=200000)
    request_id: UUID | None = None


class AccessConfirmation(BaseModel):
    providers: list[SearchProvider] = Field(default_factory=list,max_length=7)
    confirmed: bool = False
    connection_version: int


class FullTextRetry(BaseModel):
    channel: Literal['auto', 'browser'] = 'auto'


class PlanEdit(Plan):
    questions: list[str] = Field(min_length=1,max_length=12)
    queries: list[str] = Field(min_length=1,max_length=12)
    inclusion: list[str] = Field(min_length=1,max_length=20)
    exclusion: list[str] = Field(default_factory=list,max_length=20)
    scope: str = Field(default='',max_length=4000)


class StopRequest(BaseModel):
    instance_id: str
    cancel_running: bool = False


def create_app(settings: Settings | None = None, model=None, router=None) -> FastAPI:
    settings = settings or Settings.from_env()
    chunk_policy = ChunkPolicy.from_env()
    execution_policy = ExecutionPolicy.from_env()
    store = Store(settings.data)
    gateway = MCPGateway(store)
    api_management = APIManagement(store, settings)
    parser_gateway = ParserGateway(store)
    settings = api_management.restore_runtime()
    connection_version = api_management.runtime_version
    jobs: dict[str, asyncio.Task] = {}
    model_slot = asyncio.Semaphore(1)
    research_access=ResearchAccess()
    instance_id=uuid4().hex

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        store.recover_studies()
        yield
        tasks = list(jobs.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await gateway.close()

    app = FastAPI(title="ResearchPilot", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    @app.middleware("http")
    async def local_origin(request: Request, call_next):
        origin = request.headers.get("origin")
        safe_origins = {"http://127.0.0.1:8766", "http://localhost:8766", "http://127.0.0.1:5173", "http://localhost:5173"}
        safe_origins.add(str(request.base_url).rstrip('/'))
        if request.method not in {"GET", "HEAD", "OPTIONS"} and origin and origin not in safe_origins:
            return JSONResponse({"detail": "仅允许本地工作台提交请求。"}, status_code=403)
        return await call_next(request)

    @app.get("/api/health")
    async def health():
        model_configured = bool(settings.model_url and settings.model and settings.api_key)
        reranker = api_management.reranker_config()
        return {"status": "ok", "model_configured": model_configured,
                "model_name": settings.model if model_configured else "",
                "model_host": urlsplit(settings.model_url).hostname if model_configured else "",
                "connection_version": connection_version,
                "execution_policy": {"paper_concurrency":execution_policy.paper_concurrency,"text_concurrency":execution_policy.text_concurrency},
                "pdf_text_chunking": {"size": chunk_policy.size, "overlap": chunk_policy.overlap,
                                      "unit": "characters", "policy": chunk_policy.signature},
                "embedding_configured": bool(settings.embedding_url and settings.embedding_model) or any(c['purpose']=='embedding' and c['enabled'] for c in api_management.connections()),
                "reranker_configured": bool(reranker),
                "reranker": {"model":reranker["model"], "host":urlsplit(reranker["base_url"]).hostname,
                             "revision":reranker["revision"]} if reranker else None,
                "mcp_configured": bool(settings.mcp_url and settings.mcp_tool),
                "openalex_key_configured": bool(settings.openalex_key), "elsevier_key_configured": bool(settings.elsevier_key),
                "source_modes": source_modes(settings, gateway)}

    @app.get('/api/instance')
    async def instance():
        return {'project':'ResearchPilot','root':str(Path(__file__).resolve().parents[1]),'pid':os.getpid(),'instance_id':instance_id}

    @app.post('/api/runtime/stop')
    async def stop_runtime(payload: StopRequest):
        shutdown=getattr(app.state,'request_shutdown',None)
        if payload.instance_id!=instance_id or shutdown is None:
            raise HTTPException(409,'实例不匹配，或该服务不是通过统一入口启动。')
        running=[task for task in jobs.values() if not task.done()]
        if running and not payload.cancel_running:raise HTTPException(409,'仍有研究执行中，请先取消并保存。')
        for task in running:task.cancel()
        await asyncio.gather(*running,return_exceptions=True)
        asyncio.get_running_loop().call_later(.4,shutdown)
        return {'stopping':True,'cancelled_tasks':len(running),'message':'检查点已保留，仅停止本ResearchPilot实例。'}

    @app.get('/api/system/status')
    async def system_status():
        with store.connect() as db:db.execute('SELECT 1').fetchone()
        return {'api':'正常','frontend':'正常' if (Path(__file__).resolve().parents[1]/'frontend/dist/index.html').is_file() else '未构建',
            'database':'正常','model':await health(),'apis':[{k:c.get(k) for k in ['purpose','model','enabled','status','last_test']} for c in api_management.connections()],
            'mcp':[{'id':s['id'],'name':s['config']['name'],'purpose':s['config'].get('purpose'),'enabled':s['config']['enabled'],
                'last_test_status':s['status'],'tools':len(s['tools']),
                'browser':gateway.browser_status(s['id']) if s['config'].get('purpose')=='browser' else None} for s in gateway.servers()],
            'parsers':[{'engine':c['engine'],'enabled':c['enabled'],'primary':c['primary']} for c in parser_gateway.configs()]}

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError):
        if request.url.path.startswith(("/api/connections/", "/api/mcp/")):
            return JSONResponse({"detail": "连接配置格式无效。"}, status_code=422)
        return await request_validation_exception_handler(request, error)

    def save_runtime(updated: Settings):
        nonlocal settings, connection_version
        api_management.save_runtime(updated, connection_version + 1)
        settings = updated
        connection_version += 1

    @app.get("/api/sources/status")
    async def sources_status():
        return ToolRouter(settings, gateway).source_states()

    @app.get('/api/sources/sciencedirect/metadata')
    async def elsevier_metadata(doi: str = '', pii: str = ''):
        try:
            paper = await ToolRouter(settings, gateway).elsevier_metadata(doi,pii)
            return {'paper':paper,'full_text_verified':False,'message':'仅获取元数据，不代表拥有全文权限。'}
        except httpx.HTTPStatusError as error:
            raise HTTPException(502,f'Elsevier API 返回 HTTP {error.response.status_code}，未确认全文权限。') from error
        except (ValueError,httpx.RequestError) as error:
            raise HTTPException(422 if isinstance(error,SourceUnavailable) else 502,'Elsevier 元数据获取失败，请检查 Key、标识符和网络。') from error

    @app.post("/api/sources/initialize")
    async def initialize_source(payload: SourceInitialization):
        return await ToolRouter(settings, gateway).initialize(payload.provider, payload.open_login)

    @app.post('/api/research-access')
    async def confirm_research_access(payload: AccessConfirmation):
        if not payload.confirmed or payload.connection_version!=connection_version:
            raise HTTPException(409,'请确认当前配置下本次研究的来源授权。')
        tools=ToolRouter(settings,gateway)
        states=tools.source_states()
        for provider in set(payload.providers):
            if source_modes(settings,gateway).get(provider)=='browser':
                states[provider]=await tools.initialize(provider,False)
            if not states.get(provider,{}).get('ready'):
                raise HTTPException(409,f'{provider} 尚未就绪，请先授权、手动登录并检测连接。')
        return research_access.issue(payload.providers,connection_version,
            {p:tools.source_fingerprint(p) for p in set(payload.providers)})

    @app.put("/api/connections/model")
    async def configure_model(payload: ModelConnection):
        nonlocal settings, connection_version
        base_url, default_model = MODEL_PRESETS.get(payload.provider, (payload.base_url, ""))
        try:
            base_url = connection_url(base_url)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        name = payload.model.strip() or default_model
        key = payload.api_key.get_secret_value().strip()
        if not name or not key:
            raise HTTPException(422, "请填写模型标识和 API Key。")
        save_runtime(replace(settings, model_url=base_url, model=name, api_key=key))
        return await health()

    @app.post("/api/connections/model/test")
    async def test_model():
        active = settings
        if not (active.model_url and active.model and active.api_key):
            raise HTTPException(409, "请先配置模型和 API Key。")
        try:
            connection_url(active.model_url)
            checked = await ResearchModel(active).ask("连接测试", "只返回 JSON 对象 {\"ok\": true}。",
                                                      {"test": "ResearchPilot connection"}, ConnectionCheck)
        except (ValueError, ModelError) as error:
            raise HTTPException(502, str(error)) from error
        if not checked.ok:
            raise HTTPException(502, "模型未通过 JSON 返回检查。")
        return {"ok": True}

    @app.put("/api/connections/source")
    async def configure_source(payload: SourceConnection):
        nonlocal settings, connection_version
        token = payload.token.get_secret_value().strip()
        if payload.provider == "sciencedirect":
            if not token:
                raise HTTPException(422, "请填写 Elsevier API Key。")
            updated = replace(settings, elsevier_key=token)
        elif payload.provider == "openalex":
            updated = replace(settings, openalex_key=token)
        else:
            try:
                url = connection_url(payload.url, local_mcp=True)
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
            if not payload.tool.strip():
                raise HTTPException(422, "请填写已授权的 MCP 工具名。")
            updated = replace(settings, mcp_url=url, mcp_tool=payload.tool.strip(), mcp_source="cnki", mcp_token=token)
        save_runtime(updated)
        return await health()

    @app.get("/api/connections/apis")
    async def api_connections():
        return api_management.connections()

    @app.post("/api/connections/apis", status_code=201)
    async def add_api(payload: APIConnection):
        try:
            return api_management.save(payload)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.put("/api/connections/apis/{connection_id}")
    async def edit_api(connection_id: str, payload: APIConnection):
        try:
            return api_management.save(payload, connection_id)
        except KeyError as error:
            raise HTTPException(404, "未找到 API 配置。") from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.patch("/api/connections/apis/{connection_id}")
    async def toggle_api(connection_id: str, payload: MCPServerToggle):
        try:
            return api_management.toggle(connection_id, payload.enabled)
        except KeyError as error:
            raise HTTPException(404, "未找到 API 配置。") from error

    @app.delete("/api/connections/apis/{connection_id}")
    async def delete_api(connection_id: str):
        try:
            api_management.delete(connection_id)
            return {"deleted": True}
        except KeyError as error:
            raise HTTPException(404, "未找到 API 配置。") from error

    @app.get("/api/connections/apis/{connection_id}/calls")
    async def api_calls(connection_id: str):
        try:
            return api_management.calls(connection_id)
        except KeyError as error:
            raise HTTPException(404, "未找到 API 配置。") from error

    @app.post("/api/connections/apis/{connection_id}/test")
    async def test_api(connection_id: str):
        config = None
        try:
            config = api_management.connection(connection_id)
            if config['purpose']=='embedding':
                vectors = await api_management.gateway(connection_id).embed(['电絮凝去除水中污染物','Removal of contaminants by electrocoagulation'], config.get('dimensions'))
                message = f'真实 Embedding 请求通过：2 条输入、{len(vectors[0])} 维。'
            elif config['purpose']=='reranker':
                ranks = await api_management.gateway(connection_id).rerank(
                    '电絮凝如何去除水中污染物？', ['量子计算研究量子态。','电絮凝通过金属氢氧化物絮体去除水中污染物。'], 2)
                if ranks[0][0] != 1:
                    raise ModelError('重排序接口返回了结果，但相关性样例未正确排序。')
                message = '真实 Reranker 请求通过：两条候选及相关性排序正确。'
            else:
                answer = await api_management.gateway(connection_id).describe_image(
                    connection_test_image(), "图片中的色块是什么颜色？只回答颜色名称。")
                if "蓝" not in answer and "blue" not in answer.lower():
                    raise ModelError("模型未正确识别蓝色色块，请检查该模型是否支持图片输入。")
                message = "图片与文本输入测试通过。"
            api_management.record_test(config, True, message)
            return {"ok": True}
        except KeyError as error:
            raise HTTPException(404, "未找到 API 配置。") from error
        except (ValueError, ModelError) as error:
            if config:
                api_management.record_test(config, False, str(error))
            raise HTTPException(502, str(error)) from error

    @app.get("/api/papers")
    async def list_papers() -> list[Paper]:
        return store.papers()

    @app.get("/api/mcp/servers")
    async def mcp_servers():
        return gateway.servers()

    @app.post("/api/mcp/servers", status_code=201)
    async def add_mcp(payload: MCPConnection):
        return gateway.configure(payload)

    @app.put("/api/mcp/servers/{server_id}")
    async def update_mcp(server_id: str, payload: MCPConnection):
        try:
            gateway.server(server_id)
            await gateway.close(server_id)
            return gateway.configure(payload, server_id)
        except KeyError as error:
            raise HTTPException(404, "未找到 MCP 服务。") from error

    @app.patch("/api/mcp/servers/{server_id}")
    async def toggle_mcp(server_id: str, payload: MCPServerToggle):
        try:
            server = gateway.server(server_id)
            await gateway.close(server_id)
            server["config"]["enabled"] = payload.enabled
            return gateway.persist(server)
        except KeyError as error:
            raise HTTPException(404, "未找到 MCP 服务。") from error

    @app.post("/api/mcp/servers/{server_id}/discover")
    async def discover_mcp(server_id: str):
        try:
            return await gateway.discover(server_id)
        except KeyError as error:
            raise HTTPException(404, "未找到 MCP 服务。") from error
        except ValueError as error:
            raise HTTPException(502, str(error)) from error

    @app.patch("/api/mcp/servers/{server_id}/tools")
    async def toggle_mcp_tool(server_id: str, payload: MCPToolToggle):
        try:
            return gateway.toggle_tool(server_id, payload.name, payload.enabled)
        except KeyError as error:
            raise HTTPException(404, "未找到 MCP 服务或工具。") from error

    @app.post("/api/mcp/servers/{server_id}/browser-use-extension", status_code=201)
    async def create_browser_extension(server_id: str):
        try:
            source = gateway.server(server_id)["config"]
        except KeyError as error:
            raise HTTPException(404, "未找到原 Browser MCP。") from error
        if source.get("purpose") != "browser" or source.get("transport") != "stdio":
            raise HTTPException(409, "请选择已安装的本机 Playwright MCP。")
        existing = next((server for server in gateway.servers() if server["config"].get("purpose") == "browser" and browser_mode(server) == "extension"), None)
        if existing:
            return existing
        prefix = []
        for arg in source.get("args", []):
            if arg.startswith("--"):
                break
            prefix.append(arg)
        if not prefix:
            raise HTTPException(409, "无法识别现有 Playwright MCP 启动入口。")
        return gateway.configure(MCPConnection(name="ResearchPilot · Chrome 官方扩展", purpose="browser",
            browser_mode="extension", command=source["command"], args=prefix + ["--extension", "--browser", "chrome",
              "--session-name", "ResearchPilot", "--cdp-timeout", "120000", "--output-dir", str(store.directory / "browser-downloads")],
            cwd=source.get("cwd", ""), transport="stdio", keep_alive=True, timeout_seconds=180))

    @app.get("/api/mcp/servers/{server_id}/browser-status")
    async def browser_status(server_id: str):
        try:
            return gateway.browser_status(server_id)
        except (KeyError, ValueError) as error:
            raise HTTPException(404, "未找到浏览器 MCP。") from error

    @app.post("/api/mcp/servers/{server_id}/browser-connect")
    async def browser_connect(server_id: str):
        try:
            return await gateway.connect_browser(server_id)
        except KeyError as error:
            raise HTTPException(404, "未找到浏览器 MCP。") from error
        except ValueError as error:
            raise HTTPException(409, str(error)) from error

    @app.post("/api/mcp/servers/{server_id}/browser-disconnect")
    async def browser_disconnect(server_id: str):
        try:
            if any(not task.done() for task in jobs.values()):
                raise HTTPException(409,'仍有研究执行中，请等待完成或先取消任务，再更换浏览器授权。')
            if browser_mode(gateway.server(server_id)) != "extension":
                raise HTTPException(409, "独立浏览器保留原连接，不在这里断开。")
            await gateway.close(server_id)
            return gateway.browser_status(server_id)
        except KeyError as error:
            raise HTTPException(404, "未找到浏览器 MCP。") from error

    @app.post("/api/mcp/servers/{server_id}/browser-login")
    async def open_browser_login(server_id: str, payload: BrowserLogin):
        try:
            server = gateway.server(server_id)
            if server["config"].get("purpose") != "browser" or not server["config"].get("keep_alive"):
                raise HTTPException(409, "请将服务用途设为浏览器，并启用保持连接。")
            if browser_mode(server) == "extension":
                raise HTTPException(409, "请在 Chrome 手动打开并登录网站，再连接并授权该标签页。")
            url = {"sciencedirect": "https://www.sciencedirect.com/", "cnki": "https://www.cnki.net/"}[payload.provider]
            await gateway.call(server_id, "browser_navigate", {"url": url})
            return {"opened": True}
        except KeyError as error:
            raise HTTPException(404, "未找到浏览器 MCP 服务。") from error
        except ValueError as error:
            raise HTTPException(502, str(error)) from error

    @app.post("/api/papers", status_code=201)
    async def upload_paper(file: UploadFile = File(...)) -> Paper:
        try:
            content = await file.read(MAX_PDF_BYTES + 1)
            return await asyncio.to_thread(save_pdf, store, content, file.filename or "论文.pdf")
        except PDFError as error:
            raise HTTPException(422, str(error)) from error
        finally:
            await file.close()

    @app.get("/api/papers/{paper_id}/pdf")
    async def paper_pdf(paper_id: str):
        record = store.paper(paper_id)
        path = store.files / f"{paper_id}.pdf"
        if record is None or not path.is_file():
            raise HTTPException(404, "未保存该论文全文。")
        return FileResponse(path, media_type="application/pdf", headers={"X-Content-Type-Options": "nosniff"})

    @app.get("/api/papers/{paper_id}/source")
    async def paper_source(paper_id: str):
        from html import escape
        paper = store.paper(paper_id)
        if paper is None:
            raise HTTPException(404, "未找到论文。")
        path = store.files / f"{paper_id}.{paper.full_text_format}"
        if not path.is_file():
            raise HTTPException(404, "未保存该论文全文。")
        if paper.full_text_format == "pdf":
            return FileResponse(path, media_type="application/pdf")
        fragments = store.fragments([paper_id])
        body = "".join(f'<section id="{escape(fragment.id)}"><h2>{escape(fragment.section)} · {escape(fragment.locator)}</h2><pre>{escape(fragment.text)}</pre></section>' for fragment, _, _ in fragments)
        html = '<!doctype html><meta charset="utf-8"><style>body{font:15px/1.7 sans-serif;max-width:1000px;margin:32px auto;padding:20px}pre{white-space:pre-wrap}section{padding:16px;border-bottom:1px solid #ddd}section:target{background:#fff6cd}h2{font-size:15px}</style>' + f'<h1>{escape(paper.title)}</h1><p>{paper.full_text_format.upper()} 正文 · 按章节与元素定位</p>' + body
        return HTMLResponse(html, headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"})

    @app.get("/api/evidence/{evidence_id}")
    async def evidence_by_id(evidence_id: str):
        fragment = store.fragment(evidence_id)
        if fragment is None:
            raise HTTPException(404, "未找到该条原文证据。")
        return fragment

    @app.get("/api/papers/{paper_id}/evidence")
    async def evidence(paper_id: str):
        if store.paper(paper_id) is None:
            raise HTTPException(404, "未找到论文。")
        return [fragment for fragment, _, _ in store.fragments([paper_id])]

    @app.get('/api/papers/{paper_id}/inspection')
    async def inspect_paper(paper_id: str):
        paper=store.paper(paper_id)
        if not paper:raise HTTPException(404,'未找到论文。')
        def inspect():
            import hashlib
            from collections import Counter
            import pymupdf
            path=store.files/f'{paper_id}.{paper.full_text_format}'
            file={'exists':path.is_file(),'format':paper.full_text_format}
            if path.is_file():
                file.update(bytes=path.stat().st_size,sha256=hashlib.sha256(path.read_bytes()).hexdigest())
                if paper.full_text_format=='pdf':
                    with pymupdf.open(path) as pdf:file['pages']=len(pdf)
            fragments=[f for f,_,_ in store.fragments([paper_id])]
            return {'paper':paper.model_dump(),'file':file,'evidence_count':len(fragments),
                'kinds':dict(Counter(f.kind for f in fragments)),
                'formula_count':sum(f.metadata.get('mineru_type')=='equation' for f in fragments),
                'assets':store.enrichment(paper_id),'parser_runs':parser_gateway.runs(paper_id)}
        return await asyncio.to_thread(inspect)

    @app.post("/api/papers/{paper_id}/figures/analyze", status_code=201)
    async def figure_analysis(paper_id: str, payload: FigureRequest):
        try:
            return await analyze_figure(store, api_management, paper_id, payload.page, payload.bbox, payload.connection_id)
        except KeyError as error:
            raise HTTPException(404, "未找到视觉模型配置。") from error
        except PDFError as error:
            raise HTTPException(422, str(error)) from error
        except (ValueError, ModelError) as error:
            raise HTTPException(502, str(error)) from error

    @app.get('/api/papers/{paper_id}/assets')
    async def document_assets(paper_id: str):
        if not store.paper(paper_id):
            raise HTTPException(404,'未找到论文。')
        return store.enrichment(paper_id)

    @app.get('/api/parsers')
    async def parser_configs():
        return parser_gateway.configs()

    @app.get('/api/tools')
    async def tools_inventory():
        return await asyncio.to_thread(tool_inventory,store,parser_gateway)

    @app.post('/api/tools/pymupdf/test')
    async def test_pymupdf(payload: ToolTestRequest):
        if store.paper(payload.paper_id) is None:raise HTTPException(404,'未找到论文。')
        def test():
            import time
            import pymupdf
            started=time.monotonic()
            with pymupdf.open(store.files/f'{payload.paper_id}.pdf') as pdf:
                return {'ok':True,'pages':len(pdf),'characters':sum(len(p.get_text()) for p in pdf),'elapsed_ms':round((time.monotonic()-started)*1000)}
        try:return await asyncio.to_thread(test)
        except (ValueError,OSError,RuntimeError) as error:raise HTTPException(422,'PDF 基础读取测试失败。') from error

    @app.get('/api/services')
    async def services_inventory():
        return await service_status()

    @app.get('/api/services/{service}/logs')
    async def logs_for_service(service: str):
        try:return await service_logs(service)
        except (ValueError,OSError,TimeoutError) as error:raise HTTPException(502,'无法读取指定服务的日志。') from error

    @app.get('/api/connections/model')
    async def text_model_configuration():
        return {'base_url':settings.model_url,'model':settings.model,'key_configured':bool(settings.api_key)}

    @app.get('/api/connections/model/calls')
    async def text_model_calls():
        with store.connect() as db:
            rows=db.execute("SELECT created,message FROM events WHERE step='model_call' ORDER BY id DESC LIMIT 50").fetchall()
        result=[]
        for row in rows:
            try:record=json.loads(row['message'])
            except ValueError:continue
            result.append({'at':row['created'],**{k:v for k,v in record.items() if k in {'role','model','ok','usage','elapsed_ms','http_status','error_kind','finish_reason','event'}}})
        return result

    @app.put('/api/parsers/{engine}')
    async def configure_parser(engine: Engine,payload: ParserConfiguration):
        return parser_gateway.save(engine,payload)

    @app.post('/api/parsers/{engine}/probe')
    async def probe_parser(engine: Engine):
        return await parser_gateway.probe(engine)

    @app.get('/api/papers/{paper_id}/parser-runs')
    async def parser_runs(paper_id: str):
        return parser_gateway.runs(paper_id)

    @app.post('/api/papers/{paper_id}/parse-with')
    async def parse_with(paper_id: str,payload: ParserRequest):
        try:
            result=await parser_gateway.parse(paper_id,payload.engine,payload.pages)
            if not result['ok']: raise HTTPException(502,result.get('error','解析未完成。'))
            return result
        except ValueError as error:
            raise HTTPException(422,str(error)) from error

    @app.post('/api/papers/{paper_id}/enrich')
    async def enrich_document(paper_id: str, payload: EnrichmentRequest):
        try:
            return await enrich_pdf(store,paper_id,api_management,payload.connection_id,payload.analyze_figures)
        except (ValueError,OSError) as error:
            raise HTTPException(422,'图表补解析失败，请检查全文文件和视觉配置。') from error

    @app.post('/api/retrieval/search')
    async def retrieve_evidence(payload: RetrievalRequest):
        if any(store.paper(i) is None for i in payload.paper_ids):
            raise HTTPException(404,'未找到所选论文。')
        reranker = api_management.reranker_config() if payload.mode=='hybrid_rerank' else None
        retriever = Retriever(store, settings, api_management, reranker_revision=reranker['revision'] if reranker else None)
        hits = await retriever.find(payload.query,payload.paper_ids,payload.limit,payload.mode)
        return {'evidence':hits,'diagnostics':retriever.diagnostics}

    @app.get("/api/papers/{paper_id}/figures")
    async def figure_records(paper_id: str):
        if store.paper(paper_id) is None:
            raise HTTPException(404, "未找到论文。")
        with store.connect() as db:
            rows = db.execute("SELECT payload FROM figure_analyses WHERE paper_id=? ORDER BY rowid", (paper_id,)).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    @app.get("/api/papers/{paper_id}/figures/{image_id}")
    async def figure_image(paper_id: str, image_id: str):
        records = await figure_records(paper_id)
        record = next((record for record in records if record["image_id"] == image_id), None)
        if record is None:
            assets = store.enrichment(paper_id) or {}
            record = next((f for f in assets.get('figures',[]) if f['image_id']==image_id),None)
        if record is None:
            raise HTTPException(404, "未找到原文图像。")
        path = store.directory / "figures" / f'{record["image_id"]}.png'
        if not path.is_file():
            raise HTTPException(404, "原文图像文件缺失。")
        return FileResponse(path, media_type="image/png", headers={"X-Content-Type-Options": "nosniff"})

    async def run(study_id: str, payload: StudyRequest, active_settings: Settings, stage: str):
        try:
            async with model_slot:
                store.update_study(study_id, status="running")
                workflow = StudyWorkflow(store, study_id, payload, model or ResearchModel(active_settings,
                    recorder=lambda record: store.event(study_id, "model_call", json.dumps({**record,'paper_id':model_paper_id.get()}, ensure_ascii=False)),
                    started_recorder=lambda record:store.event(study_id,'model_start',json.dumps({**record,'paper_id':model_paper_id.get()},ensure_ascii=False))),
                                         router or ToolRouter(active_settings, gateway), Retriever(store, active_settings, api_management, reranker_revision=payload.reranker_revision if payload.external_consent else None), lambda: False, api_management if model is None else None, parser_gateway if model is None else None)
                result = store.study(study_id)["result"]
                if stage == "plan":
                    await workflow.plan({})
                    status, message = "waiting_plan", "研究计划已保存，等待确认。"
                elif stage == "search":
                    found = await workflow.search({"plan": Plan.model_validate(result["plan"])})
                    status = "waiting_papers" if found["papers"] else "no_relevant_papers"
                    message = "初筛完成，请确认纳入论文。" if found["papers"] else "未找到论文，请调整检索条件。"
                elif stage == "acquire":
                    await workflow.acquire(result["included_paper_ids"], result.get('fulltext_channel', 'auto'))
                    status, message = "waiting_parse", "全文获取结束，请查看获取结果并选择解析对象。"
                else:
                    completed = result.get("paper_analyses", [])
                    if stage == "report":
                        # Explicit final-report retry never re-parses or re-analyzes existing papers.
                        papers = []
                        if not any(row["approved"] for row in completed):
                            raise ModelError("没有通过审核的单篇报告，不能重试综合报告。")
                    else:
                        recorded_ids = {row["paper_id"] for row in completed}
                        # Do not re-parse already completed/approved papers on resume or failed-paper retry.
                        papers = await workflow.parse([pid for pid in result["parse_paper_ids"] if pid not in recorded_ids])
                        parsed_ids = {paper.id for paper in papers}
                        for paper_id in result["parse_paper_ids"]:
                            if paper_id not in parsed_ids and paper_id not in recorded_ids:
                                paper = store.paper(paper_id)
                                completed.append({"paper_id": paper_id, "title": paper.title, "approved": False,
                                                  "error": paper.full_text_note, "analysis": {
                                                      "background": "", "methods": "", "claims": [], "experiments": [],
                                                      "limitations": [paper.full_text_note]}})
                    store.update_study(study_id, paper_analyses=completed)
                    completed_ids = {row["paper_id"] for row in completed}
                    approved_ids = [row["paper_id"] for row in completed if row["approved"]]
                    pending = [paper for paper in papers if paper.id not in completed_ids]
                    evidence = [fragment for fragment, _, _ in store.fragments(approved_ids)]
                    state = {"plan": Plan.model_validate(result["plan"]), "papers": pending,
                             "coverage": result.get("coverage", []), "paper_index": 0, "paper_version": 0,
                             "paper_analyses": completed, "accepted_evidence": evidence, "audit_log": result.get("audit_log", []),
                             "allow_partial": result.get("allow_partial", False),
                             "report_version": result.get("report_version", 0), "report_retry_cycle": result.get("report_retry_cycle", 0), "no_analysis_reason": "needs_full_text",
                             "resume_node": result.get("resume_node", "")}
                    for key, schema in [("comparison", Comparison), ("report", Report), ("report_audit", Audit)]:
                        if result.get(key):
                            state[key] = schema.model_validate(result[key])
                    output = await workflow.build().ainvoke(state, config={"recursion_limit": 220})
                    status, message = output["status"], "分析结果已保存。"
                store.update_study(study_id, status=status)
                store.event(study_id, status, message)
        except asyncio.CancelledError:
            store.update_study(study_id, status="cancelled")
            store.event(study_id, "cancelled", "研究已取消，已有结果已保留。")
            raise
        except Exception as error:
            message = str(error) if isinstance(error, ModelError) else "研究运行失败，可检查本地服务日志后重试。"
            if not isinstance(error, ModelError):
                log.error("Study %s failed: %s", study_id, type(error).__name__)
            store.update_study(study_id, status="error", error=message)
            store.event(study_id, "error", message)

    @app.post("/api/studies", status_code=202)
    async def start_study(payload: StudyRequest):
        if not payload.question.strip() or not (payload.paper_ids or payload.providers):
            raise HTTPException(422, "请填写研究问题，并选择论文或检索来源。")
        if payload.year_from and payload.year_to and payload.year_from > payload.year_to:
            raise HTTPException(422, "起始年份不能晚于结束年份。")
        if any(store.paper(paper_id) is None for paper_id in payload.paper_ids):
            raise HTTPException(422, "部分所选论文不存在。")
        active_settings = settings
        if model is None:
            if not (active_settings.model_url and active_settings.model and active_settings.api_key):
                raise HTTPException(409, "请先配置外部模型和 API Key。")
            try:
                connection_url(active_settings.model_url)
            except ValueError as error:
                raise HTTPException(409, str(error)) from error
            if payload.connection_version != connection_version or not payload.external_consent:
                raise HTTPException(409, "请确认当前服务配置和数据发送范围后再提交。")
            if payload.reranker_revision:
                reranker = api_management.reranker_config()
                if not reranker or payload.reranker_revision != reranker['revision']:
                    raise HTTPException(409, '重排序模型配置已变化，请刷新并重新确认数据发送范围。')
            states = ToolRouter(active_settings, gateway).source_states()
            if any(not states.get(provider, {}).get("ready") for provider in payload.providers):
                raise HTTPException(409, "请先完成所有已选文献来源的初始化、连接测试或登录检测。")
            try:
                tools=ToolRouter(active_settings,gateway)
                research_access.consume(payload.access_grant,payload.providers,connection_version,
                    {p:tools.source_fingerprint(p) for p in set(payload.providers)})
            except ValueError as error:
                raise HTTPException(409,str(error)) from error
        payload=payload.model_copy(update={'access_grant':''})
        study_id = store.create_study(payload)
        store.event(study_id,'access_confirmed','本次来源授权已确认：'+('、'.join(payload.providers) or '仅使用已选本地论文'))
        store.event(study_id, "queued", "已提交研究，正在等待模型资源。")
        store.update_study(study_id, active_stage="plan")
        schedule(study_id, payload, active_settings, "plan")
        return store.study(study_id)

    def schedule(study_id, payload, active_settings, stage):
        task = asyncio.create_task(run(study_id, payload, active_settings, stage))
        jobs[study_id] = task
        def finish(completed: asyncio.Task) -> None:
            if jobs.get(study_id) is completed:
                jobs.pop(study_id, None)
            study = store.study(study_id)
            if completed.cancelled() and study and study["status"] == "queued":
                store.update_study(study_id, status="cancelled")
                store.event(study_id, "cancelled", "已取消排队任务。")
        task.add_done_callback(finish)

    def waiting_study(study_id: str, expected: str) -> dict:
        study = store.study(study_id)
        if study is None:
            raise HTTPException(404, "未找到研究。")
        if study["status"] != expected:
            raise HTTPException(409, "研究状态已变化，请刷新后重试。")
        return study

    def continue_study(study: dict, stage: str, **fields):
        payload = StudyRequest.model_validate(study["request"])
        if model is None and (not settings.api_key or payload.connection_version != connection_version):
            raise HTTPException(409, "模型配置已变化，请复用条件重新提交。")
        if not store.claim_study(study["id"], study["status"], active_stage=stage, **fields):
            raise HTTPException(409, "该操作已处理，请刷新研究状态。")
        store.event(study["id"], "confirmed", "用户已确认当前步骤。")
        schedule(study["id"], payload, settings, stage)
        return store.study(study["id"])

    @app.post("/api/studies/{study_id}/confirm-plan", status_code=202)
    async def confirm_plan(study_id: str):
        return continue_study(waiting_study(study_id, "waiting_plan"), "search")

    @app.patch('/api/studies/{study_id}/plan')
    async def edit_plan(study_id: str,payload: PlanEdit):
        waiting_study(study_id,'waiting_plan')
        if any(not x.strip() or len(x)>1500 for rows in [payload.questions,payload.queries,payload.inclusion,payload.exclusion] for x in rows):
            raise HTTPException(422,'计划各条目不能为空，且不能超过1500字。')
        if not store.edit_waiting_plan(study_id,payload.model_dump()):
            raise HTTPException(409,'计划状态已变化，请刷新。')
        store.event(study_id,'plan_edited','用户已修改研究计划，仍等待确认。')
        return store.study(study_id)

    @app.post('/api/studies/{study_id}/replan',status_code=202)
    async def replan(study_id: str):
        study=waiting_study(study_id,'waiting_plan');result=study['result']
        count=result.get('replan_count',0)
        if count>=2:raise HTTPException(409,'本任务已重新规划两次，请直接编辑计划。')
        history=[*result.get('plan_history',[]),{'at':now(),'plan':result.get('plan'),'reason':'replan'}]
        return continue_study(study,'plan',plan_history=history,replan_count=count+1)

    @app.post("/api/studies/{study_id}/confirm-papers", status_code=202)
    async def confirm_papers(study_id: str, selection: PaperSelection):
        study = waiting_study(study_id, "waiting_papers")
        ids = list(dict.fromkeys(selection.paper_ids))
        candidates = {paper["id"] for paper in study["result"]["papers"]}
        if not set(ids) <= candidates:
            raise HTTPException(422, "只能选择本次检索或上传的论文。")
        reasons={k:v.strip()[:500] for k,v in selection.exclusion_reasons.items() if k in candidates and k not in ids and v.strip()}
        return continue_study(study, "acquire", included_paper_ids=ids,user_exclusions=reasons)

    @app.post("/api/studies/{study_id}/confirm-parse", status_code=202)
    async def confirm_parse(study_id: str, selection: PaperSelection):
        study = waiting_study(study_id, "waiting_parse")
        ids = list(dict.fromkeys(selection.paper_ids))
        if not set(ids) <= set(study["result"]["included_paper_ids"]):
            raise HTTPException(422, "只能解析已确认纳入的论文。")
        for paper_id in ids:
            paper = store.paper(paper_id)
            if paper is None or not (store.files / f"{paper_id}.{paper.full_text_format}").is_file():
                raise HTTPException(422, "部分论文尚未取得全文，请先导入或重试获取。")
        return continue_study(study, "analyze", parse_paper_ids=ids)

    @app.post("/api/studies/{study_id}/confirm-partial", status_code=202)
    async def confirm_partial(study_id: str):
        study = waiting_study(study_id, "waiting_review")
        if not any(row["approved"] for row in study["result"].get("paper_analyses", [])):
            raise HTTPException(409, "尚无通过审核的论文，请先处理单篇问题。")
        return continue_study(study, "analyze", allow_partial=True)

    @app.post("/api/studies/{study_id}/retry-papers", status_code=202)
    async def retry_papers(study_id: str):
        study = waiting_study(study_id, "waiting_review")
        approved = [row for row in study["result"].get("paper_analyses", []) if row["approved"]]
        approved_ids = {row["paper_id"] for row in approved}
        # Keep previous audit findings, including failed attempts, when retrying.
        audit_log = list(study["result"].get("audit_log", []))
        checkpoints = dict(study['result'].get('paper_checkpoints',{}))
        history = list(study['result'].get('checkpoint_history',[]))
        for paper_id, checkpoint in list(checkpoints.items()):
            if paper_id not in approved_ids:
                history.append({'paper_id':paper_id,'saved_at':now(),'checkpoint':checkpoint})
                cycle=checkpoint.get('retry_cycle',0)+1
                failed=next((row for row in study['result'].get('paper_analyses',[]) if row['paper_id']==paper_id),{})
                if checkpoint.get('execution_error') or (failed.get('error') and checkpoint.get('next')!='finish_paper'):
                    # Execution failure: resume the exact node/role without resetting audit budget.
                    checkpoints[paper_id]={**checkpoint,'retry_cycle':cycle}
                else:
                    # Exhausted scientific review: allow a new bounded review cycle only for this paper.
                    audit=Audit.model_validate(checkpoint.get('paper_audit') or {'approved':False,'issues':[]})
                    roles=StudyWorkflow.repair_roles(audit) if audit.issues else {'Paper Analysis','Method & Data'}
                    if not checkpoint.get('paper_analysis'):roles={'Paper Analysis','Method & Data'}
                    old_outputs=checkpoint.get('role_outputs',{})
                    checkpoints[paper_id]={**checkpoint,'next':'paper_analysis' if roles else 'paper_synthesis',
                        'version':0,'retry_cycle':cycle,'execution_error':None,
                        'role_outputs':{role:value for role,value in old_outputs.items() if role not in roles},
                        'prior_role_outputs':{role:value for role,value in old_outputs.items() if role in roles}}
        return continue_study(study, "analyze", paper_analyses=approved, audit_log=audit_log, allow_partial=False,
            paper_checkpoints=checkpoints,checkpoint_history=history,resume_node='')

    @app.post("/api/studies/{study_id}/retry-report", status_code=202)
    async def retry_report(study_id: str):
        study = waiting_study(study_id, "review_failed")
        result = study['result']
        rows = result.get('paper_analyses', [])
        audit = result.get('report_audit') or {}
        if (not any(row['approved'] for row in rows) or (any(not row['approved'] for row in rows) and not result.get('allow_partial'))
                or not result.get('report') or not audit or audit.get('approved') or not audit.get('issues')):
            raise HTTPException(409, "当前没有可独立重试的综合审核结果。")
        history = list(result.get('report_checkpoint_history', []))
        cycle = result.get('report_retry_cycle', 0)
        history.append({'saved_at':now(), 'cycle':cycle, 'report_version':result.get('report_version',0),
                        'report':result['report'], 'comparison':result.get('comparison'), 'report_audit':audit})
        target = 'comparison' if not result.get('comparison') or StudyWorkflow.comparison_feedback(Audit.model_validate(audit)) else 'synthesis'
        return continue_study(study, 'report', report_version=0, report_retry_cycle=cycle+1,
                              report_checkpoint_history=history, resume_node=target, error='')

    @app.post("/api/studies/{study_id}/retry-fulltext", status_code=202)
    async def retry_fulltext(study_id: str, payload: FullTextRetry | None = None):
        study = waiting_study(study_id, 'waiting_parse')
        channel = payload.channel if payload else 'auto'
        if channel == 'browser' and not set(study['request'].get('providers', [])) & {'cnki', 'sciencedirect_browser'}:
            raise HTTPException(409, '本研究未选择浏览器网站；请在新研究中选择并授权，不能擅自扩大来源范围。')
        return continue_study(study, 'acquire', fulltext_channel=channel)

    @app.post("/api/studies/{study_id}/resume", status_code=202)
    async def resume(study_id: str):
        study = store.study(study_id)
        if study is None:
            raise HTTPException(404, "未找到研究。")
        if study["status"] not in {"interrupted", "error", "cancelled"} or not study["result"].get("active_stage"):
            raise HTTPException(409, "当前研究没有可恢复的执行步骤。")
        return continue_study(study, study["result"]["active_stage"], error="")

    @app.get("/api/studies")
    async def list_studies():
        return [{**{key: value for key, value in study.items() if key != "result"},
                 "paper_count": len(study["result"].get("included_paper_ids", study["request"].get("paper_ids", []))),
                 "report_available": bool(study["result"].get("report")),
                 "report_title": study["result"].get("report", {}).get("title", ""),
                 "paper_analysis_count": len(study["result"].get("paper_analyses", []))}
                for study in store.studies()]

    @app.get("/api/studies/{study_id}")
    async def get_study(study_id: str):
        study = store.study(study_id)
        if study is None:
            raise HTTPException(404, "未找到研究任务。")
        return study

    @app.get('/api/studies/{study_id}/activity')
    async def study_activity(study_id: str):
        study=store.study(study_id)
        if not study:raise HTTPException(404,'未找到研究。')
        return activity(study,store.events(study_id))

    @app.get('/api/studies/{study_id}/export')
    async def export_study(study_id: str):
        study=store.study(study_id)
        if not study or not study['result'].get('report'):raise HTTPException(404,'该研究尚无报告。')
        suffix='full' if study['status']=='approved' else 'draft-full'
        return PlainTextResponse(full_markdown(study),media_type='text/markdown',headers={'Content-Disposition':f'attachment; filename="researchpilot-{study_id}-{suffix}.md"'})

    @app.get("/api/studies/{study_id}/report-versions")
    async def report_versions(study_id: str):
        if store.study(study_id) is None:
            raise HTTPException(404, "未找到研究。")
        with store.connect() as db:
            rows = db.execute("SELECT id,created,content,status FROM report_versions WHERE study_id=? ORDER BY created DESC", (study_id,)).fetchall()
        return [dict(row) for row in rows]

    @app.post("/api/studies/{study_id}/report-versions", status_code=201)
    async def save_report_version(study_id: str, payload: ReportDraft):
        from uuid import uuid4
        study = store.study(study_id)
        if study is None or not study["result"].get("report"):
            raise HTTPException(409, "请先生成研究报告。")
        version = {"id": payload.request_id.hex if payload.request_id else uuid4().hex, "created": now(), "content": payload.content, "status": "user_draft"}
        with store.connect() as db:
            existing=db.execute('SELECT study_id,id,created,content,status FROM report_versions WHERE id=?',(version['id'],)).fetchone()
            if existing:
                if existing['study_id']!=study_id or existing['content']!=payload.content:raise HTTPException(409,'保存请求标识冲突，请刷新后重试。')
                return {k:existing[k] for k in ['id','created','content','status']}
            db.execute("INSERT INTO report_versions VALUES (?,?,?,?,?)", (version["id"], study_id, version["created"], version["content"], version["status"]))
        return version

    @app.post("/api/studies/{study_id}/cancel")
    async def cancel(study_id: str):
        task = jobs.get(study_id)
        if task is None or task.done():
            raise HTTPException(409, "此任务当前没有运行。")
        task.cancel()
        return {"id": study_id, "cancelling": True}

    @app.get("/api/studies/{study_id}/events")
    async def stream_events(study_id: str, request: Request):
        if store.study(study_id) is None:
            raise HTTPException(404, "未找到研究任务。")
        last_id = request.headers.get("last-event-id", "0")
        async def generate():
            cursor = int(last_id) if last_id.isdecimal() and len(last_id) < 18 else 0
            while not await request.is_disconnected():
                for event in store.events(study_id, cursor):
                    cursor = event["id"]
                    yield f"id: {cursor}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                current = store.study(study_id)
                if current is None or current["status"] in TERMINAL | WAITING:
                    yield f"event: done\ndata: {json.dumps(current['status'] if current else 'error')}\n\n"
                    return
                yield ": keep-alive\n\n"
                await asyncio.sleep(0.8)
        return StreamingResponse(generate(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    frontend = Path(__file__).resolve().parents[1] / "frontend" / "dist"
    if (frontend / "index.html").is_file():
        app.mount("/", StaticFiles(directory=frontend, html=True), name="workbench")
    else:
        @app.get("/")
        async def root():
            return {"project": "ResearchPilot", "api": "/docs", "workbench": "请先构建 frontend。"}
    return app
