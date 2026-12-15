"""Системный звук WASAPI отдельно от личного микрофона. Без подмены источника."""
from __future__ import annotations

from datetime import datetime, timezone
import queue
import sys
import threading
import time
import uuid
import wave
import hashlib
from uchenik.paths import data_dir

_lock = threading.RLock()
_control_lock = threading.RLock()
_stop = threading.Event()
_finish = threading.Event()  # Только штатное завершение; аварийный stop не повышается до него.
_ready = threading.Event()
_thread: threading.Thread | None = None
_lines: list[str] = []
_marks: list[dict] = []
_segments: list[dict] = []
_failure = ""
_started = ""
_binding = None
_capture_requested = None  # (monotonic, lesson elapsed); не сбрасывает часы при resume.


def _audio_source() -> str:
    if sys.platform == 'darwin':
        from uchenik.mac_audio import uses_blackhole
        return 'blackhole-output' if uses_blackhole() else 'screencapturekit-application'
    return 'wasapi-process-loopback'


def _audio_scope() -> str:
    if _audio_source() == 'blackhole-output':
        return 'computer_output'
    return 'selected_application' if sys.platform == 'darwin' else 'selected_process_tree'


def sound_status() -> dict:
    import importlib.util
    available = sys.platform == "win32" and importlib.util.find_spec("comtypes") is not None
    mac_audio = {}
    if sys.platform == 'darwin':
        from uchenik.mac_capture import available as mac_available
        from uchenik.mac_audio import status as mac_audio_status
        mac_audio = mac_audio_status()
        available = mac_audio.get('available', mac_available())
    with _lock:
        hearing = _thread is not None and _thread.is_alive() and _ready.is_set() and not _stop.is_set()
        remembering = bool(_lines or _marks)
        failure = _failure
        gaps = [dict(item) for item in _segments if item.get("gap")]
    from uchenik.capture import status as capture_status
    video = capture_status()
    seeing = bool(video.get("running") and video.get("cursor", 0) > 0
                  and not any(video.get(flag) for flag in ("paused", "pausing", "stopping", "blocked")))
    if _binding is not None:
        from uchenik.coursebook import trusted_session
        hearing = hearing and trusted_session(_binding)
    return {"session_id": _binding['session_id'] if _binding else None,
            "source_id": _binding['source_id'] if _binding else None,
            "lesson_id": _binding['lesson_id'] if _binding else None,
            "context_id": _binding['context_id'] if _binding else None,
            "source": _audio_source() if available else "unavailable", "hear": hearing,
            "see": seeing, "remember": remembering,
            "label": mac_audio.get('label') or ("Звук приложения выбранного окна и его дочерних процессов. В браузере сюда могут попасть другие вкладки."
                     if available else "Захват звука приложения недоступен. Общий звук и личный микрофон не используются вместо него."),
            "status": "blocked" if failure or not available else "running" if hearing else "idle",
            "note": failure or mac_audio.get('note', ''), "teacher_isolated": False, "capture_scope": _audio_scope(),
            "computer_output_consent_required": mac_audio.get('computer_output_consent_required', False),
            "install_required": mac_audio.get('install_required', False),
            "install_url": mac_audio.get('install_url', ''),
            "owner_microphone_captured": False,
            "gaps": gaps}


def bind_lesson(binding) -> None:
    """Связать новый урок без включения звука; без capability это невозможно."""
    global _binding, _started
    from uchenik.coursebook import trusted_session
    if not trusted_session(binding, check_window=False):
        raise ValueError('Связь занятия не подтверждена.')
    with _control_lock, _lock:
        if _thread is not None and _thread.is_alive():
            raise ValueError('Сначала останови предыдущий аудиопоток.')
        _binding = binding
        _lines.clear(); _segments.clear(); _marks.clear()
        _started = datetime.now(timezone.utc).isoformat()
    from uchenik.voice.worker import warmup_recognizer
    warmup_recognizer()


