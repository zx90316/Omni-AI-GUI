# -*- coding: utf-8 -*-
"""Drop-in replacement for the VSCC AI FAQ ``BGE_Api.py`` service.

When ``BGE_COMPAT_PORT`` is set, the backend opens a second listener on that
port that serves the same unauthenticated endpoints as the old service
(``/rerank``, ``/embed``, ``/semantic_search``, ``/health``, ``/``) with the same
request and response shapes. Existing callers keep their URL; the separate
BGE process and its duplicate copy of the models are no longer needed.

The listener shares the backend's event loop, models and request queue. While
it is enabled the BGE models stay loaded instead of being unloaded when idle.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from backend.compat_server import BIND_RETRY_SECONDS, CompatService, read_port
from backend.model_lifecycle import model_idle_manager
from backend.routers.semantic import (
    EmbeddingRequest,
    RerankRequest,
    SemanticSearchRequest,
    compute_rerank_scores,
    create_embeddings,
    semantic_search,
)
from backend.semantic_engine import model_container, request_queue

logger = logging.getLogger(__name__)

SERVICE_NAME = "BGE M3 API"
SERVICE_VERSION = "2.2.0"
BGE_RESOURCES = ("bge_reranker", "bge_embedding")


def get_compat_port() -> Optional[int]:
    """``BGE_COMPAT_PORT`` as an int, or None when unset or invalid."""
    return read_port("BGE_COMPAT_PORT")


def _gpu_info() -> dict:
    try:
        import torch

        if not torch.cuda.is_available():
            return {"available": False, "device": "CPU"}
        device = torch.cuda.current_device()
        props = torch.cuda.get_device_properties(device)
        allocated = torch.cuda.memory_allocated(device) / 1024**3
        reserved = torch.cuda.memory_reserved(device) / 1024**3
        total = props.total_memory / 1024**3
        return {
            "available": True,
            "device_count": torch.cuda.device_count(),
            "current_device": device,
            "device_name": props.name,
            "memory_allocated_gb": round(allocated, 2),
            "memory_reserved_gb": round(reserved, 2),
            "memory_total_gb": round(total, 2),
            "memory_free_gb": round(total - reserved, 2),
            "memory_usage_percent": round(reserved / total * 100, 2),
        }
    except Exception as exc:  # pragma: no cover - depends on the driver
        return {"error": f"GPU 狀態檢查失敗: {exc}"}


def create_compat_app() -> FastAPI:
    compat = FastAPI(
        title="BGE M3 相容 API（Omni AI）",
        description="與 VSCC AI FAQ 的 BGE_Api.py 相同的端點，由 Omni AI 後端提供",
        version=SERVICE_VERSION,
    )

    @compat.get("/", summary="API 根目錄")
    def read_root():
        return {
            "message": "歡迎使用 BGE M3 整合 API！",
            "version": SERVICE_VERSION,
            "endpoints": {
                "/rerank": "POST 計算文本對的相關性分數 (異步)",
                "/embed": "POST 生成文本的向量嵌入 (異步)",
                "/semantic_search": "POST 語義搜索：找出最相似的參考文本 (異步)",
                "/health": "GET 健康檢查端點",
            },
        }

    @compat.get("/health", summary="健康檢查端點")
    def health_check():
        reranker_loaded = model_container.reranker is not None
        embedding_loaded = model_container.embedding_model is not None
        ready = reranker_loaded and embedding_loaded
        status = {
            "healthy": ready,
            "timestamp": time.time(),
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "gpu_info": _gpu_info(),
            "queue_status": {
                "current_size": request_queue.qsize(),
                "max_size": request_queue.maxsize,
            },
            "models": {
                "reranker_loaded": reranker_loaded,
                "embedding_loaded": embedding_loaded,
                "all_models_ready": ready,
            },
        }
        if not ready:
            status["error"] = "模型未完全載入"
        return JSONResponse(content=status, status_code=200 if ready else 503)

    @compat.post("/rerank", summary="計算文本對的相關性分數")
    async def rerank(request: RerankRequest):
        return await compute_rerank_scores(request)

    @compat.post("/embed", summary="生成文本的向量嵌入 (Embedding)")
    async def embed(request: EmbeddingRequest):
        return await create_embeddings(request)

    @compat.post("/semantic_search", summary="語義搜索：找出最相似的參考文本")
    async def search(request: SemanticSearchRequest):
        return await semantic_search(request)

    return compat


def warm_up_models() -> None:
    """Run one tiny embed and rerank so the first real request is not slowed by GPU warm-up."""
    from backend.semantic_engine import process_embeddings_in_batches

    started = time.monotonic()
    try:
        if model_container.embedding_model is not None:
            with model_idle_manager.activity("bge_embedding"):
                process_embeddings_in_batches(["暖機", "warm up"])
        if model_container.reranker is not None:
            with model_idle_manager.activity("bge_reranker"):
                model_container.reranker.compute_score([["暖機", "warm up"]], normalize=True)
    except Exception:
        logger.exception("BGE 暖機失敗")
        return
    logger.info("BGE 暖機完成，耗時 %.1f 秒", time.monotonic() - started)


def BGECompatService(retry_seconds: float = BIND_RETRY_SECONDS) -> CompatService:
    return CompatService(
        "BGE 相容 API",
        create_compat_app,
        port_env="BGE_COMPAT_PORT",
        host_env="BGE_COMPAT_HOST",
        keep_alive=BGE_RESOURCES,
        retry_seconds=retry_seconds,
    )


bge_compat_service = BGECompatService()
