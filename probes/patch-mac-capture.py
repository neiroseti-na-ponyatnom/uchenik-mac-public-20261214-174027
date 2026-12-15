"""Воспроизводимый source patch deployment target закреплённого Swift-моста."""
from pathlib import Path
import hashlib
import json
import re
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
# Сами API ScreenCaptureKit начинаются с 12.3. Аннотации сохраняют weak linking,
# но не разрешают вызов на старой ОС: до FFI его блокирует наш Rust helper.
source_hashes = {
    'Stream.swift': '584c93da0c5dfb53770846ba2b9982d6e8c9176ba0c6d7002d1fbc213cf8bdf8',
    'ShareableContent.swift': '0e3ba9dd4e7a565d67bdd063aa14723a7d4ad754fdb6caf2c2caa2f556a587ca',
    'StreamConfiguration.swift': '4e0bc948b291279ff706ae43633e5c2fa0ae61a41cf7f56bae7c482cb57fc26e',
}


def annotate_base_api(text):
    lines = text.splitlines(keepends=True)
    inserts = []
    depth = 0
    for index, line in enumerate(lines):
        stripped = line.strip()
        if depth == 0 and re.match(r'(?:(?:public|private|internal|fileprivate|final|nonisolated\(unsafe\))\s+)*(?:func|class|struct|enum|let|var)\s', stripped):
            start = index
            while start > 0 and lines[start - 1].lstrip().startswith('@'):
                start -= 1
            if not any('@available(macOS' in item for item in lines[start:index]):
                inserts.append((start, line[:len(line) - len(line.lstrip())]))
        # Для закреплённых файлов фигурные скобки строк/комментариев сбалансированы.
        depth += line.count('{') - line.count('}')
        assert depth >= 0
    assert depth == 0 and inserts
    for index, indent in reversed(inserts):
        lines.insert(index, indent + '@available(macOS 12.3, *)\n')
    return ''.join(lines)


pending = []
for name, expected, old, new in patches:
    file = root / name
    data = file.read_bytes()
    assert hashlib.sha256(data).hexdigest() == expected, name
    assert data.count(old) == 1, name
    pending.append((file, data.replace(old, new)))
for name, expected in source_hashes.items():
    file = root / 'swift-bridge/Sources/ScreenCaptureKitBridge' / name
    data = file.read_bytes()
    assert hashlib.sha256(data).hexdigest() == expected, name
    pending.append((file, annotate_base_api(data.decode()).encode()))
file = root / 'swift-bridge/Sources/CoreMedia/CoreMedia.swift'
data = file.read_bytes()
assert hashlib.sha256(data).hexdigest() == '35ca659cf7e2c449fa0ef9e66fd52e7e6cfa03c8419512e54eed6de9d26a628d'
text = data.decode()
old = 'private func decodeFrameStatus(_ value: Any?) -> Int32? {\n'
assert text.count(old) == 1
text = text.replace(old, old + '    guard #available(macOS 12.3, *) else { return nil }\n')
# Только функции, читающие базовые frame attachments ScreenCaptureKit.
for name in ('frame_status', 'display_time', 'scale_factor', 'content_scale', 'content_rect', 'dirty_rects', 'frame_info'):
    pattern = r'(public func cm_sample_buffer_get_' + name + r'\([\s\S]*?\) -> Bool \{\n)'
    text, count = re.subn(pattern, r'\1    guard #available(macOS 12.3, *) else { return false }\n', text)
    assert count == 1, name
pending.append((file, text.encode()))
# Вначале проверены все upstream SHA; только потом меняется сборочный checkout.
for file, data in pending:
    file.write_bytes(data)
print('Swift target 12.0; base API availability 12.3; final native compile/audit required.')
