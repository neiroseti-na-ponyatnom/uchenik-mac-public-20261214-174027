"""macOS: узкий адаптер ScreenCaptureKit; без микрофона и общего микса."""
from __future__ import annotations
import json
import os
from pathlib import Path
import queue
import selectors
import struct
import subprocess
import sys
import time

PERMISSION_NOTE = ('Разреши Ученику запись экрана и звука: Системные настройки → '
                   'Конфиденциальность и безопасность → Запись экрана и системного звука. '
                   'Затем открой Ученика заново. Микрофон вместо звука занятия не включается.')


def helper_path() -> Path:
    root = Path(sys._MEIPASS) if getattr(sys, 'frozen', False) else Path(__file__).resolve().parents[3]
    return root / 'macos' / 'uchenik-mac-capture'


def available() -> bool:
    return sys.platform == 'darwin' and helper_path().is_file()


def _run(command: str, native=None, *, binary=False):
    args = [str(helper_path()), command]
    if native is not None:
        args.append(json.dumps(native, ensure_ascii=False, sort_keys=True))
    try:
        found = subprocess.run(args, capture_output=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OSError(PERMISSION_NOTE) from exc
    if found.returncode:
        raise OSError(PERMISSION_NOTE + ' Выбранное окно также должно оставаться открытым.')
    if binary:
        return found.stdout
    try:
        return json.loads(found.stdout)
    except (ValueError, UnicodeError) as exc:
        raise OSError('Ответ Mac-захвата не разобран; запись не началась.') from exc


def list_windows() -> list[dict]:
    rows = _run('list')
    if not isinstance(rows, list):
        raise OSError('Список окон не получен.')
    return rows


def identity(native: dict) -> dict:
    if native.get('platform') != 'darwin' or type(native.get('pid')) is not int or native['pid'] <= 0:
        raise OSError('Не подтверждено выбранное Mac-окно.')
    return _run('identity', native)


def capture_window(native: dict) -> bytes:
    if sys.platform == 'darwin':
        import platform
        version = platform.mac_ver()[0]
        if version and int(version.split('.')[0]) < 14:
            raise OSError('Для снимков окна нужна macOS 14 или новее. Запись звука работает отдельно.')
    if identity(native) != native:
        raise OSError('Выбранное окно изменилось.')
    data = _run('shot', native, binary=True)
    if not data.startswith(b'\x89PNG\r\n\x1a\n') or len(data) > 8_000_000:
        raise OSError('Кадр выбранного окна не получен.')
    import io
    from PIL import Image
    from uchenik.window_capture import _video_png
    with Image.open(io.BytesIO(data)) as image:
        data = _video_png(image)
    if identity(native) != native:
        raise OSError('Выбранное окно изменилось во время съёмки.')
    return data


def parse_packet(buffer: bytearray):
    """Один bounded пакет: float32 mono 16 kHz и исходный PTS ScreenCaptureKit."""
    if len(buffer) < 12:
        return None
    size, pts = struct.unpack_from('<Id', buffer)
    import math
    if not size or size > 256_000 or size % 4 or not math.isfinite(pts):
        raise OSError('Некорректный аудиопакет Mac.')
    if len(buffer) < 12 + size:
        return None
    import numpy as np
    block = np.frombuffer(bytes(buffer[12:12 + size]), dtype='<f4').copy()
    del buffer[:12 + size]
    if not np.isfinite(block).all():
        raise OSError('Некорректные samples Mac.')
    return block, pts


def receive_process(api, binding, native, pending, done, errors, offset, capture_clock=None):
    """Тот же consumer/ASR; здесь меняется только источник аппаратных samples."""
    from uchenik import loopback as owner
    child = None
    selector = selectors.DefaultSelector()
    first_pts = None
    last_end = offset
    started = time.monotonic()
    last_data = started
    buffer = bytearray()
    header = False
    stopping = None
    checked = started
    import numpy as np
    buffered, buffered_samples, buffered_start, buffered_end = [], 0, 0., 0.
    buffered_break = False

    def enqueue_buffer():
        nonlocal buffered, buffered_samples, buffered_break
        if not buffered_samples:
            return
        try:
            pending.put_nowait((np.concatenate(buffered), buffered_start, buffered_end, buffered_break))
        except queue.Full as exc:
            owner._gap('Распознавание не успевает за Mac-аудиопотоком.', buffered_start, buffered_end)
            raise OSError('Очередь Mac-аудио переполнена.') from exc
        buffered, buffered_samples, buffered_break = [], 0, False

    try:
        if owner._stop.is_set():
            return
        if owner._selected_process(binding) != native or identity(native) != native:
            raise OSError('Выбранное приложение изменилось.')
        from uchenik.mac_audio import uses_blackhole, audio_args
        args = (audio_args(binding) if uses_blackhole() else
                [str(helper_path()), 'audio', json.dumps(native, ensure_ascii=False, sort_keys=True)])
        child = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        selector.register(child.stdout, selectors.EVENT_READ)
        while True:
            now = time.monotonic()
            if owner._stop.is_set():
                if not owner._finish.is_set():
                    break
                if stopping is None:
                    child.stdin.close()
                    stopping = now
                if now - stopping > 2:
                    raise OSError('Mac-аудиопоток не завершился штатно.')
            else:
                # Нативная проверка запускает helper: не на каждом аппаратном пакете.
                # Consumer независимо проверяет допуск перед decode и commit.
                if now - checked >= .5:
                    if owner._selected_process(binding) != native:
                        raise OSError('Разрешение или выбранное приложение изменилось.')
                    checked = now
                if binding.get('schedule_id'):
                    from uchenik.webinar_plan import capture_deadline_reached
                    if capture_deadline_reached(binding):
                        with owner._lock:
                            if not owner._stop.is_set():
                                owner._finish.set()
                                owner._stop.set()
                        continue
            events = selector.select(.1)
            if not events:
                if now - last_data > 10:
                    raise OSError(PERMISSION_NOTE + ' Аудиофреймы не поступили.')
                if child.poll() is not None:
                    if stopping is not None and child.returncode == 0 and not buffer:
                        break
                    raise OSError('Mac-аудиопоток прервался.')
                continue
            data = os.read(child.stdout.fileno(), 65536)
            if not data:
                code = child.wait(timeout=2)
                if stopping is not None and code == 0 and not buffer:
                    break
                raise OSError(PERMISSION_NOTE + ' Аудиопоток остановлен.')
            last_data = now
            buffer.extend(data)
            if not header:
                if len(buffer) < 8:
                    continue
                if buffer[:8] != b'UCKPCM1\n':
                    raise OSError('Формат Mac-потока не подтверждён.')
                del buffer[:8]
                header = True
                owner._ready.set()
            while True:
                packet = parse_packet(buffer)
                if packet is None:
                    break
                block, pts = packet
                if first_pts is None:
                    first_pts = pts
                    origin = offset + max(0., now - (capture_clock or started) - len(block) / 16000)
                    if origin - offset > .5:
                        owner._gap('Начало Mac-аудиозахвата задержалось.', offset, origin)
                start = origin + pts - first_pts
                end = start + len(block) / 16000
                if start < last_end - .05:
                    raise OSError('Временная шкала Mac-аудио нарушена.')
                discontinuity = start - last_end > .1
                if discontinuity:
                    enqueue_buffer()
                    owner._gap('В Mac-аудиопотоке был пропуск.', last_end, start)
                    buffered_break = True
                if owner._stop.is_set() and not owner._finish.is_set():
                    break
                if not buffered:
                    buffered_start = start
                buffered.append(block)
                buffered_samples += len(block)
                buffered_end = end
                if buffered_samples >= 1600:
                    enqueue_buffer()
                last_end = end
        if owner._finish.is_set():
            enqueue_buffer()
        elif buffered_samples:
            owner._gap('При остановке в очереди оставался нераспознанный звук.', buffered_start, buffered_end)
    except Exception as exc:
        errors.append(type(exc).__name__)
        with owner._lock:
            owner._failure = str(exc)
        owner._gap('Mac-аудиопоток не подтверждён или остановлен.',
                   buffered_start if buffered_samples else last_end,
                   max(last_end, offset + time.monotonic() - (capture_clock or started)))
    finally:
        selector.close()
        if child is not None:
            if child.stdin and not child.stdin.closed:
                child.stdin.close()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=2)
            child.stdout.close()
        owner._ready.clear()
        done.set()
