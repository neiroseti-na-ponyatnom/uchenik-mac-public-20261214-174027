"""Изолированная Mac-приёмка отказов/позднего старта; установленная app не меняется."""
from pathlib import Path
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request


def fixture():
    # Только тестовый sidecar в отдельной подписанной копии app.
    mode = os.environ['UCHENIK_STARTUP_CASE']
    Path(os.environ['UCHENIK_HOME'], 'fixture-started').write_text('started')
    if mode == 'early-exit':
        return
    time.sleep(75 if mode == 'late-ready' else 0)
    if mode in {'timeout', 'close-starting'}:
        time.sleep(180)
        return
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            data = (json.dumps({'name': 'uchenik', 'version': '0.1.10' if mode == 'late-ready' else '0.0.0',
                                'role': 'human', 'instance_id': 'synthetic-startup-test', 'status': 'ok'}).encode()
                    if self.path == '/health' else '<html><body>Учебная проверка позднего запуска</body></html>'.encode())
            self.send_response(200); self.send_header('Content-Length', str(len(data))); self.end_headers()
            self.wfile.write(data)
        def do_POST(self):
            self.send_response(200); self.end_headers()
            threading.Thread(target=server.shutdown, daemon=True).start()
        def log_message(self, *args):
            pass
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 8765), Handler)
    server.serve_forever()
    server.server_close()


if len(sys.argv) == 2 and sys.argv[1] == '--fixture':
    fixture()
    raise SystemExit(0)

source = Path(sys.argv[1]).resolve()
output = Path(sys.argv[2]).resolve()
output.mkdir(parents=True, exist_ok=True)
folder = Path(tempfile.mkdtemp(prefix='uchenik-startup-acceptance-'))
app = folder / source.name
subprocess.run(['ditto', str(source), str(app)], check=True)
core = app / 'Contents/MacOS/uchenik-core'
core.rename(core.with_name('uchenik-core-production'))
launcher = folder / 'fixture.c'
launcher.write_text('''#include <unistd.h>
#include <stdlib.h>
int main(void) {
 const char *python = getenv("UCHENIK_TEST_PYTHON");
 const char *script = getenv("UCHENIK_TEST_FIXTURE");
 if (!python || !script) return 2;
 execl(python, python, script, "--fixture", (char *)0);
 return 2;
}
''')
subprocess.run(['xcrun', 'clang', '-mmacosx-version-min=12.0', str(launcher), '-o', str(core)], check=True)
subprocess.run(['codesign', '--force', '--sign', '-', '--timestamp=none', str(core)], check=True)
subprocess.run(['codesign', '--force', '--sign', '-', '--timestamp=none', str(app)], check=True)
report = {'status': 'FAIL', 'isolated_copy': True, 'cases': []}


def ax_close():
    # Штатное закрытие окна, а не kill или обход TCC.
    return subprocess.run(['osascript', '-e', 'tell application "System Events" to tell process "uchenik" to click button 1 of window 1'],
                          capture_output=True, timeout=15).returncode == 0


