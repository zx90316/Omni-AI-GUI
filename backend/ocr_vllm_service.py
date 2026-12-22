# -*- coding: utf-8 -*-
"""
GLM-OCR vLLM 容器服務

管理 WSL2 內 GLM-OCR vLLM 容器的啟停（compose 設定在 docker/glm-ocr）。
- 有 OCR 請求時才啟動；閒置 OCR_VLLM_IDLE_SECONDS 秒後自動停止。
- 顯存無法與 MOSS 同時容納：MOSS 啟動前會呼叫 suspend()，等進行中的請求做完後
  關閉容器；MOSS 結束後 resume()，期間新的 OCR 請求排隊等待。
"""
import logging
import os
import subprocess
import threading
import time
from contextlib import contextmanager
from typing import Callable, List, Optional

import requests

from backend.config import BASE_DIR, RESULT_DIR, _positive_int_env
from backend.moss_service import (
    WSL_DISTRO,
    _NO_WINDOW,
    _unload_idle_models,
    _wsl_distros,
    get_free_vram_mb,
    moss_service,
    read_log_tail,
)

logger = logging.getLogger(__name__)

COMPOSE_DIR = BASE_DIR / "docker" / "glm-ocr"
LOG_PATH = RESULT_DIR / "glm-ocr.log"
SERVED_MODEL = "glm-ocr"

BASE_URL = (os.environ.get("OCR_VLLM_BASE_URL") or "http://127.0.0.1:8101").rstrip("/")
# compose.yaml 的 --gpu-memory-utilization=0.40 在 16 GB 顯卡上約需 6.5 GB 可用顯存
MIN_FREE_VRAM_MB = _positive_int_env("OCR_VLLM_MIN_FREE_VRAM_MB", 6700)
START_TIMEOUT = _positive_int_env("OCR_VLLM_START_TIMEOUT", 600)
IDLE_SECONDS = _positive_int_env("OCR_VLLM_IDLE_SECONDS", 600)
# 語音辨識占用 GPU 時，OCR 請求最多等待的秒數
GPU_WAIT_TIMEOUT = 3600

Check = Callable[[], None]


class OCRVLLMError(RuntimeError):
    """GLM-OCR 容器無法啟動或無法取得 GPU"""


