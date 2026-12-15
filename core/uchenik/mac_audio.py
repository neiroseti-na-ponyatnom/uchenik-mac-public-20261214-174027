"""Выбор Mac-аудио без изменения устройств при проверке состояния."""
from pathlib import Path
import json
import platform
import subprocess
import sys

INSTALL_URL = 'https://existential.audio/blackhole/'
COMPUTER_OUTPUT_NOTE = (
    'На macOS 12 записывается весь звук компьютера через BlackHole, а не только выбранное окно. '
    'Закрой личные звонки и другие источники звука. Ученик временно включит «Ученик: звук + динамики», '
    'чтобы звук оставался слышен, и вернёт прежний выход после записи. Личный микрофон не используется.')
INSTALL_NOTE = ('Для звука компьютера на macOS 12 нужен бесплатный BlackHole 2ch. '
                'Установи официальный пакет, следуй указаниям установщика и открой Ученика заново. '
                'В «Настройке Audio MIDI» ничего менять не нужно.')


def uses_blackhole() -> bool:
    version = platform.mac_ver()[0]
    return sys.platform == 'darwin' and bool(version) and int(version.split('.')[0]) == 12


def legacy_path() -> Path:
    root = Path(sys._MEIPASS) if getattr(sys, 'frozen', False) else Path(__file__).resolve().parents[3]
    return root / 'macos' / 'uchenik-mac-legacy'


def status() -> dict:
    if not uses_blackhole():
        return {}
    found = {'audio_backend': 'blackhole-output', 'capture_scope': 'computer_output',
             'computer_output_consent_required': True, 'install_url': INSTALL_URL,
             'available': False, 'note': INSTALL_NOTE, 'label': COMPUTER_OUTPUT_NOTE}
    try:
        result = subprocess.run([str(legacy_path()), 'status'], capture_output=True, timeout=5, check=False)
        if result.returncode:
            raise OSError('status failed')
        report = json.loads(result.stdout)
        if report.get('major') != 12 or type(report.get('blackhole_installed')) is not bool:
            raise ValueError('invalid status')
        found['available'] = report['blackhole_installed']
        found['install_required'] = not report['blackhole_installed']
        if found['available']:
            found['note'] = ''
    except (OSError, ValueError, subprocess.TimeoutExpired):
        found['note'] = 'Не удалось проверить BlackHole. Закрой Ученика и открой заново. Запись звука не началась.'
        found['install_required'] = False
    return found


def audio_args(binding: dict) -> list[str]:
    if binding.get('system_audio_consent') is not True or binding.get('computer_output_consent') is not True:
        raise OSError('Запись всего звука компьютера и временное переключение выхода отдельно не разрешены.')
    report = status()
    if report.get('available') is not True:
        raise OSError(report.get('note') or INSTALL_NOTE)
    return [str(legacy_path()), 'audio', '--consent-computer-output']
