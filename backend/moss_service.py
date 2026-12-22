# -*- coding: utf-8 -*-
"""
MOSS-Transcribe-Diarize 服務

管理 WSL2 內 vLLM 容器的啟停，並呼叫其 /v1/audio/transcriptions API。
vLLM 啟動後會一直占用大部分顯存，因此只在有任務時執行：
任務逐一處理，沒有人排隊時就停止容器。
"""
import json
import logging
import os
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import requests

from backend.config import BASE_DIR, RESULT_DIR, _positive_int_env

logger = logging.getLogger(__name__)

COMPOSE_DIR = BASE_DIR / "docker" / "moss"
LOG_PATH = RESULT_DIR / "moss.log"
SERVED_MODEL = "moss"

WSL_DISTRO = os.environ.get("MOSS_WSL_DISTRO") or "Ubuntu-26.04"
BASE_URL = (os.environ.get("MOSS_BASE_URL") or "http://127.0.0.1:8100").rstrip("/")
MIN_FREE_VRAM_MB = _positive_int_env("MOSS_MIN_FREE_VRAM_MB", 10500)
START_TIMEOUT = _positive_int_env("MOSS_START_TIMEOUT", 900)

# 兩次回傳之間的最長等待時間；長音訊要先編碼完才會有第一段輸出
READ_TIMEOUT = 900

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

Segment = Dict[str, Any]
# 由呼叫端提供；任務已取消或逾時就丟出例外
Check = Callable[[], None]


class MossError(RuntimeError):
    """MOSS 服務無法啟動或請求失敗"""


class MossIncompleteError(MossError):
    """轉錄中途結束，只取得部分段落"""

    def __init__(self, message: str, segments: List[Segment]):
        super().__init__(message)
        self.segments = segments


def normalize_hotwords(hotwords: Optional[str]) -> str:
    """將使用者輸入的熱詞整理成以逗號分隔、不重複的清單"""
    words = (w.strip() for w in re.split(r"[,，、;；\n]+", hotwords or ""))
    return ", ".join(dict.fromkeys(w for w in words if w))


def get_free_vram_mb() -> Optional[int]:
    """取得第一張 GPU 的可用顯存（MB），無法偵測時回傳 None"""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=15, creationflags=_NO_WINDOW,
        ).stdout
        return int(out.splitlines()[0])
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return None


def _unload_idle_models():
    """卸載後端內目前沒人使用的模型（OCR、CLIP、BGE），下次使用時會自動重新載入。

    設為常駐的模型（例如開啟 BGE 相容 API 時的 BGE）不卸載，
    以免外部服務的請求變慢。
    """
    from backend.model_lifecycle import model_idle_manager

    for name, state in model_idle_manager.status().items():
        if state["loaded"] and not state["active"] and not state.get("keep_alive"):
            model_idle_manager.unload_now(name)