def start_listen(*, binding=None) -> dict:
    global _thread, _failure, _started, _binding, _capture_requested
    requested = time.monotonic()
    from uchenik.coursebook import trusted_session
    if not trusted_session(binding) or binding.get('system_audio_consent') is not True:
        return {'status': 'blocked', 'hear': False, 'note': 'Для звука выбери занятие и отдельно разреши запись звука приложения.'}
    found = sound_status()
    if _audio_source() == 'blackhole-output' and binding.get('computer_output_consent') is not True:
        return {**found, 'status': 'blocked', 'hear': False,
                'note': 'Отдельно разреши запись всего звука компьютера и временное переключение выхода. Запись не началась.'}
    if found["source"] != _audio_source():
        return found
    from uchenik.voice.model import model_ready
    if not model_ready():
        return {**found, "status": "blocked", "note": "Сначала загрузи распознавание в настройках голоса. Запись звука не началась."}
    with _control_lock, _lock:
        if _thread is not None and _thread.is_alive():
            return sound_status()
        _stop.clear()
        _finish.clear()
        _ready.clear()
        _failure = ""
        same_lesson = binding is not None and binding is _binding
        _binding = binding
        if not same_lesson:
            _lines.clear()
            _marks.clear()
            _segments.clear()
            _started = datetime.now(timezone.utc).isoformat()
        elapsed = max(0.0, (datetime.now(timezone.utc) - datetime.fromisoformat(_started)).total_seconds())
        _capture_requested = (requested, max(0.0, elapsed - (time.monotonic() - requested)))
        _thread = threading.Thread(target=_listen, name="uchenik-loopback", daemon=True)
        _thread.start()
    return {**sound_status(), "status": "starting", "note": (
        'Открываю звук компьютера через BlackHole. Личный микрофон не используется.'
        if _audio_source() == 'blackhole-output' else
        'Открываю звук приложения выбранного окна. Микрофон остаётся отдельным.')}


def resume_listen() -> dict:
    """Возобновить только прежнее human-разрешённое занятие, не новый источник."""
    return start_listen(binding=_binding)


def lesson_binding() -> dict | None:
    return dict(_binding) if _binding else None


def append_text(text: str) -> None:
    cleaned = " ".join(str(text or "").split())
    if cleaned:
        with _lock:
            _lines.append(cleaned)


def append_audio(data: bytes) -> dict:
    # Старый маршрут присылал личный микрофон в конспект преподавателя.
    # Голос пользователя принимается существующим /v1/voice/utterance.
    return {"status": "blocked", "text": "", "model_called": False,
            "summary": "Личный микрофон не добавляется к речи занятия. Обратись к Ученику голосовой кнопкой диалога."}


def mark_moment(label: str = "вот это сохрани", *, frame=None) -> dict:
    with _lock:
        tail = _lines[-1] if _lines else ""
        moment = {'session_id': _binding['session_id'] if _binding else None,
                  'context_id': _binding['context_id'] if _binding else None,
                  'label': label[:80], 'text': tail, 'at': datetime.now(timezone.utc).isoformat()}
        if _binding is not None:
            from uchenik.store import connect
            from uchenik.coursebook import moment_context
            db = connect()
            try:
                moment['context'] = moment_context(db,_binding)
            finally:
                db.close()
        if frame is not None:
            moment['frame'] = dict(frame)
        _persist_segment(moment, kind='lesson.moment')
        _marks.append(moment)
    return {"marked": True, 'session_id': moment['session_id'], 'context_saved': 'context' in moment}


def marks() -> list[dict]:
    with _lock:
        return [dict(item) for item in _marks]


def segments() -> list[dict]:
    with _lock:
        return [dict(item) for item in _segments]


def stop_capture(*, timeout: float = 2.0, finalize: bool = False) -> dict:
    global _thread
    with _lock:
        if not finalize:
            _finish.clear()
        elif not _stop.is_set():
            _finish.set()
        _stop.set()
    with _control_lock:
        with _lock:
            thread = _thread
        if thread is not None and thread.is_alive():
            if thread is threading.current_thread():
                return {"status": "stopping", "stopped": False}
            thread.join(timeout=max(0.0, timeout))
            if thread.is_alive():
                return {"status": "stopping", "stopped": False}
        with _lock:
            _thread = None
        return {"status": "completed", "stopped": True}


def pause_listen() -> dict:
    stopped = stop_capture(timeout=30.0, finalize=True)
    return {**stopped, "summary": "Получение звука на паузе." if stopped["stopped"] else "Пауза запрошена; аудиопоток ещё завершается."}


def stop_listen() -> str:
    if not stop_capture(timeout=30.0, finalize=True)["stopped"]:
        raise OSError("Аудиопоток ещё останавливается. Текст пока не завершён.")
    with _lock:
        return " ".join(_lines).strip()


