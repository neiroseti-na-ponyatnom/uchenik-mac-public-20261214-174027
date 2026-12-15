"""Подпись onedir изнутри наружу, без hardened runtime и без --deep."""
from pathlib import Path
import subprocess
import sys

root = Path(sys.argv[1]).resolve()
# В ARM-wheel NumPy остался RPATH компилятора. Зависимая libgfortran
# уже лежит рядом; меняется только путь поиска до подписи, не minOS.
internal = root / 'Contents/Frameworks' if root.suffix == '.app' else root / '_internal'
openblas = internal / 'numpy/.dylibs/libopenblas64_.0.dylib'
old_rpath = '/opt/gfortran-darwin-arm64-cross/lib/gcc/arm64-apple-darwin20.0.0/11.3.0'
if openblas.is_file():
    commands = subprocess.check_output(['otool', '-l', str(openblas)], text=True)
    if 'path ' + old_rpath + ' (offset ' in commands:
        assert openblas.with_name('libgfortran.5.dylib').is_file()
        subprocess.run(['install_name_tool', '-rpath', old_rpath, '@loader_path',
                        str(openblas)], check=True)
        print('NUMPY_COMPILER_RPATH_RELOCATED')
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
