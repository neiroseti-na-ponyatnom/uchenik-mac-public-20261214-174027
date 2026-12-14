"""Озвучка ответа средствами системы. Если русского голоса нет — остаётся текст."""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
from pathlib import Path

from uchenik.paths import data_dir
from uchenik.winquiet import check_output as quiet_output
from uchenik.winquiet import popen as quiet_popen

_BACKEND = None
_PROC: subprocess.Popen | None = None
_PROC_LOCK = threading.Lock()
_CONTROL_LOCK = threading.RLock()
_WORKER: threading.Thread | None = None
_CANCEL = threading.Event()
_VOICE: str | None = None
_VOICE_LOOKED = False


def bind(fn) -> None:
    """Подмена для проверок. None — снова системный голос."""
    global _BACKEND
    _BACKEND = fn


def runs_inline() -> bool:
    return _BACKEND is not None


def start(text: str, token: int, done) -> bool:
    global _WORKER, _CANCEL
    spoken = _clip(text)
    if not spoken:
        return False
    with _CONTROL_LOCK:
        if _WORKER is not None and _WORKER.is_alive():
            return False  # Не создавать наложение двух озвучек.
        with _PROC_LOCK:
            if _PROC is not None and _PROC.poll() is None:
                return False
        if _BACKEND is not None:
            return bool(_BACKEND(spoken))
        command = _command(spoken)
        if not command:
            return False
        cancel = threading.Event()
        _CANCEL = cancel

        def run() -> None:
            global _PROC
            proc = None
            try:
                if cancel.is_set():
                    return
                proc = quiet_popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                with _PROC_LOCK:
                    _PROC = proc
                # Stop мог прийти, пока Popen ещё не вернул дескриптор.
                if cancel.is_set() and proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=120)
            except (OSError, subprocess.SubprocessError):
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=0.2)
                    except (OSError, subprocess.SubprocessError):
                        pass
            finally:
                stopped = proc is None or proc.poll() is not None
                with _PROC_LOCK:
                    if _PROC is proc and stopped:
                        _PROC = None
                if stopped:
                    done(token)

        _WORKER = threading.Thread(target=run, name="uchenik-tts", daemon=True)
        _WORKER.start()
        return True


def stop(*, timeout: float = 0.3) -> dict:
    with _CONTROL_LOCK:
        _CANCEL.set()
        with _PROC_LOCK:
            proc = _PROC
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        worker = _WORKER
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=max(0.0, timeout))
        with _PROC_LOCK:
            current = _PROC
        stopped = (worker is None or not worker.is_alive()) and (current is None or current.poll() is not None)
        return {"status": "completed" if stopped else "stopping", "stopped": stopped}


def russian_voice(names: list[str]) -> str | None:
    preferred = ("milena", "yuri", "katya")
    pairs = [(name, name.lower()) for name in names if name]
    for want in preferred:
        for original, lowered in pairs:
            if want in lowered:
                return original
    for original, lowered in pairs:
        if "ru_ru" in lowered or "russian" in lowered or "(ru)" in lowered or lowered.endswith(" ru"):
            return original
    return None


def _clip(text: str) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= 500:
        return clean
    short = clean[:500].rsplit(" ", 1)[0]
    return (short or clean[:500]) + "…"


def _command(text: str) -> list[str] | None:
    if sys.platform == "darwin":
        voice = _macos_voice()
        if not voice:
            return None
        return ["say", "-v", voice, text]
    if sys.platform == "win32":
        script = _windows_script()
        note = data_dir() / "voice" / "say.txt"
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text(text, encoding="utf-8")
        return [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            str(note),
        ]
    binary = shutil.which("espeak-ng") or shutil.which("espeak")
    if not binary:
        return None
    return [binary, "-v", "ru", text]


def _macos_voice() -> str | None:
    global _VOICE, _VOICE_LOOKED
    if _VOICE_LOOKED:
        return _VOICE
    _VOICE_LOOKED = True
    try:
        output = quiet_output(["say", "-v", "?"], text=True, timeout=8, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        _VOICE = None
        return None
    names = []
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            names.append(parts[0] + " " + parts[1])
    _VOICE = russian_voice(names) or russian_voice([line.split()[0] for line in output.splitlines() if line.split()])
    return _VOICE


def _windows_script() -> Path:
    path = data_dir() / "voice" / "say.ps1"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(
            [
                "Add-Type -AssemblyName System.Speech",
                "$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer",
                "$voice = $synth.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'ru*' } | Select-Object -First 1",
                "if (-not $voice) { exit 2 }",
                "$synth.SelectVoice($voice.VoiceInfo.Name)",
                "$text = Get-Content -LiteralPath $args[0] -Raw -Encoding UTF8",
                "$synth.Speak($text)",
            ]
        ),
        encoding="utf-8",
    )
    return path
