# -*- coding: utf-8 -*-
"""
Semantic Reranking & Embedding Router
"""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from typing import List, Dict, Any, Optional
import asyncio
from asyncio import Future

import numpy as np

from backend.semantic_engine import (
    model_container, 
    request_queue, 
    config, 
    init_semantic_models,
    start_worker
)
from backend.model_lifecycle import model_idle_manager
from backend.model_availability import require_models

router = APIRouter(
    prefix="/semantic",
    tags=["Semantic"]
)

# ================= 請求模型 =================
class RerankRequest(BaseModel):
    pairs: List[List[str]] = Field(
        ...,
        json_schema_extra={
            "example": [
                ['what is panda?', 'hi'],
                ['what is panda?', 'The giant panda (Ailuropoda melanoleuca) is a bear species endemic to China.']
            ]
        },
        description="需要計算分數的文本對列表，格式為 [query, document]"
    )
    normalize: bool = Field(
        default=True,
        description="是否對分數進行正規化"
    )

class EmbeddingRequest(BaseModel):
    sentences: List[str] = Field(
        ...,
        json_schema_extra={"example": ['你好', '世界', 'Hello', 'World']},
        description="需要進行向量化的文本列表"
    )

class SemanticSearchRequest(BaseModel):
    query: str = Field(..., json_schema_extra={"example": "什麼是熊貓?"}, description="要搜索的問題或查詢文本")
    references: List[str] = Field(
        ...,
        json_schema_extra={"example": ["你好", "大熊貓是中國特有的熊科動物", "今天天氣很好"]},
        description="參考文本列表",
    )
    rerank: bool = Field(default=False, description="是否使用重排序模型進行二次排序")
    embed: bool = Field(default=True, description="是否使用向量模型進行評分")
    top_n: Optional[int] = Field(
        default=None, ge=1, description="僅返回前 N 個最相似的結果（不指定則返回所有結果）"
    )

# ================= 共用請求處理 =================
async def process_request(model_name: str, data: Dict[str, Any], timeout: float = None):
    if timeout is None:
        timeout = config.request_timeout

    resource_name = (
        "bge_reranker" if model_name == "reranker" else "bge_embedding"
    )
    with model_idle_manager.activity(resource_name):
        selected_model = (
            model_container.reranker
            if model_name == "reranker"
            else model_container.embedding_model
        )
        if selected_model is None:
            initialized = await asyncio.to_thread(init_semantic_models, model_name)
            selected_model = (
                model_container.reranker
                if model_name == "reranker"
                else model_container.embedding_model
            )
            if not initialized or selected_model is None:
                raise HTTPException(
                    status_code=503,
                    detail="Semantic 模型未安裝或無法從本機快取載入，請先在 Manager 下載模型。",
                )
        start_worker()

        if request_queue.full():
            raise HTTPException(
                status_code=503,
                detail="語意處理佇列已滿，請稍後再試。",
            )

        loop = asyncio.get_running_loop()
        future: Future = loop.create_future()

        try:
            await request_queue.put((model_name, data, future))
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            if not future.done():
                future.cancel()
            raise HTTPException(status_code=504, detail="語意處理逾時")
        except HTTPException:
            raise
        except Exception as e:
            if not future.done():
                future.cancel()
            raise HTTPException(status_code=500, detail=str(e))

# ================= 路由 =================
@router.post("/rerank", summary="計算文本對的相關性分數")
async def compute_rerank_scores(request: RerankRequest):
    require_models(["bge_reranker"])
    if not request.pairs:
        raise HTTPException(status_code=400, detail="文本對列表不能為空")
        
    for i, pair in enumerate(request.pairs):
        if len(pair) != 2:
            raise HTTPException(status_code=400, detail="文本對格式錯誤，應包含兩個元素: [query, doc]")
            
    result = await process_request('reranker', request.model_dump())
    return {"scores": result}

@router.post("/embed", summary="生成文本的向量嵌入 (Embedding)")
async def create_embeddings(request: EmbeddingRequest):
    require_models(["bge_embedding"])
    if not request.sentences:
        raise HTTPException(status_code=400, detail="句子列表不能為空")
        
    result = await process_request('embedding', request.model_dump())
    return {"embeddings": result}

def _as_list(scores) -> List[float]:
    """compute_score 只有一組文本對時回傳單一數值"""
    if isinstance(scores, (list, tuple, np.ndarray)):
        return [float(score) for score in scores]
    return [float(scores)]


def validate_semantic_search(request: SemanticSearchRequest) -> None:
    if not request.query or not request.query.strip():
        raise HTTPException(status_code=400, detail="查詢文本不能為空")
    if not request.references:
        raise HTTPException(status_code=400, detail="參考文本列表不能為空")
    if not request.embed and not request.rerank:
        raise HTTPException(status_code=400, detail="必須至少啟用一種評分方式（embed 或 rerank）")
    required = (["bge_embedding"] if request.embed else []) + (["bge_reranker"] if request.rerank else [])
    require_models(required)


async def run_semantic_search(request: SemanticSearchRequest) -> List[Dict[str, Any]]:
    """找出與查詢最相似的參考文本，算法與 VSCC AI FAQ 的 BGE 服務相同。

    先用向量的餘弦相似度排序（embed_score），需要時再用 reranker 重新排序（rerank_score）。
    """
    query, references = request.query, list(request.references)
    results: List[Dict[str, Any]] = [
        {"index": idx, "reference": reference} for idx, reference in enumerate(references)
    ]

    if request.embed:
        vectors = np.asarray(
            await process_request("embedding", {"sentences": [query] + references}),
            dtype=np.float32,
        )
        query_vec = vectors[0] / (np.linalg.norm(vectors[0]) + 1e-8)
        ref_vecs = vectors[1:] / (np.linalg.norm(vectors[1:], axis=1, keepdims=True) + 1e-8)
        for item, score in zip(results, ref_vecs @ query_vec):
            item["embed_score"] = float(score)
        results.sort(key=lambda item: item["embed_score"], reverse=True)

    if request.rerank:
        pairs = [[query, item["reference"]] for item in results]
        scores = _as_list(await process_request("reranker", {"pairs": pairs, "normalize": True}))
        for item, score in zip(results, scores):
            item["rerank_score"] = score
        results.sort(key=lambda item: item.get("rerank_score", 0), reverse=True)

    if request.top_n:
        results = results[: request.top_n]
    return results


@router.post("/semantic_search", summary="語義搜索：找出最相似的參考文本")
async def semantic_search(request: SemanticSearchRequest):
    validate_semantic_search(request)
    results = await run_semantic_search(request)
    return {
        "query": request.query,
        "results": results,
        "total_matches": len(results),
        "embed_enabled": request.embed,
        "rerank_enabled": request.rerank,
    }

@router.get("/health")
def health_check():
    return {
        "healthy": model_container.models_loaded,
        "models": {
            "reranker_loaded": model_container.reranker is not None,
            "embedding_loaded": model_container.embedding_model is not None,
        },
        "queue_size": request_queue.qsize()
    }
