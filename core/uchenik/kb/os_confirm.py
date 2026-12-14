"""Подтверждение владельца средствами системы.

Windows: окно CredUI. macOS: LocalAuthentication. Если экрана нет, права не выдаются.
Оболочка и HTTP это окно не нажимают.
"""

from __future__ import annotations

import sys


def confirm_owner(reason: str) -> tuple[bool, str]:
    text = " ".join(str(reason or "Разрешить запись в агента").split())[:180]
    if sys.platform == "win32":
        return _windows(text)
    if sys.platform == "darwin":
        return _mac(text)
    return False, "На этой системе нет отдельного подтверждения. Нажми «Разрешить» в привязанном Telegram."


def _windows(reason: str) -> tuple[bool, str]:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    desktop = user32.OpenInputDesktop(0, False, 0x0100)
    if not desktop:
        return False, "Нет экрана, на котором можно подтвердить. Нажми «Разрешить» в Telegram."
    user32.CloseDesktop(desktop)
    credui = ctypes.WinDLL("credui", use_last_error=True)
    cred_buffer = ctypes.c_void_p()
    cred_size = wintypes.DWORD(0)
    flags = 0x1 | 0x80000  # GENERIC | ENUMERATE_CURRENT_USER
    info = ctypes.c_void_p()
    ok = credui.CredUIPromptForWindowsCredentialsW(
        None,
        0,
        ctypes.byref(wintypes.ULONG(0)),
        None,
        0,
        ctypes.byref(cred_buffer),
        ctypes.byref(cred_size),
        None,
        flags,
    )
    if cred_buffer:
        ctypes.windll.ole32.CoTaskMemFree(cred_buffer)
    del info
    if ok == 0:
        return True, "Система подтвердила владельца."
    return False, "Система не подтвердила владельца. Запись в агента не делаю."


def _mac(reason: str) -> tuple[bool, str]:
    import subprocess

    from uchenik.winquiet import run as quiet_run

    swift = """
import LocalAuthentication
import Foundation
let ctx = LAContext()
var err: NSError?
let reason = CommandLine.arguments.dropFirst().first ?? "Разрешить запись"
if !ctx.canEvaluatePolicy(.deviceOwnerAuthentication, error: &err) {
    fputs("unavailable\\n", stderr)
    exit(2)
}
let sem = DispatchSemaphore(value: 0)
var allowed = false
ctx.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: reason) { ok, _ in
    allowed = ok
    sem.signal()
}
_ = sem.wait(timeout: .now() + 20)
exit(allowed ? 0 : 1)
"""
    try:
        ran = quiet_run(["swift", "-e", swift, reason], timeout=25, capture_output=True, check=False, text=True)
    except (OSError, subprocess.TimeoutExpired):
        return False, "Подтверждение macOS не открылось. Нажми «Разрешить» в Telegram."
    if ran.returncode == 0:
        return True, "Система подтвердила владельца."
    if ran.returncode == 2:
        return False, "На этом Mac нельзя подтвердить владельца. Нажми «Разрешить» в Telegram."
    return False, "Система не подтвердила владельца. Запись в агента не делаю."
