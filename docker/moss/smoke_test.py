# -*- coding: utf-8 -*-
"""
MOSS 容器冒煙測試

用法（在專案根目錄執行）：
    .venv\\Scripts\\python.exe docker\\moss\\smoke_test.py 錄音檔 [--hotwords "VSCC, TNCAP"]

依序測試 60 秒片段、加熱詞的同一片段、26 分鐘片段，
並記錄啟動時間、顯存與 WSL 記憶體用量。容器會在結束時關閉。
"""
import argparse
import json
import logging
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from backend.config import FFMPEG_DIR, RESULT_DIR  # noqa: E402
from backend.moss_service import (  # noqa: E402
    WSL_DISTRO, MossError, MossIncompleteError, get_free_vram_mb, moss_service,
)

LONG_SECONDS = 26 * 60


def cut_wav(source: str, seconds: int) -> Path:
    out = RESULT_DIR / f"moss_smoke_{seconds}s.wav"
    subprocess.run(
        [str(Path(FFMPEG_DIR) / "ffmpeg.exe"), "-y", "-v", "error", "-i", source,
         "-t", str(seconds), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out)],
        check=True,
    )
    return out


def wsl_available_mb():
    out = subprocess.run(
        ["wsl.exe", "-d", WSL_DISTRO, "--", "cat", "/proc/meminfo"], capture_output=True, text=True,
    ).stdout
    match = re.search(r"MemAvailable:\s+(\d+)", out)
    return int(match.group(1)) // 1024 if match else None


class LowWaterMark:
    """背景取樣，記錄可用顯存與 WSL 可用記憶體的最低值"""

    def __init__(self):
        self.vram = []
        self.ram = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self._stop.wait(5):
            for values, value in ((self.vram, get_free_vram_mb()), (self.ram, wsl_available_mb())):
                if value is not None:
                    values.append(value)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join()


def run_case(name: str, wav: Path, hotwords: str = "") -> dict:
    print(f"\n=== {name} ===")
    started = time.monotonic()
    result = {"name": name, "hotwords": hotwords, "ok": True}
    try:
        segments = moss_service.transcribe(str(wav), hotwords)
    except MossIncompleteError as e:
        segments = e.segments
        result.update(ok=False, error=str(e))
    except MossError as e:
        segments = []
        result.update(ok=False, error=str(e))
    result.update(
        seconds=round(time.monotonic() - started, 1),
        speakers=sorted({s["speaker"] for s in segments}),
        last_end=max((s["end"] for s in segments), default=None),
        segments=segments,
    )
    print(f"{'通過' if result['ok'] else '失敗：' + result['error']}｜耗時 {result['seconds']} 秒｜"
          f"{len(segments)} 段｜語者 {result['speakers']}｜最後一段結束於 {result['last_end']} 秒")
    for s in segments[:8]:
        print(f"  [{s['start']:.2f} → {s['end']:.2f}] {s['speaker']}: {s['text']}")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="MOSS 容器冒煙測試")
    parser.add_argument("audio", help="錄音檔，建議 26 分鐘以上")
    parser.add_argument("--hotwords", default="VSCC, TNCAP")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)

    short_wav = cut_wav(args.audio, 60)
    long_wav = cut_wav(args.audio, LONG_SECONDS)
    report = {"audio": args.audio, "free_vram_before_mb": get_free_vram_mb()}

    started = time.monotonic()
    try:
        with moss_service.session(lambda m: print(m, flush=True)):
            report["startup_seconds"] = round(time.monotonic() - started, 1)
            report["free_vram_loaded_mb"] = get_free_vram_mb()
            with LowWaterMark() as low:
                report["cases"] = [
                    run_case("60 秒", short_wav),
                    run_case("60 秒＋熱詞", short_wav, args.hotwords),
                    run_case("26 分鐘", long_wav),
                ]
            report["min_free_vram_mb"] = min(low.vram, default=None)
            report["min_wsl_available_mb"] = min(low.ram, default=None)
    except MossError as e:
        report["error"] = str(e)
        print(f"\n啟動失敗：{e}")
    finally:
        short_wav.unlink(missing_ok=True)
        long_wav.unlink(missing_ok=True)

    time.sleep(5)
    moss_service.wait_idle()
    report["free_vram_after_mb"] = get_free_vram_mb()
    out = RESULT_DIR / "moss_smoke.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n=== 資源 ===")
    for key in ("startup_seconds", "free_vram_before_mb", "free_vram_loaded_mb", "min_free_vram_mb",
                "min_wsl_available_mb", "free_vram_after_mb"):
        print(f"{key}: {report.get(key)}")
    print(f"完整結果：{out}")
    return 0 if "error" not in report and all(c["ok"] for c in report["cases"]) else 1


if __name__ == "__main__":
    sys.exit(main())
