"""Клей к готовому входу Штирлица. Логика входа и чтения живёт в vendor/shtirlits."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path


def tools_dir() -> Path:
    # Before personal/desktop_login and every other vendor import, not setdefault.
    os.environ["OPENTELE_NO_FETCH"] = "1"
    name = "macos" if sys.platform == "darwin" else "windows"
    candidates = []
    if getattr(sys, "frozen", False):
        root = Path(getattr(sys, "_MEIPASS", ""))
        candidates.append(root / "shtirlits" / name / "tools")
    here = Path(__file__).resolve()
    candidates.append(here.parents[2] / "vendor" / "shtirlits" / name / "tools")
    candidates.append(here.parents[1] / "shtirlits" / name / "tools")
    folder = None
    for candidate in candidates:
        if candidate.is_dir() and (candidate / "desktop_login.py").is_file():
            folder = candidate
            break
    if folder is None:
        raise ValueError("Файлы входа Штирлица не лежат в поставке.")
    path = str(folder)
    if path not in sys.path:
        sys.path.insert(0, path)
    return folder


def probe_login(folder: str) -> str:
    """Тот же разбор tdata, что у кнопки, без выхода в сеть."""
    import threading

    tools_dir()
    from desktop_login import DesktopBackend

    DesktopBackend()
    box: dict[str, str] = {}

    def work() -> None:
        try:
            DesktopBackend().accounts(folder, None)
            box["message"] = "loaded"
        except Exception as exc:
            box["message"] = f"{exc.__class__.__name__}: {exc}"

    thread = threading.Thread(target=work, name="uchenik-telegram-probe", daemon=True)
    thread.start()
    thread.join(20)
    if thread.is_alive():
        return "TDesktop: папка tdata не разобрана"
    return box.get("message") or "нет ответа"


def found_folder():
    tools_dir()
    from analytics import Invalid
    from desktop_login import selected_folder
    from desktop_setup import standard_desktop_folder

    try:
        return selected_folder(standard_desktop_folder())
    except Invalid as exc:
        raise ValueError(str(exc)) from None


def desktop_ready() -> bool:
    try:
        tools_dir()
        from personal import vault_path

        path = vault_path()
    except Exception:
        return False
    return path.is_file() and not path.is_symlink()


def desktop_fingerprint() -> str:
    """Отпечаток поколения vendor vault, не расшифровка сессии и не source consent."""
    tools_dir()
    from personal import connection_fingerprint, vault_path

    return connection_fingerprint(vault_path())


def read_client_credentials() -> dict:
    """Только явный pull вызывает штатный vendor loader; вход и поиск tdata запрещены."""
    tools_dir()
    from personal import read_credentials

    return read_credentials()


def connect_from_form(*, passcode: str = "", password: str = "") -> dict:
    tools_dir()
    from analytics import Invalid
    from desktop_login import login_desktop
    from desktop_setup import standard_desktop_folder

    folder = standard_desktop_folder()

    class Dialogs:
        def desktop_setup(self):
            return {"folder": folder, "passcode": passcode or None, "password": password or None}

        def confirm_reconnect(self, name):
            return False

        def desktop_account(self, count):
            return None

    try:
        return asyncio.run(login_desktop(Dialogs()))
    except Invalid as exc:
        raise ValueError(str(exc)) from None
