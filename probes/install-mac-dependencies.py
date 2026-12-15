"""Только Mac: совместимые двоичные зависимости; общий requirements не меняется."""
from pathlib import Path
import importlib.metadata
import json
import subprocess
import sys

root = Path(__file__).resolve().parents[1]
requirements = root / 'core/requirements.txt'
overrides = {'av': '14.2.0', 'playwright': '1.56.0', 'cryptography': '46.0.3'}
lines = []
for line in requirements.read_text(encoding='utf-8').splitlines():
    name = line.partition('==')[0]
    lines.append(f'{name}=={overrides[name]}' if name in overrides else line)
output = root / 'platform/macos/requirements-resolved.txt'
output.write_text('\n'.join(lines) + '\n', encoding='utf-8')
subprocess.run([sys.executable, '-m', 'pip', 'install', '--no-binary=tgcrypto',
                '-r', str(output), '-r', str(root / 'platform/macos/requirements-build.txt')], check=True)
subprocess.run([sys.executable, '-m', 'pip', 'check'], check=True)
# Лицензии именно установленных версий входят в onedir вместе с прежними лицензиями.
folder = root / 'licenses/mac-dependencies'
folder.mkdir(parents=True, exist_ok=True)
records = []
for name in overrides:
    distribution = importlib.metadata.distribution(name)
    for file in distribution.files or []:
        if any('license' in part.lower() or 'copying' in part.lower() for part in file.parts):
            source = distribution.locate_file(file)
            if source.is_file():
                destination = folder / name / str(file)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(source.read_bytes())
    records.append({'name': name, 'version': distribution.version,
                    'metadata': dict(distribution.metadata), 'source': 'https://pypi.org/project/' + name + '/' + distribution.version + '/'})
(folder / 'provenance.json').write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding='utf-8')