def _gap(reason: str, start: float, end: float) -> None:
    global _failure
    with _lock:
        item = {**({k: _binding[k] for k in ('session_id', 'source_id', 'lesson_id', 'context_id')} if _binding else {}),
                'source': _audio_source(), 'started_utc': _started,
                'start_seconds': round(start, 3), 'end_seconds': round(end, 3), 'gap': reason}
        _segments.append(item)
    # Тот же журнал занятия и прежняя проверка прав. Пропуск без текста/аудио
    # должен пережить падение до finish_webinar, а не жить только в RAM.
    try:
        _persist_segment(item, kind='lesson.audio.gap')
    except Exception:
        with _lock:
            _failure = 'Отметка пропуска звука не сохранена: разрешение или хранилище недоступны. Полное покрытие не подтверждено.'


def _persist_segment(item: dict, *, kind: str = 'lesson.audio.segment', finalizing: bool = False) -> None:
    if _binding is None:
        return
    from uchenik.store import connect
    from uchenik.coursebook import session_allowed
    from uchenik.lifecycle import append_event
    db = connect()
    try:
        db.execute('BEGIN IMMEDIATE')
        receipt = None
        if _binding.get('schedule_id'):
            from uchenik.webinar_plan import execution_allowed
            if not execution_allowed(_binding):
                # Только служебная квитанция известного хвоста, НЕ поздний материал.
                from uchenik.webinar_plan import audio_gap_finalization_allowed
                if kind == 'lesson.audio.gap' and audio_gap_finalization_allowed(db, _binding):
                    receipt = _final_gap_receipt(item, _binding)
                elif kind == 'lesson.audio.segment' and finalizing and _finish.is_set():
                    from uchenik.webinar_plan import audio_tail_finalization_allowed
                    if not audio_tail_finalization_allowed(db, _binding, _started, item['start_seconds'], item['end_seconds']):
                        raise OSError('final audio permission lost')
                else:
                    raise OSError('schedule permission lost before transcript commit')
        if finalizing and not _finish.is_set():
            raise OSError('audio finalization cancelled')
        if not session_allowed(db, _binding, {'capture', 'retain'}):
            raise OSError('lesson permission lost before transcript commit')
        stream = 'lesson.session:' + _binding['session_id']
        if receipt is not None:
            import json
            # BEGIN IMMEDIATE + прежний журнал: одинаковый финальный хвост один раз.
            body = json.dumps(receipt, ensure_ascii=False)
            if db.execute('SELECT 1 FROM schema_events WHERE stream=? AND kind=? AND body=? LIMIT 1',
                          (stream, kind, body)).fetchone():
                db.commit()
                return
        append_event(db, stream, kind, receipt if receipt is not None else item, commit=False)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()



def _final_gap_receipt(item, binding) -> dict:
    """Закрытый формат metadata: не может переносить речь, аудио или внешний источник."""
    import math
    reasons = {
        'Последний короткий пакет не передан распознаванию при остановке.': 'final_short_packet',
        'Последний неполный фрагмент не распознан при остановке.': 'final_incomplete_fragment',
        'При остановке в очереди оставался нераспознанный звук.': 'final_pending_audio',
        'Время занятия истекло во время распознавания: фрагмент не принят.': 'deadline_during_recognition',
        'Остановка во время распознавания: фрагмент не принят.': 'stopped_during_recognition',
    }
    scope = ('session_id', 'source_id', 'lesson_id', 'context_id')
    if (set(item) != set(scope) | {'source', 'started_utc', 'start_seconds', 'end_seconds', 'gap'}
            or any(item[k] != binding[k] for k in scope)
            or item['source'] != _audio_source() or item['started_utc'] != _started
            or item['gap'] not in reasons):
        raise OSError('invalid final audio gap metadata')
    start, end = item['start_seconds'], item['end_seconds']
    if (any(type(x) not in (int, float) or not math.isfinite(x) for x in (start, end))
            or start < 0 or end < start):
        raise OSError('invalid final audio gap interval')
    return {**{k: binding[k] for k in scope}, 'gap': reasons[item['gap']],
            'start_seconds': start, 'end_seconds': end}


def _selected_process(binding) -> dict:
    """PID берётся только из проверенного выбранного окна, не из HTTP/имени exe."""
    import json
    from uchenik.capture import selected_identity
    from uchenik.coursebook import trusted_session
    if not trusted_session(binding) or binding.get('system_audio_consent') is not True:
        raise OSError('lesson audio permission lost')
    selected, native = selected_identity()
    digest = hashlib.sha256(json.dumps(native, sort_keys=True).encode()).hexdigest()
    if (selected != binding['window_id'] or digest != binding['native_sha256']
            or type(native.get('pid')) is not int or native['pid'] <= 0
            or not trusted_session(binding)):
        raise OSError('selected process identity lost')
    return native


