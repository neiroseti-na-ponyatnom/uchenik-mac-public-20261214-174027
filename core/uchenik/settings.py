from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

from uchenik.os_vault import VaultError, vault
from uchenik.paths import data_dir


_SETTINGS_LOCK = threading.RLock()


def _settings_path() -> Path:
    return data_dir() / "settings.json"


def _key_path() -> Path:
    return data_dir() / "provider.key"


def _forget_key_file() -> None:
    path = _key_path()
    if path.is_symlink() or not path.exists():
        return
    path.unlink()


def _write_private(path: Path, payload: bytes) -> None:
    if path.is_symlink():
        raise ValueError("Файл настроек не должен быть ссылкой.")
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


SELLERS = (
    ("deepseek", "DeepSeek", "https://api.deepseek.com"),
    ("openrouter", "OpenRouter", "https://openrouter.ai/api/v1"),
    ("moonshot", "Kimi / Moonshot", "https://api.moonshot.ai/v1"),
    ("zai", "Z.ai / GLM", "https://api.z.ai/api/paas/v4"),
    ("minimax", "MiniMax", "https://api.minimax.io/v1"),
    ("openai", "OpenAI", "https://api.openai.com/v1"),
    ("other", "Другой продавец", ""),
)


def provider_api_base_url(base_url: str) -> str:
    """Точный API-путь известного шлюза; без смены хоста, fallback и запроса."""
    value = base_url.strip().rstrip("/")
    if value.lower() == "https://api.mwapi.dev":
        return "https://api.mwapi.dev/v1"
    return value


def seller_url(seller: str) -> str:
    for key, _title, url in SELLERS:
        if key == seller:
            return url
    return ""


def _read_provider_settings() -> dict:
    path = _settings_path()
    raw = {"base_url": "", "model": "", "seller": "", "provider": "openai-compatible"}
    if path.is_file() and not path.is_symlink():
        try:
            found = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            found = {}
        if isinstance(found, dict):
            selected = found.get('active_connection')
            profiles = found.get('connections', {})
            if selected and isinstance(profiles, dict) and selected in profiles:
                from uchenik.connection_settings import checked, route
                config = profiles[selected]
                clean = checked({k: v for k, v in config.items() if k in {
                    'mode', 'api_format', 'base_url', 'model', 'cli_tool', 'cli_path', 'seller'}})
                clean.update(key_saved=config.get('key_saved') is True,
                             credential_revision=config.get('credential_revision', ''))
                return route(clean)
            for field in ("base_url", "model", "seller", "provider", "anthropic_model",
                          "anthropic_credential_service", "anthropic_credential_account"):
                if isinstance(found.get(field), str):
                    raw[field] = found[field]
    return raw


def load_provider_route() -> dict:
    """Raw-only route: safe inside a budget transaction; never reads a secret."""
    raw = _read_provider_settings()
    if raw.get('connection_id'):
        return raw
    if raw['provider'] == 'anthropic':
        raw.update(base_url='https://api.anthropic.com',
                   model=raw.get('anthropic_model', ''), seller='anthropic')
    elif raw['provider'] != 'openai-compatible':
        raise ValueError('Неизвестный протокол поставщика; запрос не отправлен.')
    raw['effective_base_url'] = provider_api_base_url(raw['base_url'])
    return raw


def load_public() -> dict:
    raw = load_provider_route()
    # Native credential existence is deliberately not probed by a settings GET.
    raw["key_set"] = raw.get('key_saved', False) if raw.get('connection_id') else None if raw['provider'] == 'anthropic' else bool(read_key())
    from uchenik.connection_settings import CLI_TITLES, find_cli
    raw['cli_tools'] = [{'id': k, 'title': v, 'found': bool(find_cli(k, raw.get('cli_path', '') if k == raw.get('cli_tool') else '')), 'mcp_launch_supported': k == 'claude'} for k, v in CLI_TITLES.items()]
    path = _settings_path()
    stored = json.loads(path.read_text(encoding='utf-8')) if path.is_file() and not path.is_symlink() else {}
    raw['connections'] = ([{'id': 'legacy', 'title': 'Первоначальное подключение — прежний ключ не переносится'}] if stored.get('base_url') or stored.get('provider') == 'anthropic' else []) + [{'id': k, 'title': (CLI_TITLES.get(v.get('cli_tool'), '') if v.get('mode') == 'subscription_cli' else v.get('base_url', '')) + ' · ' + (v.get('model') or 'модель клиента')} for k, v in stored.get('connections', {}).items()]
    raw['credential_pointer_configured'] = bool(raw.get('anthropic_credential_service') and raw.get('anthropic_credential_account'))
    raw["key_storage"] = "not_probed" if raw["key_set"] is None else "os" if raw["key_set"] else "none"
    try:
        from uchenik.autostart import enabled as autostart_enabled
        raw["autostart"] = autostart_enabled()
    except OSError:
        raw["autostart"] = False
    raw["sellers"] = [{"id": key, "title": title, "base_url": url} for key, title, url in SELLERS]
    from uchenik.mind import route_label
    from uchenik.model_policy import status
    raw["mind_label"] = route_label()
    raw["model_policy"] = status()
    from uchenik.agent_runtime import enabled as agent_enabled
    raw['agent_mode'] = agent_enabled()
    raw["balance"] = {"status": "unknown", "amount": None, "currency": None,
                      "note": "Баланс поставщика неизвестен. Это не денежный hard cap."}
    return raw


