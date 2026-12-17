# -*- coding: utf-8 -*-
"""
測試 MOSS 服務的排隊、啟停與串流解析（不需要 GPU 或 Docker）

執行：.venv\\Scripts\\python.exe -m unittest tests.test_moss_service
"""
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from backend import moss_service as ms


def seg(i, start, end, speaker, text):
    return {"type": "transcript.text.segment", "id": f"seg_{i}",
            "start": start, "end": end, "speaker": speaker, "text": text}


DONE = {"type": "transcript.text.done", "text": "", "usage": {}}


class FakeVllm(BaseHTTPRequestHandler):
    """依 server.events 回傳 SSE，並記下收到的請求"""

    def do_GET(self):
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        self.server.body = self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(self.server.status)
        self.end_headers()
        for event in self.server.events:
            self.wfile.write(f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def log_message(self, *args):
        pass


class TranscribeTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeVllm)
        self.server.status, self.server.events = 200, []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        patcher = mock.patch.object(ms, "BASE_URL", f"http://127.0.0.1:{self.server.server_port}")
        patcher.start()
        self.addCleanup(patcher.stop)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.wav = str(Path(tmp.name) / "a.wav")
        Path(self.wav).write_bytes(b"RIFF")
        self.service = ms.MossService()
        self.addCleanup(self.service._http.close)

    def test_returns_segments_and_reports_each(self):
        self.server.events = [
            {"type": "transcript.text.delta", "delta": "你好", "segment_id": "seg_0"},
            seg(0, 0.5, 1.5, "S01", "你好"),
            seg(1, 2.0, 3.0, "S02", "晚餐吃什麼"),
            DONE,
        ]
        seen = []
        result = self.service.transcribe(self.wav, "VSCC、TNCAP，VSCC", seen.append)
        self.assertEqual(result, [
            {"start": 0.5, "end": 1.5, "speaker": "S01", "text": "你好"},
            {"start": 2.0, "end": 3.0, "speaker": "S02", "text": "晚餐吃什麼"},
        ])
        self.assertEqual(seen, result)
        self.assertIn(b"VSCC, TNCAP\r\n", self.server.body)
        self.assertIn(b"diarized_json", self.server.body)

    def test_no_hotwords_field_when_empty(self):
        self.server.events = [DONE]
        self.assertEqual(self.service.transcribe(self.wav, " ， "), [])
        self.assertNotIn(b"hotwords", self.server.body)

    def test_stream_error_keeps_partial_segments(self):
        self.server.events = [seg(0, 0, 1, "S01", "前半"), {"error": {"message": "invalid transcript"}}]
        with self.assertRaises(ms.MossIncompleteError) as ctx:
            self.service.transcribe(self.wav)
        self.assertEqual(len(ctx.exception.segments), 1)
        self.assertIn("invalid transcript", str(ctx.exception))

    def test_missing_done_event_is_incomplete(self):
        self.server.events = [seg(0, 0, 1, "S01", "前半")]
        with self.assertRaises(ms.MossIncompleteError):
            self.service.transcribe(self.wav)

    def test_http_error(self):
        self.server.status = 400
        with self.assertRaises(ms.MossError) as ctx:
            self.service.transcribe(self.wav)
        self.assertNotIsInstance(ctx.exception, ms.MossIncompleteError)

    def test_connection_refused(self):
        with mock.patch.object(ms, "BASE_URL", "http://127.0.0.1:9"):
            with self.assertRaises(ms.MossError):
                self.service.transcribe(self.wav)


class SessionTest(unittest.TestCase):
    def setUp(self):
        self.service = ms.MossService()
        self.addCleanup(self.service._http.close)
        self.calls = []
        self.service._ensure_started = lambda notify: self.calls.append("start")
        self.service.stop = lambda: self.calls.append("stop")
        self.service._proc = object()  # 視為容器執行中

    def test_queue_runs_one_at_a_time_and_stops_once(self):
        active, peak, messages = [], [], []

        def job(n):
            with self.service.session(messages.append):
                active.append(n)
                peak.append(len(active))
                time.sleep(0.1)
                active.remove(n)

        threads = [threading.Thread(target=job, args=(n,)) for n in range(3)]
        for t in threads:
            t.start()
            time.sleep(0.02)
        for t in threads:
            t.join(5)
        self.assertTrue(self.service.wait_idle(5))
        self.assertEqual(peak, [1, 1, 1])
        self.assertEqual(self.calls.count("stop"), 1)
        self.assertEqual(self.calls[-1], "stop")
        self.assertEqual(sum("排隊中" in m for m in messages), 2)

    def test_job_failure_releases_and_stops(self):
        with self.assertRaises(ValueError):
            with self.service.session():
                raise ValueError
        self.assertTrue(self.service.wait_idle(5))
        self.assertEqual(self.calls, ["start", "stop"])
        with self.service.session():
            pass
        self.assertTrue(self.service.wait_idle(5))
        self.assertEqual(self.calls, ["start", "stop"] * 2)

    def test_stopping_blocks_next_job_but_not_current_result(self):
        stopping = threading.Event()
        self.service.stop = lambda: (stopping.wait(5), self.calls.append("stop"))
        with self.service.session():
            pass  # 容器還沒關完就離開
        self.assertEqual(self.calls, ["start"])
        threading.Timer(0.1, stopping.set).start()
        with self.service.session():
            pass
        self.assertTrue(self.service.wait_idle(5))
        self.assertEqual(self.calls, ["start", "stop"] * 2)


class StartupTest(unittest.TestCase):
    def setUp(self):
        self.service = ms.MossService()
        self.addCleanup(self.service._http.close)
        self.service.is_healthy = lambda: False

    def test_insufficient_vram_does_not_launch(self):
        with mock.patch.object(ms, "get_free_vram_mb", return_value=500), \
                mock.patch.object(ms.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(ms.MossError, "顯存不足"):
                with self.service.session():
                    pass
        popen.assert_not_called()

    def test_early_exit_reports_log_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "moss.log"

            def popen(*args, stdout, **kwargs):
                stdout.write("There is no distribution".encode("utf-16-le"))
                return mock.Mock(poll=lambda: 1)

            with mock.patch.object(ms, "get_free_vram_mb", return_value=None), \
                    mock.patch.object(ms, "LOG_PATH", log), \
                    mock.patch.object(ms.subprocess, "Popen", side_effect=popen):
                with self.assertRaisesRegex(ms.MossError, "There is no distribution"):
                    with self.service.session():
                        pass

    def test_cleanup_stale_only_when_distro_running(self):
        for output, expected in ((b"Ubuntu-26.04\r\n", 1), (b"Other\r\n", 0), (b"", 0)):
            with self.subTest(output=output), \
                    mock.patch.object(ms, "WSL_DISTRO", "Ubuntu-26.04"), \
                    mock.patch.object(ms.subprocess, "run", return_value=mock.Mock(stdout=output)), \
                    mock.patch.object(self.service, "_compose_down") as down:
                self.service.cleanup_stale()
                self.assertEqual(down.call_count, expected)


if __name__ == "__main__":
    unittest.main()
