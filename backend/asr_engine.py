# -*- coding: utf-8 -*-
"""
ASR 核心引擎
以 MOSS-Transcribe-Diarize（vLLM 容器，見 moss_service.py）轉錄並分語者，
再整理成字幕短句與語者段落。
"""
import re
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import List, Dict, Any, Callable, Optional

from backend.moss_service import MossIncompleteError, moss_service

# 長音訊分段（秒）。單段上限為 MAX_CHUNK + OVERLAP，
# 調整時要一併檢查 docker/moss/compose.yaml 的 token 與音訊長度上限。
TARGET_CHUNK = 23 * 60
MAX_CHUNK = 24 * 60
OVERLAP = 2 * 60

# 推算逐字時間用：中日韓文字逐字切，英文單字與數字不拆開
_TOKEN_RE = re.compile(r"[^\W_\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff]+(?:['’.\-][A-Za-z0-9]+)*|.", re.DOTALL)


def get_asr_runtime_status() -> Dict[str, Any]:
    """Return process-local ASR scheduler state without loading ML dependencies."""
    from backend.asr_control import active_control_count

    return {
        "busy": moss_service.busy,
        "tracked_tasks": active_control_count(),
    }


class ASRCancelledError(RuntimeError):
    """Raised when a user cooperatively cancels an ASR task."""


class ASRTimeoutError(TimeoutError):
    """Raised when an ASR task exceeds its configured wall-clock deadline."""


def _is_punctuation(ch: str) -> bool:
    """判斷字元是否為標點符號（中英文皆涵蓋）"""
    if ch in '，。！？、；：＂＇（）《》【】…—·,.:;!?\'"()[]{}~@#$%^&*+-=/<>':
        return True
    cat = unicodedata.category(ch)
    return cat.startswith("P")


def _get_cc():
    """延遲載入繁簡轉換器"""
    from opencc import OpenCC
    return OpenCC('s2twp')


def detect_device() -> dict:
    """偵測可用裝置，回傳 device/dtype 設定"""
    import torch

    if torch.cuda.is_available():
        # 部分較舊的 CUDA GPU 不支援 bfloat16；強制使用會在推論階段才報錯。
        supports_bf16 = getattr(torch.cuda, "is_bf16_supported", lambda: False)()
        dtype = torch.bfloat16 if supports_bf16 else torch.float16
        return {"device": "cuda:0", "dtype": dtype, "label": "CUDA GPU"}
    else:
        return {"device": "cpu", "dtype": torch.float32, "label": "CPU"}


