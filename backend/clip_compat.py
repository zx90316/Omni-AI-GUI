# -*- coding: utf-8 -*-
"""Drop-in replacement for the web-PaddleOCR ``clip_service.py`` (port 8081).

When ``CLIP_COMPAT_PORT`` is set, the backend serves the old unauthenticated
endpoints on that port with the same request and response shapes:

* ``POST /match-page`` – find the PDF page most similar to template images.
* ``POST /api/extract-feature`` – 512-d normalized CLIP image vector.
* ``GET /health``

It uses the same model as the old service, ``openai/clip-vit-base-patch32``,
so stored vectors and tuned thresholds stay valid. The old service sent each
candidate page to a PaddleOCR service to detect void stamps; this uses the
backend's own OCR provider instead (``OCR_PROVIDER``).
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import threading
from typing import List, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from PIL import Image
from pydantic import BaseModel

from backend.clip_engine import image_embeds
from backend.compat_server import CompatService
from backend.model_lifecycle import model_idle_manager
from backend.model_registry import MODEL_IDS

logger = logging.getLogger(__name__)

RESOURCE = "clip_base"
VOID_KEYWORDS = ["廢止", "作廢", "VOID", "CANCELLED", "CANCELED"]

_load_lock = threading.Lock()
_inference_lock = threading.Lock()
_model = None
_processor = None
_device: Optional[str] = None


# ── 模型 ──

def load_model():
    """Lazily load CLIP ViT-B/32 from the local Hugging Face cache."""
    global _model, _processor, _device
    with _load_lock:
        if _model is not None:
            return _model, _processor, _device

        import torch
        from transformers import CLIPModel, CLIPProcessor
        from backend.network_utils import is_model_cached, make_offline_error_message

        model_id = MODEL_IDS[RESOURCE]
        if not is_model_cached(model_id):
            raise RuntimeError(make_offline_error_message(model_id))
        device = "cuda" if torch.cuda.is_available() else "cpu"
        model = CLIPModel.from_pretrained(model_id, local_files_only=True).to(device)
        model.eval()
        processor = CLIPProcessor.from_pretrained(model_id, local_files_only=True)
        _model, _processor, _device = model, processor, device
        model_idle_manager.mark_loaded(RESOURCE)
        logger.info("CLIP ViT-B/32 已載入至 %s", device)
        return _model, _processor, _device


def unload_model() -> bool:
    global _model, _processor, _device
    with _load_lock:
        had_model = _model is not None
        _model = _processor = _device = None
    if had_model:
        import gc
        import torch

        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    return had_model


model_idle_manager.register(RESOURCE, unload_model)


def _image_features(images: List[Image.Image]):
    import torch

    model, processor, device = load_model()
    inputs = processor(images=images, return_tensors="pt", padding=True)
    inputs = {key: tensor.to(device) for key, tensor in inputs.items()}
    with torch.no_grad():
        features = image_embeds(model, inputs)
    return features / features.norm(dim=-1, keepdim=True)


def compute_image_similarity(image: Image.Image, templates: List[Image.Image]) -> float:
    """Highest cosine similarity between ``image`` and any template (old algorithm)."""
    import torch

    features = _image_features([image] + templates)
    similarities = torch.matmul(features[0:1], features[1:].T).squeeze()
    if len(templates) == 1:
        return similarities.item()
    return similarities.max().item()


def extract_feature(image: Image.Image) -> List[float]:
    with model_idle_manager.activity(RESOURCE), _inference_lock:
        return _image_features([image]).cpu().numpy().flatten().tolist()


def pdf_to_images(pdf_bytes: bytes, dpi: int = 200) -> List[Image.Image]:
    """Render every page the same way the old service did."""
    import fitz

    document = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        zoom = dpi / 72
        matrix = fitz.Matrix(zoom, zoom)
        images = []
        for page in document:
            png = page.get_pixmap(matrix=matrix).tobytes("png")
            images.append(Image.open(io.BytesIO(png)))
        return images
    finally:
        document.close()


def score_pages(pages, positives, negatives) -> List[dict]:
    with model_idle_manager.activity(RESOURCE), _inference_lock:
        scores = []
        for idx, page in enumerate(pages):
            positive = compute_image_similarity(page, positives)
            negative = compute_image_similarity(page, negatives) if negatives else 0
            scores.append({"page_index": idx, "positive": positive, "negative": negative})
        return scores


# ── 廢止頁面檢查 ──

def ocr_page_text(page_image: Image.Image) -> str:
    """Plain text of a page from the backend's OCR provider."""
    from backend.ocr_engine import _call_glm_ocr, _pil_to_base64

    result = _call_glm_ocr(
        _pil_to_base64(page_image, "PNG"),
        "OCR",
        raw_mode=True,
        provider=os.getenv("OCR_PROVIDER", "local"),
        model=os.getenv("OCR_MODEL", MODEL_IDS["glm_ocr"]),
    )
    if not result.get("success"):
        raise RuntimeError(result.get("error") or "OCR 失敗")
    return result.get("raw") or ""


