"""WAV → внешний BlackHole → неизменённый frozen production VAD/ASR.

Только изолированный hosted runner. Не меняет приложение, default input или TCC.
"""
from pathlib import Path
import array
import hashlib
import json
import math
import os
import platform
import selectors
import signal
import struct
import subprocess
import sys
import tempfile
import time
import wave


FIXTURE_SHA = 'f3ac4f6e5b818ec89bdd884f60637daa32ef0ed19a11981b7e02e3e7799dfd79'
BLACKHOLE_UID = 'BlackHole2ch_UID'


def padded_fixture(source, destination):
    assert hashlib.sha256(source.read_bytes()).hexdigest() == FIXTURE_SHA
    with wave.open(str(source), 'rb') as wav:
        params = wav.getparams()
        raw = wav.readframes(wav.getnframes())
    assert params.comptype == 'NONE' and params.sampwidth in (2, 3, 4)
    silence = bytes(3 * params.framerate * params.nchannels * params.sampwidth)
    with wave.open(str(destination), 'wb') as wav:
        wav.setparams(params)
        wav.writeframes(raw + silence)
    with wave.open(str(destination), 'rb') as wav:
        assert wav.readframes(params.nframes) == raw
        assert wav.readframes(3 * params.framerate) == silence
    return (params.nframes / params.framerate + 3,
            {'source_sha256': FIXTURE_SHA, 'padded_sha256': hashlib.sha256(destination.read_bytes()).hexdigest(),
             'tail_silence_seconds': 3, 'original_samples_unchanged': True})


def levels(channels):
    result = []
    for values in channels:
        assert values and all(math.isfinite(v) for v in values), 'Пустой или некорректный PCM'
        result.append({'samples': len(values), 'peak': max(map(abs, values)),
                       'rms': math.sqrt(sum(v * v for v in values) / len(values)),
                       'nonzero_samples': sum(v != 0 for v in values)})
    return result


def read_wave_levels(path):
    with wave.open(str(path), 'rb') as wav:
        assert wav.getsampwidth() == 2 and wav.getnchannels() == 2
        frames, rate = wav.getnframes(), wav.getframerate()
        values = array.array('h', wav.readframes(frames))
    return {'seconds': frames / rate, 'channels': levels([[v / 32768 for v in values[c::2]] for c in range(2)])}


class Packets:
    def __init__(self):
        self.buffer = bytearray()
        self.header = False
        self.samples = array.array('f')
        self.end = 0.0
        self.count = 0

    def feed(self, raw):
        self.buffer.extend(raw)
        if not self.header and len(self.buffer) >= 8:
            assert self.buffer[:8] == b'UCKPCM1\n', 'Неверный заголовок PCM'
            del self.buffer[:8]
            self.header = True
        while self.header and len(self.buffer) >= 12:
            size, pts = struct.unpack_from('<Id', self.buffer)
            assert 0 < size <= 256000 and size % 4 == 0 and math.isfinite(pts), 'Неверный пакет PCM'
            if len(self.buffer) < 12 + size:
                break
            assert abs(pts - self.end) < .001, 'Разрыв последовательности PCM'
            values = array.array('f', self.buffer[12:12 + size])
            assert all(math.isfinite(v) for v in values), 'Некорректные samples'
            self.samples.extend(values)
            self.end = pts + len(values) / 16000
            self.count += 1
            del self.buffer[:12 + size]

    def save(self, path):
        pcm = array.array('h', [max(-32768, min(32767, round(v * 32767))) for v in self.samples])
        with wave.open(str(path), 'wb') as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000)
            wav.writeframes(pcm.tobytes())


