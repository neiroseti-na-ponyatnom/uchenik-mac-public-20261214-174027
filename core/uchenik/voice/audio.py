"""Запись с микрофона и голосовые файлы → одна дорожка 16 кГц."""

from __future__ import annotations

import array
import io
import sys
import wave
from pathlib import Path


class VoiceError(ValueError):
    """Понятная ошибка без путей и без ключей."""


class VoiceConflict(VoiceError):
    """Экран прислал устаревшую версию."""


def decode_audio(data: bytes, name: str = "speech.wav") -> tuple[list[float], int]:
    if not data:
        raise VoiceError("Пустая запись.")
    if data[:4] == b"RIFF":
        return decode_wav(data)
    suffix = Path(name or "").suffix.lower()
    if suffix == ".pcm":
        return _pcm_floats(data), 16000
    if suffix == ".wav":
        return decode_wav(data)
    return decode_compressed(data)


def decode_wav(data: bytes) -> tuple[list[float], int]:
    try:
        handle = wave.open(io.BytesIO(data), "rb")
    except (wave.Error, EOFError) as exc:
        raise VoiceError("Не разобрал запись.") from exc
    with handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        frames = handle.readframes(handle.getnframes())
    if width != 2 or channels not in {1, 2} or rate <= 0:
        raise VoiceError("Не разобрал запись.")
    samples = _pcm_floats(frames)
    if channels == 2:
        paired = samples[: len(samples) - len(samples) % 2]
        samples = [(paired[i] + paired[i + 1]) / 2 for i in range(0, len(paired), 2)]
    return resample(samples, rate), 16000


def decode_compressed(data: bytes) -> tuple[list[float], int]:
    try:
        import av
    except ImportError as exc:
        raise VoiceError("Этот звуковой файл я не разобрал.") from exc
    try:
        container = av.open(io.BytesIO(data))
    except av.FFmpegError as exc:
        raise VoiceError("Этот звуковой файл я не разобрал.") from exc
    if not container.streams.audio:
        raise VoiceError("В файле нет речи.")
    resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=16000)
    chunks: list[bytes] = []

    def take(frame) -> None:
        if frame is None:
            return
        converted = resampler.resample(frame)
        frames = converted if isinstance(converted, list) else [converted]
        for item in frames:
            if item is None:
                continue
            chunks.append(item.to_ndarray().reshape(-1).tobytes())

    try:
        for frame in container.decode(audio=0):
            take(frame)
        take(None)
    except av.FFmpegError as exc:
        raise VoiceError("Этот звуковой файл я не разобрал.") from exc
    finally:
        container.close()
    return resample(_pcm_floats(b"".join(chunks)), 16000), 16000


def resample(samples: list[float], src: int, dst: int = 16000) -> list[float]:
    if src == dst or not samples:
        return samples
    if src <= 0:
        raise VoiceError("Не разобрал запись.")
    out_len = int(len(samples) * dst / src)
    if out_len <= 0:
        return []
    last = len(samples) - 1
    scale = src / dst
    out: list[float] = []
    for index in range(out_len):
        pos = index * scale
        left = int(pos)
        if left >= last:
            out.append(samples[last])
            continue
        mix = pos - left
        out.append(samples[left] * (1.0 - mix) + samples[left + 1] * mix)
    return out


def write_wav(path: Path, samples: list[float], rate: int = 16000) -> None:
    raw = array.array("h", (max(-32768, min(32767, int(sample * 32767))) for sample in samples))
    if sys.byteorder != "little":
        raw.byteswap()
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(raw.tobytes())


def _pcm_floats(raw: bytes) -> list[float]:
    if len(raw) % 2:
        raw = raw[:-1]
    values = array.array("h")
    values.frombytes(raw)
    if sys.byteorder != "little":
        values.byteswap()
    return [value / 32768.0 for value in values]
