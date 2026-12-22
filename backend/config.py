# -*- coding: utf-8 -*-
"""
Omni AI 配置管理
"""
import os
from pathlib import Path
from dotenv import load_dotenv


def _positive_int_env(name: str, default: int, minimum: int = 1) -> int:
    """Read a positive integer without making application import fragile."""
    try:
        return max(minimum, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default

# 載入 .env 檔案。Manager 啟動時已把當時的 .env 放進環境變數並傳給後端，
# 這裡覆蓋它們，讓「改 .env 後只重啟後端」也能套用新值。
load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)

# 路徑配置（此檔案位於 backend/，BASE_DIR 指向專案根目錄）
BASE_DIR = Path(__file__).parent.parent
RESULT_DIR = BASE_DIR / "results"
RESULT_DIR.mkdir(exist_ok=True)

# 音訊處理
AUDIO_SAMPLE_RATE = 16000
ASR_MAX_UPLOAD_MB = _positive_int_env("ASR_MAX_UPLOAD_MB", 2048)
ASR_TASK_TIMEOUT_SECONDS = _positive_int_env("ASR_TASK_TIMEOUT_SECONDS", 4 * 60 * 60, 60)

# FFmpeg 路徑（yt-dlp 音頻轉檔用）
FFMPEG_DIR = str(BASE_DIR / "ffmpeg-master-latest-win64-gpl-shared" / "bin")

# ASR 模型配置（模型在 vLLM 容器內執行，見 moss_service.py 與 docker/moss/）
MODELS = {
    "MOSS 0.9B": "OpenMOSS-Team/MOSS-Transcribe-Diarize",
}
DEFAULT_MODEL = "MOSS 0.9B"

# MOSS 自動辨識語言，vLLM 的實作不接受語言參數
LANGUAGES = {
    "自動": "auto",
}
DEFAULT_LANGUAGE = "自動"
