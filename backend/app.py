# -*- coding: utf-8 -*-
"""
FastAPI 應用入口
"""
import logging
import shutil

from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware

from backend.config import RESULT_DIR
from backend.database import init_db
from backend.auth_utils import get_current_user
from backend.routers.tasks import router as tasks_router
from backend.routers.youtube import router as youtube_router
from backend.routers.llm import router as llm_router
from backend.routers.auth import router as auth_router
from backend.routers.ocr import router as ocr_router
from backend.routers.clip_search import router as clip_search_router
from backend.routers.workflow import router as workflow_router
from backend.routers.semantic import router as semantic_router
from backend.routers.system import router as system_router
from backend.moss_service import moss_service
from backend.semantic_engine import init_semantic_models, start_worker, stop_worker_and_cleanup
from backend.network_utils import check_huggingface_reachable, set_hf_offline_env, unset_hf_offline_env

logger = logging.getLogger(__name__)

app = FastAPI(
    title="Omni AI API",
    description="多模態語音/視覺/語意操作 API — 基於 MOSS / BGE / Clip",
    version="2.1.0",
)

# ── CORS 設定 ──
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── 路由掛載（需驗證）──
auth_required = [Depends(get_current_user)]
app.include_router(tasks_router, dependencies=auth_required)
app.include_router(youtube_router, dependencies=auth_required)

# ── 路由掛載（無需驗證）──
app.include_router(llm_router)
app.include_router(auth_router)
app.include_router(ocr_router)
app.include_router(clip_search_router)
app.include_router(workflow_router)
app.include_router(semantic_router)
app.include_router(system_router)


@app.on_event("startup")
async def startup():
    """啟動時初始化資料庫、偵測網路狀態並啟動語意模型背景程序"""
    init_db()
    # 後端上次若異常結束，可能留下轉錄用的暫存 WAV
    for leftover in (RESULT_DIR / "work").glob("moss_*"):
        shutil.rmtree(leftover, ignore_errors=True)

    # 先設離線模式，避免載入模型時因代理逾時卡住
    set_hf_offline_env()

    if check_huggingface_reachable():
        unset_hf_offline_env()
        logger.info("HuggingFace Hub 連線正常，已解除離線模式")
    else:
        logger.warning("HuggingFace Hub 不可達，維持離線模式")

    import asyncio
    
    async def load_bge():
        await asyncio.to_thread(init_semantic_models)
        start_worker()
        
    asyncio.create_task(load_bge())
    # 後端上次若異常結束，MOSS 容器可能還占著顯存
    asyncio.create_task(asyncio.to_thread(moss_service.cleanup_stale))

@app.on_event("shutdown")
def shutdown():
    stop_worker_and_cleanup()
    moss_service.stop()


@app.get("/")
def root():
    return {"message": "Omni AI API is running", "docs": "/docs"}
