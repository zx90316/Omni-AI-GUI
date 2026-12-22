# -*- coding: utf-8 -*-
"""ASREngine 測試：片段銜接、逐字時間、分句與語者歸組（不需要 GPU）"""
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.insert(0, ".")
import numpy as np
import soundfile as sf

from backend import moss_service as ms
from backend.asr_engine import MAX_CHUNK, OVERLAP, ASREngine


def seg(start, end, speaker, text="內容"):
    return {"start": start, "end": end, "speaker": speaker, "text": text}


def old_chars(text, step=0.3):
    """舊引擎存下的逐字資料：沒有 speaker 與 seg_end"""
    chars = []
    for ch in text:
        if ch in "，。？" and chars:
            chars[-1]["text"] += ch
        else:
            start = len(chars) * step
            chars.append({"text": ch, "start": start, "end": start + step})
    return chars


class LinkSpeakersTest(unittest.TestCase):
    def test_swapped_ids_are_matched_by_shared_time(self):
        previous = [seg(0, 100, "S01"), seg(100, 130, "S02"), seg(130, 160, "S01")]
        current = [seg(101, 129, "S01"), seg(131, 160, "S02"), seg(160, 200, "S01")]
        self.assertEqual(ASREngine._link_speakers(previous, current), {"S01": "S02", "S02": "S01"})

    def test_unmatched_speaker_gets_new_id(self):
        previous = [seg(0, 160, "S01"), seg(50, 60, "S03")]
        current = [seg(100, 160, "S01"), seg(170, 180, "S02")]
        self.assertEqual(ASREngine._link_speakers(previous, current), {"S01": "S01", "S02": "S04"})

    def test_two_speakers_never_share_one_id(self):
        previous = [seg(0, 160, "S01")]
        current = [seg(100, 140, "S01"), seg(140, 160, "S02")]
        mapping = ASREngine._link_speakers(previous, current)
        self.assertEqual(len(set(mapping.values())), 2)

    def test_brief_crosstalk_is_not_a_match(self):
        previous = [seg(0, 160, "S01")]
        current = [seg(159.5, 175, "S01")]
        self.assertEqual(ASREngine._link_speakers(previous, current), {"S01": "S02"})


class AppendChunkTest(unittest.TestCase):
    def test_overlap_is_kept_once(self):
        previous = [seg(i * 10, i * 10 + 10, "S01", f"p{i}") for i in range(10)]
        current = [seg(i * 10 + 0.2, i * 10 + 10.1, "S01", f"c{i}") for i in range(6, 15)]
        merged = ASREngine._append_chunk(previous, current, 60)
        self.assertEqual([int(s["text"][1:]) for s in merged], list(range(15)))
        self.assertEqual(merged[0]["text"][0], "p")
        self.assertEqual(merged[-1]["text"][0], "c")

    def test_silent_chunk_keeps_previous(self):
        previous = [seg(0, 10, "S01")]
        self.assertEqual(ASREngine._append_chunk(previous, [], 5), previous)


class CharsTest(unittest.TestCase):
    def test_tokens_and_times(self):
        chars = ASREngine._segments_to_chars([seg(10, 14, "S01", "你好，VSCC 測試。")])
        self.assertEqual([c["text"] for c in chars], ["你", "好，", "VSCC ", "測", "試。"])
        self.assertEqual(chars[0]["start"], 10)
        self.assertAlmostEqual(chars[-1]["end"], 14, places=2)
        self.assertTrue(all(a["end"] == b["start"] for a, b in zip(chars, chars[1:])))
        self.assertEqual([c.get("seg_end", False) for c in chars], [False] * 4 + [True])
        self.assertTrue(all(c["speaker"] == "S01" for c in chars))

    def test_empty_text_and_no_speaker(self):
        self.assertEqual(ASREngine._segments_to_chars([seg(0, 1, "S01", " ")]), [])
        self.assertNotIn("speaker", ASREngine._segments_to_chars([seg(0, 1, "S01")], with_speaker=False)[0])


