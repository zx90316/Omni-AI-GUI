# -*- coding: utf-8 -*-
"""
音訊處理工具模組
處理音訊格式轉換、載入等功能
"""
import soundfile as sf
import av
from pathlib import Path
from typing import Optional

from backend.config import AUDIO_SAMPLE_RATE


# ============================================
# 音訊處理函式
# ============================================

def convert_to_wav(
    input_path: str,
    output_path: str,
    start_time: Optional[float] = None,
    end_time: Optional[float] = None,
) -> str:
    """
    轉換音訊為 WAV 格式 (16kHz 單聲道)

    Args:
        input_path: 輸入檔案路徑
        output_path: 輸出 WAV 檔案路徑
        start_time: 開始時間 (秒)
        end_time: 結束時間 (秒)

    Returns:
        輸出檔案路徑
    """
    output_path = Path(output_path)
    if output_path.exists():
        return str(output_path)

    with av.open(input_path) as input_container:
        input_stream = input_container.streams.audio[0]

        resampler = av.audio.resampler.AudioResampler(
            format='s16',
            layout='mono',
            rate=AUDIO_SAMPLE_RATE
        )

        if start_time is not None:
            input_container.seek(int(start_time * av.time_base))

        with av.open(str(output_path), 'w', format='wav') as output_container:
            output_stream = output_container.add_stream(
                'pcm_s16le',
                rate=AUDIO_SAMPLE_RATE,
                layout='mono'
            )

            current_time = start_time if start_time is not None else 0.0

            for frame in input_container.decode(input_stream):
                frame_time = float(frame.pts * frame.time_base) if frame.pts is not None else current_time

                if end_time is not None and frame_time >= end_time:
                    break

                resampled_frames = resampler.resample(frame)

                for resampled_frame in resampled_frames:
                    for packet in output_stream.encode(resampled_frame):
                        output_container.mux(packet)

                current_time = frame_time

            for packet in output_stream.encode():
                output_container.mux(packet)

    print(f"[OK] 音訊已轉換: {output_path}")
    return str(output_path)


def get_audio_duration(filepath: str) -> float:
    """取得音訊時長 (秒)"""
    info = sf.info(filepath)
    return info.duration
