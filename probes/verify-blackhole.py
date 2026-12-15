"""Нативная CI-проба внешнего BlackHole: WAV → реальный route → frozen VAD/ASR.

Не устанавливает драйвер, не меняет TCC и не использует личный микрофон.
Запускается только явно в изолированном hosted runner после установки пакета.
"""
from pathlib import Path
import hashlib
import json
import os
import selectors
import struct
import subprocess
import sys
import tempfile
import time
import wave

app, fixture, output = (Path(value).resolve() for value in sys.argv[1:4])
helper = app / 'Contents/MacOS/_internal/macos/uchenik-mac-legacy'
core = app / 'Contents/MacOS/uchenik-core'
assert helper.is_file() and core.is_file()
assert fixture.name == 'ru-short.wav'
assert hashlib.sha256(fixture.read_bytes()).hexdigest() == 'f3ac4f6e5b818ec89bdd884f60637daa32ef0ed19a11981b7e02e3e7799dfd79'
output.mkdir(parents=True, exist_ok=True)
report = {'status': 'FAIL', 'backend': 'blackhole-output', 'capture_scope': 'computer_output',
          'driver_embedded': False, 'microphone_fallback': False, 'route_restored': False}
child = None
selector = selectors.DefaultSelector()


def status():
    return json.loads(subprocess.check_output([str(helper), 'status', '--route-details'], timeout=10))


before = status()
assert before['blackhole_installed'] is True
assert before.get('default_output_uid'), 'Нет исходного устройства вывода для проверки восстановления'
try:
    child = subprocess.Popen([str(helper), 'audio', '--consent-computer-output'],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    selector.register(child.stdout, selectors.EVENT_READ)
    buffer = bytearray()
    packets = []
    header = False
    player = None
    played_at = None
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        assert child.poll() is None, 'Захват BlackHole завершился преждевременно'
        for key, _ in selector.select(.1):
            data = os.read(key.fileobj.fileno(), 65536)
            assert data, 'EOF до окончания звуковой пробы'
            buffer.extend(data)
        if not header and len(buffer) >= 8:
            assert buffer[:8] == b'UCKPCM1\n'
            del buffer[:8]
            header = True
        while header and len(buffer) >= 12:
            size, pts = struct.unpack_from('<Id', buffer)
            assert 0 < size <= 256000 and size % 4 == 0
            if len(buffer) < 12 + size:
                break
            packets.append((pts, bytes(buffer[12:12 + size])))
            del buffer[:12 + size]
        # Первый PCM сам по себе ещё не доказывает, что смена output закончилась.
        if packets and player is None:
            current = status()
            if current['default_output_uid'].startswith('app.uchenik.output.'):
                assert current['default_output_uid'] != before['default_output_uid']
                player = subprocess.Popen(['/usr/bin/afplay', str(fixture)])
                played_at = time.monotonic()
        if player is not None and player.poll() is not None and time.monotonic() - played_at > 5:
            assert player.returncode == 0
            break
    else:
        raise AssertionError('Не завершён реальный вывод WAV через BlackHole')
    assert packets and header
    child.stdin.close()
    child.wait(timeout=10)
    assert child.returncode == 0, 'Аудиопомощник не завершился штатно'
    after = status()
    report['route_restored'] = after['default_output_uid'] == before['default_output_uid']
    assert report['route_restored'], 'Прежний выход не восстановлен'
    # Проверка непрерывности native PCM, без удаления тишины или вырезания речи.
    end = 0.0
    floats = []
    import array
    for pts, raw in packets:
        assert abs(pts - end) < .001, 'Разрыв в последовательности PCM'
        values = array.array('f')
        values.frombytes(raw)
        floats.extend(values)
        end = pts + len(values) / 16000
    assert any(abs(value) > .01 for value in floats), 'В BlackHole пришла только тишина'
    pcm = array.array('h', [max(-32768, min(32767, round(value * 32767))) for value in floats])
    recorded = output / 'blackhole-captured.wav'
    with wave.open(str(recorded), 'wb') as wav:
        wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000)
        wav.writeframes(pcm.tobytes())
    probe = output / 'blackhole-asr.json'
    env = {key: value for key, value in os.environ.items()
           if not (key.endswith('API_KEY') or key in {'GH_TOKEN', 'GITHUB_TOKEN', 'ANTHROPIC_AUTH_TOKEN'})}
    with tempfile.TemporaryDirectory(prefix='uchenik-blackhole-profile-') as home:
        env.update(UCHENIK_HOME=home, UCHENIK_VAULT='memory', OPENTELE_NO_FETCH='1')
        subprocess.run([str(core), '--mac-vad-probe', str(recorded), str(probe)],
                       env=env, check=True, timeout=180)
    heard = json.loads(probe.read_text(encoding='utf-8'))
    normalized = ' '.join(''.join(c if c.isalnum() else ' ' for c in heard['text'].lower()).split())
    assert heard['frozen'] and heard['production_factory'] == 'loopback._default_phrase_transcriber'
    assert normalized == 'я тебя люблю', 'Фраза не дошла через BlackHole целиком'
    # Неравенство SHA допустимо: VAD режет PCM с тишиной. Сама production-проба
    # проверяет побайтово каждый целый chunk, переданный в ASR.
    report.update(status='PASS', text=heard['text'], captured_samples=len(floats),
                  fixture_sha256=hashlib.sha256(fixture.read_bytes()).hexdigest(),
                  captured_sha256=hashlib.sha256(recorded.read_bytes()).hexdigest(),
                  whole_chunk_gate_verified=heard['ok'], asr_calls=heard['asr_calls'])
finally:
    selector.close()
    if child is not None and child.poll() is None:
        if not child.stdin.closed:
            child.stdin.close()
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill(); child.wait(timeout=10)
    restored = status()
    report['route_restored'] = restored.get('default_output_uid') == before['default_output_uid']
    (output / 'blackhole-route.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
