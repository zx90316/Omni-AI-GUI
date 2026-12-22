# -*- coding: utf-8 -*-
"""
測試 GLM-OCR 容器的按需啟動、閒置關閉、讓位給 MOSS，以及 vllm provider（不需要 GPU 或 Docker）

執行：.venv\\Scripts\\python.exe -m unittest tests.test_ocr_vllm_service
"""
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from PIL import Image

from backend import moss_service as ms
from backend import ocr_vllm_service as ovs
from backend.ocr_providers import GenerationOptions, ManagedVLLMOCRProvider, OCRProviderError


class FakeProc:
    """模擬前景執行的 docker compose up"""

    def __init__(self):
        self.exited = False

    def poll(self):
        return 0 if self.exited else None

    def wait(self, timeout=None):
        self.exited = True

    def kill(self):
        self.exited = True


def make_service():
    """回傳啟動、停止都不碰 WSL 的服務；launches 記錄啟動次數"""
    service = ovs.OCRVLLMService()
    service.launches = 0
    service.downs = 0

    def launch():
        service.launches += 1
        time.sleep(0.05)  # 讓並行的請求有機會同時進入
        service._proc = FakeProc()

    def down():
        service.downs += 1

    service._launch = launch
    service._compose_down = down
    service.is_healthy = lambda: service.running
    return service