class ASREngine:
    """
    ASR 引擎，整合轉錄、語者分離、分句功能。

    Args:
        on_progress: 進度回呼 (percent: float, message: str)
        should_cancel: 回傳 True 表示使用者已取消
        timeout_seconds: 整個任務（含排隊與啟動容器）的時限
    """

    def __init__(
        self,
        on_progress: Optional[Callable[[float, str], None]] = None,
        should_cancel: Optional[Callable[[], bool]] = None,
        timeout_seconds: Optional[float] = None,
    ):
        self.on_progress = on_progress or (lambda p, m: None)
        self.should_cancel = should_cancel or (lambda: False)
        self.timeout_seconds = timeout_seconds
        self._deadline: Optional[float] = None

    def _interruption_reason(self) -> Optional[str]:
        """Return cancellation/timeout reason without raising (safe for callbacks)."""
        try:
            if self.should_cancel():
                return "cancelled"
        except Exception:
            # A broken cancellation callback must not crash model execution.
            pass
        if self._deadline is not None and time.monotonic() >= self._deadline:
            return "timeout"
        return None

    def _check_interrupted(self, stage: str) -> None:
        reason = self._interruption_reason()
        if reason == "cancelled":
            raise ASRCancelledError(f"ASR 任務已取消（階段：{stage}）")
        if reason == "timeout":
            raise ASRTimeoutError(f"ASR 任務執行逾時（階段：{stage}）")

    def _progress(self, percent: float, message: str):
        """更新進度"""
        # 進度屬於可觀測性功能，不應因 SSE 中斷或資料庫暫時鎖定而中止 ASR。
        try:
            self.on_progress(percent, message)
        except Exception as exc:
            print(f"[WARN] 更新 ASR 進度失敗（轉錄繼續）: {exc}")
        print(f"[{percent:.0f}%] {message}")

    # ============================================
    # 音訊分段
    # ============================================

    def split_audio_by_silence(
        self,
        audio_path: str,
        target_duration: float = TARGET_CHUNK,
        max_duration: float = MAX_CHUNK,
        silence_threshold_db: float = -40.0,
        min_silence_duration: float = 0.3,
        frame_duration: float = 0.02,
    ) -> List[tuple]:
        """依靜音段切分音訊，回傳各段 (start_sec, end_sec) 清單"""
        import numpy as np
        import soundfile as sf
        with sf.SoundFile(audio_path, mode="r") as audio_file:
            sr = audio_file.samplerate
            total_duration = len(audio_file) / sr if sr else 0.0
            if total_duration <= target_duration:
                return [(0.0, total_duration)]

            self._progress(3, f"偵測靜音段... (音訊長度: {total_duration:.1f}s)")
            frame_size = int(sr * frame_duration)
            if frame_size <= 0:
                raise ValueError("靜音偵測 frame_duration 必須大於 0")

            threshold_linear = 10 ** (silence_threshold_db / 20.0)
            silence_regions = []
            in_silence = False
            silence_start = 0.0
            frame_index = 0

            # 每次只讀約 10 秒，RAM 使用量不再隨音訊長度線性成長。
            block_size = frame_size * 512
            for block in audio_file.blocks(
                blocksize=block_size,
                dtype="float32",
                always_2d=True,
            ):
                self._check_interrupted("靜音偵測")
                complete_samples = (len(block) // frame_size) * frame_size
                if complete_samples == 0:
                    continue
                frames = block[:complete_samples].reshape(-1, frame_size, block.shape[1])
                mono_frames = frames.mean(axis=2)
                rms_values = np.sqrt(np.mean(mono_frames * mono_frames, axis=1))

                for rms in rms_values:
                    time_sec = frame_index * frame_duration
                    if rms < threshold_linear:
                        if not in_silence:
                            in_silence = True
                            silence_start = time_sec
                    elif in_silence:
                        silence_end = time_sec
                        if silence_end - silence_start >= min_silence_duration:
                            silence_regions.append((silence_start, silence_end))
                        in_silence = False
                    frame_index += 1

            if in_silence:
                silence_end = min(total_duration, frame_index * frame_duration)
                if silence_end - silence_start >= min_silence_duration:
                    silence_regions.append((silence_start, silence_end))

        # 依靜音段選擇切分點
        chunks = []
        current_start = 0.0

        while current_start < total_duration:
            ideal_end = current_start + target_duration

            if ideal_end >= total_duration:
                chunks.append((current_start, total_duration))
                break

            search_start = max(current_start + 60.0, ideal_end - 30.0)
            search_end = min(total_duration, current_start + max_duration)

            best_split = None
            best_distance = float("inf")

            for s_start, s_end in silence_regions:
                mid = (s_start + s_end) / 2
                if search_start <= mid <= search_end:
                    dist = abs(mid - ideal_end)
                    if dist < best_distance:
                        best_distance = dist
                        best_split = mid

            if best_split is not None:
                chunks.append((current_start, best_split))
                current_start = best_split
            else:
                forced_end = min(current_start + max_duration, total_duration)
                chunks.append((current_start, forced_end))
                current_start = forced_end

        self._progress(4, f"分段完成：{len(chunks)} 個片段")
        return chunks

    # ============================================
    # MOSS 轉錄
    # ============================================

    def _transcribe_chunks(self, wav_path: str, hotwords: str) -> List[Dict[str, Any]]:
        """分段轉錄整個音訊，回傳語者編號一致、時間不重複的段落"""
        import soundfile as sf

        def check():
            self._check_interrupted("語音辨識")

        chunks = self.split_audio_by_silence(wav_path)
        # 第二段起往前多取一段重疊，用來對應前後段的語者；最後一欄表示是否已是重試
        pending = [(max(0.0, start - OVERLAP) if i else start, end, False)
                   for i, (start, end) in enumerate(chunks)]
        total = chunks[-1][1]
        sr = sf.info(wav_path).samplerate
        merged: List[Dict[str, Any]] = []

        chunk_path = str(Path(wav_path).with_name("chunk.wav"))
        with moss_service.session(lambda message: self._progress(5, message), check):
            self._progress(15, "開始轉錄...")

            while pending:
                check()
                start, end, is_retry = pending.pop(0)
                data, _ = sf.read(wav_path, start=int(start * sr), stop=int(end * sr), dtype='int16')
                sf.write(chunk_path, data, sr, subtype='PCM_16')

                def on_segment(segment, offset=start):
                    done = min(offset + segment["end"], total)
                    self._progress(15 + done / total * 75,
                                   f"轉錄中：{self.format_time(done)} / {self.format_time(total)}")

                try:
                    segments = moss_service.transcribe(chunk_path, hotwords, on_segment, check)
                except MossIncompleteError as e:
                    if not e.segments and abs(data).max(initial=0) < 100:
                        segments = []  # 整段靜音，模型沒有內容可輸出
                    elif is_retry or end - start <= OVERLAP * 2:
                        raise
                    else:
                        middle = (start + end) / 2
                        pending[:0] = [(start, middle, True), (middle - OVERLAP / 2, end, True)]
                        self._progress(15 + start / total * 75, "此片段輸出不完整，縮短後重試...")
                        continue

                segments = [{**s, "start": s["start"] + start, "end": s["end"] + start} for s in segments]
                merged = self._append_chunk(merged, segments, start)

        return merged

    @staticmethod
    def _link_speakers(
        previous: List[Dict[str, Any]],
        current: List[Dict[str, Any]],
    ) -> Dict[str, str]:
        """
        依重疊區的共同發言時間，將新片段的語者對應到既有編號。

        一對一配對；重疊區內沒有發言或對不上的語者給新編號。
        """
        known = {s["speaker"] for s in previous}
        next_id = max((int(name[1:]) for name in known), default=0) + 1

        window_start = min((s["start"] for s in current), default=0.0)
        window_end = max((s["end"] for s in previous), default=0.0)
        shared: Dict[tuple, float] = {}
        spoken: Dict[str, float] = {}
        for cur in current:
            spoken[cur["speaker"]] = spoken.get(cur["speaker"], 0.0) + max(
                0.0, min(cur["end"], window_end) - cur["start"])
            for prev in previous:
                if prev["end"] <= window_start:
                    continue
                common = min(cur["end"], prev["end"]) - max(cur["start"], prev["start"])
                if common > 0:
                    key = (cur["speaker"], prev["speaker"])
                    shared[key] = shared.get(key, 0.0) + common

        mapping: Dict[str, str] = {}
        for (cur_name, prev_name), seconds in sorted(shared.items(), key=lambda kv: -kv[1]):
            if cur_name in mapping or prev_name in mapping.values():
                continue
            # 太短或只占少部分時間的重疊多半是搶話，不足以認定是同一人
            if seconds >= 1.0 and seconds >= spoken[cur_name] * 0.5:
                mapping[cur_name] = prev_name

        for segment in current:
            if segment["speaker"] not in mapping:
                mapping[segment["speaker"]] = f"S{next_id:02d}"
                next_id += 1
        return mapping

    @classmethod
    def _append_chunk(
        cls,
        previous: List[Dict[str, Any]],
        current: List[Dict[str, Any]],
        overlap_start: float,
    ) -> List[Dict[str, Any]]:
        """接上新片段：統一語者編號，重疊區的內容只保留一份"""
        if not previous:
            return current
        mapping = cls._link_speakers(previous, current)
        current = [{**s, "speaker": mapping[s["speaker"]]} for s in current]
        if not current:
            return previous

        # 片段邊緣的內容可能被切斷，因此在重疊區中間、兩邊段落邊界最接近的位置交接
        overlap_end = max(s["end"] for s in previous)
        middle = (overlap_start + overlap_end) / 2
        starts = [s["start"] for s in current]
        candidates = [s["end"] for s in previous if s["end"] > overlap_start]
        cut = min(
            candidates,
            key=lambda t: min(abs(t - b) for b in starts) * 10 + abs(t - middle) / 10,
            default=overlap_end,
        )
        return (
            [s for s in previous if (s["start"] + s["end"]) / 2 <= cut]
            + [s for s in current if (s["start"] + s["end"]) / 2 > cut]
        )

    @staticmethod
    def _segments_to_chars(
        segments: List[Dict[str, Any]],
        with_speaker: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        將段落拆成逐字時間戳。

        MOSS 只提供段落起訖時間，段內時間按字數比例推算。
        每段最後一字帶 seg_end 標記，供分句時斷開。
        """
        chars = []
        for segment in segments:
            tokens: List[str] = []
            for token in _TOKEN_RE.findall(segment["text"].strip()):
                # 標點與空白沒有自己的發音時間，併入前一字
                if tokens and len(token) == 1 and (token.isspace() or _is_punctuation(token)):
                    tokens[-1] += token
                else:
                    tokens.append(token)
            if not tokens:
                continue
            if not _is_punctuation(tokens[-1][-1]):
                tokens[-1] += " "  # 段尾沒有標點時，避免合併段落後文字黏在一起

            # 一個英文單字的發音長度大約隨字母數增加
            weights = [max(1.0, len(t) * 0.35) if t[0].isascii() else 1.0 for t in tokens]
            scale = (segment["end"] - segment["start"]) / sum(weights)
            cursor = segment["start"]
            for token, weight in zip(tokens, weights):
                char = {"text": token, "start": round(cursor, 3), "end": round(cursor + weight * scale, 3)}
                if with_speaker:
                    char["speaker"] = segment["speaker"]
                chars.append(char)
                cursor += weight * scale
            chars[-1]["seg_end"] = True
        return chars

    # ============================================
    # 分句
    # ============================================

    def build_sentences_from_chars(
        self,
        chars: List[Dict[str, Any]],
        diar_segments: List[Dict],
        mode: str = "subtitle",
        max_sentence_chars: int = 30,
        force_cut_chars: int = 50,
        to_traditional: bool = True,
    ) -> List[Dict[str, Any]]:
        """從字元級對齊結果重新分句與匹配語者"""
        if not chars:
            text = ""
            if to_traditional:
                text = _get_cc().convert(text)
            return [{"start": 0.0, "end": 0.0, "speaker": "UNKNOWN", "text": text}]

        def make_sentence(buf: List[Dict[str, Any]]) -> Dict[str, Any]:
            valid_start = buf[0]["start"]
            for c in buf:
                if c["text"].strip() and c["end"] > c["start"]:
                    valid_start = c["start"]
                    break
            sentence = {
                "start": valid_start,
                "end": buf[-1]["end"],
                "text": "".join(c["text"] for c in buf),
            }
            # MOSS 的逐字資料已帶語者，不必再依時間比對
            if "speaker" in buf[0]:
                sentence["speaker"] = buf[0]["speaker"]
            return sentence

        # Step 2: 處理分段
        sentences_from_chars = []  # [{start, end, text}, ...]
        buf_chars = []

        if mode == "subtitle":
            sentence_end_chars = set('。！？!?')
            comma_chars = set('，,')
            for char in chars:
                buf_chars.append(char)
                ch = char["text"]

                should_cut = char.get("seg_end", False)
                # 句末標點斷句
                if len(ch) == 1 and ch in sentence_end_chars:
                    should_cut = True
                elif len(ch) > 1 and ch[-1] in sentence_end_chars:
                    should_cut = True
                # 逗號補切（超過 max_sentence_chars）
                buf_text_len = sum(len(c["text"]) for c in buf_chars)
                if not should_cut and buf_text_len >= max_sentence_chars:
                    if len(ch) == 1 and ch in comma_chars:
                        should_cut = True
                    elif len(ch) > 1 and ch[-1] in comma_chars:
                        should_cut = True
                # 強制切斷
                if not should_cut and buf_text_len >= force_cut_chars:
                    should_cut = True

                if should_cut and buf_chars:
                    sentences_from_chars.append(make_sentence(buf_chars))
                    buf_chars = []
        else:
            # Diarization mode: split cautiously without char counts limits mostly
            sentence_end_chars = set('。！？!?')
            for i, char in enumerate(chars):
                buf_chars.append(char)
                ch = char["text"]

                should_cut = char.get("seg_end", False)
                if len(ch) == 1 and ch in sentence_end_chars:
                    should_cut = True
                elif len(ch) > 1 and ch[-1] in sentence_end_chars:
                    should_cut = True
                
                # Check for large time gaps (e.g. > 1.5s) to split paragraphs
                if i + 1 < len(chars):
                    next_char = chars[i+1]
                    if next_char["start"] - char["end"] > 1.5:
                        should_cut = True
                
                # Only force cut if it's crazy long (> 150 chars)
                buf_text_len = sum(len(c["text"]) for c in buf_chars)
                if not should_cut and buf_text_len >= 150:
                    should_cut = True

                if should_cut and buf_chars:
                    sentences_from_chars.append(make_sentence(buf_chars))
                    buf_chars = []

        # 處理剩餘
        if buf_chars:
            sentences_from_chars.append(make_sentence(buf_chars))

        if not sentences_from_chars:
            text = "".join(c["text"] for c in chars)
            if to_traditional:
                converter = _get_cc()
                text = converter.convert(text)
            return [{"start": 0.0, "end": 0.0, "speaker": "UNKNOWN", "text": text}]

        # Step 3: 為每個句子匹配語者（依時間重疊比例）
        last_speaker = diar_segments[0]["speaker"] if diar_segments else "UNKNOWN"

        for sent in sentences_from_chars:
            if "speaker" in sent:
                last_speaker = sent["speaker"]
                continue

            sent_start = sent["start"]
            sent_end = sent["end"]
            sent_duration = sent_end - sent_start

            if sent_duration <= 0 or not diar_segments:
                sent["speaker"] = last_speaker
                continue

            # 計算每個語者與此句子的時間重疊量
            speaker_overlap = {}
            for d in diar_segments:
                overlap_start = max(sent_start, d["start"])
                overlap_end = min(sent_end, d["end"])
                overlap = max(0.0, overlap_end - overlap_start)
                if overlap > 0:
                    spk = d["speaker"]
                    speaker_overlap[spk] = speaker_overlap.get(spk, 0.0) + overlap

            if speaker_overlap:
                # 選擇重疊量最大的語者
                best_speaker = max(speaker_overlap, key=speaker_overlap.get)
                sent["speaker"] = best_speaker
                last_speaker = best_speaker
            else:
                # 無重疊時使用最近的語者
                sent_mid = (sent_start + sent_end) / 2
                min_dist = float("inf")
                nearest_speaker = last_speaker
                for d in diar_segments:
                    if sent_mid < d["start"]:
                        dist = d["start"] - sent_mid
                    elif sent_mid > d["end"]:
                        dist = sent_mid - d["end"]
                    else:
                        dist = 0
                    if dist < min_dist:
                        min_dist = dist
                        nearest_speaker = d["speaker"]
                if min_dist <= 2.0:
                    sent["speaker"] = nearest_speaker
                    last_speaker = nearest_speaker
                else:
                    sent["speaker"] = last_speaker

        # Step 4: 合併同語者的連續句子 (針對 diarization 模式特別重要)
        merged = [sentences_from_chars[0].copy()]
        for sent in sentences_from_chars[1:]:
            prev = merged[-1]
            time_gap = sent["start"] - prev["end"]
            
            should_merge = False
            if sent["speaker"] == prev["speaker"]:
                if mode == "diarization":
                    # 在 diarization 模式下，只要是同個語者且中間沒有過長的靜音，就合併成同一句
                    if time_gap < 1.5:
                        should_merge = True
                else:
                    # 在 subtitle 模式下，只有極短的碎片才合併，避免字幕過長
                    if time_gap < 0.2 and len(sent["text"]) < 5 and len(prev["text"]) < 40:
                        should_merge = True

            if should_merge:
                prev["end"] = sent["end"]
                prev["text"] += sent["text"]
            else:
                merged.append(sent.copy())

        # Step 5: 過濾雜訊
        final = []
        for seg in merged:
            duration = seg["end"] - seg["start"]
            text = seg["text"].strip()
            if duration < 0.05 and not text:
                continue
            seg["text"] = seg["text"].rstrip()
            final.append(seg)

        # Step 6: 繁體中文轉換
        if to_traditional:
            converter = _get_cc()
            for seg in final:
                seg["text"] = converter.convert(seg["text"])
            for c in chars:
                c["text"] = converter.convert(c["text"])

        return final

    # ============================================
    # 語者歸組
    # ============================================

    @staticmethod
    def group_by_speaker(
        sentences: List[Dict[str, Any]],
        gap_threshold: float = 1.5,
    ) -> List[Dict[str, Any]]:
        """
        將語者分離逐句結果歸組為段落結構。
        同語者 + 間隔 < gap_threshold → 合併為同一段落。

        輸入: [{start, end, speaker, text}, ...]
        輸出: [{speaker, start, end, segments: [{start, end, text}], combined_text}, ...]
        """
        if not sentences:
            return []

        groups = []
        current_group = {
            "speaker": sentences[0].get("speaker", "UNKNOWN"),
            "start": sentences[0]["start"],
            "end": sentences[0]["end"],
            "segments": [{
                "start": sentences[0]["start"],
                "end": sentences[0]["end"],
                "text": sentences[0]["text"],
            }],
        }

        for sent in sentences[1:]:
            spk = sent.get("speaker", "UNKNOWN")
            time_gap = sent["start"] - current_group["end"]

            if spk == current_group["speaker"] and time_gap < gap_threshold:
                # 同語者且間隔短 → 併入當前段落
                current_group["end"] = sent["end"]
                current_group["segments"].append({
                    "start": sent["start"],
                    "end": sent["end"],
                    "text": sent["text"],
                })
            else:
                # 語者切換或間隔過長 → 結束舊段落，開新段落
                current_group["combined_text"] = "".join(
                    seg["text"] for seg in current_group["segments"]
                )
                groups.append(current_group)
                current_group = {
                    "speaker": spk,
                    "start": sent["start"],
                    "end": sent["end"],
                    "segments": [{
                        "start": sent["start"],
                        "end": sent["end"],
                        "text": sent["text"],
                    }],
                }

        # 處理最後一個段落
        current_group["combined_text"] = "".join(
            seg["text"] for seg in current_group["segments"]
        )
        groups.append(current_group)

        return groups

    # ============================================
    # 完整流程
    # ============================================

    def run(
        self,
        input_path: str,
        enable_diarization: bool = True,
        to_traditional: bool = True,
        hotwords: str = "",
        start_time: Optional[float] = None,
        end_time: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        完整 ASR 流程：轉檔 → 分段轉錄（含語者）→ 分句與歸組

        Args:
            input_path: 輸入音訊路徑（任意格式）
            enable_diarization: 結果是否保留語者
            to_traditional: 是否轉為繁體中文
            hotwords: 熱詞，以逗號分隔
            start_time: 選取片段開頭秒數；未指定時從媒體開頭辨識
            end_time: 選取片段結尾秒數；未指定時辨識至媒體結尾

        Returns:
            {
                "raw_text": str,
                "sentences": [{start, end, speaker, text}, ...],
                "diarization_result": [{speaker, start, end, segments, combined_text}, ...] 或 None,
                "chars": [{start, end, text, ...}, ...],
                "diar_segments": [{start, end, speaker}, ...],
            }
        """
        from backend.audio_utils import convert_to_wav
        from backend.config import RESULT_DIR

        self._deadline = (
            time.monotonic() + float(self.timeout_seconds)
            if self.timeout_seconds is not None
            else None
        )
        self._check_interrupted("任務啟動")

        work_root = Path(RESULT_DIR) / "work"
        work_root.mkdir(parents=True, exist_ok=True)

        # 每個任務使用獨立工作目錄，杜絕 converted.wav / chunk.wav 競態。
        with tempfile.TemporaryDirectory(
            prefix="asr_", dir=work_root, ignore_cleanup_errors=True,
        ) as temp_dir:
            self._progress(0, "轉換音訊格式...")
            wav_path = str(Path(temp_dir) / "converted.wav")
            try:
                convert_to_wav(
                    str(input_path),
                    wav_path,
                    start_time=start_time,
                    end_time=end_time,
                    should_cancel=lambda: self._interruption_reason() is not None,
                )
            except InterruptedError as exc:
                self._check_interrupted("音訊轉換")
                raise ASRCancelledError("ASR 任務在音訊轉換階段中止") from exc
            segments = self._transcribe_chunks(wav_path, hotwords)

        self._progress(90, "整理字幕與語者段落...")
        # MOSS 輸出簡體；先整段轉換再拆字，用詞轉換才有上下文可依據
        if to_traditional:
            converter = _get_cc()
            segments = [{**s, "text": converter.convert(s["text"])} for s in segments]

        chars = self._segments_to_chars(segments, with_speaker=enable_diarization)
        diar_segments = [
            {"start": s["start"], "end": s["end"], "speaker": s["speaker"]} for s in segments
        ] if enable_diarization else []

        # 字幕短句
        sentences = self.build_sentences_from_chars(
            chars=chars, diar_segments=diar_segments, mode="subtitle", to_traditional=False,
        )

        # 語者歸組段落
        diarization_result = None
        if diar_segments:
            diarization_result = self.group_by_speaker(self.build_sentences_from_chars(
                chars=chars, diar_segments=diar_segments, mode="diarization", to_traditional=False,
            ))

        self._progress(95, "處理完成")
        self._check_interrupted("結果完成")
        return {
            "raw_text": "".join(c["text"] for c in chars).strip(),
            "sentences": sentences,
            "diarization_result": diarization_result,
            "chars": chars,
            "diar_segments": diar_segments,
        }

    # ============================================
    # 匯出
    # ============================================

    @staticmethod
    def format_time(seconds: float) -> str:
        """將秒數格式化為 MM:SS.mmm"""
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        s = seconds % 60
        if h > 0:
            return f"{h:02d}:{m:02d}:{s:06.3f}"
        return f"{m:02d}:{s:06.3f}"

    @staticmethod
    def format_srt_time(seconds: float) -> str:
        """SRT 時間格式 HH:MM:SS,mmm"""
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        s = int(seconds % 60)
        ms = int((seconds % 1) * 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    @classmethod
    def export_txt(cls, segments: List[Dict], output_path: str):
        """匯出為 TXT"""
        with open(output_path, "w", encoding="utf-8") as f:
            for seg in segments:
                start = cls.format_time(seg["start"])
                end = cls.format_time(seg["end"])
                speaker = seg.get("speaker", "")
                text = seg["text"]
                if speaker:
                    f.write(f"[{start} → {end}] {speaker}: {text}\n")
                else:
                    f.write(f"[{start} → {end}] {text}\n")

    @classmethod
    def export_srt(cls, segments: List[Dict], output_path: str):
        """匯出為 SRT 字幕"""
        with open(output_path, "w", encoding="utf-8") as f:
            for i, seg in enumerate(segments, 1):
                start = cls.format_srt_time(seg["start"])
                end = cls.format_srt_time(seg["end"])
                speaker = seg.get("speaker", "")
                text = seg["text"]
                f.write(f"{i}\n")
                f.write(f"{start} --> {end}\n")
                if speaker:
                    f.write(f"[{speaker}] {text}\n")
                else:
                    f.write(f"{text}\n")
                f.write("\n")

    @staticmethod
    def export_raw_txt(raw_text: str, output_path: str):
        """匯出原始 ASR 全文（純文字，不含時間/語者）"""
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(raw_text)

    @classmethod
    def export_subtitle_txt(cls, sentences: List[Dict], output_path: str):
        """匯出 YouTube 風格字幕（時間戳+文字交錯）"""
        with open(output_path, "w", encoding="utf-8") as f:
            for sent in sentences:
                start = cls.format_time(sent["start"])
                f.write(f"{start}\n")
                f.write(f"{sent['text']}\n")

    @classmethod
    def export_subtitle_srt(cls, sentences: List[Dict], output_path: str):
        """匯出單句 SRT 字幕（適合上字幕）"""
        with open(output_path, "w", encoding="utf-8") as f:
            for i, sent in enumerate(sentences, 1):
                start = cls.format_srt_time(sent["start"])
                end = cls.format_srt_time(sent["end"])
                f.write(f"{i}\n")
                f.write(f"{start} --> {end}\n")
                f.write(f"{sent['text']}\n")
                f.write("\n")
