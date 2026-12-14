"""Распознавание в отдельном процессе, чтобы ядро в простое не держало модель."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from uchenik.voice.audio import VoiceError
from uchenik.winquiet import run as quiet_run


def transcribe_wav_file(path: Path, *, run=None, timeout: int = 180) -> str:
    if run is not None:
        text = run(path)
        return " ".join(str(text or "").split())
    out = path.with_suffix(".result.json")
    command = _command(path, out)
    try:
        quiet_run(command, timeout=timeout, capture_output=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise VoiceError(f"Не удалось распознать речь: {exc.__class__.__name__}") from exc
    if not out.is_file():
        raise VoiceError("Не удалось распознать речь на этом компьютере.")
    try:
        payload = json.loads(out.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise VoiceError("Не удалось распознать речь на этом компьютере.") from exc
    finally:
        try:
            out.unlink()
        except OSError:
            pass
    if not isinstance(payload, dict) or not payload.get("ok"):
        message = payload.get("error") if isinstance(payload, dict) else ""
        raise VoiceError(message or "Не удалось распознать речь на этом компьютере.")
    return " ".join(str(payload.get("text") or "").split())


def _command(wav: Path, out: Path) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "voice-transcribe", str(wav), str(out)]
    return [sys.executable, "-m", "uchenik.voice.worker", str(wav), str(out)]
