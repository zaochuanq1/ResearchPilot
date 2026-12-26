import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .documents import MAX_PDF_BYTES, PDFError, index_pdf
from .model import ModelError, ResearchModel
from .retrieval import Retriever
from .schema import Paper, StudyRequest
from .settings import Settings
from .sources import ToolRouter
from .storage import Store
from .workflow import StudyWorkflow

TERMINAL = {"approved", "review_failed", "needs_full_text", "error", "cancelled", "interrupted"}
log = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, model=None, router=None) -> FastAPI:
    settings = settings or Settings.from_env()
    store = Store(settings.data)
    model = model if model is not None else ResearchModel(settings)
    router = router if router is not None else ToolRouter(settings)
    jobs: dict[str, asyncio.Task] = {}
    model_slot = asyncio.Semaphore(1)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        store.recover_studies()
        yield
        tasks = list(jobs.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(title="ResearchPilot", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    @app.middleware("http")
    async def local_origin(request: Request, call_next):
        origin = request.headers.get("origin")
        safe_origins = {"http://127.0.0.1:8766", "http://localhost:8766", "http://127.0.0.1:5173", "http://localhost:5173"}
        if request.method not in {"GET", "HEAD", "OPTIONS"} and origin and origin not in safe_origins:
            return JSONResponse({"detail": "仅允许本地工作台提交请求。"}, status_code=403)
        return await call_next(request)

    @app.get("/api/health")
    async def health():
        return {"status": "ok", "model_configured": bool(settings.model_url and settings.model),
                "embedding_configured": bool(settings.embedding_url and settings.embedding_model),
                "mcp_configured": bool(settings.mcp_url and settings.mcp_tool),
                "openalex_key_configured": bool(settings.openalex_key), "elsevier_key_configured": bool(settings.elsevier_key)}

    @app.get("/api/papers")
    async def list_papers() -> list[Paper]:
        return store.papers()

    @app.post("/api/papers", status_code=201)
    async def upload_paper(file: UploadFile = File(...)) -> Paper:
        try:
            content = await file.read(MAX_PDF_BYTES + 1)
            return await asyncio.to_thread(index_pdf, store, content, file.filename or "论文.pdf")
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

    @app.get("/api/papers/{paper_id}/evidence")
    async def evidence(paper_id: str):
        if store.paper(paper_id) is None:
            raise HTTPException(404, "未找到论文。")
        return [fragment for fragment, _, _ in store.fragments([paper_id])]

    async def run(study_id: str, payload: StudyRequest):
        try:
            async with model_slot:
                store.update_study(study_id, status="running")
                workflow = StudyWorkflow(store, study_id, payload, model, router, Retriever(store, settings), lambda: False)
                output = await workflow.build().ainvoke({}, config={"recursion_limit": 220})
                store.update_study(study_id, status=output["status"])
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
        if isinstance(model, ResearchModel) and not (settings.model_url and settings.model):
            raise HTTPException(409, "请在 .env 配置模型地址和名称，重启服务后再开始。")
        study_id = store.create_study(payload)
        store.event(study_id, "queued", "已提交研究，正在等待模型资源。")
        task = asyncio.create_task(run(study_id, payload))
        jobs[study_id] = task
        def finish(completed: asyncio.Task) -> None:
            jobs.pop(study_id, None)
            study = store.study(study_id)
            if completed.cancelled() and study and study["status"] == "queued":
                store.update_study(study_id, status="cancelled")
                store.event(study_id, "cancelled", "已取消排队任务。")
        task.add_done_callback(finish)
        return store.study(study_id)

    @app.get("/api/studies")
    async def list_studies():
        return [{key: value for key, value in study.items() if key != "result"} for study in store.studies()]

    @app.get("/api/studies/{study_id}")
    async def get_study(study_id: str):
        study = store.study(study_id)
        if study is None:
            raise HTTPException(404, "未找到研究任务。")
        return study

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
                if current is None or current["status"] in TERMINAL:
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
