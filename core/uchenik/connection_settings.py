"""Выбор подключения, адаптированный из tools/ai_provider.py Штирлица.

Только настройки: без discovery-запросов, fallback, переноса чужих ключей и памяти.
Секреты остаются в существующем OS vault Ученика, отдельно для каждого адреса.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from urllib.parse import urlsplit

MODES = ('api_key', 'subscription_cli')
API_FORMATS = ('auto', 'openai', 'anthropic')
CLI_TITLES = {'claude': 'Claude Code', 'codex': 'Codex', 'kimi': 'Kimi Code', 'minimax': 'MiniMax Code'}
CLI_NAMES = {
    'claude': ('claude', 'claude.exe'),
    'codex': ('codex', 'codex.exe', 'codex.cmd'),
    'kimi': ('kimi', 'kimi.exe', 'kimi-cli', 'kimi.cmd'),
    'minimax': ('mcode', 'mcode.exe', 'mcode.cmd', 'minimax', 'minimax-code', 'mmcode', 'minimax.exe'),
}
MODEL_RE = r'[A-Za-z0-9][A-Za-z0-9._:/@+\[\]-]{0,119}'


def resolved_format(value):
    selected = value.get('api_format', 'auto')
    if selected != 'auto':
        return selected
    url = value.get('base_url', '').lower()
    return 'anthropic' if 'anthropic' in (urlsplit(url).hostname or '') or url.endswith('/messages') else 'openai'


def checked(value):
    if not isinstance(value, dict) or set(value) - {'mode', 'api_format', 'base_url', 'model', 'cli_tool', 'cli_path', 'seller'}:
        raise ValueError('Неизвестные поля подключения.')
    result = {'mode': 'api_key', 'api_format': 'auto', 'base_url': '', 'model': '', 'cli_tool': 'claude', 'cli_path': '', 'seller': ''}
    for key, item in value.items():
        if not isinstance(item, str) or any(ord(c) < 32 for c in item):
            raise ValueError('Настройки подключения должны быть строками без служебных символов.')
        result[key] = item.strip()
    if result['mode'] not in MODES or result['api_format'] not in API_FORMATS or result['cli_tool'] not in CLI_TITLES:
        raise ValueError('Выбери режим, формат API и агентный клиент из списка.')
    if result['model'] and not re.fullmatch(MODEL_RE, result['model']):
        raise ValueError('Укажи точное имя модели без пробелов и команд.')
    if result['mode'] == 'api_key':
        url = result['base_url'].rstrip('/')
        parts = urlsplit(url)
        if (len(url) > 300 or any(c.isspace() for c in url) or parts.scheme != 'https'
                or not parts.hostname or parts.username is not None or parts.password is not None
                or parts.query or parts.fragment or not result['model']):
            raise ValueError('Нужны точная модель и HTTPS-адрес API без логина, пароля и параметров.')
        if result['api_format'] == 'auto':
            result['api_format'] = resolved_format(result)
        # SDK добавляет свой путь. Полный endpoint из формы приводится к base URL.
        for suffix in ('/chat/completions', '/messages'):
            if url.endswith(suffix):
                url = url[:-len(suffix)]
        if resolved_format(result) == 'anthropic' and url.endswith('/v1'):
            url = url[:-3]
        result['base_url'] = url
    elif result['cli_path']:
        path = Path(result['cli_path'])
        if len(str(path)) > 500 or not path.is_absolute():
            raise ValueError('Укажи полный путь к агентному клиенту.')
    return result


def identity(config):
    # Смена модели или ключа у того же адреса НЕ обходит его неизвестный расход.
    scope = ([config['mode'], config['base_url'], resolved_format(config)] if config['mode'] == 'api_key'
             else [config['mode'], config['cli_tool'], config['cli_path']])
    return hashlib.sha256(json.dumps(scope, ensure_ascii=False).encode()).hexdigest()[:32]


def route(config):
    result = dict(config)
    result['connection_id'] = identity(config)
    if config['mode'] == 'subscription_cli':
        result.update(provider='subscription-cli', base_url='https://subscription.local/' + config['cli_tool'],
                      model=config['model'] or 'client-default')
    else:
        result['provider'] = 'anthropic' if resolved_format(config) == 'anthropic' else 'openai-compatible'
    from uchenik.settings import provider_api_base_url
    result['effective_base_url'] = provider_api_base_url(result['base_url'])
    return result


def save(payload):
    """Атомарная смена настроек, прежняя БД знаний и финансовая история не меняются."""
    from uchenik import settings, model_policy
    if not isinstance(payload, dict) or set(payload) - {'connection', 'connection_id', 'api_key', 'clear_key'}:
        raise ValueError('Неверная форма подключения.')
    with settings._SETTINGS_LOCK:
        path = settings._settings_path()
        if path.is_symlink():
            raise ValueError('Файл настроек не должен быть ссылкой.')
        stored = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
        profiles = dict(stored.get('connections', {}))
        if 'connection_id' in payload:
            selected = payload['connection_id']
            if selected == 'legacy' and set(payload) == {'connection_id'} and (stored.get('base_url') or stored.get('provider') == 'anthropic'):
                model_policy.revoke()
                stored.pop('active_connection', None)
                settings._write_private(path, json.dumps(stored, ensure_ascii=False).encode('utf-8'))
                return {'model_called': False, 'financial_grant_required': True, 'summary': 'Первоначальное подключение выбрано без копирования его ключа. Нужен новый допуск.'}
            if set(payload) != {'connection_id'} or selected not in profiles:
                raise ValueError('Выбери сохранённое подключение.')
        else:
            config = checked(payload.get('connection'))
            selected = identity(config)
            old = profiles.get(selected, {})
            key = payload.get('api_key', '')
            clear = payload.get('clear_key', False)
            if not isinstance(key, str) or len(key) > 4096 or any(c.isspace() or ord(c) < 32 for c in key):
                raise ValueError('Ключ — одна строка без пробелов и переносов.')
            if type(clear) is not bool or clear and key:
                raise ValueError('Нельзя одновременно заменить и удалить ключ.')
            if config['mode'] != 'api_key' and (key or clear):
                raise ValueError('Ключ API не передаётся подписочному клиенту.')
            config['key_saved'] = old.get('key_saved', False)
            config['credential_revision'] = old.get('credential_revision', '')
            # Отзыв ДО изменения секрета. Даже сбой записи не возвращает допуск.
            model_policy.revoke()
            if key or clear:
                import uuid
                account = 'connection-' + selected
                backend = settings.vault()
                previous = backend.get(account)
                try:
                    if clear:
                        backend.delete(account)
                    else:
                        backend.set(account, key)
                    config['key_saved'] = bool(key)
                    config['credential_revision'] = str(uuid.uuid4())
                    profiles[selected] = config
                    stored.update(connections=profiles, active_connection=selected)
                    settings._write_private(path, json.dumps(stored, ensure_ascii=False).encode('utf-8'))
                except Exception:
                    if previous:
                        backend.set(account, previous)
                    else:
                        backend.delete(account)
                    raise
                return {'model_called': False, 'connection_id': selected, 'financial_grant_required': True,
                        'summary': 'Подключение сохранено. Ключ закреплён только за этим адресом. Расходы разрешаются отдельно.'}
            profiles[selected] = config
        model_policy.revoke()
        stored.update(connections=profiles, active_connection=selected)
        settings._write_private(path, json.dumps(stored, ensure_ascii=False).encode('utf-8'))
        return {'model_called': False, 'connection_id': selected, 'financial_grant_required': True,
                'summary': 'Подключение выбрано. Память и материалы сохранены. Модель не вызывалась.'}


def find_cli(tool, cli_path=''):
    if tool not in CLI_NAMES:
        return None
    if cli_path:
        path = Path(cli_path)
        return str(path) if path.is_file() and not path.is_symlink() else None
    for name in CLI_NAMES[tool]:
        found = shutil.which(name)
        if found:
            return found
    home = Path.home()
    folders = [home / '.local/bin', home / '.npm-global/bin', home / '.bun/bin', home / '.cargo/bin',
               home / '.claude/local', home / '.codex/bin', home / '.kimi/bin', home / '.mcode/bin']
    for env in ('APPDATA', 'LOCALAPPDATA', 'ProgramFiles'):
        if os.environ.get(env):
            folders.extend([Path(os.environ[env]) / 'npm', Path(os.environ[env]) / 'Programs' / tool])
    for folder in folders:
        for name in CLI_NAMES[tool]:
            path = folder / name
            if path.is_file() and not path.is_symlink():
                return str(path)
    if tool in {'claude', 'codex'}:
        from uchenik.mind import _find
        return _find(tool, 'anthropic.claude-code-*' if tool == 'claude' else 'openai.chatgpt-*',
                     ('**/' + tool + '.exe', '**/' + tool)) or None
    return None
