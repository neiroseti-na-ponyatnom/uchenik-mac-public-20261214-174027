"""Подготовка только Mac-сборки: исходные модели из SHA-проверенных частей."""
from pathlib import Path
import hashlib
import json
import subprocess
import sys

root = Path.cwd()
manifest = json.loads((root/'ci-models/manifest.json').read_text(encoding='utf-8'))
for record in manifest:
    destination = root / record['destination']
    assert destination.resolve().is_relative_to((root/'models').resolve())
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with destination.open('wb') as out:
        for part in record['parts']:
            data = (root/'ci-models'/part).read_bytes()
            out.write(data); digest.update(data)
    assert digest.hexdigest() == record['sha256'], record['destination']
# Изменения только сгенерированной Mac-конфигурации в CI, не Windows-конфига.
conf = json.loads((root/'src-tauri/tauri.conf.json').read_text(encoding='utf-8'))
conf['bundle']['targets'] = ['app', 'dmg']
conf['bundle']['macOS']['minimumSystemVersion'] = '12.0'
conf['bundle']['macOS']['signingIdentity'] = '-'
# Без Developer ID: штатная ad-hoc подпись, без hardened runtime/library validation.
conf['bundle']['macOS']['hardenedRuntime'] = False
def mac_bundle_files(root):
    # PyInstaller BUNDLE разделяет код/данные и создаёт перекрёстные ссылки.
    # В .app bootloader использует Frameworks; _internal остаётся рядом с ядром.
    staging = root / 'dist/macos-layout/MacOS'
    staging.mkdir(parents=True, exist_ok=True)
    link, target = staging / '_internal', '../Frameworks'
    if link.is_symlink():
        assert link.readlink() == Path(target), 'Неожиданная ссылка сборки'
    else:
        assert not link.exists(), 'Путь сборки уже занят'
        link.symlink_to(target, target_is_directory=True)
    return {
        'MacOS/': '../dist/macos-layout/MacOS/',
        'Frameworks/': '../dist/uchenik-core-runtime.app/Contents/Frameworks/',
        'Resources/': '../dist/uchenik-core-runtime.app/Contents/Resources/',
    }


conf['bundle']['macOS']['files'] = mac_bundle_files(root)
for window in conf['app']['windows']:
    if window['label'] == 'main':
        window['url'] = 'mac-startup.html'
(root/'src-tauri/tauri.macos.conf.json').write_text(json.dumps(conf, ensure_ascii=False, indent=2), encoding='utf-8')
(root/'package.json').write_text(json.dumps({'name':'uchenik-mac-build','private':True,'devDependencies':{'@tauri-apps/cli':'^2'}}),encoding='utf-8')
subprocess.run([sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean', 'platform/macos/core.spec'], check=True)
