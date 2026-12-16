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


def scan_permission_prompts(allow_microphone=False):
    # Все процессы, а не предположение о владельце системного окна.
    # В stdout только тип известного запроса/кнопки, без текста чужих окон.
    script = r'''
    tell application "System Events"
        set rows to ""
        set completeScan to true
        set processesScanned to 0
        set windowsScanned to 0
        repeat with proc in every application process
            try
                set processName to name of proc as text
                set processPID to unix id of proc as text
                set processWindows to windows of proc
                set processesScanned to processesScanned + 1
                repeat with dialog in processWindows
                    set windowsScanned to windowsScanned + 1
                    set dialogText to ""
                    set buttonsFound to {}
                    set denyButton to missing value
                    set allowButton to missing value
                    set elementsFound to entire contents of dialog
                    repeat with element in elementsFound
                        set elementRole to role of element as text
                        if elementRole is "AXStaticText" then
                            try
                                set dialogText to dialogText & " " & (value of element as text)
                            on error number errorCode
                                set completeScan to false
                                set rows to rows & "error" & tab & (errorCode as text) & linefeed
                            end try
                        else if elementRole is "AXButton" then
                            set buttonName to ""
                            try
                                set buttonName to name of element as text
                            on error number errorCode
                                set completeScan to false
                                set rows to rows & "error" & tab & (errorCode as text) & linefeed
                            end try
                            if buttonName is in {"Don’t Allow", "Don't Allow", "Не разрешать"} then set denyButton to element
                            if buttonName is in {"Allow", "Разрешить", "OK", "ОК"} then set allowButton to element
                        end if
                    end repeat
                    set promptKind to "none"
                    ignoring case
                        set localNetwork to ((dialogText contains "local network") or (dialogText contains "локальной сети") or (dialogText contains "локальную сеть"))
                        set microphonePrompt to ((dialogText contains "microphone") or (dialogText contains "микрофон"))
                        set pythonClient to dialogText contains "Python"
                        set audioTestClient to ((dialogText contains "ffmpeg") or (dialogText contains "uchenik-mac-legacy") or (dialogText contains "Ученик"))
                    end ignoring
                    if denyButton is not missing value then set promptKind to "unknown_permission"
                    if localNetwork then set promptKind to "local_network"
                    if microphonePrompt then set promptKind to "microphone"
                    if promptKind is not "none" then
                        set actionTaken to "none"
                        if localNetwork and pythonClient and denyButton is not missing value then
                            click denyButton
                            set actionTaken to "denied"
                        else if microphonePrompt and audioTestClient and allowButton is not missing value and ALLOW_MICROPHONE then
                            click allowButton
                            set actionTaken to "granted"
                        end if
                        set rows to rows & "prompt" & tab & processName & tab & processPID & tab & promptKind & tab & actionTaken & linefeed
                    end if
                end repeat
            on error number errorCode
                set completeScan to false
                set rows to rows & "error" & tab & (errorCode as text) & linefeed
            end try
        end repeat
        return "scan" & tab & (completeScan as text) & tab & processesScanned & tab & windowsScanned & linefeed & rows
    end tell
    '''.replace('ALLOW_MICROPHONE', 'true' if allow_microphone else 'false')
    done = subprocess.run(['osascript', '-e', script], capture_output=True, timeout=20)
    result = {'scan_complete': False, 'found': 0, 'dismissed': 0, 'remaining': [],
              'permission_granted': False, 'processes_scanned': 0, 'windows_scanned': 0,
              'returncode': done.returncode, 'prompts': [], 'errors': []}
    if done.returncode:
        result['errors'].append('OSASCRIPT_FAILED')
        return result
    for line in done.stdout.decode('utf-8').strip().splitlines():
        fields = line.split('\t')
        if fields[0] == 'scan' and len(fields) == 4:
            result.update(scan_complete=fields[1] == 'true', processes_scanned=int(fields[2]), windows_scanned=int(fields[3]))
        elif fields[0] == 'error':
            result['errors'].append({'ax_error': fields[1]})
        elif fields[0] == 'prompt' and len(fields) == 5:
            prompt = dict(zip(('owner', 'pid', 'kind', 'action'), fields[1:]))
            result['prompts'].append(prompt)
            result['found'] += 1
            result['dismissed'] += int(prompt['action'] == 'denied')
            result['permission_granted'] |= prompt['action'] == 'granted'
            result['remaining'].append(prompt)
        else:
            result['errors'].append('INVALID_SCAN_OUTPUT')
    result['scan_complete'] &= not result['errors'] and result['processes_scanned'] > 0
    return result


def dismiss_local_network_prompt(allow_microphone=False):
    observations = []
    clean = 0
    for attempt in range(5):
        observed = scan_permission_prompts(allow_microphone)
        observations.append(observed)
        if not observed['scan_complete']:
            break
        clean = clean + 1 if not observed['found'] else 0
        if clean >= 2:
            break
        time.sleep(.5)
    last = observations[-1]
    return {'scan_complete': last['scan_complete'], 'remaining': last['remaining'],
            'found': sum(s['found'] for s in observations),
            'dismissed': sum(s['dismissed'] for s in observations),
            'permission_granted': any(s['permission_granted'] for s in observations),
            'clean_observations': clean, 'observations': observations,
            'verified_absent': clean >= 2 and last['scan_complete']}


def checked_screenshot(image, case, key):
    check = dismiss_local_network_prompt()
    case[key] = check
    # И при отказе сохраняем кадр, но он не становится чистым приёмочным снимком.
    subprocess.run(['/usr/sbin/screencapture', '-x', str(image)], check=True, timeout=15)
    after = scan_permission_prompts()
    check['after_screenshot'] = after
    check['screenshot_clean'] = check['verified_absent'] and after['scan_complete'] and not after['found']
    assert check['screenshot_clean'], 'Системный запрос остался или его отсутствие не доказано'


if len(sys.argv) >= 2 and sys.argv[1] == '--prompt-check':
    try:
        checked = dismiss_local_network_prompt('--microphone' in sys.argv[2:])
    except Exception as error:
        checked = {'scan_complete': False, 'remaining': ['UNVERIFIED'], 'verified_absent': False,
                   'error': type(error).__name__}
    print(json.dumps(checked, ensure_ascii=False))
    raise SystemExit(0 if checked['verified_absent'] else 1)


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
        case['prompt_before_launch'] = dismiss_local_network_prompt()
        if not case['prompt_before_launch']['verified_absent']:
            subprocess.run(['/usr/sbin/screencapture', '-x', str(output / (mode + '-prelaunch-blocked.png'))], timeout=15)
            raise AssertionError('Не проверены системные окна перед запуском')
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
                    # Снимок сохраняется до assertion, в том числе при отказе.
                    image = output / (mode + '-state.png')
                    checked_screenshot(image, case, 'prompt_before_state_screenshot')
                    case['state_screenshot'] = image.name
                    assert state == ('ready' if mode == 'late-ready' else 'failed')
                    if mode == 'late-ready':
                        assert 60 < elapsed < 120
                    if mode in {'timeout', 'wrong-version'}:
                        assert elapsed >= 120
                    time.sleep(2)  # Дать локальной странице прочитать состояние.
                    assert child.poll() is None, 'Окно не осталось живым'
                    image = output / (mode + '.png')
                    checked_screenshot(image, case, 'prompt_before_screenshot')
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
