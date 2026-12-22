# -*- coding: utf-8 -*-
"""ASR 取消、逾時、片段範圍與進度容錯的回歸測試（不需要 GPU 或 Docker）。"""
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import soundfile as sf

sys.path.insert(0, ".")

from backend import moss_service as ms
from backend.asr_control import (
    active_control_count,
    clear_cancel_event,
    get_or_create_cancel_event,
    request_cancel,
)
from backend.asr_engine import ASRCancelledError, ASREngine, ASRTimeoutError


class ASRStabilityTests(unittest.TestCase):
    def setUp(self):
        self.result_root = tempfile.TemporaryDirectory()
        self.addCleanup(self.result_root.cleanup)
        self.converted = []

        audio_module = types.ModuleType("backend.audio_utils")

        def convert_to_wav(input_path, output_path, start_time=None, end_time=None, should_cancel=None):
            self.converted.append({"path": Path(output_path), "start_time": start_time, "end_time": end_time})
            sf.write(output_path, np.full(16000, 0.1, dtype="float32"), 16000)
            return output_path

        audio_module.convert_to_wav = convert_to_wav
        config_module = types.ModuleType("backend.config")
        config_module.RESULT_DIR = Path(self.result_root.name)
        patcher = patch.dict(sys.modules, {"backend.audio_utils": audio_module, "backend.config": config_module})
        patcher.start()
        self.addCleanup(patcher.stop)

        # 換一個乾淨的服務實例，不碰真的容器
        self.service = ms.MossService()
        self.addCleanup(self.service._http.close)
        self.service._ensure_started = lambda notify, check: None
        # 各測試可替換 self.service.transcribe；引擎呼叫的是模組層級的 moss_service
        self.service.transcribe = lambda path, hotwords="", on_segment=None, check=None: [
            {"start": 0.0, "end": 1.0, "speaker": "S01", "text": "测试"}
        ]
        for name, value in (
            ("session", self.service.session),
            ("transcribe", lambda *a, **k: self.service.transcribe(*a, **k)),
        ):
            p = patch.object(ms.moss_service, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_engine(self, engine, **kwargs):
        return engine.run("input.mp3", enable_diarization=False, to_traditional=True, **kwargs)

    def test_progress_callback_failure_does_not_abort_asr(self):
        engine = ASREngine(on_progress=lambda p, m: (_ for _ in ()).throw(RuntimeError("database locked")))
        result = self.run_engine(engine)
        self.assertEqual(result["raw_text"], "測試")

    def test_selected_range_is_passed_to_audio_conversion(self):
        self.run_engine(ASREngine(), start_time=12.5, end_time=47.25)
        self.assertEqual(
            {k: self.converted[0][k] for k in ("start_time", "end_time")},
            {"start_time": 12.5, "end_time": 47.25},
        )

    def test_workspace_is_isolated_and_removed(self):
        self.run_engine(ASREngine())
        self.run_engine(ASREngine())
        first, second = (c["path"].parent for c in self.converted)
        self.assertNotEqual(first, second)
        self.assertFalse(first.exists() or second.exists())

    def test_cancelled_task_stops_while_queued(self):
        cancel_event = threading.Event()
        engine = ASREngine(should_cancel=cancel_event.is_set)
        errors = []
        with self.service.session():  # 另一個任務正在使用 MOSS
            worker = threading.Thread(target=lambda: self._capture(engine, errors))
            worker.start()
            time.sleep(0.1)
            cancel_event.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ASRCancelledError)

    def test_task_times_out_while_queued(self):
        engine = ASREngine(timeout_seconds=0.1)
        errors = []
        with self.service.session():
            worker = threading.Thread(target=lambda: self._capture(engine, errors))
            worker.start()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertIsInstance(errors[0], ASRTimeoutError)

    def test_cancel_during_transcription_is_reported_as_cancelled(self):
        cancel_event = threading.Event()

        def transcribe(path, hotwords="", on_segment=None, check=None):
            cancel_event.set()
            check()
            return []

        self.service.transcribe = transcribe
        with self.assertRaises(ASRCancelledError):
            self.run_engine(ASREngine(should_cancel=cancel_event.is_set))
        self.assertTrue(self.service.wait_idle(5))

    def test_cancel_event_registry_is_idempotent_and_cleans_up(self):
        task_id = 987654
        clear_cancel_event(task_id)
        event = get_or_create_cancel_event(task_id)
        self.assertFalse(event.is_set())
        self.assertTrue(request_cancel(task_id))
        self.assertFalse(request_cancel(task_id))
        self.assertIs(event, get_or_create_cancel_event(task_id))
        self.assertTrue(event.is_set())
        clear_cancel_event(task_id)
        self.assertEqual(active_control_count(), 0)

    def _capture(self, engine, errors):
        try:
            self.run_engine(engine)
        except Exception as exc:
            errors.append(exc)


if __name__ == "__main__":
    unittest.main()