class HelperJournal:
    """Наблюдаемые факты; неизвестную внутреннюю причину не угадывает."""

    def __init__(self, output, args):
        self.output = output
        self.errors = []
        # Только фиксированная команда helper, без окружения и секретов.
        self.data = {'argv': list(map(str, args)), 'state': 'NOT_STARTED',
                     'pid': None, 'returncode': None, 'parent_actions': [],
                     'stderr_file': 'helper.stderr', 'internal_reason': 'NOT_OBSERVED'}

    def record(self, **values):
        self.data.update(values)
        try:
            (self.output / 'helper-lifecycle.json').write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2), encoding='utf-8')
        except OSError as exc:
            self.errors.append({'type': type(exc).__name__, 'errno': exc.errno})

    def parent_action(self, action, process):
        self.data['parent_actions'].append({'action': action,
                                            'returncode_before_action': process.poll()})
        self.record()

    def exit_origin(self, code):
        actions = self.data['parent_actions']
        if any(a['returncode_before_action'] is None for a in actions):
            return 'NORMAL_STOP_REQUESTED' if actions[0]['action'] == 'normal-stop-stdin' else 'CLEANUP_STOP_REQUESTED'
        return 'SELF_EXIT' if code is not None else 'NOT_OBSERVED'

    def finish(self, process, packets, failure, stage):
        code = None
        if process is not None:
            try:
                code = process.poll()
            except OSError as exc:
                self.errors.append({'type': type(exc).__name__, 'errno': exc.errno})
        path = self.output / 'helper.stderr'
        try:
            raw = path.read_bytes() if path.exists() else b''
        except OSError as exc:
            raw = b''
            self.errors.append({'type': type(exc).__name__, 'errno': exc.errno})
        reason = ('UNKNOWN_SILENT_EXIT' if code not in (None, 0) and not raw else
                  'STDERR_AVAILABLE' if raw else 'NO_INTERNAL_ERROR_REPORTED')
        if self.data['state'] == 'SPAWN_FAILED':
            reason = 'SPAWN_FAILED'
        self.record(state='FINISHED' if code is not None else self.data['state'],
                    exit_origin=self.exit_origin(code),
                    returncode=code, signal=-code if code is not None and code < 0 else None,
                    stdin_closed=bool(process and process.stdin and process.stdin.closed),
                    pcm_header=packets.header, captured_packets=packets.count,
                    captured_samples=len(packets.samples), pending_protocol_bytes=len(packets.buffer),
                    primary_failure=failure, final_stage=stage, internal_reason=reason,
                    stderr_bytes=len(raw), stderr_text=raw[:16384].decode('utf-8', errors='replace'),
                    stderr_truncated=len(raw) > 16384)


# Наблюдатель компилируется отдельно от app и только читает системные CoreAudio API.
OBSERVER = r'''
#import <Foundation/Foundation.h>
#import <CoreAudio/CoreAudio.h>
#include <vector>
static AudioObjectPropertyAddress addr(AudioObjectPropertySelector s) {
    return {s, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain};
}
template<class T> static bool get(AudioObjectID o, AudioObjectPropertySelector s, T &v) {
    auto a=addr(s); UInt32 n=sizeof(v);
    return AudioObjectGetPropertyData(o,&a,0,nullptr,&n,&v)==noErr;
}
static std::vector<AudioObjectID> list(AudioObjectID o, AudioObjectPropertySelector s, bool &ok) {
    auto a=addr(s); UInt32 n=0;
    if (AudioObjectGetPropertyDataSize(o,&a,0,nullptr,&n)!=noErr) {ok=false; return {};}
    std::vector<AudioObjectID> v(n/sizeof(AudioObjectID));
    if(n && AudioObjectGetPropertyData(o,&a,0,nullptr,&n,v.data())!=noErr) {ok=false;return {};}
    return v;
}
static NSString *text(AudioObjectID d, AudioObjectPropertySelector s) {
    CFStringRef v=nullptr; if(!get(d,s,v)||!v) return @"";
    return CFBridgingRelease(v);
}
static NSDictionary *device(AudioObjectID d) {
    return @{@"id":@(d),@"name":text(d,kAudioObjectPropertyName),@"uid":text(d,kAudioDevicePropertyDeviceUID)};
}
int main(int argc,char **argv) { @autoreleasepool {
    bool ok=true; AudioObjectID out=0;
    ok=get(kAudioObjectSystemObject,kAudioHardwarePropertyDefaultOutputDevice,out);
    NSMutableDictionary *r=[@{@"default_output":device(out)} mutableCopy];
    CFArrayRef sub=nullptr;
    if(get(out,kAudioAggregateDevicePropertyFullSubDeviceList,sub)&&sub)
        r[@"output_subdevice_uids"]=CFBridgingRelease(sub);
    if(argc==2) {
        pid_t target=atoi(argv[1]); NSMutableArray *found=[NSMutableArray new];
        for(auto p:list(kAudioObjectSystemObject,kAudioHardwarePropertyProcessObjectList,ok)) {
            pid_t pid=0; if(!get(p,kAudioProcessPropertyPID,pid)) {ok=false;continue;}
            if(pid!=target) continue;
            UInt32 running=0; if(!get(p,kAudioProcessPropertyIsRunningInput,running)) ok=false;
            NSMutableArray *devs=[NSMutableArray new];
            for(auto d:list(p,kAudioProcessPropertyDevices,ok)) [devs addObject:device(d)];
            [found addObject:@{@"pid":@(pid),@"running_input":@(running!=0),@"devices":devs}];
        }
        r[@"processes"]=found;
    }
    r[@"scan_complete"]=@(ok);
    NSData *data=[NSJSONSerialization dataWithJSONObject:r options:0 error:nil];
    fwrite(data.bytes,1,data.length,stdout); return ok?0:2;
}}
'''


