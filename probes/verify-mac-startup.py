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
    Path(os.environ['UCHENIK_HOME'], 'fixture-pid').write_text(str(os.getpid()))
    if mode == 'early-exit':
        return
    time.sleep(75 if mode == 'late-ready' else 0)
    if mode in {'timeout', 'close-starting'}:
        time.sleep(180)
        return
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            health = self.path == '/health'
            data = (json.dumps({'name': 'uchenik', 'version': '0.1.10' if mode == 'late-ready' else '0.0.0',
                                'role': 'human', 'instance_id': 'synthetic-startup-test', 'status': 'ok'}).encode('utf-8')
                    if health else '<html><head><meta charset="utf-8"></head><body>Учебная проверка позднего запуска</body></html>'.encode('utf-8'))
            self.send_response(200)
            self.send_header('Content-Type', ('application/json' if health else 'text/html') + '; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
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

def canonical_test_folder(folder):
    # macOS /var -> /private/var: Tauri отвергает symlink в пути executable.
    # Меняем только путь тестовой копии, не защиту и не установленную app.
    return folder.resolve(strict=True)


source = Path(sys.argv[1]).resolve()
output = Path(sys.argv[2]).resolve()
output.mkdir(parents=True, exist_ok=True)
folder_unresolved = Path(tempfile.mkdtemp(prefix='uchenik-startup-acceptance-'))
folder = canonical_test_folder(folder_unresolved)
app = folder / source.name
subprocess.run(['ditto', str(source), str(app)], check=True)
core = app / 'Contents/MacOS/uchenik-core'
core.rename(core.with_name('uchenik-core-production'))
launcher = folder / 'fixture.c'
launcher.write_text('''#include <unistd.h>
#include <stdlib.h>
#include <stdio.h>
#include <errno.h>
static void record(const char *state, int error) {
 const char *home = getenv("UCHENIK_HOME");
 if (!home) return;
 char path[4096];
 snprintf(path, sizeof(path), "%s/launcher-state", home);
 FILE *out = fopen(path, "w");
 if (out) { fprintf(out, "%s %d", state, error); fclose(out); }
}
int main(void) {
 const char *python = getenv("UCHENIK_TEST_PYTHON");
 const char *script = getenv("UCHENIK_TEST_FIXTURE");
 record("entered", 0);
 if (!python || !script) { record("missing-test-env", 0); return 2; }
 record("before-exec", 0);
 execl(python, python, "-I", script, "--fixture", (char *)0);
 record("exec-failed", errno);
 return 2;
}
''')
subprocess.run(['xcrun', 'clang', '-mmacosx-version-min=12.0', str(launcher), '-o', str(core)], check=True)
subprocess.run(['codesign', '--force', '--sign', '-', '--timestamp=none', str(core)], check=True)
subprocess.run(['codesign', '--force', '--sign', '-', '--timestamp=none', str(app)], check=True)
report = {'status': 'FAIL', 'isolated_copy': True, 'cases': [],
          'temporary_root_canonicalized': folder_unresolved != folder,
          'original_root_symlink_count': sum(p.is_symlink() for p in (folder_unresolved, *folder_unresolved.parents)),
          'launch_path_symlink_count': sum(p.is_symlink() for p in (app, *app.parents))}


def test_environment(home, mode):
    env = {key: value for key, value in os.environ.items()
           if not (key.endswith('API_KEY') or key in {'GH_TOKEN', 'GITHUB_TOKEN', 'ANTHROPIC_AUTH_TOKEN'})}
    env.update(UCHENIK_HOME=str(home), UCHENIK_VAULT='memory', UCHENIK_MAC_DIAGNOSTICS='1',
               UCHENIK_STARTUP_CASE=mode, UCHENIK_TEST_PYTHON=sys.executable,
               UCHENIK_TEST_FIXTURE=str(Path(__file__).resolve()))
    return env


def fixture_diagnostics(home):
    state = home / 'launcher-state'
    return {'launcher_state': state.read_text() if state.exists() else 'NOT_ENTERED',
            'fixture_started': (home / 'fixture-started').exists()}



def ax_close():
    # Штатное закрытие окна, а не kill или обход TCC.
    return subprocess.run(['osascript', '-e', 'tell application "System Events" to tell process "uchenik" to click button 1 of window 1'],
                          capture_output=True, timeout=15).returncode == 0


def dismiss_local_network_prompt():
    # Только штатный отказ в запросе Python о локальной сети, не выдача прав.
    # Не трогаем TCC, настройки системы или другие запросы разрешений.
    script = '''
    tell application "System Events"
        set dismissed to 0
        repeat with processName in {"UserNotificationCenter", "NotificationCenter"}
            if exists process (contents of processName) then
                tell process (contents of processName)
                    repeat with dialog in windows
                        set dialogText to ""
                        repeat with element in entire contents of dialog
                            try
                                if role of element is "AXStaticText" then set dialogText to dialogText & " " & (value of element as text)
                            end try
                        end repeat
                        ignoring case
                            set matchesPrompt to (dialogText contains "Python") and ((dialogText contains "local network") or (dialogText contains "локальной сети") or (dialogText contains "локальную сеть"))
                        end ignoring
                        if matchesPrompt then
                            set denied to false
                            repeat with element in entire contents of dialog
                                try
                                    if role of element is "AXButton" then
                                        set label to name of element as text
                                        if label is in {"Don’t Allow", "Don't Allow", "Не разрешать"} then
                                            click element
                                            set denied to true
                                            set dismissed to dismissed + 1
                                            exit repeat
                                        end if
                                    end if
                                end try
                            end repeat
                            if not denied then error "LOCAL_NETWORK_DENY_UNAVAILABLE"
                        end if
                    end repeat
                end tell
            end if
        end repeat
        return dismissed
    end tell
    '''
    result = subprocess.run(['osascript', '-e', script], capture_output=True, timeout=15)
    assert result.returncode == 0, 'Не удалось штатно убрать запрос локальной сети'
    count = int(result.stdout.strip())
    if count:
        time.sleep(1)
        result = subprocess.run(['osascript', '-e', script], capture_output=True, timeout=15)
        assert result.returncode == 0 and int(result.stdout.strip()) == 0, 'Запрос разрешения остался перед снимком'
    return {'dismissed': count, 'permission_granted': False}


try:
    assert report['launch_path_symlink_count'] == 0, 'Путь тестовой app содержит symlink'
    report['launcher_executable'] = os.access(core, os.X_OK)
    signature = subprocess.run(['codesign', '--verify', '--deep', '--strict', str(app)], capture_output=True)
    report['isolated_signature_valid'] = signature.returncode == 0
    assert report['launcher_executable'] and report['isolated_signature_valid'], 'Некорректная тестовая копия'
    control_home = folder / 'launcher-control'
    control_home.mkdir()
    control = subprocess.run([str(core)], env=test_environment(control_home, 'early-exit'),
                             capture_output=True, timeout=15)
    report['launcher_control'] = dict(fixture_diagnostics(control_home), exit_code=control.returncode)
    assert control.returncode == 0 and report['launcher_control']['fixture_started'], 'Прямой запуск fixture не работает'
    for mode in ('late-ready', 'timeout', 'early-exit', 'missing-sidecar', 'wrong-version', 'foreign-port', 'close-starting'):
        with socket.socket() as sock:
            assert sock.connect_ex(('127.0.0.1', 8765)) != 0, 'Порт занят до изолированной проверки'
        case = {'case': mode, 'status': 'FAIL'}
        report['cases'].append(case)
        home = folder / mode
        home.mkdir()
        env = test_environment(home, mode)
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
                    # Наблюдаем весь 120-секундный предел приложения с запасом.
                    # Запас не меняет ниже критерий late-ready: elapsed < 120.
                    deadline = started + 150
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
                    case.update(fixture_diagnostics(home))
                    if mode == 'late-ready' and state == 'ready':
                        with urllib.request.urlopen('http://127.0.0.1:8765/', timeout=5) as response:
                            case['html_charset'] = response.headers.get_content_charset()
                            case['html_utf8_text_verified'] = 'Учебная проверка позднего запуска' in response.read().decode('utf-8')
                        assert case['html_charset'] == 'utf-8' and case['html_utf8_text_verified'], 'Неверная кодировка тестовой страницы'
                    case['prompt_before_state_screenshot'] = dismiss_local_network_prompt()
                    # Снимок сохраняется до assertion, в том числе при отказе.
                    image = output / (mode + '-state.png')
                    subprocess.run(['/usr/sbin/screencapture', '-x', str(image)], check=True, timeout=15)
                    case['state_screenshot'] = image.name
                    assert state == ('ready' if mode == 'late-ready' else 'failed')
                    if mode == 'late-ready':
                        assert 60 < elapsed < 120
                    if mode in {'timeout', 'wrong-version'}:
                        assert elapsed >= 120
                    time.sleep(2)  # Дать локальной странице прочитать состояние.
                    assert child.poll() is None, 'Окно не осталось живым'
                    image = output / (mode + '.png')
                    case['prompt_before_screenshot'] = dismiss_local_network_prompt()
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
            case.update(fixture_diagnostics(home))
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
