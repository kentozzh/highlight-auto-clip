"""Local batch upload and verified downloads."""
import json
import logging
import os
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .batch import run_batch
from .download import MAX_EPISODE_BYTES, MAX_SERIES_BYTES, MAX_SERIES_EPISODES, DownloadError, url_uploads
from .episode_sheet import MAX_SHEET_BYTES, SheetError, read_series, template
from .media import Variant
from .model import Model, QwenModel
from .runner import _error_text, run_episode
from .scheduler import Scheduler
from .store import Store

STATIC = Path(__file__).with_name("static")
HighlightCount = Annotated[int, Form(gt=0, le=2**53 - 1)]
Versions = Annotated[list[Variant], Form(min_length=1)]


class UrlSubmission(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=MAX_SERIES_EPISODES)
    first_index: int = Field(default=1, ge=0, lt=2**53)
    force: bool = False
    highlight_count: int = Field(default=1, gt=0, lt=2**53)
    variants: list[Variant] = Field(min_length=1)


def create_app(root: Path, model: Model | None = None, limit: int = 2) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        if not hasattr(app.state, "scheduler"):
            store = Store(root, auto_cleanup=True)
            adapter = model if model is not None else QwenModel()
            app.state.config = json.dumps([
                getattr(adapter, "model", type(adapter).__qualname__), getattr(adapter, "review_model", None),
                {k: v for k, v in os.environ.items() if k.startswith(("CLIPPER_", "QWEN_"))
                 or k == "DASHSCOPE_BASE_URL"}
            ], sort_keys=True)
            def run(job):
                if job.highlight_count is None:
                    run_episode(job, store, adapter)
                else:
                    try:
                        run_batch(job, store, adapter)
                    except Exception as error:
                        store.record(job.id, "result", {
                            "state": "failed", "error": _error_text(error), "retryable": True,
                        })

            scheduler = Scheduler(store, run, limit)
            app.state.store = store
            app.state.scheduler = scheduler
        scheduler = app.state.scheduler
        scheduler.start()
        try:
            yield
        finally:
            if not scheduler.stop():
                logging.getLogger(__name__).warning(
                    "Wait for active episode workers to drain before restarting this app."
                )

    app = FastAPI(lifespan=lifespan)

    def check_space():
        if shutil.disk_usage(app.state.store.root).free < 10 * 1024**3:
            raise HTTPException(507, "任务盘剩余空间不足 10 GiB，已暂停接收新任务。请先释放空间。")

    @app.middleware("http")
    async def check_before_upload(request, call_next):
        if request.method == "POST" and request.url.path.rstrip("/") in {"/batches", "/batches/urls", "/batches/xlsx"}:
            try:
                check_space()
            except HTTPException as error:
                return JSONResponse({"detail": error.detail}, status_code=error.status_code)
        return await call_next(request)

    def enqueue(files, variants, highlight_count, first_index, force):
        check_space()
        if first_index + len(files) > 2**53:
            raise HTTPException(422, "起始集号过大。")
        batch = app.state.store.create_batch(files, set(variants), highlight_count, first_index=first_index,
                                             force=force, config=app.state.config)
        app.state.scheduler.notify()
        return {"id": batch, "batch_id": batch}

    @app.post("/batches", status_code=202)
    def submit(files: Annotated[list[UploadFile], File()], variants: Versions,
               highlight_count: HighlightCount = 1, first_index: Annotated[int, Form(ge=0)] = 1,
               force: Annotated[bool, Form()] = False):
        if len(files) > MAX_SERIES_EPISODES or any(
            not item.filename or not item.size or Path(item.filename).suffix.lower() not in {".mp4", ".mov"}
            for item in files
        ):
            raise HTTPException(422, "请选择 1 至 200 个非空 MP4 或 MOV 文件。")
        if max(item.size for item in files) > MAX_EPISODE_BYTES or sum(item.size for item in files) > MAX_SERIES_BYTES:
            raise HTTPException(413, "单集不能超过 500 MB，整剧不能超过 50 GB。")
        return enqueue([(Path(item.filename).name, item.file) for item in files],
                       variants, highlight_count, first_index, force)

    def remote(urls, variants, highlight_count, first_index, force, title=None):
        try:
            return enqueue(url_uploads(urls, first_index, title=title), variants, highlight_count, first_index, force)
        except DownloadError as error:
            raise HTTPException(error.status, str(error)) from None

    @app.post("/batches/urls", status_code=202)
    def submit_urls(payload: UrlSubmission):
        return remote(**payload.model_dump())

    @app.get("/batches/xlsx/template")
    def sheet_template():
        return Response(template(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": 'attachment; filename="highlight-auto-clip.xlsx"'})

    @app.post("/batches/xlsx")
    def submit_sheet(file: UploadFile, preview: Annotated[bool, Form()] = False,
                     variants: Versions = ["highlight"], highlight_count: HighlightCount = 1,
                     force: Annotated[bool, Form()] = False):
        if not (file.filename or "").lower().endswith(".xlsx") or not 0 < (file.size or 0) <= MAX_SHEET_BYTES:
            raise HTTPException(422, "请选择不超过 5 MiB 的 XLSX 文件。")
        try:
            series = read_series(file.file)
        except SheetError as error:
            raise HTTPException(422, str(error)) from None
        if preview:
            return {"series": [item.summary() for item in series]}
        results = []
        for item in series:
            try:
                outcome = remote(item.urls, variants, highlight_count, item.first_index, force, item.title)
            except HTTPException as error:
                outcome = {"error": error.detail, "code": error.status_code}
            results.append({**item.summary(), **outcome})
        failed = [item for item in results if "error" in item]
        status = failed[0]["code"] if len(failed) == len(results) else 207 if failed else 202
        return JSONResponse({"series": results}, status_code=status)

    @app.get("/api/batches")
    def history(limit: Annotated[int, Query(ge=1, le=100)] = 20,
                offset: Annotated[int, Query(ge=0, lt=2**31)] = 0):
        return JSONResponse(app.state.store.history(limit, offset), headers={"Cache-Control": "no-store"})

    @app.get("/history")
    @app.get("/batches")
    @app.get("/batches/{batch_id}/view")
    def dashboard():
        return FileResponse(STATIC / "index.html")

    @app.get("/batches/{batch_id}")
    def snapshot(batch_id: str):
        try:
            return app.state.store.snapshot(batch_id)
        except KeyError:
            raise HTTPException(404, "找不到该批次") from None

    @app.post("/batches/{batch_id}/retry", status_code=202)
    def retry(batch_id: str):
        try:
            queued = app.state.store.retry(batch_id)
        except KeyError:
            raise HTTPException(404, "找不到该批次") from None
        if queued:
            app.state.scheduler.notify()
        return {"id": batch_id, "queued": queued}

    @app.get("/episodes/{episode_id}/outputs/{variant}")
    def download(episode_id: str, variant: Variant):
        path = app.state.store.ready_output(episode_id, variant)
        if path is None:
            raise HTTPException(404, "该成片尚未就绪")
        return FileResponse(path, media_type="video/mp4", filename=f"{episode_id}-{variant}.mp4")

    @app.get("/episodes/{job_id}/outputs/{rank}/{variant}")
    def download_highlight(job_id: str, rank: int, variant: Variant):
        path = app.state.store.ready_output(job_id, variant, rank)
        if path is None:
            raise HTTPException(404, "该高光尚未就绪")
        name = path.name if path.parent.parent == app.state.store.finished_root else f"{job_id}-{rank}-{variant}.mp4"
        return FileResponse(path, media_type="video/mp4", filename=name)

    app.mount("/", StaticFiles(directory=STATIC, html=True, check_dir=False), name="dashboard")
    return app


app = create_app(Path(os.getenv("CLIPPER_ROOT", "jobs")), limit=int(os.getenv("MAX_PARALLEL_EPISODES", "2")))