async def check_page_voided(page_image: Image.Image) -> tuple[bool, dict]:
    try:
        text = (await asyncio.to_thread(ocr_page_text, page_image)).upper()
    except Exception as exc:
        logger.warning("廢止檢測失敗: %s", exc)
        return False, {"error": str(exc)}
    found = [keyword for keyword in VOID_KEYWORDS if keyword.upper() in text]
    return bool(found), {
        "is_voided": bool(found),
        "found_keywords": found,
        "text_snippet": text[:200],
    }


# ── API ──

class PageMatchResponse(BaseModel):
    success: bool
    matched_page_number: Optional[int] = None
    matching_score: Optional[float] = None
    matched_page_base64: Optional[str] = None
    all_page_scores: Optional[List[dict]] = None
    voided_pages_checked: Optional[List[dict]] = None
    error: Optional[str] = None


class ExtractFeatureRequest(BaseModel):
    image_base64: str


class ExtractFeatureResponse(BaseModel):
    success: bool
    vector: Optional[List[float]] = None
    vector_dimension: Optional[int] = None
    error: Optional[str] = None


async def _read_templates(files: List[UploadFile], required: bool) -> List[Image.Image]:
    label = "正例" if required else "反例"
    images = []
    for template in files:
        if not template.filename:
            if required:
                raise HTTPException(status_code=400, detail="正例範本文件名為空")
            continue
        content = await template.read()
        if not content:
            if required:
                raise HTTPException(status_code=400, detail=f"正例範本 {template.filename} 內容為空")
            logger.warning("反例範本 %s 內容為空，跳過", template.filename)
            continue
        try:
            images.append(Image.open(io.BytesIO(content)).convert("RGB"))
        except Exception as exc:
            if required:
                raise HTTPException(
                    status_code=400,
                    detail=f"無法讀取正例範本 {template.filename}: {exc}。請確認上傳的是有效的圖片檔案（PNG、JPG 等格式）",
                )
            logger.warning("無法載入%s範本 %s: %s，跳過此文件", label, template.filename, exc)
    return images


def _no_match_error(scores: List[dict], positive_threshold: float, negative_threshold: float) -> str:
    max_pos = max((s["positive_similarity"] for s in scores), default=0)
    qualified = [s for s in scores if s["positive_similarity"] >= positive_threshold]
    if qualified:
        min_neg = min(s["negative_similarity"] for s in qualified)
        return (
            f"未找到符合條件的頁面。有 {len(qualified)} 頁達到正例閾值 >= {positive_threshold}，"
            f"但它們的反例分數（最低: {min_neg:.4f}）都未低於反例閾值 <= {negative_threshold}。請降低反例閾值。"
        )
    return (
        f"未找到符合條件的頁面。所有頁面的正例分數（最高: {max_pos:.4f}）都未達到正例閾值 >= "
        f"{positive_threshold}。請降低正例閾值。"
    )


