"""Проверка уведомления. На Windows и Mac это системное уведомление, не запись в журнал вместо него."""

from __future__ import annotations

import sys

from uchenik.kb.errors import KbError
from uchenik.lifecycle import append_event
from uchenik.store import connect
from uchenik.winquiet import run as quiet_run

_TEXT = "Проверка дошла."


def notify_argv(platform: str) -> list[str]:
    if platform == "darwin":
        return ["osascript", "-e", f'display notification "{_TEXT}" with title "Ученик"']
    if platform == "win32":
        script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "Add-Type -AssemblyName System.Drawing; "
            "$n = New-Object System.Windows.Forms.NotifyIcon; "
            "$n.Icon = [System.Drawing.SystemIcons]::Information; "
            "$n.Visible = $true; "
            f"$n.ShowBalloonTip(3000, 'Ученик', '{_TEXT}', 'Info'); "
            "Start-Sleep -Milliseconds 400; $n.Dispose()"
        )
        return ["powershell", "-NoProfile", "-Command", script]
    return []


def show_system(run=None) -> None:
    command = notify_argv(sys.platform)
    if not command:
        raise OSError("На этой системе уведомление не показывается.")
    runner = run or quiet_run
    done = runner(command, capture_output=True, text=True, timeout=15, check=False)
    if getattr(done, "returncode", 1) != 0:
        raise OSError("Уведомление не показалось.")


def test_channel(channel: str, notify=None) -> dict:
    name = " ".join(str(channel or "").split())
    if name not in {"window", "system"}:
        raise KbError(503, "TOOL_UNAVAILABLE", "Такого канала уведомлений нет.", "Проверь окно Ученика.")
    shown = False
    if name == "system" or sys.platform in {"win32", "darwin"}:
        try:
            (notify or show_system)()
            shown = True
        except OSError as exc:
            raise KbError(503, "TOOL_UNAVAILABLE", "Системное уведомление не показалось.", "Проверь центр уведомлений.") from exc
    db = connect()
    try:
        seq = append_event(db, "notifications", "notification.tested", {"channel": name, "shown": shown})
    finally:
        db.close()
    summary = "Системное уведомление показано." if shown else "Окно получило проверку."
    return {
        "schema_version": 1,
        "status": "ok",
        "summary": summary,
        "channel": name,
        "shown": shown,
        "event_seq": seq,
        "model_called": False,
    }