def read_provider_key(route: dict) -> str:
    from uchenik.model_policy import require_model_start, ModelStartDenied
    require_model_start('dialogue.openai_complete')
    if route != load_provider_route():
        raise ModelStartDenied('provider_route_mismatch')
    if route.get('connection_id'):
        if route.get('mode') != 'api_key':
            raise ValueError('Подписочный клиент использует собственный вход, не API-ключ.')
        key = vault().get('connection-' + route['connection_id'])
        if not key:
            raise ValueError('Для этого адреса ключ не сохранён. Вставь его в настройках.')
        return key
    if route['provider'] == 'anthropic':
        from uchenik.model_policy import require_model_start
        require_model_start('dialogue.openai_complete')
        # Use the same explicit Windows backend as the existing keyring integration,
        # not keyring.get_password (which may select a plaintext/file backend).
        service, account = route.get('anthropic_credential_service'), route.get('anthropic_credential_account')
        if not service or not account:
            raise ValueError('Не задан указатель отдельного ключа Anthropic.')
        try:
            import sys
            if sys.platform != 'win32':
                raise ValueError('Для этого указателя требуется Windows Credential Manager.')
            from keyring.backends.Windows import WinVaultKeyring
            key = WinVaultKeyring().get_password(service, account)
        except Exception:
            raise ValueError('Отдельный ключ Anthropic недоступен; запрос не отправлен.') from None
        if not isinstance(key, str) or not key.strip():
            raise ValueError('Отдельный ключ Anthropic не прочитан; запрос не отправлен.')
        return key
    return read_key(strict=True)


def read_key(*, strict: bool = False) -> str:
    try:
        stored = vault().get("api_key") or ""
    except VaultError:
        if strict:
            raise
        stored = ""
    if stored:
        _forget_key_file()
        return stored
    path = _key_path()
    if not path.is_file() or path.is_symlink():
        return ""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not text:
        _forget_key_file()
        return ""
    try:
        vault().set("api_key", text)
    except VaultError:
        if strict:
            raise
        return ""
    _forget_key_file()
    return text