def _receive_process(api, binding, native, pending, done, errors, offset, capture_clock=None):
    """COM-клиент принадлежит одному потоку. Общего аудиомикса здесь нет."""
    client = cap = None
    initialized = False
    first_packet = True
    # WASAPI обычно выдаёт миллисекундные пакеты. Очередь и дорогие проверки
    # потребителя работают блоками ~100 мс, не на каждом аппаратном пакете.
    import numpy as np
    buffered, buffered_samples, buffered_start, buffered_end = [], 0, 0.0, 0.0
    buffered_break = False

    def enqueue_buffer():
        nonlocal buffered, buffered_samples, buffered_break
        if not buffered_samples:
            return
        packet = (np.concatenate(buffered), buffered_start, buffered_end)
        try:
            pending.put_nowait((*packet, True) if buffered_break else packet)
            buffered_break = False
        except queue.Full:
            _gap('Распознавание не успевает: часть звука пропущена.', buffered_start, buffered_end)
            # Даже потеря 100 мс должна разорвать состояние декодера.
            buffered_break = True
        buffered, buffered_samples = [], 0

    try:
        api['com_init']()
        initialized = True
        if _stop.is_set():
            return
        if _selected_process(binding) != native:
            raise OSError('selected process changed before activation')
        client, cap = api['open'](native['pid'])
        if _selected_process(binding) != native:
            raise OSError('selected process changed during activation')
        clock = capture_clock if capture_clock is not None else time.monotonic()
        position = offset
        def receive_packets():
            nonlocal position, buffered, buffered_samples, buffered_start, buffered_end, first_packet, buffered_break
            for block, discontinuity in api['read'](cap):
                if _stop.is_set() and not _finish.is_set():
                    break
                end = max(position + len(block) / 16000, offset + time.monotonic() - clock)
                start = end - len(block) / 16000
                if first_packet:
                    first_packet = False
                    if start - offset > 0.5:
                        _gap('Начало аудиозахвата задержалось; этот интервал не записан.', offset, start)
                position = end
                if discontinuity:
                    enqueue_buffer()
                    buffered_break = True
                    _gap('Аудиопоток приложения сообщил о пропуске.', start, end)
                if not buffered:
                    buffered_start = start
                buffered.append(block)
                buffered_samples += len(block)
                buffered_end = end
                if buffered_samples >= 1600:
                    enqueue_buffer()

        _ready.set()
        while not _stop.is_set():
            if binding.get('schedule_id'):
                from uchenik.webinar_plan import capture_deadline_reached
                if capture_deadline_reached(binding):
                    with _lock:
                        if not _stop.is_set():
                            _finish.set()
                            _stop.set()
                    break
            if _selected_process(binding) != native:
                raise OSError('selected process changed')
            receive_packets()
            _stop.wait(0.01)
        if _finish.is_set():
            # Один финальный read до client.Stop(); аварийный stop хвост не дочитывает.
            receive_packets()
    except Exception as exc:
        errors.append(type(exc).__name__)
    finally:
        if first_packet and capture_clock is not None and time.monotonic() - capture_clock > 0.5:
            _gap('Аудиофреймы не поступили после запроса захвата.', offset, offset + time.monotonic() - capture_clock)
        if buffered_samples:
            try:
                packet = (np.concatenate(buffered), buffered_start, buffered_end)
                pending.put_nowait((*packet, True) if buffered_break else packet)
            except queue.Full:
                _gap('Последний короткий пакет не передан распознаванию при остановке.', buffered_start, buffered_end)
        _ready.clear()
        try:
            if client is not None:
                client.Stop()
        except Exception as exc:
            errors.append(type(exc).__name__)
        finally:
            cap = client = None  # Освободить COM pointers до CoUninitialize.
            if initialized:
                api['com_uninit']()
            done.set()


def _default_phrase_transcriber():
    from pathlib import Path
    from uchenik.voice.worker import create_vad_phrase_transcriber
    root = Path(sys._MEIPASS) if getattr(sys, 'frozen', False) else Path(__file__).resolve().parents[3]
    return create_vad_phrase_transcriber(root / 'models')


