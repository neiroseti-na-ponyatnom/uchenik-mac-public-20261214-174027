"""Настройка отдельного ключа Anthropic из окна приложения, без терминала."""
from __future__ import annotations


def native_settings(payload):
    import sys
    from uchenik.settings import save_settings, load_provider_route
    from uchenik.os_vault import service_name
    if sys.platform != 'win32':
        raise ValueError('Этот способ подключения предназначен для Windows.')
    if not isinstance(payload, dict) or set(payload) - {'api_key', 'model', 'clear_key'}:
        raise ValueError('Неизвестные поля подключения.')
    model = payload.get('model', 'claude-opus-5-5')
    if not isinstance(model, str) or not 1 <= len(model.strip()) <= 120:
        raise ValueError('Укажи точное имя модели Anthropic.')
    key = payload.get('api_key')
    if key is not None and (not isinstance(key, str) or not 1 <= len(key.strip()) <= 4096 or any(ord(c) < 32 for c in key)):
        raise ValueError('Вставь ключ в поле пароля, без перевода строки.')
    if payload.get('clear_key') and key:
        raise ValueError('Нельзя одновременно записать и удалить ключ.')
    service = service_name() + '.anthropic'
    if payload.get('clear_key') or key:
        from keyring.backends.Windows import WinVaultKeyring
        ring = WinVaultKeyring()
        try:
            if payload.get('clear_key'):
                # Удаляется только отдельная запись этой установки, не чужой pointer.
                ring.delete_password(service, 'api_key')
            else:
                ring.set_password(service, 'api_key', key.strip())
        except Exception:
            raise ValueError('Системное хранилище не подтвердило действие с ключом. В файл ключ не записан.') from None
    saved = save_settings(provider='anthropic', model=model.strip(),
        credential_service=service, credential_account='api_key')
    saved['summary'] = 'Подключение сохранено без вызова модели. Расходы разрешаются отдельно.'
    return saved
