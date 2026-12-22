# -*- coding: utf-8 -*-
"""
FastAPI 應用入口
"""
import logging
import shutil
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from backend.config import RESULT_DIR
from backend.database import fail_interrupted_tasks, init_db
from backend.auth_utils import get_current_user
from backend.routers.tasks import router as tasks_router
from backend.routers.youtube import router as youtube_router
from backend.routers.auth import router as auth_router
from backend.routers.ocr import router as ocr_router
from backend.routers.clip_search import router as clip_search_router
from backend.routers.workflow import router as workflow_router
from backend.routers.semantic import router as semantic_router
from backend.routers.system import router as system_router
from backend.bge_compat import bge_compat_service, warm_up_models
from backend.clip_compat import clip_compat_service
from backend.moss_service import moss_service
from backend.ocr_vllm_service import ocr_vllm_service
from backend.semantic_engine import init_semantic_models, start_worker, stop_worker_and_cleanup
from backend.model_lifecycle import model_idle_manager
from backend.network_utils import set_hf_offline_env

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_application: FastAPI):
    """Run the existing startup/shutdown lifecycle without deprecated events."""
    await startup()
    try:
        yield
    finally:
        await bge_compat_service.stop()
        await clip_compat_service.stop()
        shutdown()


app = FastAPI(
    title="Omni AI API",
    description="多模態語音/視覺/語意操作 API — 基於 MOSS / BGE / Clip",
    version="2.1.0",
    lifespan=lifespan,
)
app.state.ready = False
app.state.started_at = time.time()
app.state.semantic_status = "not_started"

# ── CORS 設定 ──
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── 路由掛載（需驗證）──
# All inference endpoints can consume substantial CPU/GPU resources.  Keep
# only authentication, health checks, and the read-only system status public.
auth_required = [Depends(get_current_user)]
app.include_router(tasks_router, dependencies=auth_required)
app.include_router(youtube_router, dependencies=auth_required)
app.include_router(ocr_router, dependencies=auth_required)
app.include_router(clip_search_router, dependencies=auth_required)
app.include_router(workflow_router, dependencies=auth_required)
app.include_router(semantic_router, dependencies=auth_required)

# ── 路由掛載（無需驗證）──
app.include_router(auth_router)
app.include_router(system_router)


async def startup():
    """Initialize storage and load only models already installed by Manager."""
    app.state.ready = False
    init_db()
    interrupted_count = fail_interrupted_tasks()
    if interrupted_count:
        logger.warning("已將 %d 個因服務重啟中斷的任務標記為失敗", interrupted_count)

    # 上次若異常結束，可能留下轉錄用的暫存 WAV
    for leftover in (RESULT_DIR / "work").glob("asr_*"):
        shutil.rmtree(leftover, ignore_errors=True)

    # Manager exclusively owns model downloads. Inference must remain local-only
    # so a feature invocation cannot silently start a network download.
    set_hf_offline_env()
    logger.info("模型載入已設為 local-only；缺少模型時請使用 Manager 下載")

    import asyncio
    
    async def load_bge():
        app.state.semantic_status = "loading"
        try:
            initialized = await asyncio.to_thread(init_semantic_models)
            if initialized:
                start_worker()
                if bge_compat_service.enabled:
                    await asyncio.to_thread(warm_up_models)
                app.state.semantic_status = "ready"
            else:
                app.state.semantic_status = "unavailable"
        except Exception:
            app.state.semantic_status = "error"
            logger.exception("語意模型背景初始化失敗")
        
    asyncio.create_task(load_bge())
    # 取代 VSCC AI FAQ 的 BGE 服務：在設定的埠提供相同 API，BGE 常駐
    if bge_compat_service.start():
        logger.info("BGE 相容 API 已啟用（埠 %s），BGE 模型將常駐", bge_compat_service.port)
    # 取代 web-PaddleOCR 的 CLIP 服務（/match-page、/api/extract-feature）
    if clip_compat_service.start():
        logger.info("CLIP 相容 API 已啟用（埠 %s）", clip_compat_service.port)
    # 上次若異常結束，MOSS 容器可能還占著顯存
    asyncio.create_task(asyncio.to_thread(moss_service.cleanup_stale))
    asyncio.create_task(asyncio.to_thread(ocr_vllm_service.cleanup_stale))
    app.state.ready = True

def shutdown():
    app.state.ready = False
    moss_service.stop()
    ocr_vllm_service.stop()
    stop_worker_and_cleanup()
    model_idle_manager.shutdown()


@app.get("/health/live", tags=["health"])
def health_live():
    """Process-level liveness. A response proves the event loop is serving requests."""
    return {
        "status": "alive",
        "uptime_seconds": round(max(0.0, time.time() - app.state.started_at), 3),
    }


@app.get("/health/ready", tags=["health"])
def health_ready():
    """Core readiness; optional semantic model loading is reported separately."""
    payload = {
        "status": "ready" if app.state.ready else "starting",
        "semantic": app.state.semantic_status,
        "bge_compat": bge_compat_service.status(),
        "clip_compat": clip_compat_service.status(),
    }
    if not app.state.ready:
        return JSONResponse(status_code=503, content=payload)
    return payload


@app.get("/")
def root():
    return {"message": "Omni AI API is running", "docs": "/docs"}