def verify_runtime_input(runtime, pid, machine, stderr_path):
    """Резерв для пустого списка устройств на ARM и Intel, не для неверного входа."""
    result = {'status': 'UNVERIFIED', 'source': 'external-coreaudio', 'helper_devices': []}
    actual = [p for p in runtime.get('processes', []) if p.get('pid') == pid and p.get('running_input') is True]
    if runtime.get('scan_complete') is not True:
        return result
    if any(d.get('uid') == BLACKHOLE_UID for p in actual for d in p.get('devices', [])):
        result['status'] = 'PASS'
        return result
    matches = [p for p in runtime.get('processes', []) if p.get('pid') == pid]
    if len(matches) != 1 or matches[0].get('devices') != []:
        return result
    result['source'] = 'helper-audiounit-readback'
    try:
        lines = stderr_path.read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeError):
        return result
    observations = []
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, TypeError):
            # Незавершённая строка stderr не подтверждает выбранное устройство.
            return result
        if not isinstance(row, dict):
            return result
        if row.get('role') != 'audio' or row.get('pid') != pid:
            continue
        if row.get('code') != 0:
            return result
        if row.get('reason') == 'INPUT_DEVICE_OBSERVATION: фактическое устройство AudioUnit':
            details = row.get('details')
            if not isinstance(details, dict):
                return result
            device_id = details.get('actual_id')
            if (type(device_id) is not int or device_id <= 0
                    or details.get('expected_id') != device_id
                    or details.get('readback_osstatus') != 0
                    or details.get('actual_uid') != BLACKHOLE_UID
                    or details.get('expected_uid') != BLACKHOLE_UID):
                return result
            observations.append(row)
    started = [row for row in observations if row.get('stage') == 'after-engine-start']
    if not started:
        return result
    row = started[-1]
    result.update(status='PASS', helper_pid=pid, helper_stage=row['stage'],
                  helper_devices=[{'id': row['details']['actual_id'], 'uid': row['details']['actual_uid']}])
    return result



def live_routing_rows(path, pid):
    rows = []
    for line in path.read_text(encoding='utf-8').splitlines():
        row = json.loads(line)
        if row.get('role') == 'audio' and row.get('pid') == pid and row.get('stage') == 'live-routing':
            assert row.get('code') == 0 and isinstance(row.get('details'), dict)
            rows.append(row['details'])
    return rows


def verify_live_routing(rows, expected_route):
    wav = [r for r in rows if r.get('trigger') == 'wav-checkpoint']
    assert wav, 'Нет живого замера устройств во время WAV'
    for r in wav:
        assert r.get('engine_running') is True, 'Аудиодвижок остановлен во время WAV'
        units = ['input_unit'] if r.get('capture_topology') == 'input-only-auhal' else ['input_unit', 'output_unit']
        if r.get('capture_topology') == 'input-only-auhal':
            output = r.get('output_unit', {})
            assert output.get('readback_osstatus') == 0 and output.get('enabled') == 0, 'Выходной writer BlackHole не отключён'
            assert r.get('tap_callbacks', 0) > 0 and 0 <= r.get('last_callback_age_seconds', 99) < 2, 'Входной AUHAL перестал выдавать PCM'
        for unit in units:
            actual = r.get(unit, {})
            assert actual.get('readback_osstatus') == 0 and actual.get('device', {}).get('uid') == BLACKHOLE_UID, 'Узел движка ушёл с BlackHole во время WAV'
        assert r.get('system_output', {}).get('uid') == expected_route, 'WAV проигрывается не в штатный маршрут'
        assert BLACKHOLE_UID in r.get('system_output', {}).get('subdevice_uids', []), 'В маршруте WAV отсутствует BlackHole'
    return {'status': 'PASS', 'wav_checkpoints': len(wav), 'expected_output_uid': expected_route}