class OCRVLLMService:
    """GLM-OCR 容器的生命週期"""

    def __init__(self):
        self._cond = threading.Condition()
        self._active = 0            # 進行中的請求數
        self._suspended = False     # MOSS 正在使用 GPU
        self._last_used = 0.0
        self._lifecycle_lock = threading.RLock()  # 串行化啟動與停止
        self._proc: Optional[subprocess.Popen] = None
        self._watchdog: Optional[threading.Thread] = None
        self._http = requests.Session()
        # 不使用系統代理，否則本機請求會被送到代理伺服器
        self._http.trust_env = False

    @property
    def base_url(self) -> str:
        return BASE_URL

    @property
    def running(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    @staticmethod
    def is_installed() -> bool:
        """執行容器的 WSL 發行版是否存在（不會喚醒 WSL）"""
        return WSL_DISTRO in _wsl_distros()

    def is_healthy(self) -> bool:
        try:
            return self._http.get(f"{BASE_URL}/health", timeout=3).status_code == 200
        except requests.RequestException:
            return False

    # ============================================
    # 請求
    # ============================================

    @contextmanager
    def request(self):
        """在一次 OCR 推論期間保持容器運作；容器未啟動就先啟動"""
        deadline = time.monotonic() + GPU_WAIT_TIMEOUT
        with self._cond:
            if self._suspended:
                logger.info("語音辨識正在使用 GPU，OCR 請求排隊等待")
            while self._suspended:
                # 排隊中的轉錄任務被取消時沒有人呼叫 resume()，MOSS 閒置就自行恢復
                if not moss_service.busy:
                    self._suspended = False
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise OCRVLLMError("語音辨識正在使用 GPU，OCR 等待逾時，請稍後再試。")
                self._cond.wait(min(remaining, 1.0))
            self._active += 1
        try:
            self._ensure_started()
            yield BASE_URL
        finally:
            with self._cond:
                self._active -= 1
                self._last_used = time.monotonic()
                self._cond.notify_all()

    # ============================================
    # 讓位給 MOSS
    # ============================================

    def suspend(self, notify: Callable[[str], None], check: Optional[Check] = None):
        """暫停接受新請求，等進行中的請求做完後停止容器，釋放顯存"""
        check = check or (lambda: None)
        with self._cond:
            self._suspended = True
            if self._active:
                notify("等待進行中的 OCR 完成，以釋放 GPU...")
            try:
                while self._active:
                    self._cond.wait(0.25)
                    check()
            except BaseException:
                self._suspended = False
                self._cond.notify_all()
                raise
        if self._proc is not None:
            notify("關閉 OCR 服務以釋放 GPU...")
        self.stop()

    def resume(self):
        """MOSS 結束後恢復接受 OCR 請求"""
        with self._cond:
            if self._suspended:
                self._suspended = False
                self._cond.notify_all()

    # ============================================
    # 容器啟停
    # ============================================

    def _wsl_compose(self, *args: str) -> List[str]:
        return ["wsl.exe", "-d", WSL_DISTRO, "--cd", str(COMPOSE_DIR),
                "--", "docker", "compose", *args]

    def _ensure_started(self):
        with self._lifecycle_lock:
            if self.running and self.is_healthy():
                return
            if not self.running:
                self._launch()

            started = time.monotonic()
            while not self.is_healthy():
                if not self.running:
                    self._proc = None
                    raise OCRVLLMError(
                        f"GLM-OCR 服務啟動失敗，安裝步驟見 docker/glm-ocr/README.md。日誌末段：\n{self._log_tail()}"
                    )
                if time.monotonic() - started > START_TIMEOUT:
                    self.stop()
                    raise OCRVLLMError(
                        f"GLM-OCR 服務在 {START_TIMEOUT} 秒內未就緒。日誌末段：\n{self._log_tail()}"
                    )
                time.sleep(2)
            logger.info("GLM-OCR 服務已就緒（%.0f 秒）", time.monotonic() - started)

    def _launch(self):
        free = get_free_vram_mb()
        if free is not None and free < MIN_FREE_VRAM_MB:
            _unload_idle_models()
            free = get_free_vram_mb()
        if free is not None and free < MIN_FREE_VRAM_MB:
            raise OCRVLLMError(
                f"顯存不足，無法啟動 GLM-OCR 服務：目前可用 {free} MB，需要 {MIN_FREE_VRAM_MB} MB。"
                "請先關閉其他使用 GPU 的程式再重試。"
            )

        logger.info("啟動 GLM-OCR vLLM 服務")
        try:
            # 前景執行 docker compose up：WSL 沒有前景程序時會自動關閉，連同容器一起停止
            with open(LOG_PATH, "wb") as log:
                self._proc = subprocess.Popen(
                    self._wsl_compose("up", "--no-color"),
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    env={**os.environ, "WSL_UTF8": "1"}, creationflags=_NO_WINDOW,
                )
        except OSError as e:
            raise OCRVLLMError(f"無法執行 WSL：{e}。安裝步驟見 docker/glm-ocr/README.md。") from e
        self._last_used = time.monotonic()
        self._start_watchdog()

    def _start_watchdog(self):
        if self._watchdog is not None and self._watchdog.is_alive():
            return
        self._watchdog = threading.Thread(target=self._watch_idle, name="ocr-vllm-idle", daemon=True)
        self._watchdog.start()

    def _watch_idle(self):
        """閒置超過 IDLE_SECONDS 就停止容器"""
        while self._proc is not None:
            time.sleep(min(15, IDLE_SECONDS))
            with self._cond:
                idle = self._active == 0 and time.monotonic() - self._last_used >= IDLE_SECONDS
            if idle and self._proc is not None:
                logger.info("GLM-OCR 服務閒置 %d 秒，停止容器", IDLE_SECONDS)
                self.stop(only_if_idle=True)

    def stop(self, only_if_idle: bool = False):
        """停止並移除容器，釋放顯存（模型保留在 volume）"""
        with self._lifecycle_lock:
            if self._proc is None:
                return
            if only_if_idle:
                with self._cond:
                    if self._active or time.monotonic() - self._last_used < IDLE_SECONDS:
                        return
            self._compose_down()
            try:
                self._proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None

    def cleanup_stale(self):
        """清除上次後端異常結束時留下的容器；WSL 沒在執行就不喚醒它"""
        with self._lifecycle_lock:
            if self._proc is None and WSL_DISTRO in _wsl_distros("--running"):
                self._compose_down()

    def _compose_down(self):
        try:
            result = subprocess.run(
                self._wsl_compose("down", "--timeout", "5"),
                capture_output=True, timeout=120, env={**os.environ, "WSL_UTF8": "1"},
                creationflags=_NO_WINDOW,
            )
            if result.returncode != 0:
                logger.error("停止 GLM-OCR 容器失敗: %s",
                             result.stderr.decode("utf-8", errors="replace").strip())
        except (OSError, subprocess.SubprocessError) as e:
            logger.error("停止 GLM-OCR 容器失敗: %s", e)

    @staticmethod
    def _log_tail(lines: int = 15) -> str:
        return read_log_tail(LOG_PATH, lines)

    def status(self) -> dict:
        with self._cond:
            return {
                "running": self.running,
                "active_requests": self._active,
                "suspended": self._suspended,
                "idle_seconds": IDLE_SECONDS,
            }


ocr_vllm_service = OCRVLLMService()
