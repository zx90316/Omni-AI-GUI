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

from backend.config import BASE_DIR, RESULT_DIR

logger = logging.getLogger(__name__)

COMPOSE_DIR = BASE_DIR / "docker" / "moss"
LOG_PATH = RESULT_DIR / "moss.log"
SERVED_MODEL = "moss"

WSL_DISTRO = os.environ.get("MOSS_WSL_DISTRO", "Ubuntu-26.04")
BASE_URL = os.environ.get("MOSS_BASE_URL", "http://127.0.0.1:8100").rstrip("/")
MIN_FREE_VRAM_MB = int(os.environ.get("MOSS_MIN_FREE_VRAM_MB", "10500"))
START_TIMEOUT = int(os.environ.get("MOSS_START_TIMEOUT", "900"))

# 兩次回傳之間的最長等待時間；長音訊要先編碼完才會有第一段輸出
READ_TIMEOUT = 900

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

Segment = Dict[str, Any]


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
    def session(self, on_status: Optional[Callable[[str], None]] = None):
        """
        取得 MOSS 使用權，期間容器保持運作。

        同時只有一個任務能進入；離開時若沒有其他任務等待，就停止容器。
        """
        notify = on_status or (lambda message: None)

        with self._cond:
            must_wait = self._busy
        if must_wait:
            notify("排隊中，等待前一個轉錄任務完成...")

        with self._cond:
            self._waiting += 1
            try:
                while self._busy:
                    self._cond.wait()
                self._busy = True
            finally:
                self._waiting -= 1

        try:
            self._ensure_started(notify)
            yield self
        finally:
            with self._cond:
                last = self._waiting == 0
            if last and self._proc is not None:
                # 關閉容器要數十秒，放到背景執行，讓任務先存結果；關完才放行下一個任務
                threading.Thread(target=self._stop_and_release, daemon=True).start()
            else:
                self._release()

    def _stop_and_release(self):
        try:
            self.stop()
        finally:
            self._release()

    def _release(self):
        with self._cond:
            self._busy = False
            self._cond.notify_all()

    def wait_idle(self, timeout: Optional[float] = None) -> bool:
        """等到沒有任務且容器已停止"""
        with self._cond:
            return self._cond.wait_for(lambda: not self._busy, timeout)

    # ============================================
    # 容器啟停
    # ============================================

    def is_healthy(self) -> bool:
        try:
            return self._http.get(f"{BASE_URL}/health", timeout=3).status_code == 200
        except requests.RequestException:
            return False

    def _wsl_compose(self, *args: str) -> List[str]:
        return ["wsl.exe", "-d", WSL_DISTRO, "--cd", str(COMPOSE_DIR),
                "--", "docker", "compose", *args]

    def _ensure_started(self, notify: Callable[[str], None]):
        healthy = self.is_healthy()
        if healthy and self._proc is not None and self._proc.poll() is None:
            return

        if not healthy:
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

        started = time.monotonic()
        while not self.is_healthy():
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
        try:
            out = subprocess.run(
                ["wsl.exe", "--list", "--running", "--quiet"],
                capture_output=True, timeout=30, env={**os.environ, "WSL_UTF8": "1"},
                creationflags=_NO_WINDOW,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return
        running = out.replace(b"\x00", b"").decode("utf-8", errors="ignore").split()
        if WSL_DISTRO in running:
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
        try:
            raw = LOG_PATH.read_bytes()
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

    # ============================================
    # 轉錄
    # ============================================

    def transcribe(
        self,
        wav_path: str,
        hotwords: str = "",
        on_segment: Optional[Callable[[Segment], None]] = None,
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