def create_compat_app() -> FastAPI:
    compat = FastAPI(title="CLIP 圖像匹配服務（Omni AI）", description="基於 CLIP 的圖像相似度匹配服務")

    @compat.post("/match-page", response_model=PageMatchResponse)
    async def match_pdf_page(
        pdf_file: UploadFile = File(...),
        positive_templates: List[UploadFile] = File(...),
        negative_templates: List[UploadFile] = File(default=[]),
        positive_threshold: float = Form(0.95),
        negative_threshold: float = Form(0.55),
        skip_voided: bool = Form(False),
        top_n_for_void_check: int = Form(5),
    ):
        """找出 PDF 中最匹配的頁面；skip_voided 時跳過含廢止關鍵字的候選頁"""
        try:
            if pdf_file.content_type != "application/pdf":
                raise HTTPException(status_code=400, detail="請上傳有效的 PDF 檔案")
            pdf_bytes = await pdf_file.read()
            positives = await _read_templates(positive_templates, required=True)
            if not positives:
                raise HTTPException(status_code=400, detail="至少需要提供一張正例範本圖片")
            negatives = await _read_templates(negative_templates, required=False)

            pages = await asyncio.to_thread(pdf_to_images, pdf_bytes, 200)
            raw = await asyncio.to_thread(score_pages, pages, positives, negatives)

            all_scores, candidates = [], []
            for item in raw:
                all_scores.append({
                    "page": item["page_index"] + 1,
                    "positive_similarity": float(item["positive"]),
                    "negative_similarity": float(item["negative"]),
                })
                if item["positive"] >= positive_threshold and item["negative"] <= negative_threshold:
                    candidates.append(item)

            if not candidates:
                return PageMatchResponse(
                    success=False,
                    error=_no_match_error(all_scores, positive_threshold, negative_threshold),
                    all_page_scores=all_scores,
                )

            candidates.sort(key=lambda c: c["positive"], reverse=True)
            voided_pages = []
            best = None
            if skip_voided:
                check_count = min(top_n_for_void_check, len(candidates))
                for candidate in candidates[:check_count]:
                    is_voided, info = await check_page_voided(pages[candidate["page_index"]])
                    if not is_voided:
                        best = candidate
                        break
                    voided_pages.append({
                        "page": candidate["page_index"] + 1,
                        "positive_similarity": float(candidate["positive"]),
                        "negative_similarity": float(candidate["negative"]),
                        "void_detection": info,
                    })
                if best is None:
                    if len(candidates) > check_count:
                        best = min(candidates[check_count:check_count + 5], key=lambda c: c["negative"])
                    else:
                        return PageMatchResponse(
                            success=False,
                            error=f"前 {check_count} 個候選頁面都包含廢止關鍵字，沒有找到有效頁面",
                            voided_pages_checked=voided_pages,
                            all_page_scores=all_scores,
                        )
            else:
                best = min(candidates[:5], key=lambda c: c["negative"])

            buffer = io.BytesIO()
            pages[best["page_index"]].save(buffer, format="PNG")
            return PageMatchResponse(
                success=True,
                matched_page_number=best["page_index"] + 1,
                matching_score=float(best["positive"]),
                matched_page_base64=base64.b64encode(buffer.getvalue()).decode("utf-8"),
                all_page_scores=all_scores,
                voided_pages_checked=voided_pages or None,
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("match-page 失敗")
            return PageMatchResponse(success=False, error=f"處理過程中發生錯誤: {exc}")

    @compat.post("/api/extract-feature", response_model=ExtractFeatureResponse)
    async def extract_image_feature(request: ExtractFeatureRequest):
        """從 Base64 圖像提取已正規化的 512 維 CLIP 向量"""
        try:
            data = request.image_base64
            if "," in data:
                data = data.split(",")[1]
            image = Image.open(io.BytesIO(base64.b64decode(data))).convert("RGB")
            vector = await asyncio.to_thread(extract_feature, image)
            return ExtractFeatureResponse(success=True, vector=vector, vector_dimension=len(vector))
        except Exception as exc:
            logger.warning("向量提取失敗: %s", exc)
            return ExtractFeatureResponse(success=False, error=str(exc))

    @compat.get("/health")
    async def health_check():
        return {"status": "healthy", "message": "CLIP 向量提取服務運行正常"}

    return compat


clip_compat_service = CompatService(
    "CLIP 相容 API",
    create_compat_app,
    port_env="CLIP_COMPAT_PORT",
    host_env="CLIP_COMPAT_HOST",
)
