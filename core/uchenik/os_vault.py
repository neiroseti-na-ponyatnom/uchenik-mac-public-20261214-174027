"""Ключ поставщика только в хранилище операционной системы.

Windows — Credential Manager, macOS — связка ключей.
В файл ключ не пишется. На Linux хранилища ОС нет: в проверках
используется память процесса, тоже не файл.
"""

from __future__ import annotations

import sys
import os
import hashlib
from pathlib import Path

from uchenik.paths import data_dir

SERVICE = "uchenik.provider"


def service_name() -> str:
    """Штатная установка сохраняет прежний ключ; отдельный home изолирован.

    Не мигрировать общий ключ в тестовую/перенесённую копию автоматически.
    Даже frozen-копия с UCHENIK_HOME не должна читать ключ штатной установки.
    """
    override = os.environ.get("UCHENIK_HOME")
    if not override:
        return SERVICE
    if sys.platform == "win32":
        default = Path(os.environ.get("APPDATA") or str(Path.home())) / "Uchenik"
    elif sys.platform == "darwin":
        default = Path.home() / "Library" / "Application Support" / "Uchenik"
    else:
        default = Path.home() / ".local" / "share" / "uchenik"
    actual = os.path.normcase(str(Path(override).resolve()))
    if actual == os.path.normcase(str(default.resolve())):
        return SERVICE
    return SERVICE + "." + hashlib.sha256(actual.encode("utf-8")).hexdigest()[:32]


class VaultError(ValueError):
    pass


class MemoryVault:
    """Память процесса, отдельно для каждой папки данных. В поставке Windows и macOS не используется."""

    def __init__(self) -> None:
        self._items: dict[tuple[str, str], str] = {}

    def set(self, account: str, secret: str) -> None:
        self._items[(str(data_dir()), account)] = secret

    def get(self, account: str) -> str | None:
        return self._items.get((str(data_dir()), account))

    def delete(self, account: str) -> None:
        self._items.pop((str(data_dir()), account), None)


class OsKeyringVault:
    """Явный backend keyring. Общий keyring не берём: он может молча выбрать файл."""

    def __init__(self) -> None:
        import keyring

        if sys.platform == "win32":
            from keyring.backends.Windows import WinVaultKeyring

            self._ring = WinVaultKeyring()
        elif sys.platform == "darwin":
            from keyring.backends.macOS import Keyring

            self._ring = Keyring()
        else:
            raise VaultError("На этой системе нет связки ключей. В файл секрет не записан.")
        self._keyring = keyring

    def set(self, account: str, secret: str) -> None:
        try:
            self._ring.set_password(service_name(), account, secret)
        except Exception as exc:
            raise VaultError("Системное хранилище не приняло ключ. В файл он не записан.") from exc

    def get(self, account: str) -> str | None:
        try:
            return self._ring.get_password(service_name(), account)
        except Exception as exc:
            raise VaultError("Системное хранилище не открылось.") from exc

    def delete(self, account: str) -> None:
        try:
            self._ring.delete_password(service_name(), account)
        except Exception:
            # Некоторые backend сообщают ошибку и при уже отсутствующем ключе.
            pass
        try:
            remaining = self._ring.get_password(service_name(), account)
        except Exception as exc:
            raise VaultError("Удаление ключа не подтверждено системным хранилищем.") from exc
        if remaining is not None:
            raise VaultError("Системное хранилище не удалило ключ.")


_vault: MemoryVault | OsKeyringVault | None = None


def choose_backend(platform: str, frozen: bool, env: dict[str, str]) -> str:
    """Память только по явному флагу и только у незамороженной программы.

    Импорт unittest сам по себе ничего не переключает.
    """
    choice = (env.get("UCHENIK_VAULT") or "").strip()
    if choice == "memory" and not frozen:
        return "memory"
    if platform in {"win32", "darwin"}:
        return "os"
    return "memory"


def vault() -> MemoryVault | OsKeyringVault:
    global _vault
    if _vault is not None:
        return _vault
    import os

    kind = choose_backend(sys.platform, bool(getattr(sys, "frozen", False)), dict(os.environ))
    _vault = MemoryVault() if kind == "memory" else OsKeyringVault()
    return _vault


def use_vault(store: MemoryVault | OsKeyringVault) -> None:
    global _vault
    _vault = store
