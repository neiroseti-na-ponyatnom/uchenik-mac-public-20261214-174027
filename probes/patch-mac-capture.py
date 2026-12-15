"""Воспроизводимый source patch deployment target закреплённого Swift-моста."""
from pathlib import Path
import hashlib
import json
import subprocess

manifest = Path('platform/macos/capture/Cargo.toml')
metadata = json.loads(subprocess.check_output(['cargo', 'metadata', '--format-version', '1', '--manifest-path', str(manifest)]))
package = next(item for item in metadata['packages'] if item['name'] == 'screencapturekit')
assert '27b09df700ec55a668391b485aed2de56a95cb54' in package['source']
root = Path(package['manifest_path']).parent
patches = [
    ('build.rs', '02229f9e88b59016a4e6cf2d6c656f612c68eb41bf1b6b6aeb3c7662958727e5',
     b'const SWIFT_DEPLOYMENT_TARGET: &str = "12.3";', b'const SWIFT_DEPLOYMENT_TARGET: &str = "12.0";'),
    ('swift-bridge/Package.swift', '04e2957327143f876e3b8c41f0919c10a12124364bc8562b9061ece1617bdabc',
     b'.macOS("12.3")', b'.macOS("12.0")'),
]
for name, expected, old, new in patches:
    file = root / name
    data = file.read_bytes()
    assert hashlib.sha256(data).hexdigest() == expected, name
    assert data.count(old) == 1, name
    file.write_bytes(data.replace(old, new))
print('Swift source deployment target: 12.0; API availability must pass native compiler and final Mach-O audit.')
