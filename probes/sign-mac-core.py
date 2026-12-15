"""Подпись onedir изнутри наружу, без hardened runtime и без --deep."""
from pathlib import Path
import subprocess
import sys

root = Path(sys.argv[1]).resolve()
magic = {bytes.fromhex(value) for value in ('cffaedfe', 'cefaedfe', 'feedfacf', 'feedface',
                                           'cafebabe', 'cafebabf', 'bebafeca', 'bfbafeca')}
for path in sorted(root.rglob('*'), key=lambda value: len(value.parts), reverse=True):
    if not path.is_file() or path.is_symlink():
        continue
    with path.open('rb') as stream:
        native = stream.read(4) in magic
    if not native:
        continue
    kind = subprocess.check_output(['file', '-b', str(path)], text=True)
    if 'Java class' in kind:
        continue
    subprocess.run(['codesign', '--force', '--sign', '-', '--timestamp=none', str(path)], check=True)
for path in sorted(root.rglob('*.framework'), key=lambda value: len(value.parts), reverse=True):
    if path.is_dir() and not path.is_symlink():
        subprocess.run(['codesign', '--force', '--sign', '-', '--timestamp=none', str(path)], check=True)
print('ONEDIR_ADHOC_SIGNED')
