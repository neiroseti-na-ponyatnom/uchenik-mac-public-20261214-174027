"""Секреты — только native macOS Keychain. Файлы содержат ссылки, не секреты.

Разведка: keyring v25.7.0/backends/macOS, Apple SecKeychain.h.
SecKeychainSetUserInteractionAllowed устарел, но доступен в macOS; ошибка API
останавливает фоновую работу. Нативная проверка на Mac обязательна.
"""
from __future__ import annotations
import ctypes
import json
import os
import re
import sys
from uuid import uuid4

from analytics import Invalid

SERVICE = 'org.shtirlits.student.local.v1'
_BACKGROUND = False


def forbid_background_prompts(*, library=None):
    """Только свой отдельный worker-процесс, не системная настройка Keychain."""
    global _BACKGROUND
    if library is None:
        if sys.platform != 'darwin':
            raise Invalid('Фоновая защита Keychain требует macOS.')
        try:
            library = ctypes.CDLL('/System/Library/Frameworks/Security.framework/Security')
        except OSError:
            raise Invalid('Защита фонового доступа Keychain недоступна.') from None
    try:
        fn = library.SecKeychainSetUserInteractionAllowed
        fn.argtypes = [ctypes.c_ubyte]
        fn.restype = ctypes.c_int32
        if fn(0) != 0:
            raise Invalid('Keychain не подтвердил запрет фоновых диалогов.')
    except (AttributeError, OSError):
        raise Invalid('Keychain не подтвердил запрет фоновых диалогов.') from None
    _BACKGROUND = True


def backend():
    if sys.platform != 'darwin':
        raise Invalid('Защищённый вход этого комплекта работает только в macOS.')
    # Не принимать произвольный Keychain из окружения или автоподбор другого backend.
    if os.environ.get('KEYCHAIN_PATH'):
        raise Invalid('Нестандартный KEYCHAIN_PATH не используется для личных доступов.')
    try:
        from keyring.backends.macOS import Keyring
        value = Keyring()
        if type(value) is not Keyring:
            raise Invalid('Не подтверждён системный backend Keychain.')
        return value
    except Exception:
        raise Invalid('Системная связка ключей недоступна. Открытого резервного файла нет.') from None


def protect(data, *, reader=None):
    if _BACKGROUND:
        raise Invalid('Фоновый worker не создаёт новые подключения Keychain.')
    if not isinstance(data, bytes) or not 0 < len(data) <= 1024 * 1024:
        raise Invalid('Некорректная запись защищённого подключения.')
    identity = uuid4().hex
    try:
        value = data.decode('utf-8')
        keychain = reader if reader is not None else backend()
        keychain.set_password(SERVICE, identity, value)
        if keychain.get_password(SERVICE, identity) != value:
            raise Invalid('Keychain не подтвердил сохранение.')
    except Exception:
        raise Invalid('Подключение не сохранено: Keychain недоступен или доступ отклонён. Автоматического повтора нет.') from None
    return json.dumps({'format': 1, 'storage': 'macos_keychain', 'service': SERVICE,
                       'item': identity}, separators=(',', ':')).encode('utf-8')


def unprotect(data, *, reader=None):
    try:
        if not isinstance(data, bytes) or len(data) > 4096:
            raise ValueError()
        ref = json.loads(data)
        if (set(ref) != {'format', 'storage', 'service', 'item'} or ref['format'] != 1
                or ref['storage'] != 'macos_keychain' or ref['service'] != SERVICE
                or not re.fullmatch('[a-f0-9]{32}', ref['item'])):
            raise ValueError()
    except (ValueError, TypeError, KeyError):
        raise Invalid('Неизвестная ссылка на личное подключение Keychain.') from None
    try:
        keychain = reader if reader is not None else backend()
        value = keychain.get_password(SERVICE, ref['item'])
        if not isinstance(value, str) or not value or len(value.encode('utf-8')) > 1024 * 1024:
            raise ValueError()
        return value.encode('utf-8')
    except Exception:
        raise Invalid('Не удалось получить подключение из Keychain. Проверьте связку ключей в своём сеансе; автоматического повтора нет.') from None


def credential_bytes(data, decrypt=False):
    return unprotect(data) if decrypt else protect(data)