def _listen(*, phrase_factory=_default_phrase_transcriber) -> None:
    # Обычный запуск — принятый локальный VAD + GigaAM из ресурсов сборки.
    # Явный None оставлен только для проверки прежнего streaming-пути.
    global _failure
    pending = queue.Queue(maxsize=256)
    done, errors = threading.Event(), []
    receiver = None
    first_com_import = 'comtypes' not in sys.modules
    clock = time.monotonic()
    binding = _binding
    blocks, first, last = [], 0.0, 0.0
    transcriber = None
    phrase_origin = None
    packet_end = None
    try:
        import numpy as np
        if sys.platform == 'darwin':
            from uchenik.mac_capture import receive_process
            api = None
        else:
            from uchenik.process_loopback_win import _loopback_api
            receive_process = _receive_process
            api = _loopback_api()
        from uchenik.voice.worker import _load_recognizer, StreamingTranscriber
        from uchenik.coursebook import trusted_session
        native = _selected_process(binding)
        if _stop.is_set():
            return
        recording = str(uuid.uuid4())
        folder = data_dir() / 'webinar' / recording
        requested, offset = _capture_requested or (clock, max(0.0, (datetime.now(timezone.utc) - datetime.fromisoformat(_started)).total_seconds()))
        receiver = threading.Thread(target=receive_process,
            args=(api, binding, native, pending, done, errors, offset, requested), name='uchenik-process-audio', daemon=True)
        receiver.start()
        if phrase_factory is None:
            recognizer = _load_recognizer()  # Receiver уже собирает ранние samples.
            transcriber = StreamingTranscriber(recognizer)
        else:
            transcriber = phrase_factory()  # VAD/ASR тоже только ПОСЛЕ receiver.start.
        def permitted(first, last, finalizing):
            if errors or (_stop.is_set() and not _finish.is_set()):
                raise OSError('audio stopped or failed')
            if trusted_session(binding):
                if _selected_process(binding) == native:
                    return
            if finalizing and _finish.is_set() and binding.get('schedule_id'):
                from uchenik.store import connect
                from uchenik.webinar_plan import audio_tail_finalization_allowed
                db = connect()
                try:
                    if audio_tail_finalization_allowed(db, binding, _started, first, last):
                        return
                finally:
                    db.close()
            raise OSError('lesson audio permission lost')

        def accept(text, finalizing=False):
            nonlocal blocks
            finalizing = finalizing or (_stop.is_set() and _finish.is_set())
            permitted(first, last, finalizing)
            # Тишина закрывает endpoint, но не создаёт сегмент, WAV или gap.
            if not text.strip():
                blocks = []
                return
            samples = np.concatenate(blocks)
            folder.mkdir(parents=True, exist_ok=True)
            filename = str(round(first * 1000)) + '.wav'
            audio_path = folder / filename
            committed = False
            try:
                raw = (np.clip(samples, -1, 1) * 32767).astype('<i2').tobytes()
                with wave.open(str(audio_path), 'wb') as original:
                    original.setnchannels(1)
                    original.setsampwidth(2)
                    original.setframerate(16000)
                    original.writeframes(raw)
                segment = {**{k: binding[k] for k in ('session_id', 'source_id', 'lesson_id', 'context_id')},
                           'source': _audio_source(), 'capture_scope': _audio_scope(),
                           'native_sha256': binding['native_sha256'], 'started_utc': _started,
                           'start_seconds': round(first, 3), 'end_seconds': round(last, 3), 'text': text,
                           'audio_ref': {'file': 'webinar/' + recording + '/' + filename,
                                         'sha256': hashlib.sha256(audio_path.read_bytes()).hexdigest()}}
                permitted(first, last, finalizing)
                _persist_segment(segment, finalizing=finalizing)
                committed = True
                with _lock:
                    if text:
                        _lines.append(text)
                    _segments.append(segment)
                blocks = []
            finally:
                if not committed:
                    audio_path.unlink(missing_ok=True)  # Только собственный ещё не принятый файл.

        def accept_phrases(phrases, finalizing=False):
            nonlocal blocks, first, last
            for phrase in phrases:
                first = phrase_origin + phrase['start_sample'] / 16000
                last = phrase_origin + phrase['end_sample'] / 16000
                # Сохраняем учёт реальных samples ДО decode: finish уже снял
                # фразу с VAD, и при ошибке finally должен записать её как gap.
                blocks = [phrase['samples']]
                permitted(first, last, finalizing or (_stop.is_set() and _finish.is_set()))
                text = transcriber.decode(phrase)
                # accept повторяет permission check после decode и перед commit.
                accept(text, finalizing)

        def feed(block, start, end, discontinuity=False, *, finalizing=False):
            nonlocal first, last, blocks, phrase_origin, packet_end
            permitted(start, end, finalizing or (_stop.is_set() and _finish.is_set()))
            if block.ndim != 1 or not len(block) or not np.isfinite(block).all():
                raise OSError('invalid audio samples')
            if phrase_factory is not None:
                if packet_end is not None and (discontinuity or start - packet_end > .3):
                    # Не декодировать незавершённую речь через настоящую дыру.
                    interval = transcriber.unfinished_interval
                    if interval is not None:
                        _gap('Незавершённая речь перед пропуском звука не распознана.',
                             phrase_origin + interval[0] / 16000, phrase_origin + interval[1] / 16000)
                    transcriber.reset()
                    if not discontinuity:
                        _gap('Аудиопоток прерывался; интервал не записан.', packet_end, start)
                    phrase_origin = None
                if phrase_origin is None:
                    phrase_origin = start
                packet_end = start + len(block) / 16000
                first, last = start, packet_end
                accept_phrases(transcriber.push(block), finalizing)
                return
            if blocks and (discontinuity or start - last > .3):
                # Не склеивать слова через реальную дыру в захвате.
                accept(transcriber.text(), finalizing)
                transcriber.reset()
                if not discontinuity:  # Аппаратный gap уже записан receiver.
                    _gap('Аудиопоток прерывался; интервал не записан.', last, start)
            # Даже большой аппаратный пакет декодируется шагами по 100 мс.
            for position in range(0, len(block), 1600):
                part = block[position:position + 1600]
                part_start = start + position / 16000
                permitted(part_start, end, finalizing or (_stop.is_set() and _finish.is_set()))
                if not blocks:
                    first = part_start
                blocks.append(part)
                last = part_start + len(part) / 16000
                endpoint, text = transcriber.push(part)
                if endpoint:
                    accept(text, finalizing)
                    transcriber.reset()

        while not _stop.is_set():
            if binding.get('schedule_id'):
                from uchenik.webinar_plan import capture_deadline_reached
                if capture_deadline_reached(binding):
                    with _lock:
                        if not _stop.is_set():
                            _finish.set()
                            _stop.set()
                    break
            if errors:
                raise OSError('process loopback stopped')
            if done.is_set() and pending.empty():
                if _finish.is_set():
                    break
                raise OSError('process loopback stopped')
            try:
                if _selected_process(binding) != native:
                    raise OSError('lesson permission or source lost')
            except OSError:
                if _stop.is_set() and _finish.is_set():
                    break  # Граница расписания могла наступить между двумя проверками.
                raise
            try:
                packet = pending.get(timeout=0.2)
            except queue.Empty:
                continue
            feed(*packet)
    except Exception as exc:
        _finish.clear()
        with _lock:
            _failure = ('Звук выбранного приложения остановлен: связь занятия, аудиопоток или распознавание недоступны. '
                        'Общий звук и микрофон не включались. [' + type(exc).__name__ + ']')
        _gap(_failure, first if blocks else offset if receiver else 0.0, max(last, (offset if receiver else 0.0) + time.monotonic() - clock))
    finally:
        _stop.set()
        if receiver is not None:
            receiver.join()  # Внешний stop остаётся stopping, пока COM/ASR не завершены.
        if _finish.is_set() and not errors and transcriber is not None:
            try:
                while True:
                    try:
                        packet = pending.get_nowait()
                    except queue.Empty:
                        break
                    feed(*packet, finalizing=True)
                # Тот же stream, после полного аппаратного хвоста; не новый файл-фрагмент.
                permitted(first, last, True)
                if phrase_factory is not None:
                    accept_phrases(transcriber.finish(), True)
                else:
                    text = transcriber.finish()
                    if blocks:
                        accept(text, True)
            except Exception as exc:
                with _lock:
                    _failure = 'Последний аудиофрагмент не принят: ' + type(exc).__name__
        if phrase_factory is not None and transcriber is not None and phrase_origin is not None:
            interval = transcriber.unfinished_interval
            if interval is not None:
                _gap('Последний неполный фрагмент не распознан при остановке.',
                     phrase_origin + interval[0] / 16000, phrase_origin + interval[1] / 16000)
        if blocks:
            _gap('Последний неполный фрагмент не распознан при остановке.', first, last)
        if not pending.empty():
            _gap('При остановке в очереди оставался нераспознанный звук.', last, last + sum(len(x[0]) for x in list(pending.queue)) / 16000)
        if sys.platform == 'win32' and first_com_import and 'comtypes' in sys.modules:
            sys.modules['comtypes'].CoUninitialize()
        _ready.clear()
