"""Секреты Telegram только в системной связке ключей.

Связка не изолирует секрет от других программ того же пользователя.
В журнал, ответы и файлы состояния секрет не пишется.
"""

from __future__ import annotations


class VaultError(ValueError):
    pass


class MemoryVault:
    """Подмена для проверок. В поставке не используется."""

    def __init__(self) -> None:
        self._items: dict[str, str] = {}

    def set(self, key: str, value: str) -> None:
        self._items[key] = value

    def get(self, key: str) -> str | None:
        return self._items.get(key)

    def delete(self, key: str) -> None:
        self._items.pop(key, None)


class KeyringVault:
    SERVICE = "uchenik.telegram"

    def set(self, key: str, value: str) -> None:
        try:
            import keyring

            keyring.set_password(self.SERVICE, key, value)
        except Exception:
            raise VaultError("Системная связка ключей не приняла секрет. В файл он не записан.") from None

    def get(self, key: str) -> str | None:
        try:
            import keyring

            return keyring.get_password(self.SERVICE, key)
        except Exception:
            raise VaultError("Системная связка ключей недоступна.") from None

    def delete(self, key: str) -> None:
        try:
            import keyring

            keyring.delete_password(self.SERVICE, key)
        except Exception:
            return


_vault: MemoryVault | KeyringVault | None = None


def vault() -> MemoryVault | KeyringVault:
    global _vault
    if _vault is None:
        _vault = KeyringVault()
    return _vault


def use_vault(store: MemoryVault | KeyringVault) -> None:
    global _vault
    _vault = store


def secret_present(key: str) -> bool:
    try:
        return bool(vault().get(key))
    except VaultError:
        return False