def main(app, fixture, output, routing_mode=None):
    output.mkdir(parents=True, exist_ok=True)
    helper = app / 'Contents/MacOS/_internal/macos/uchenik-mac-legacy'
    core = app / 'Contents/MacOS/uchenik-core'
    report = {'status': 'FAIL', 'stage': 'prepare', 'route_restored': False,
              'backend': 'blackhole-output', 'microphone_fallback': False, 'driver_embedded': False,
              'capture_scope': 'computer_output', 'attribution': 'UNRESOLVED', 'timeline': [],
              'production_vad_asr': 'NOT_RUN', 'input_runtime_verification': 'UNVERIFIED'}
    start = time.monotonic()
    child = player = recorder = None
    log_handles = []
    packets = Packets()
    before = None
    original_uid = None
    selector = selectors.DefaultSelector()
    restore_checks = []
    failure = None
    stop_sent = False
    command_index = 0
    helper_args = [helper, 'audio', '--consent-computer-output']
    if routing_mode == 'observe': helper_args.append('--observe-routing')
    report['routing_mode'] = routing_mode or 'default'
    journal = HelperJournal(output, helper_args)

    def event(name, **data):
        report['timeline'].append({'seconds': round(time.monotonic() - start, 3), 'event': name, **data})
        try:
            (output / 'blackhole-route.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        except OSError as exc:
            report.setdefault('evidence_errors', []).append({'type': type(exc).__name__, 'errno': exc.errno})

    def cleanup_error(label, exc):
        report.setdefault('cleanup_errors', []).append({'process': label, 'error': type(exc).__name__})

    def run(args, label, check=True, timeout=20):
        nonlocal command_index
        command_index += 1
        tag = f'{command_index:03d}-{label}'
        done = subprocess.run(list(map(str, args)), capture_output=True, timeout=timeout)
        (output / (tag + '.stdout')).write_bytes(done.stdout)
        (output / (tag + '.stderr')).write_bytes(done.stderr)
        event('command', label=tag, returncode=done.returncode)
        if check:
            assert done.returncode == 0, f'Команда {tag} завершилась с {done.returncode}'
        return done

    def status():
        return json.loads(run([helper, 'status', '--route-details'], 'status').stdout)

    def observe(pid=None):
        args = [output / 'audio-observer'] + ([str(pid)] if pid else [])
        return json.loads(run(args, 'coreaudio-observe').stdout)

    def prompt_check():
        result = run([sys.executable, '-I', Path(__file__).with_name('verify-mac-startup.py'),
                      '--prompt-check', '--microphone'], 'prompt-check', check=False, timeout=50)
        parsed = json.loads(result.stdout)
        event('prompt', result=parsed)
        reason = [e for observation in parsed.get('observations', []) for e in observation.get('errors', [])]
        available = parsed['verified_absent'] or parsed.get('observer_status') in {'UNAVAILABLE', 'WARN'}
        report['permission_observer_status'] = parsed.get('observer_status', 'VERIFIED' if parsed['verified_absent'] else 'FAILED')
        assert result.returncode == 0 and available, f'Проверка системных окон не завершена: {reason or parsed.get("remaining", [])}'

    def launch(args, tag, pipe=False):
        if tag == 'helper':
            journal.record(state='STARTING', launch_stage=report['stage'])
        try:
            stderr = (output / (tag + '.stderr')).open('wb'); log_handles.append(stderr)
            stdout = subprocess.PIPE if pipe else (output / (tag + '.stdout')).open('wb')
            if not pipe: log_handles.append(stdout)
            p = subprocess.Popen(list(map(str, args)), stdin=subprocess.PIPE, stdout=stdout, stderr=stderr)
        except OSError as exc:
            if tag == 'helper':
                journal.record(state='SPAWN_FAILED', spawn_error={'type': type(exc).__name__, 'errno': exc.errno})
            raise
        if tag == 'helper':
            journal.record(state='RUNNING', pid=p.pid)
        event('spawn', label=tag, pid=p.pid)
        return p

    def record(tag):
        # Сначала перечисление подтвердило точное имя входа, не default microphone.
        return launch(['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'info',
                       '-f', 'avfoundation', '-i', ':BlackHole 2ch', '-t', '3',
                       '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', '-y', output / (tag + '.wav')], tag)

    def recorder_ready(p, tag, pump=None):
        limit = time.monotonic() + 20
        checked = 0.0
        while time.monotonic() < limit:
            if pump: pump(.05)
            assert p.poll() is None, f'ffmpeg {tag} завершился до проигрывания'
            if time.monotonic() - checked > 2:
                prompt_check(); checked = time.monotonic()
            text = (output / (tag + '.stderr')).read_text(encoding='utf-8', errors='replace')
            # Этот заголовок появляется после открытия AVFoundation audio input.
            if 'Input #0, avfoundation' in text:
                return
            time.sleep(.05)
        raise AssertionError('Не получена готовность независимого захвата BlackHole')

    def finish_recorder(p, tag):
        assert p.wait(timeout=12) == 0, f'ffmpeg {tag} завершился с ошибкой'
        measured = read_wave_levels(output / (tag + '.wav'))
        report[tag] = measured
        event('independent_levels', label=tag, **measured)
        assert measured['seconds'] >= 2.9 and any(c['peak'] > .01 for c in measured['channels']), 'Независимый захват BlackHole: нет сигнала'

    def pump(timeout):
        for key, _ in selector.select(timeout):
            data = os.read(key.fileobj.fileno(), 65536)
            if not data:
                selector.unregister(key.fileobj)
                code = child.poll()
                journal.record(eof={'packets': packets.count, 'stop_sent': stop_sent, 'returncode': code})
                event('helper_eof', packets=packets.count, stop_sent=stop_sent, returncode=code)
                if not stop_sent:
                    raise AssertionError('EOF до окончания звуковой пробы')
            else:
                packets.feed(data)

    def restore(label):
        if original_uid is None: return
        run(['SwitchAudioSource', '-u', original_uid, '-t', 'output'], 'restore-' + label)
        actual = status()['default_output_uid']
        restore_checks.append({'phase': label, 'uid_matches': actual == original_uid})
        assert actual == original_uid, 'Не восстановлен исходный выход'

    try:
        assert helper.is_file() and core.is_file() and fixture.name == 'ru-short.wav'
        before = status()
        assert before['blackhole_installed'] is True
        original_uid = before['default_output_uid']
        assert original_uid and original_uid != BLACKHOLE_UID and not original_uid.startswith('app.uchenik.output.')
        report['before'] = before
        run(['SwitchAudioSource', '-a', '-f', 'json'], 'devices')
        run(['SwitchAudioSource', '-c', '-t', 'input', '-f', 'json'], 'system-default-input-observation')
        run(['ffmpeg', '-hide_banner', '-f', 'avfoundation', '-list_devices', 'true', '-i', ''], 'avfoundation-devices', check=False)
        source = output / 'audio-observer.mm'; source.write_text(OBSERVER, encoding='utf-8')
        run(['xcrun', 'clang++', '-std=c++17', '-fobjc-arc', '-framework', 'Foundation', '-framework', 'CoreAudio',
             source, '-o', output / 'audio-observer'], 'compile-readonly-observer', timeout=45)
        duration, report['fixture'] = padded_fixture(fixture, output / 'padded-fixture.wav')
        report['padded_duration_seconds'] = duration
        report['stage'] = 'direct-blackhole-control'
        run(['SwitchAudioSource', '-s', 'BlackHole 2ch', '-t', 'output'], 'select-blackhole')
        direct = status(); report['direct_route'] = observe()
        assert direct['default_output_uid'] == BLACKHOLE_UID
        recorder = record('direct-control')
        recorder_ready(recorder, 'direct-control')
        player = launch(['/usr/bin/afplay', output / 'padded-fixture.wav'], 'direct-player')
        finish_recorder(recorder, 'direct-control')
        assert player.wait(timeout=duration + 10) == 0
        restore('after-direct-control')
        report['stage'] = 'helper-ready'
        child = launch(helper_args, 'helper', pipe=True)
        selector.register(child.stdout, selectors.EVENT_READ)
        prompt_check()
        limit = time.monotonic() + 25
        stable_uid = None
        stable_count = 0
        while time.monotonic() < limit:
            pump(.1)
            prompt_check()
            assert child.poll() is None, 'Аудиопомощник завершился до готовности'
            current = status()
            uid = current['default_output_uid']
            if packets.count and uid.startswith('app.uchenik.output.'):
                stable_count = stable_count + 1 if stable_uid == uid else 1
                stable_uid = uid
                if stable_count >= 2: break
            time.sleep(.2)
        else:
            raise AssertionError('Не получена готовность PCM и штатного маршрута')
        runtime = observe(child.pid); report['before_playback'] = runtime
        assert child.poll() is None, 'Аудиопомощник завершился перед проверкой входа'
        verification = verify_runtime_input(runtime, child.pid, platform.machine(), output / 'helper.stderr')
        report['input_runtime_evidence'] = verification
        report['input_runtime_verification'] = verification['status']
        report['expected_input_uid'] = BLACKHOLE_UID
        assert child.poll() is None and verification['status'] == 'PASS', 'Не подтверждён вход BlackHole у PID помощника'
        assert runtime['default_output']['uid'] == stable_uid
        assert BLACKHOLE_UID in runtime.get('output_subdevice_uids', []), 'BlackHole отсутствует в штатном маршруте'
        recorder = record('application-route')
        recorder_ready(recorder, 'application-route', pump)
        report['stage'] = 'playback-with-tail'
        samples_at_play = len(packets.samples)
        played_at = time.monotonic()
        player = launch(['/usr/bin/afplay', output / 'padded-fixture.wav'], 'application-player')
        event('playback_start', packets=packets.count, samples=samples_at_play, output_uid=stable_uid)
        if routing_mode:
            child.send_signal(signal.SIGUSR1)
            event('wav-routing-checkpoint', helper_pid=child.pid)
        limit = played_at + duration + 15
        last_route_check = played_at
        while time.monotonic() < limit:
            pump(.05)
            assert child.poll() is None, 'Аудиопомощник завершился во время пробы'
            if time.monotonic() - last_route_check > 1:
                if routing_mode and player.poll() is None:
                    child.send_signal(signal.SIGUSR1)
                    event('wav-routing-checkpoint', helper_pid=child.pid)
                observed = status()
                event('route-during-playback', uid=observed['default_output_uid'])
                assert observed['default_output_uid'] == stable_uid, 'Системный выход изменился во время пробы'
                last_route_check = time.monotonic()
            # Ожидаем WAV целиком, хвост тишины и ограниченный drain по PCM.
            if player.poll() is not None and time.monotonic() - played_at >= duration + .5:
                assert player.returncode == 0
                assert (len(packets.samples) - samples_at_play) / 16000 >= duration, 'PCM короче проигранного WAV'
                break
        else:
            raise AssertionError('Не завершены WAV и хвостовая тишина')
        finish_recorder(recorder, 'application-route')
        report['after_playback'] = observe(child.pid)
        if routing_mode == 'pinned':
            report['live_routing_verification'] = verify_live_routing(
                live_routing_rows(output / 'helper.stderr', child.pid), stable_uid)
        report['stage'] = 'stop-and-drain'
        stop_sent = True
        journal.parent_action('normal-stop-stdin', child)
        child.stdin.close()
        limit = time.monotonic() + 10
        while time.monotonic() < limit and selector.get_map():
            pump(.05)
        assert not selector.get_map(), 'Нет EOF после штатной остановки'
        assert child.wait(timeout=2) == 0, 'Аудиопомощник завершился с ошибкой'
        assert not packets.buffer, 'Неполный последний пакет PCM'
        assert status()['default_output_uid'] == original_uid, 'Помощник не восстановил исходный выход'
        packets.save(output / 'blackhole-captured.wav')
        report['native_levels'] = levels([packets.samples])
        assert report['native_levels'][0]['peak'] > .01, 'В BlackHole пришла только тишина'
        report['playback_native_levels'] = levels([packets.samples[samples_at_play:]])
        assert report['playback_native_levels'][0]['peak'] > .01, 'После начала WAV помощник записал только тишину'
        report['stage'] = 'production-vad-asr'
        env = {k: v for k, v in os.environ.items() if not (k.endswith('API_KEY') or k in {'GH_TOKEN', 'GITHUB_TOKEN', 'ANTHROPIC_AUTH_TOKEN'})}
        with tempfile.TemporaryDirectory(prefix='uchenik-blackhole-profile-') as home:
            env.update(UCHENIK_HOME=home, UCHENIK_VAULT='memory', OPENTELE_NO_FETCH='1')
            with (output / 'production.stdout').open('wb') as out, (output / 'production.stderr').open('wb') as err:
                done = subprocess.run([str(core), '--mac-vad-probe', str(output / 'blackhole-captured.wav'), str(output / 'blackhole-asr.json')],
                                      env=env, stdout=out, stderr=err, timeout=180)
        report['production_returncode'] = done.returncode
        assert done.returncode == 0, 'Frozen VAD-ASR завершился с ошибкой'
        heard = json.loads((output / 'blackhole-asr.json').read_text(encoding='utf-8'))
        normalized = ' '.join(''.join(c if c.isalnum() else ' ' for c in heard['text'].lower()).split())
        assert heard['frozen'] and heard['production_factory'] == 'loopback._default_phrase_transcriber'
        assert normalized == 'я тебя люблю' and heard['ok'] and heard['asr_calls'] > 0, 'Фраза не дошла через BlackHole целиком'
        report.update(status='PASS', production_vad_asr='PASS', attribution='NO_FAILURE', text=heard['text'],
                      whole_chunk_gate_verified=heard['ok'], asr_calls=heard['asr_calls'])
    except BaseException as exc:
        failure = exc
        report['failure'] = {'type': type(exc).__name__, 'message': str(exc), 'stage': report['stage']}
        if report['stage'] == 'production-vad-asr': report['production_vad_asr'] = 'FAIL'
        event('failure', **report['failure'])
    finally:
        if child is not None and child.stdin and not child.stdin.closed:
            try:
                journal.parent_action('cleanup-close-stdin', child)
                child.stdin.close()
            except Exception as exc:
                cleanup_error('helper-stdin', exc)
        stop_sent = True
        drain_until = time.monotonic() + 5
        try:
            while selector.get_map() and time.monotonic() < drain_until:
                pump(.05)
        except BaseException as exc:
            report['drain_error'] = type(exc).__name__
        report['captured_packets'] = packets.count
        report['captured_samples'] = len(packets.samples)
        report['pending_protocol_bytes'] = len(packets.buffer)
        try:
            packets.save(output / 'blackhole-captured.wav')
            if packets.samples: report['native_levels'] = levels([packets.samples])
        except Exception as exc:
            cleanup_error('pcm-save', exc)
        report['processes'] = {}
        # Отдельно прибираем только собственные процессы, не скрывая первоначальный отказ.
        for label, proc in [('player', player), ('recorder', recorder), ('helper', child)]:
            if proc is None: continue
            try:
                if proc.poll() is None:
                    if proc.stdin and not proc.stdin.closed: proc.stdin.close()
                    if label != 'helper': proc.terminate()
                    try: proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        if label == 'helper': journal.parent_action('cleanup-kill', proc)
                        proc.kill(); proc.wait(timeout=5)
                report['processes'][label] = {'pid': proc.pid, 'returncode': proc.returncode}
            except Exception as exc:
                cleanup_error(label, exc)
        try:
            selector.close()
        except Exception as exc:
            cleanup_error('selector', exc)
        try:
            restore('final')
            report['route_restored'] = original_uid is not None and all(c['uid_matches'] for c in restore_checks)
        except Exception as exc:
            report['restore_error'] = type(exc).__name__ + ': ' + str(exc)
        report['restore_checks'] = restore_checks
        for handle in log_handles:
            try: handle.close()
            except Exception as exc: cleanup_error('log-close', exc)
        journal.finish(child, packets, report.get('failure'), report['stage'])
        report['helper_diagnostics'] = journal.data
        if routing_mode and child is not None:
            try: report['live_routing'] = live_routing_rows(output / 'helper.stderr', child.pid)
            except Exception as exc: cleanup_error('live-routing-read', exc)
        if journal.errors: report['journal_errors'] = journal.errors
        if (not report['route_restored'] or report.get('cleanup_errors') or report.get('evidence_errors')
                or journal.errors): report['status'] = 'FAIL'
        event('finished', status=report['status'])
    if failure: raise failure
    assert report['status'] == 'PASS', 'Не завершено восстановление стенда'


if __name__ == '__main__':
    assert len(sys.argv) in (4, 5)
    option = sys.argv[4] if len(sys.argv) == 5 else None
    assert option in (None, '--observe-routing', '--live-routing')
    main(*(Path(v).resolve() for v in sys.argv[1:4]),
         routing_mode='observe' if option == '--observe-routing' else 'pinned' if option else None)
