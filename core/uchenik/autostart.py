"""Автозапуск при входе в систему. По умолчанию выключен, выключается той же настройкой.

Windows — папка автозагрузки пользователя, macOS — LaunchAgent, Linux — autostart.
Проверка пишет только в папку из UCHENIK_AUTOSTART_DIR.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def autostart_dir() -> Path:
    override = os.environ.get("UCHENIK_AUTOSTART_DIR", "").strip()
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home())
        return Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents"
    return Path.home() / ".config" / "autostart"


def _marker() -> Path:
    if sys.platform == "win32" and not os.environ.get("UCHENIK_AUTOSTART_DIR"):
        return autostart_dir() / "Uchenik.cmd"
    if sys.platform == "darwin" and not os.environ.get("UCHENIK_AUTOSTART_DIR"):
        return autostart_dir() / "app.uchenik.core.plist"
    return autostart_dir() / "uchenik-autostart.desktop"


def _command() -> str:
    if getattr(sys, "frozen", False):
        return str(Path(sys.executable))
    root = Path(__file__).resolve().parents[1]
    return f"{sys.executable} -m uchenik"


def enabled() -> bool:
    path = _marker()
    return path.is_file() and not path.is_symlink()


def apply_autostart(turn_on: bool) -> dict:
    path = _marker()
    if path.is_symlink():
        return {"autostart": False, "summary": "Автозапуск указывает на ссылку. Он не включён."}
    if not turn_on:
        if path.exists():
            path.unlink()
        return {"autostart": False, "summary": "Автозапуск выключен."}
    path.parent.mkdir(parents=True, exist_ok=True)
    command = _command()
    if path.suffix == ".cmd":
        text = f'@echo off\r\nstart "" "{command}"\r\n'
    elif path.suffix == ".plist":
        text = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<plist version="1.0"><dict>\n'
            "<key>Label</key><string>app.uchenik.core</string>\n"
            "<key>RunAtLoad</key><true/>\n"
            f"<key>ProgramArguments</key><array><string>{command}</string></array>\n"
            "</dict></plist>\n"
        )
    else:
        text = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Ученик\n"
            f"Exec={command}\n"
            "X-GNOME-Autostart-enabled=true\n"
        )
    path.write_text(text, encoding="utf-8")
    return {"autostart": True, "summary": "Ученик откроется при входе. Это можно выключить."}