class SentencesTest(unittest.TestCase):
    def setUp(self):
        self.engine = ASREngine()

    def build(self, chars, diar, mode="subtitle"):
        return self.engine.build_sentences_from_chars(chars, diar, mode=mode, to_traditional=False)

    def test_speaker_change_without_punctuation(self):
        segments = [seg(0, 2, "S01", "你今天要去哪裡"), seg(2, 4, "S02", "我要去彰化辦事")]
        chars = ASREngine._segments_to_chars(segments)
        for mode in ("subtitle", "diarization"):
            result = self.build(chars, segments, mode)
            self.assertEqual([(s["speaker"], s["text"]) for s in result],
                             [("S01", "你今天要去哪裡"), ("S02", "我要去彰化辦事")])

    def test_old_task_is_still_split_by_punctuation_and_time(self):
        chars = old_chars("你好啊你是誰。晚餐吃什麼呢？")
        diar = [{"start": 0.0, "end": 1.8, "speaker": "SPEAKER_01"},
                {"start": 1.8, "end": 5.0, "speaker": "SPEAKER_02"}]
        result = self.build(chars, diar)
        self.assertEqual([(s["speaker"], s["text"]) for s in result],
                         [("SPEAKER_01", "你好啊你是誰。"), ("SPEAKER_02", "晚餐吃什麼呢？")])

    def test_group_by_speaker(self):
        groups = ASREngine.group_by_speaker([
            seg(0.0, 1.5, "A"), seg(1.6, 3.0, "A"), seg(3.5, 5.0, "B"),
            seg(5.5, 7.0, "A"), seg(7.1, 8.0, "A"), seg(20.0, 22.0, "A"),
        ])
        self.assertEqual([(g["speaker"], len(g["segments"])) for g in groups],
                         [("A", 2), ("B", 1), ("A", 2), ("A", 1)])


class RunTest(unittest.TestCase):
    """以假的 MOSS 服務測試完整流程"""

    def run_engine(self, seconds, transcribe, amplitude=0.1, **kwargs):
        calls = []

        @contextmanager
        def session(on_status=None, check=None):
            yield

        def fake(path, hotwords="", on_segment=None, check=None):
            duration = sf.info(path).duration
            calls.append((round(duration), hotwords))
            segments = transcribe(len(calls), duration)
            for s in segments:
                on_segment(s)
            return segments

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(ms.moss_service, "session", session), \
                mock.patch.object(ms.moss_service, "transcribe", fake):
            wav = Path(tmp) / "in.wav"
            sf.write(wav, np.full(int(seconds * 16000), amplitude, dtype="float32"), 16000)
            result = ASREngine().run(str(wav), **kwargs)
        return result, calls

    def test_long_audio_is_chunked_with_overlap(self):
        def transcribe(call, duration):
            return [seg(t, t + 10, "S01", "这是测试") for t in range(0, int(duration) - 9, 10)]

        result, calls = self.run_engine(60 * 60, transcribe, hotwords="VSCC")
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(d <= MAX_CHUNK + OVERLAP and h == "VSCC" for d, h in calls))
        starts = [s["start"] for s in result["diar_segments"]]
        self.assertEqual(starts, sorted(starts))
        self.assertEqual(len(starts), 360)  # 不重複、不遺漏
        self.assertEqual({s["speaker"] for s in result["diar_segments"]}, {"S01"})
        self.assertTrue(result["raw_text"].startswith("這是測試"))

    def test_incomplete_chunk_is_split_once_then_fails(self):
        def fails_once(call, duration):
            if call == 1:
                raise ms.MossIncompleteError("截斷", [seg(0, 1, "S01")])
            return [seg(t, t + 10, "S01") for t in range(0, int(duration) - 9, 10)]

        result, calls = self.run_engine(600, fails_once)
        self.assertEqual([d for d, _ in calls], [600, 300, 360])
        self.assertEqual(len(result["diar_segments"]), 60)

        def always_fails(call, duration):
            raise ms.MossIncompleteError("截斷", [seg(0, 1, "S01")])

        with self.assertRaises(ms.MossIncompleteError):
            self.run_engine(600, always_fails)

    def test_silence_and_no_diarization(self):
        def nothing(call, duration):
            raise ms.MossIncompleteError("沒有內容", [])

        result, _ = self.run_engine(5, nothing, amplitude=0.0)
        self.assertEqual(result["raw_text"], "")

        result, _ = self.run_engine(5, lambda c, d: [seg(0, 5, "S01", "你好")], enable_diarization=False)
        self.assertIsNone(result["diarization_result"])
        self.assertEqual(result["diar_segments"], [])
        self.assertEqual(result["sentences"][0]["text"], "你好")


if __name__ == "__main__":
    unittest.main()
