"""Вход через свой Telegram Desktop без регистрации my.telegram.org.

Разведка: 05_teya/instrumenty/telegram/vhod_opentele.py и сборщик Ночной смены;
изучен исходник opentele2 1.2.1. Источник tdata используется только для создания
НОВОЙ сессии; исходный каталог не копируется и не записывается в комплект.
"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from analytics import Invalid


class DesktopBackend:
    def __init__(self):
        try:
            from opentele2.td import TDesktop
            from opentele2.api import API, CreateNewSession
            from opentele2.tl import TelegramClient
            from telethon.sessions import StringSession
        except ImportError as exc:
            raise Invalid('Для входа через Telegram Desktop нужно установить зависимости комплекта. Регистрация API не нужна.') from exc
        self.TDesktop, self.API = TDesktop, API
        self.CreateNewSession, self.TelegramClient, self.StringSession = CreateNewSession, TelegramClient, StringSession

    def accounts(self, folder, passcode):
        desktop = self.TDesktop(str(folder), passcode=passcode or None)
        if not desktop.isLoaded() or not desktop.accountsCount:
            raise Invalid('В выбранной папке не найден авторизованный Telegram Desktop. Войдите в приложение и выберите его папку tdata.')
        return list(desktop.accounts)

    async def create(self, account, password):
        api = self.API.TelegramDesktop
        client = await self.TelegramClient.FromTDesktop(
            account, session=self.StringSession(), flag=self.CreateNewSession, api=api,
            password=password or None, auto_post_login=False, receive_updates=True,
            connection_retries=1, request_retries=1, flood_sleep_threshold=0, timeout=25)
        return client, api


def selected_folder(value):
    if value is None:
        raise Invalid('Выбор отменён. Данные Telegram Desktop не открывались.')
    path = Path(value)
    if not path.is_dir() or path.name.casefold() != 'tdata':
        raise Invalid('Выберите папку tdata своего Telegram Desktop, не файл сессии Ночной смены.')
    if any(p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction()) for p in (path, *path.parents)):
        raise Invalid('Папка через ссылку не используется. Выберите прямой путь к своему Telegram Desktop.')
    # Только наличие служебного файла, не его чтение и не обход других каталогов.
    if not any((path / name).is_file() for name in ('key_datas', 'key_data')):
        raise Invalid('Это не распознанная папка Telegram Desktop: нет служебного файла ключа. Ничего не прочитано.')
    return path


async def login_desktop(dialogs, *, path=None, backend=None, reconnect=False):
    from personal import store_credentials, vault_path, connection_fingerprint
    target = Path(path) if path else vault_path()
    replacement = None
    if target.exists() or target.is_symlink():
        if reconnect is not True:
            raise Invalid('Личное подключение уже сохранено; повторный вход не запускается.')
        if not dialogs.confirm_reconnect('Telegram'):
            raise Invalid('Подключение отменено. Прежний вход сохранён без изменений.')
        replacement = connection_fingerprint(target)
    elif reconnect:
        raise Invalid('Сохранённого подключения нет. Используйте обычное подключение Telegram.')
    selection = dialogs.desktop_setup()
    if not isinstance(selection, dict) or set(selection) != {'folder', 'passcode', 'password'}:
        raise Invalid('Подключение не разрешено. Данные Telegram Desktop не открывались.')
    folder = selected_folder(selection['folder'])
    local_passcode = selection.pop('passcode')
    password = selection.pop('password')
    backend = backend if backend is not None else DesktopBackend()
    client = None
    # Сторонние журналы не должны печатать идентификаторы, данные RPC или токены.
    loggers = [logging.getLogger(name) for name in ('opentele2', 'telethon')]
    disabled = [logger.disabled for logger in loggers]
    for logger in loggers: logger.disabled = True
    try:
        accounts = backend.accounts(folder, local_passcode)
        local_passcode = None
        if not accounts:
            raise Invalid('В Telegram Desktop нет доступного аккаунта.')
        index = dialogs.desktop_account(len(accounts)) if len(accounts) > 1 else 0
        if type(index) is not int or not 0 <= index < len(accounts):
            raise Invalid('Аккаунт не выбран. Новое подключение не создавалось.')
        client, api = await asyncio.wait_for(backend.create(accounts[index], password), timeout=90)
        password = None
        if not await asyncio.wait_for(client.is_user_authorized(), timeout=25):
            raise Invalid('Telegram не подтвердил новый вход. Подключение не сохранено.')
        value = {'format': 2, 'method': 'telegram_desktop', 'session': client.session.save()}
        if not isinstance(value['session'], str) or not value['session']:
            raise Invalid('Telegram не вернул новую сессию. Подключение не сохранено.')
        if replacement is None:
            store_credentials(value, target)
        else:
            store_credentials(value, target, replacement_sha256=replacement)
        return {'telegram_reader': 'connected', 'login_method': 'telegram_desktop_new_session',
                'session_storage': 'macos_keychain', 'messages_sent': False, 'channels_read': 0,
                'personal_chats_read': 0, 'source_copied': False}
    except Invalid:
        raise
    except Exception as exc:
        kind = type(exc).__name__
        if kind in {'NoPasswordProvided', 'PasswordIncorrect', 'SessionPasswordNeededError', 'PasswordHashInvalidError'}:
            raise Invalid('Telegram требует верный облачный пароль 2FA. Вход не сохранён; исходный Telegram Desktop не изменён.') from None
        if any(word in kind.casefold() for word in ('passcode', 'decrypt', 'password')):
            raise Invalid('Не удалось открыть Telegram Desktop: проверьте локальный код блокировки. Данные не заменены.') from None
        if 'flood' in kind.casefold():
            raise Invalid('Telegram ограничил новые входы. Повтор автоматически не запускается; действующий Telegram Desktop не менялся.') from None
        raise Invalid('Вход через Telegram Desktop остановлен (' + kind + '). Секреты скрыты. Если Telegram успел создать новую сессию, проверьте список устройств перед повтором.') from None
    finally:
        password = local_passcode = None
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), timeout=10)
            except Exception:
                pass
        for logger, was_disabled in zip(loggers, disabled): logger.disabled = was_disabled


class DesktopDialogsMixin:
    def desktop_setup(self):
        from desktop_setup import DesktopSetup
        return DesktopSetup(self.root).run()

    def desktop_account(self, count):
        value = self.simpledialog.askinteger('Несколько аккаунтов Telegram Desktop',
            f'В папке обнаружено аккаунтов: {count}. Какой подключить? Введите номер от 1 до {count}. '
            'Если порядок неясен, нажмите «Отмена» — аккаунт автоматически не выбирается.',
            minvalue=1, maxvalue=count, parent=self.root)
        return value - 1 if value is not None else None