class RequestTest(unittest.TestCase):
    def test_concurrent_requests_start_container_once(self):
        service = make_service()

        def use():
            with service.request():
                time.sleep(0.02)

        threads = [threading.Thread(target=use) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(service.launches, 1)
        self.assertTrue(service.running)
        self.assertEqual(service.status()["active_requests"], 0)

    def test_running_container_is_reused(self):
        service = make_service()
        with service.request():
            pass
        with service.request():
            pass
        self.assertEqual(service.launches, 1)

    def test_container_that_exited_is_relaunched(self):
        service = make_service()
        with service.request():
            pass
        service._proc.exited = True
        with service.request():
            pass
        self.assertEqual(service.launches, 2)

    def test_early_exit_reports_log_tail(self):
        service = make_service()

        def launch_and_die():
            proc = FakeProc()
            proc.exited = True
            service._proc = proc

        service._launch = launch_and_die
        with mock.patch.object(service, "_log_tail", return_value="ValueError: boom"):
            with self.assertRaisesRegex(ovs.OCRVLLMError, "ValueError: boom"):
                with service.request():
                    pass
        self.assertIsNone(service._proc)
        self.assertEqual(service.status()["active_requests"], 0)


class StartupTest(unittest.TestCase):
    def test_insufficient_vram_unloads_idle_models_then_gives_up(self):
        service = ovs.OCRVLLMService()
        with mock.patch.object(ovs, "get_free_vram_mb", return_value=1000), \
                mock.patch.object(ovs, "_unload_idle_models") as unload, \
                mock.patch.object(ovs.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(ovs.OCRVLLMError, "顯存不足"):
                service._launch()
        unload.assert_called_once()
        popen.assert_not_called()

    def test_vram_freed_by_unloading_allows_launch(self):
        service = ovs.OCRVLLMService()
        with mock.patch.object(ovs, "get_free_vram_mb", side_effect=[1000, 9000]), \
                mock.patch.object(ovs, "_unload_idle_models"), \
                mock.patch.object(ovs.subprocess, "Popen", return_value=FakeProc()) as popen, \
                mock.patch.object(ovs, "LOG_PATH", ms.RESULT_DIR / "glm-ocr-test.log"), \
                mock.patch.object(service, "_start_watchdog"):
            service._launch()
        popen.assert_called_once()
        self.assertIn("compose", popen.call_args.args[0])
        (ms.RESULT_DIR / "glm-ocr-test.log").unlink(missing_ok=True)


class IdleTest(unittest.TestCase):
    def test_recent_use_is_not_stopped(self):
        service = make_service()
        with service.request():
            pass
        service.stop(only_if_idle=True)
        self.assertTrue(service.running)
        self.assertEqual(service.downs, 0)

    def test_idle_container_is_stopped(self):
        service = make_service()
        with service.request():
            pass
        service._last_used -= ovs.IDLE_SECONDS + 1
        service.stop(only_if_idle=True)
        self.assertFalse(service.running)
        self.assertEqual(service.downs, 1)

    def test_active_request_is_never_stopped_by_idle_check(self):
        service = make_service()
        with service.request():
            service._last_used -= ovs.IDLE_SECONDS + 1
            service.stop(only_if_idle=True)
            self.assertTrue(service.running)


class SuspendTest(unittest.TestCase):
    def setUp(self):
        # suspend 期間模擬 MOSS 正在使用 GPU
        patcher = mock.patch.object(ms.MossService, "busy", new_callable=mock.PropertyMock, return_value=True)
        self.moss_busy = patcher.start()
        self.addCleanup(patcher.stop)

    def test_suspend_waits_for_active_request_then_stops(self):
        service = make_service()
        release = threading.Event()
        order = []

        def ocr():
            with service.request():
                release.wait(5)
                order.append("ocr done")

        t = threading.Thread(target=ocr)
        t.start()
        while service.status()["active_requests"] == 0:
            time.sleep(0.01)

        def moss():
            service.suspend(lambda m: None)
            order.append("suspended")

        s = threading.Thread(target=moss)
        s.start()
        time.sleep(0.1)
        self.assertEqual(order, [])  # 還在等 OCR
        release.set()
        t.join(5)
        s.join(5)
        self.assertEqual(order, ["ocr done", "suspended"])
        self.assertFalse(service.running)
        self.assertEqual(service.downs, 1)

    def test_requests_wait_while_suspended_and_continue_after_resume(self):
        service = make_service()
        service.suspend(lambda m: None)
        done = threading.Event()

        def ocr():
            with service.request():
                done.set()

        threading.Thread(target=ocr, daemon=True).start()
        self.assertFalse(done.wait(0.3))
        self.assertEqual(service.launches, 0)
        service.resume()
        self.assertTrue(done.wait(5))
        self.assertEqual(service.launches, 1)

    def test_waiting_request_resumes_when_moss_is_idle(self):
        """排隊中的轉錄任務被取消時沒有人呼叫 resume()"""
        service = make_service()
        service.suspend(lambda m: None)
        done = threading.Event()

        def ocr():
            with service.request():
                done.set()

        threading.Thread(target=ocr, daemon=True).start()
        self.assertFalse(done.wait(0.3))
        self.moss_busy.return_value = False
        self.assertTrue(done.wait(5))

    def test_cancelled_suspend_lifts_the_block(self):
        service = make_service()
        release = threading.Event()

        def ocr():
            with service.request():
                release.wait(5)

        t = threading.Thread(target=ocr)
        t.start()
        while service.status()["active_requests"] == 0:
            time.sleep(0.01)

        def cancelled():
            raise InterruptedError("cancelled")

        with self.assertRaises(InterruptedError):
            service.suspend(lambda m: None, cancelled)
        self.assertFalse(service.status()["suspended"])
        release.set()
        t.join(5)
        self.assertTrue(service.running)  # 沒有讓出 GPU，容器照常運作


class MossCoordinationTest(unittest.TestCase):
    def setUp(self):
        self.service = ms.MossService()
        self.service._ensure_started = lambda notify, check: setattr(self.service, "_proc", object())
        self.service.stop = lambda: setattr(self.service, "_proc", None)
        self.ocr = mock.Mock()
        patcher = mock.patch.object(ovs, "ocr_vllm_service", self.ocr)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_ocr_is_suspended_before_start_and_resumed_after_stop(self):
        with self.service.session():
            self.ocr.suspend.assert_called_once()
            self.ocr.resume.assert_not_called()
        self.service.wait_idle(5)
        self.ocr.resume.assert_called_once()

    def test_ocr_stays_suspended_between_queued_transcriptions(self):
        second_started = threading.Event()
        release_second = threading.Event()

        def second():
            with self.service.session():
                second_started.set()
                release_second.wait(5)

        with self.service.session():
            t = threading.Thread(target=second)
            t.start()
            while self.service._waiting == 0:
                time.sleep(0.01)
        self.assertTrue(second_started.wait(5))
        self.ocr.resume.assert_not_called()
        release_second.set()
        t.join(5)
        self.service.wait_idle(5)
        self.ocr.resume.assert_called_once()


class FakeChat(BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        payload = json.dumps({"choices": [{"message": {"content": "辨識結果"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class ProviderTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeChat)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        service = make_service()
        for patcher in (
            mock.patch.object(ovs, "ocr_vllm_service", service),
            mock.patch.object(ovs, "BASE_URL", f"http://127.0.0.1:{self.server.server_port}"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.service = service

    def test_request_goes_to_container_with_served_model_and_image_first(self):
        provider = ManagedVLLMOCRProvider()
        text = provider.recognize(Image.new("RGB", (8, 8)), "Text Recognition:",
                                  GenerationOptions(model="zai-org/GLM-OCR"))
        self.assertEqual(text, "辨識結果")
        body = self.server.body
        self.assertEqual(body["model"], ovs.SERVED_MODEL)
        content = body["messages"][0]["content"]
        self.assertEqual([item["type"] for item in content], ["image_url", "text"])
        self.assertEqual(self.service.launches, 1)

    def test_service_error_becomes_provider_error(self):
        def fail():
            raise ovs.OCRVLLMError("顯存不足")

        self.service._launch = fail
        with self.assertRaisesRegex(OCRProviderError, "顯存不足"):
            ManagedVLLMOCRProvider().recognize(Image.new("RGB", (8, 8)), "Text Recognition:",
                                               GenerationOptions())


if __name__ == "__main__":
    unittest.main()