def validate_base_url(value: str) -> str:
    parts = urlsplit(value.strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("Напиши адрес с http:// или https://. Пароль в ссылку не вставляй.")
    return value.strip().rstrip("/")


def save_settings(*, base_url: str | None = None, model: str | None = None, api_key: str | None = None, clear_key: bool = False, seller: str | None = None,
                  provider: str | None = None, credential_service: str | None = None,
                  credential_account: str | None = None) -> dict:
    with _SETTINGS_LOCK:
        stored = _read_provider_settings()
        if stored.get('connection_id'):
            if provider is not None or credential_service is not None or credential_account is not None:
                raise ValueError('Сохрани выбранное подключение через его форму, без переноса прежнего ключа.')
            from uchenik.connection_settings import save
            config = {k: stored[k] for k in ('mode', 'api_format', 'base_url', 'model', 'cli_tool', 'cli_path', 'seller')}
            if base_url is not None:
                config['base_url'] = base_url
            if model is not None:
                config['model'] = model
            if seller is not None:
                config['seller'] = seller
            payload = {'connection': config, 'clear_key': clear_key}
            if api_key is not None:
                payload['api_key'] = api_key
            return save(payload)
        selected = stored['provider'] if provider is None else provider
        if selected not in {'anthropic', 'openai-compatible'}:
            raise ValueError('Выбери явный протокол поставщика.')
        if selected == 'anthropic' or provider is not None:
            if api_key is not None or clear_key or base_url is not None or seller is not None:
                raise ValueError('Выбор протокола не переносит и не меняет прежний адрес или ключ.')
            if selected == 'anthropic':
                values = (credential_service if credential_service is not None else stored.get('anthropic_credential_service'),
                          credential_account if credential_account is not None else stored.get('anthropic_credential_account'))
                if any(not isinstance(v, str) or not v.strip() or len(v) > 200 or any(ord(c) < 32 for c in v) for v in values):
                    raise ValueError('Нужны точные service/account отдельной записи Windows Credential Manager, не сам ключ.')
                if values[1] != 'api_key':
                    raise ValueError('Разрешён только отдельный API-key account.')
                # Existing service is derived by the existing vault; no secret read.
                from uchenik.os_vault import service_name
                if values[0] == service_name():
                    raise ValueError('Для Anthropic нужна отдельная запись, не прежний ключ.')
                native_model = model if model is not None else stored.get('anthropic_model', 'claude-opus-5-5')
                if not isinstance(native_model, str) or not native_model.strip() or len(native_model) > 120:
                    raise ValueError('Укажи точную модель Anthropic.')
                stored.update(anthropic_credential_service=values[0], anthropic_credential_account=values[1], anthropic_model=native_model.strip())
            elif credential_service is not None or credential_account is not None or model is not None:
                raise ValueError('Возврат прежнего протокола выполняется без изменения его настроек.')
            stored['provider'] = selected
            from uchenik.model_policy import revoke
            revoke()
            _write_private(_settings_path(), json.dumps(stored, ensure_ascii=False).encode('utf-8'))
            # No model start or credential probe on activation; grant is separate.
            return {'provider': selected, 'model_called': False, 'financial_grant_required': True}
        return _save_settings(base_url=base_url, model=model, api_key=api_key, clear_key=clear_key, seller=seller)


def _save_settings(*, base_url=None, model=None, api_key=None, clear_key=False, seller=None) -> dict:
    # Ошибка хранилища не означает, что старого ключа нет.
    # Иначе после его восстановления старый ключ мог бы попасть на новый адрес.
    try:
        previous_key = read_key(strict=True)
    except VaultError as exc:
        raise ValueError("Настройки не изменены: системное хранилище не открылось. Повтори сохранение после восстановления доступа к нему.") from exc
    current = _read_provider_settings()
    current["key_set"] = bool(previous_key)
    old_base, old_model = current["base_url"], current["model"]
    if seller:
        current["seller"] = seller.strip()[:40]
        url = seller_url(current["seller"])
        if url:
            current["base_url"] = url
    if base_url is not None:
        value = str(base_url).strip()
        current["base_url"] = validate_base_url(value) if value else seller_url(current.get("seller", ""))
    if model is not None:
        current["model"] = str(model).strip()[:120]
    new_key = api_key.strip() if isinstance(api_key, str) else ""
    if current["key_set"] and current["base_url"] != old_base and not (new_key or clear_key):
        raise ValueError("Адрес поставщика изменился. Введи ключ для этого адреса заново или удали прежний ключ. Старый ключ не переносится автоматически.")
    stored = _read_provider_settings()
    stored.update(base_url=current['base_url'], model=current['model'], seller=current.get('seller') or '')
    payload = json.dumps(stored, ensure_ascii=False).encode('utf-8')
    changed_key = clear_key or bool(new_key)
    if changed_key or (current["base_url"], current["model"]) != (old_base, old_model):
        from uchenik.model_policy import revoke
        revoke()
    if changed_key:
        try:
            if clear_key:
                vault().delete("api_key")
            else:
                vault().set("api_key", new_key)
        except VaultError as exc:
            raise ValueError("Настройки не изменены: системное хранилище не приняло изменение ключа. Ключ в файл не записан.") from exc
    try:
        _write_private(_settings_path(), payload)
    except (OSError, ValueError):
        if changed_key:
            try:
                if previous_key:
                    vault().set("api_key", previous_key)
                else:
                    vault().delete("api_key")
            except VaultError:
                from uchenik.model_policy import revoke
                revoke()
                raise ValueError("Настройки не сохранены, восстановление ключа не подтверждено. Новые запросы запрещены; введи ключ заново.") from None
        raise
    if changed_key:
        _forget_key_file()
    return load_public()


def _first_model(base_url: str, api_key: str) -> str:
    from uchenik.model_policy import require_model_start
    require_model_start("settings.provider_discovery")
    raise RuntimeError("Provider discovery requires an explicit authorized transport")