def _wsl_distros(*options: str) -> List[str]:
    """列出 WSL 發行版名稱；沒有安裝 WSL 時回傳空清單"""
    try:
        out = subprocess.run(
            ["wsl.exe", "--list", "--quiet", *options],
            capture_output=True, timeout=30, env={**os.environ, "WSL_UTF8": "1"},
            creationflags=_NO_WINDOW,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return out.replace(b"\x00", b"").decode("utf-8", errors="ignore").split()


def read_log_tail(path: Path, lines: int = 15) -> str:
    """取出 compose 日誌末段，並補上前段的根本錯誤"""
    try:
        raw = path.read_bytes()
    except OSError:
        return "（無日誌）"
    # wsl.exe 本身的錯誤訊息可能是 UTF-16，容器輸出則是 UTF-8
    encoding = "utf-16-le" if b"\x00" in raw else "utf-8"
    text = raw.decode(encoding, errors="replace")
    content = [line.rstrip() for line in text.splitlines() if line.strip()]
    tail = content[-lines:]
    # vLLM 的根本原因在前段，末段只有通用的初始化失敗訊息
    cause = next((line for line in content if re.search(r"\b\w*Error: ", line)), None)
    if cause and cause not in tail:
        tail = [cause, "..."] + tail
    return "\n".join(tail)


class MossService:
    """容器生命週期與轉錄 API 用戶端"""

    def __init__(self):
        self._cond = threading.Condition()
        self._busy = False
        self._waiting = 0
        self._stop_lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._http = requests.Session()
        # 不使用系統代理，否則本機請求會被送到代理伺服器
        self._http.trust_env = False

    # ============================================
    # 任務排隊
    # ============================================

    @contextmanager
    def session(
        self,
        on_status: Optional[Callable[[str], None]] = None,
        check: Optional[Check] = None,
    ):
        """
        取得 MOSS 使用權，期間容器保持運作。

        同時只有一個任務能進入；離開時若沒有其他任務等待，就停止容器。
        """
        notify = on_status or (lambda message: None)
        check = check or (lambda: None)

        with self._cond:
            must_wait = self._busy
        if must_wait:
            notify("排隊中，等待前一個轉錄任務完成...")

        with self._cond:
            self._waiting += 1
            try:
                while self._busy:
                    self._cond.wait(0.25)
                    check()
                self._busy = True
            finally:
                self._waiting -= 1

        try:
            from backend.ocr_vllm_service import ocr_vllm_service

            # 顯存無法同時容納兩個 vLLM 容器：先讓 OCR 容器關閉，MOSS 停止後才恢復
            ocr_vllm_service.suspend(notify, check)
            self._ensure_started(notify, check)
            yield self
        finally:
            with self._cond:
                last = self._waiting == 0
            if last and self._proc is not None:
                # 關閉容器要數十秒，放到背景執行，讓任務先存結果；關完才放行下一個任務
                threading.Thread(target=self._stop_and_release, daemon=True).start()
            else:
                if last:
                    self._resume_ocr()
                self._release()

    def _stop_and_release(self):
        try:
            self.stop()
        finally:
            # 先恢復 OCR 再放行：下一個轉錄任務取得使用權後會再暫停 OCR
            with self._cond:
                idle = self._waiting == 0
            if idle:
                self._resume_ocr()
            self._release()

    def _release(self):
        with self._cond:
            self._busy = False
            self._cond.notify_all()

    @staticmethod
    def _resume_ocr():
        from backend.ocr_vllm_service import ocr_vllm_service

        ocr_vllm_service.resume()

    def wait_idle(self, timeout: Optional[float] = None) -> bool:
        """等到沒有任務且容器已停止"""
        with self._cond:
            return self._cond.wait_for(lambda: not self._busy, timeout)

    # ============================================
    # 容器啟停
    # ============================================

    @property
    def busy(self) -> bool:
        """是否有任務進行中，或容器仍在關閉"""
        return self._busy

    @staticmethod
    def is_installed() -> bool:
        """執行 MOSS 的 WSL 發行版是否存在（不會喚醒 WSL）"""
        return WSL_DISTRO in _wsl_distros()

    def is_healthy(self) -> bool:
        try:
            return self._http.get(f"{BASE_URL}/health", timeout=3).status_code == 200
        except requests.RequestException:
            return False

    def _wsl_compose(self, *args: str) -> List[str]:
        return ["wsl.exe", "-d", WSL_DISTRO, "--cd", str(COMPOSE_DIR),
                "--", "docker", "compose", *args]

    def _ensure_started(self, notify: Callable[[str], None], check: Check):
        # 前一個任務可能在容器啟動途中取消，此時沿用啟動中的容器
        if self._proc is None or self._proc.poll() is not None:
            self._launch(notify)

        started = time.monotonic()
        while not self.is_healthy():
            check()
            # stop() 可能在後端關閉時從另一個執行緒清掉 _proc
            if self._proc is None or self._proc.poll() is not None:
                self._proc = None
                raise MossError(
                    f"MOSS 服務啟動失敗，安裝步驟見 docker/moss/README.md。日誌末段：\n{self._log_tail()}"
                )
            elapsed = int(time.monotonic() - started)
            if elapsed > START_TIMEOUT:
                self.stop()
                raise MossError(
                    f"MOSS 服務在 {START_TIMEOUT} 秒內未就緒。日誌末段：\n{self._log_tail()}"
                )
            notify(f"載入 MOSS 模型中...（已等待 {elapsed} 秒）")
            time.sleep(3)

    def _launch(self, notify: Callable[[str], None]):
        if not self.is_healthy():
            free = get_free_vram_mb()
            if free is not None and free < MIN_FREE_VRAM_MB:
                notify("釋放閒置模型占用的顯存...")
                _unload_idle_models()
                free = get_free_vram_mb()
            if free is not None and free < MIN_FREE_VRAM_MB:
                raise MossError(
                    f"顯存不足，無法啟動 MOSS：目前可用 {free} MB，需要 {MIN_FREE_VRAM_MB} MB。"
                    "請先關閉其他使用 GPU 的程式再重試。"
                )

        notify("啟動 MOSS 語音辨識服務...")
        try:
            # 前景執行 docker compose up：WSL 沒有前景程序時會自動關閉，連同容器一起停止
            with open(LOG_PATH, "wb") as log:
                self._proc = subprocess.Popen(
                    self._wsl_compose("up", "--no-color"),
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    env={**os.environ, "WSL_UTF8": "1"}, creationflags=_NO_WINDOW,
                )
        except OSError as e:
            raise MossError(f"無法執行 WSL：{e}。安裝步驟見 docker/moss/README.md。") from e

    def stop(self):
        """停止並移除容器，釋放顯存（模型保留在 volume）"""
        with self._stop_lock:
            if self._proc is None:
                return
            self._compose_down()
            try:
                self._proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None

    def cleanup_stale(self):
        """清除上次後端異常結束時留下的容器；WSL 沒在執行就不喚醒它"""
        with self._cond:
            if self._busy:
                return  # 已有任務在啟動容器，compose up 會自行取代殘留的容器
            self._busy = True
        try:
            self._cleanup_stale()
        finally:
            self._release()

    def _cleanup_stale(self):
        if WSL_DISTRO in _wsl_distros("--running"):
            self._compose_down()

    def _compose_down(self):
        try:
            result = subprocess.run(
                self._wsl_compose("down", "--timeout", "5"),
                capture_output=True, timeout=120, env={**os.environ, "WSL_UTF8": "1"},
                creationflags=_NO_WINDOW,
            )
            if result.returncode != 0:
                logger.error("停止 MOSS 容器失敗: %s",
                             result.stderr.decode("utf-8", errors="replace").strip())
        except (OSError, subprocess.SubprocessError) as e:
            logger.error("停止 MOSS 容器失敗: %s", e)

    @staticmethod
    def _log_tail(lines: int = 15) -> str:
        return read_log_tail(LOG_PATH, lines)

    # ============================================
    # 轉錄
    # ============================================

    def transcribe(
        self,
        wav_path: str,
        hotwords: str = "",
        on_segment: Optional[Callable[[Segment], None]] = None,
        check: Optional[Check] = None,
    ) -> List[Segment]:
        """
        轉錄單一音訊檔（單次上限見 compose.yaml 的 --max-model-len）

        Returns:
            [{start, end, speaker, text}, ...]，時間以秒計、相對於此檔開頭

        Raises:
            MossIncompleteError: 輸出中途結束，例外的 segments 含已取得的段落
        """
        data = {
            "model": SERVED_MODEL,
            "response_format": "diarized_json",
            "temperature": "0",
            "stream": "true",
        }
        hotwords = normalize_hotwords(hotwords)
        if hotwords:
            data["hotwords"] = hotwords

        segments: List[Segment] = []
        try:
            with open(wav_path, "rb") as f, self._http.post(
                f"{BASE_URL}/v1/audio/transcriptions",
                data=data,
                files={"file": (Path(wav_path).name, f, "audio/wav")},
                stream=True,
                timeout=(10, READ_TIMEOUT),
            ) as resp:
                if resp.status_code != 200:
                    raise MossError(f"MOSS 轉錄請求失敗（HTTP {resp.status_code}）：{resp.text[:500]}")

                for line in resp.iter_lines():
                    if check:
                        check()  # 中止時離開 with 會斷線，vLLM 隨即停止推論
                    if not line.startswith(b"data: ") or line == b"data: [DONE]":
                        continue
                    event = json.loads(line[6:])
                    if "error" in event:
                        error = event["error"]
                        message = error.get("message") if isinstance(error, dict) else error
                        raise MossIncompleteError(f"MOSS 轉錄中途失敗：{message}", segments)
                    if event.get("type") == "transcript.text.segment":
                        segment = {k: event[k] for k in ("start", "end", "speaker", "text")}
                        segments.append(segment)
                        if on_segment:
                            on_segment(segment)
                    elif event.get("type") == "transcript.text.done":
                        logger.info("MOSS 轉錄完成，token 用量: %s", event.get("usage"))
                        return segments
        except requests.RequestException as e:
            raise MossIncompleteError(f"與 MOSS 服務的連線中斷：{e}", segments) from e

        raise MossIncompleteError("MOSS 轉錄未正常結束", segments)


moss_service = MossService()
