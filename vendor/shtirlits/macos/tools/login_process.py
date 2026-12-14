"""Отдельный процесс входа: HTTP не ждёт GUI; повторная кнопка не дублирует вход.

Разведка: существующий cabinet.connector синхронно ждал Tk в HTTP-потоке;
переиспользуем agent_cli connect и его обезличенный результат вместо новой авторизации.
"""
from __future__ import annotations
import json
import subprocess
import sys
import threading
from pathlib import Path


class LoginProcess:
    def __init__(self, command=None, *, root=None):
        self.command = command or [sys.executable, '-u', '-X', 'utf8', str(Path(__file__).with_name('agent_cli.py')), 'connect']
        if root is not None:
            self.command = self.command + ['--root', str(Path(root).resolve())]
        self.process = None
        self.lock = threading.Lock()
        self.result = {'state': 'idle'}

    def start(self, *, reconnect=False, retry=False):
        with self.lock:
            current = self.status()
            if current['state'] == 'waiting': return current
            # Никакого автоматического повторного входа после ошибки/успеха.
            if self.process is not None and current['state'] != 'cancelled' and not reconnect and not (retry and current['state'] == 'failed'): return current
            command = self.command + (['--reconnect'] if reconnect else [])
            self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                cwd=str(Path(__file__).resolve().parent), creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            self.result = {'state': 'waiting'}
            return dict(self.result)

    def status(self):
        if self.process is None: return dict(self.result)
        code = self.process.poll()
        if code is None: return {'state': 'waiting'}
        if self.result['state'] != 'waiting': return dict(self.result)
        # agent_cli печатает один короткий JSON без реквизитов; чужой вывод в страницу не попадает.
        raw = self.process.stdout.read(16385) if self.process.stdout else b''
        if self.process.stdout: self.process.stdout.close()
        try:
            value = json.loads(raw.decode('utf-8')) if len(raw) <= 16384 else {}
        except (ValueError, UnicodeError): value = {}
        if code == 0 and value.get('telegram_reader') == 'connected':
            self.result = {'state': 'connected'}
        else:
            reason = value.get('reason', '')
            # Только известные локальные сообщения, не произвольный текст процесса.
            if isinstance(reason, str) and any(reason.startswith(prefix) for prefix in ('Подключение отменено.', 'Личное подключение уже сохранено;')):
                self.result = {'state': 'cancelled' if reason.startswith('Подключение отменено.') else 'stored'}
            else:
                self.result = {'state': 'failed'}
        return dict(self.result)
