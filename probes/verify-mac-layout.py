"""Проверка конечного onedir и полного manifest без запуска вложенного кода."""
from pathlib import Path
import hashlib
import importlib.util
import json
import os
import plistlib
import subprocess
import sys
from PyInstaller.archive.readers import CArchiveReader


def manifest(root):
    result = []
    for path in sorted(root.rglob('*')):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            assert path.resolve().is_relative_to(root.resolve()), 'Внешняя ссылка в app'
            result.append({'file': relative, 'symlink': os.readlink(path)})
        elif path.is_file():
            with path.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            result.append({'file': relative, 'bytes': path.stat().st_size, 'sha256': digest})
    return result


if __name__ == '__main__':
    app = Path(sys.argv[1]).resolve()
    arch = sys.argv[2]
    output = Path(sys.argv[3]).resolve()
    output.mkdir(parents=True, exist_ok=True)
    report = {'status': 'FAIL'}
    try:
        core = app / 'Contents/MacOS/uchenik-core'
        internal = core.parent / '_internal'
        assert core.is_file() and internal.is_dir(), 'Не onedir layout'
        assert internal.is_symlink() and os.readlink(internal) == '../Frameworks'
        assert internal.resolve() == (app / 'Contents/Frameworks').resolve()
        assert (internal / 'macos/uchenik-mac-legacy').is_file()
        assert (internal / 'macos/uchenik-mac-capture').is_file()
        assert not any('blackhole' in path.name.lower() and path.suffix in {'.pkg', '.driver'}
                       for path in app.rglob('*')), 'Драйвер BlackHole не должен входить в app'
        archive = CArchiveReader(str(core))
        extracting = [name for name, entry in archive.toc.items() if entry[-1] in {'b', 'x', 'Z'}]
        assert not extracting, 'Найдены извлекаемые onefile binary/data'
        info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
        assert info['LSMinimumSystemVersion'] == '12.0'
        spec = importlib.util.spec_from_file_location('mac_audit', Path(__file__).with_name('mac-binary-audit.py'))
        audit = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(audit)
        binaries = audit.audit(app, signed=True, expected_arch=arch)
        (output / 'packaged-binaries.json').write_text(json.dumps(binaries, ensure_ascii=False, indent=2), encoding='utf-8')
        assert binaries['status'] == 'PASS', 'Пакет содержит неподходящий Mach-O или подпись'
        subprocess.run(['codesign', '--verify', '--deep', '--strict', str(app)], check=True)
        installed = manifest(app)
        (output / 'app-manifest.json').write_text(json.dumps(installed, ensure_ascii=False, indent=2), encoding='utf-8')
        if len(sys.argv) > 4:
            assert installed == manifest(Path(sys.argv[4]).resolve()), 'Установленная app отличается от DMG'
        report.update(status='PASS', onedir=True, extracting_carchive_entries=extracting,
                      minimum_system_version=info['LSMinimumSystemVersion'],
                      files=len(installed), hardened_runtime=False, signatures=True,
                      mach_o_slices=len(binaries['mach_o_slices']))
    finally:
        (output / 'package-layout.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