try:
    for mode in ('late-ready', 'timeout', 'early-exit', 'missing-sidecar', 'wrong-version', 'foreign-port', 'close-starting'):
        with socket.socket() as sock:
            assert sock.connect_ex(('127.0.0.1', 8765)) != 0, 'Порт занят до изолированной проверки'
        case = {'case': mode, 'status': 'FAIL'}
        report['cases'].append(case)
        home = folder / mode
        home.mkdir()
        env = {key: value for key, value in os.environ.items()
               if not (key.endswith('API_KEY') or key in {'GH_TOKEN', 'GITHUB_TOKEN', 'ANTHROPIC_AUTH_TOKEN'})}
        env.update(UCHENIK_HOME=str(home), UCHENIK_VAULT='memory', UCHENIK_MAC_DIAGNOSTICS='1',
                   UCHENIK_STARTUP_CASE=mode, UCHENIK_TEST_PYTHON=sys.executable,
                   UCHENIK_TEST_FIXTURE=str(Path(__file__).resolve()))
        foreign = None
        child = None
        if mode == 'missing-sidecar':
            core.rename(core.with_name('uchenik-core-fixture'))
            subprocess.run(['codesign', '--force', '--sign', '-', '--timestamp=none', str(app)], check=True)
        if mode == 'foreign-port':
            class Foreign(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200); self.end_headers()
                    self.wfile.write(b'{"name":"foreign","version":"0.0.0","role":"human"}')
                def do_POST(self):
                    case['foreign_stop_called'] = True
                    self.send_response(403); self.end_headers()
                def log_message(self, *args):
                    pass
            foreign = http.server.ThreadingHTTPServer(('127.0.0.1', 8765), Foreign)
            threading.Thread(target=foreign.serve_forever, daemon=True).start()
        log_path = output / (mode + '.log')
        started = time.monotonic()
        try:
            with log_path.open('wb') as log:
                child = subprocess.Popen([str(app / 'Contents/MacOS/uchenik')], env=env, stdout=log, stderr=subprocess.STDOUT)
                if mode == 'close-starting':
                    time.sleep(3)
                    assert child.poll() is None
                    assert ax_close(), 'Нет разрешённого доступа к закрытию окна'
                    assert child.wait(timeout=15) == 0
                    assert time.monotonic() - started < 25
                else:
                    deadline = started + (150 if mode in {'timeout', 'wrong-version'} else 110)
                    while time.monotonic() < deadline:
                        assert child.poll() is None, 'Оболочка завершилась вместо окна'
                        content = log_path.read_text(encoding='utf-8', errors='replace')
                        match = re.search(r'MAC_CORE_STARTUP (ready|failed) ([0-9.]+)', content)
                        if match:
                            break
                        time.sleep(.25)
                    else:
                        raise AssertionError('Не получено состояние старта')
                    state, elapsed = match.group(1), float(match.group(2))
                    case.update(startup_state=state, startup_seconds=elapsed)
                    assert state == ('ready' if mode == 'late-ready' else 'failed')
                    if mode == 'late-ready':
                        assert 60 < elapsed < 120
                    if mode in {'timeout', 'wrong-version'}:
                        assert elapsed >= 120
                    time.sleep(2)  # Дать локальной странице прочитать состояние.
                    assert child.poll() is None, 'Окно не осталось живым'
                    image = output / (mode + '.png')
                    subprocess.run(['/usr/sbin/screencapture', '-x', str(image)], check=True, timeout=15)
                    case['screenshot'] = image.name
                    case['visual_review'] = 'NOT_RUN: нужен просмотр снимка'
                    assert 'Failed to setup app' not in content and 'panicked at' not in content
                    if mode != 'late-ready':
                        assert ax_close(), 'Нет разрешённого доступа к закрытию окна'
                        assert child.wait(timeout=15) == 0, 'Закрытие ошибки не завершило оболочку'
                    if mode == 'foreign-port':
                        assert not (home / 'fixture-started').exists(), 'Запущено ядро при занятом порту'
                        assert not case.get('foreign_stop_called', False), 'Приложение пыталось остановить чужой сервер'
                        with socket.create_connection(('127.0.0.1', 8765), timeout=2):
                            pass
                case['status'] = 'PASS'
        finally:
            if mode == 'late-ready':
                try:
                    with urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=2) as response:
                        own_fixture = json.load(response).get('instance_id') == 'synthetic-startup-test'
                    if own_fixture:
                        with urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:8765/stop-fixture', data=b'', method='POST'), timeout=2):
                            pass
                except OSError:
                    pass
            if child is not None and child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill(); child.wait(timeout=10)
            if foreign is not None:
                foreign.shutdown(); foreign.server_close()
            if mode == 'missing-sidecar':
                core.with_name('uchenik-core-fixture').rename(core)
                subprocess.run(['codesign', '--force', '--sign', '-', '--timestamp=none', str(app)], check=True)
            # Отдельный sidecar запускается через exec: plugin-shell завершает свой child.
            time.sleep(2)
    report['status'] = 'PASS'
finally:
    (output / 'startup-cases.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
