from __future__ import annotations

import json
import os
import sys
import uuid
from functools import lru_cache
from pathlib import Path


def root_dir() -> Path:
    """Постоянный корень установки; выбор копии не меняет его."""
    override = os.environ.get("UCHENIK_HOME")
    if override:
        path = Path(override)
    elif sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home())
        path = Path(base) / "Uchenik"
    elif sys.platform == "darwin":
        path = Path.home() / "Library" / "Application Support" / "Uchenik"
    else:
        path = Path.home() / ".local" / "share" / "uchenik"
    path.mkdir(parents=True, exist_ok=True)
    return path.absolute()


def linked(path: Path) -> bool:
    return path.is_symlink() or path.exists() and bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def instance_home(root: Path, selected: str) -> Path:
    if not isinstance(selected, str) or str(uuid.UUID(selected)) != selected:
        raise ValueError("Номер копии не подходит.")
    path = root / "instances" / selected
    if any(linked(node) for node in (root, root / "instances", path, path / "uchenik.sqlite", path / "restore.json")):
        raise ValueError("Копия содержит ссылку.")
    if not (path / "uchenik.sqlite").is_file() or not (path / "restore.json").is_file():
        raise ValueError("Копия не восстановлена.")
    receipt = json.loads((path / "restore.json").read_text(encoding="utf-8"))
    if not isinstance(receipt, dict) or receipt.get("instance_id") != selected or type(receipt.get("schema_version")) is not int or receipt.get("schema_version") != 1:
        raise ValueError("Квитанция восстановления не подходит.")
    return path


@lru_cache(maxsize=16)
def _selected_home(root_name: str) -> tuple[Path, str]:
    # Фиксируется на весь процесс: запись выбора не переключает живые соединения.
    root = Path(root_name)
    choice = root / "active-instance.json"
    if not choice.exists() and not choice.is_symlink():
        return root, ""
    try:
        if linked(root) or linked(choice) or choice.stat().st_size > 1024:
            raise ValueError("Ссылка вместо выбора копии.")
        found = json.loads(choice.read_text(encoding="utf-8"))
        if not isinstance(found, dict) or type(found.get("schema_version")) is not int or found.get("schema_version") != 1:
            raise ValueError("Выбор копии повреждён.")
        selected = found.get("instance_id")
        return (root if selected == "original" else instance_home(root, selected)), ""
    except (OSError, ValueError, TypeError, AttributeError):
        # Не открываем путь из повреждённого файла. Исходные данные остаются доступны.
        return root, "Выбор копии повреждён или недоступен. Открыты исходные данные; выбери копию заново."


def data_dir() -> Path:
    return _selected_home(str(root_dir()))[0]


def selection_warning() -> str:
    return _selected_home(str(root_dir()))[1]


def ui_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS")) / "ui"
    return Path(__file__).resolve().parents[2] / "ui"
