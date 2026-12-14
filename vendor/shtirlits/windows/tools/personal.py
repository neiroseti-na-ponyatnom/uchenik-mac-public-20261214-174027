"""Личный вход Windows: секреты вводятся в локальные скрытые поля, не в чат.

Telegram StringSession хранится только в памяти и зашифрованной DPAPI-записи.
Никакие авторские сессии не ищутся. Запуск connect требует отдельного согласия.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import json
import os
import re
import sys
from contextlib import asynccontextmanager
from ctypes import wintypes
from pathlib import Path

from analytics import Invalid, save_new
from desktop_login import DesktopDialogsMixin


class Blob(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]


def dpapi(data, decrypt=False):
    if sys.platform != 'win32':
        raise Invalid('Этот комплект личного входа рассчитан на Windows.')
    buffer = ctypes.create_string_buffer(data)
    src = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    dst = Blob()
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if decrypt:
        fn = crypt.CryptUnprotectData
        fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                       ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    else:
        fn = crypt.CryptProtectData
        fn.argtypes = [ctypes.POINTER(Blob), wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p,
                       ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    fn.restype = wintypes.BOOL
    # CRYPTPROTECT_UI_FORBIDDEN; привязка к текущему пользователю Windows.
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise Invalid('Защищённое хранилище Windows не выполнило операцию.')
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        kernel.LocalFree(dst.data)


def home():
    if sys.platform != 'win32' or not os.environ.get('LOCALAPPDATA'):
        raise Invalid('Нужно локальное хранилище пользователя Windows.')
    return Path(os.environ['LOCALAPPDATA']) / 'Shtirlits'


def vault_path():
    return home() / 'telegram.dpapi'


def read_credentials(path=None):
    path = Path(path) if path else vault_path()
    if path.is_symlink() or path.stat().st_size > 1024 * 1024:
        raise Invalid('Некорректная запись личного подключения.')
    value = json.loads(dpapi(path.read_bytes(), decrypt=True).decode('utf-8'))
    legacy = set(value) == {'api_id', 'api_hash', 'session'} and type(value.get('api_id')) is int
    desktop = set(value) == {'format', 'method', 'session'} and value.get('format') == 2 and value.get('method') == 'telegram_desktop'
    if not (legacy or desktop) or not isinstance(value.get('session'), str) or not value['session']:
        raise Invalid('Неизвестный формат личного подключения.')
    return value


def connection_fingerprint(path):
    """Только отпечаток шифротекста; прежние ключи не расшифровываются."""
    import hashlib
    path = Path(path)
    if (not path.is_file() or path.is_symlink() or path.stat().st_size > 1024 * 1024
            or any(p.is_symlink() or p.is_junction() for p in path.parents)):
        raise Invalid('Сохранённое подключение нельзя безопасно заменить.')
    return hashlib.sha256(path.read_bytes()).hexdigest()


def replace_connection(path, encrypted, expected_sha256):
    """Только после отдельного подтверждения: новый вход проверен, старый сохранён."""
    from uuid import uuid4
    from scheduled_worker import worker_lock
    path = Path(path)
    if path.name not in ('telegram.dpapi', 'telegram-bot.dpapi', 'max-bot.dpapi'):
        raise Invalid('Неизвестный вид личного подключения.')
    root = path.parent
    with worker_lock(root) as locked:
        if not locked:
            raise Invalid('Сейчас выполняется другая работа. Старое подключение не изменено. Если новый вход уже создан, проверьте устройства Telegram перед повтором.')
        if connection_fingerprint(path) != expected_sha256:
            raise Invalid('Подключение изменилось после подтверждения. Ничего не заменено.')
        folder = root / 'connection-backups'
        if folder.is_symlink() or folder.is_junction():
            raise Invalid('Небезопасный путь резервной копии подключения.')
        folder.mkdir(exist_ok=True)
        backup = folder / (path.name + '.' + uuid4().hex)
        with backup.open('xb') as stream:
            stream.write(path.read_bytes())
            stream.flush()
            os.fsync(stream.fileno())
        temporary = folder / (uuid4().hex + '.new')
        with temporary.open('xb') as stream:
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
        # Отзываем допуски ДО замены. При сбое прежняя запись остаётся,
        # но никакое разрешение не становится активным само по себе.
        if path.name == 'telegram.dpapi' and (root / 'scheduled-runs.sqlite3').exists():
            from contextlib import closing
            from scheduled_runs import ScheduledRuns
            queue = ScheduledRuns(root)
            with closing(queue.connect()) as db:
                ids = [row['id'] for row in db.execute("SELECT id FROM recurring_consents WHERE state='active'")]
            for consent_id in ids:
                queue.pause_recurring(consent_id, 'revoked')
        from cabinet_actions import DeliveryControl
        DeliveryControl(root).revoke({})
        if connection_fingerprint(path) != expected_sha256:
            raise Invalid('Подключение изменилось. Резервная копия сохранена; замена остановлена.')
        os.replace(temporary, path)


def store_credentials(value, path=None, *, replacement_sha256=None):
    path = Path(path) if path else vault_path()
    encrypted = dpapi(json.dumps(value).encode('utf-8'))
    path.parent.mkdir(parents=True, exist_ok=True)
    if replacement_sha256 is not None:
        replace_connection(path, encrypted, replacement_sha256)
        return
    # Новый вход не заменяет прежнее подключение молча.
    with path.open('xb') as stream:
        stream.write(encrypted)
        stream.flush()
        os.fsync(stream.fileno())


class LocalDialogs(DesktopDialogsMixin):
    def __init__(self):
        import tkinter as tk
        from tkinter import messagebox, simpledialog
        self.root = tk.Tk()
        self.root.withdraw()
        self.messagebox, self.simpledialog = messagebox, simpledialog

    def application_credentials(self):
        from telegram_setup import ApplicationSetup
        return ApplicationSetup(self.root).run()

    def consent(self):
        return self.messagebox.askyesno('Штирлиц — личный Telegram',
            'Подключить ваш личный Telegram для чтения только выбранных каналов?\n\n'
            'При первом запуске откроется настройщик ваших собственных реквизитов. '
            'В комплекте нет общих ключей и чужих сессий. Telegram получит ваши данные входа. '
            'Код и пароль вводятся только в отдельных скрытых окнах, не в чате.\n\n'
            'Реквизиты и сессия сохранятся зашифрованными для текущего пользователя Windows '
            'вне папки комплекта. Код и пароль не сохраняются. '
            'Штирлиц не читает личные чаты; сама сессия технически позволяет более широкий доступ. '
            'Её можно отозвать в Telegram → Настройки → Устройства. '
            'Чтение публикаций и отправка отчётов этим не разрешаются.', parent=self.root)

    def confirm_reconnect(self, kind):
        return self.messagebox.askyesno('Подключить заново — ' + kind,
            'Создать новое личное подключение? Старый вход останется на месте до успешной проверки нового. '
            'При замене его зашифрованная копия сохранится отдельно; ничего не удаляется.\n\n'
            'Для нового Telegram-входа регулярное разрешение и доставка будут отозваны. '
            'Для нового бота будет отозвана доставка. Включить их обратно можно только отдельно в кабинете. '
            'Публикации, отчёты и Telegram Desktop не меняются. Продолжить?', parent=self.root)

    def secret(self, title, question):
        value = self.simpledialog.askstring(title, question, show='*', parent=self.root)
        if value is None or not value.strip():
            raise Invalid('Ввод отменён. Подключение не сохранено.')
        return value.strip()

    def close(self):
        self.root.destroy()


async def login(dialogs, *, path=None, backend=None, reconnect=False):
    from desktop_login import login_desktop
    return await login_desktop(dialogs, path=path, backend=backend, reconnect=reconnect)


async def _legacy_api_login(dialogs, *, client_factory=None, path=None, app_path=None):
    """Исторический маршрут только для регрессии; CLI и кабинет его не вызывают."""
    path = Path(path) if path else vault_path()
    app_path = Path(app_path) if app_path else path.with_name('telegram-app.dpapi')
    if path.exists():
        raise Invalid('Личное подключение уже сохранено; повторный вход не нужен.')
    if not dialogs.consent():
        raise Invalid('Подключение не разрешено.')
    from telegram_setup import ensure_application
    application = ensure_application(dialogs, app_path)
    api_id, api_hash = application['api_id'], application['api_hash']
    phone = dialogs.secret('Ваш Telegram', 'Номер телефона с кодом страны:')
    if not re.fullmatch(r'\+[0-9]{7,15}', phone):
        raise Invalid('Номер вводится с + и кодом страны.')
    if client_factory is None:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        client = TelegramClient(StringSession(), api_id, api_hash, connection_retries=1,
                                request_retries=1, flood_sleep_threshold=0, timeout=30)
    else:
        client = client_factory(api_id, api_hash)
    try:
        await client.connect()
        request = await client.send_code_request(phone)
        code = dialogs.secret('Код Telegram', 'Код из Telegram (никому не сообщайте):')
        try:
            await client.sign_in(phone=phone, code=code, phone_code_hash=request.phone_code_hash)
        except Exception as exc:
            # Импорт типа не нужен подменным тестам; других ошибок не глотаем.
            if type(exc).__name__ != 'SessionPasswordNeededError':
                raise
            password = dialogs.secret('Двухэтапная защита', 'Облачный пароль Telegram:')
            await client.sign_in(password=password)
        if not await client.is_user_authorized():
            raise Invalid('Telegram не подтвердил вход.')
        value = {'api_id': api_id, 'api_hash': api_hash, 'session': client.session.save()}
        if not isinstance(value['session'], str) or not value['session']:
            raise Invalid('Сессия входа не получена.')
        store_credentials(value, path)
        return {'telegram_reader': 'connected', 'session_storage': 'windows_dpapi',
                'messages_sent': False, 'channels_read': 0}
    finally:
        await client.disconnect()


@asynccontextmanager
async def connected_client(*, root=None):
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    value = read_credentials(Path(root) / 'telegram.dpapi') if root is not None else read_credentials()
    if value.get('method') == 'telegram_desktop':
        from opentele2.tl import TelegramClient as DesktopClient
        from opentele2.api import API
        client = DesktopClient(StringSession(value['session']), api=API.TelegramDesktop,
            auto_post_login=False, receive_updates=False, connection_retries=1,
            request_retries=1, flood_sleep_threshold=0, timeout=30)
    else:
        client = TelegramClient(StringSession(value['session']), value['api_id'], value['api_hash'],
                                connection_retries=1, request_retries=1, flood_sleep_threshold=0, timeout=30)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise Invalid('Личное подключение отозвано; нужен новый вход.')
        yield client
    finally:
        await client.disconnect()


def main():
    parser = argparse.ArgumentParser(description='Личный локальный вход Штирлица')
    parser.add_argument('command', choices=['connect', 'status'])
    args = parser.parse_args()
    if args.command == 'status':
        # Наличие файла — не проверка сетевой авторизации.
        print(json.dumps({'stored': vault_path().is_file(), 'live_verified': False}))
        return 0
    dialogs = LocalDialogs()
    try:
        print(json.dumps(asyncio.run(login(dialogs)), ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({'status': 'not_connected', 'reason': str(exc) if isinstance(exc, Invalid)
                          else type(exc).__name__}, ensure_ascii=False))
        return 2
    finally:
        dialogs.close()


if __name__ == '__main__':
    raise SystemExit(main())
