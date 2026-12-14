"""Отдельный локальный процесс входа. HTTP не получает код, пароль или сессию."""
from __future__ import annotations
import json
import subprocess
import sys
import threading
from pathlib import Path
from analytics import Invalid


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
            if self.process is not None and current['state'] != 'cancelled' and not reconnect and not (retry and current['state'] == 'failed'): return current
            command = self.command + (['--reconnect'] if reconnect else [])
            self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                cwd=str(Path(__file__).resolve().parent), creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            self.result = {'state': 'waiting'}
            return dict(self.result)

    def cancel(self):
        """Прямое действие пользователя; завершает только собственный процесс входа."""
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    raise Invalid('Окно входа ещё закрывается. Отмените вход в нём и обновите состояние. Отключение не завершено.') from None
                if self.process.stdout:
                    self.process.stdout.close()
            self.process = None
            self.result = {'state': 'cancelled'}
            return dict(self.result)

    def reset(self):
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                raise Invalid('Сначала отмените вход в отдельном окне.')
            self.process = None
            self.result = {'state': 'idle'}

    def status(self):
        if self.process is None: return dict(self.result)
        code = self.process.poll()
        if code is None: return {'state': 'waiting'}
        if self.result['state'] != 'waiting': return dict(self.result)
        raw = self.process.stdout.read(16385) if self.process.stdout else b''
        if self.process.stdout: self.process.stdout.close()
        try:
            value = json.loads(raw.decode('utf-8')) if len(raw) <= 16384 else {}
        except (ValueError, UnicodeError): value = {}
        if code == 0 and value.get('telegram_reader') == 'connected':
            self.result = {'state': 'connected'}
        else:
            reason = value.get('reason', '')
            if isinstance(reason, str) and any(reason.startswith(prefix) for prefix in ('Подключение отменено.', 'Личное подключение уже сохранено;')):
                self.result = {'state': 'cancelled' if reason.startswith('Подключение отменено.') else 'stored'}
            else:
                self.result = {'state': 'failed'}
        return dict(self.result)
