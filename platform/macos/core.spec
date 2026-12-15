# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
import sys
from PyInstaller.utils.hooks import collect_all, collect_submodules
root = Path.cwd()
sys.path.insert(0, str(root/'core'))
datas = [(str(root/'ui'), 'ui'), (str(root/'program'), 'program'),
         (str(root/'program'), 'uchenik/cards'), (str(root/'vendor/shtirlits'), 'shtirlits'),
         (str(root/'licenses'), 'licenses'), (str(root/'models'), 'models')]
binaries = [(str(root/'platform/macos/capture/target/release/uchenik-mac-capture'), 'macos'),
            (str(root/'platform/macos/legacy/uchenik-mac-legacy'), 'macos')]
hiddenimports = collect_submodules('uchenik') + ['mcp.client.stdio', 'mcp.client.session', 'mcp.server.fastmcp',
    'mcp.server.stdio', 'tzdata', 'keyring.backends.macOS', 'opentele2.td', 'opentele2.tl', 'opentele2.api']
for module in ('anthropic', 'pypdf', 'docx', 'openpyxl', 'pptx', 'sherpa_onnx', 'av', 'playwright',
               'keyring', 'telethon', 'opentele2', 'docstring_parser', 'httpx2', 'httpcore2', 'aiogram'):
    data, bins, hidden = collect_all(module)
    datas += data; binaries += bins; hiddenimports += hidden
a = Analysis([str(root/'core/launch.py')], pathex=[str(root/'core')],
             binaries=binaries, datas=datas, hiddenimports=hiddenimports,
             excludes=['mcp.cli','openai.helpers'], optimize=0)
# ctypes-поиск может собрать Homebrew OpenSSL и затереть библиотеку Python.
# Сохраняем те же ABI-3 библиотеки из поставки самого интерпретатора.
import _ssl
from PyInstaller.depend.bindepend import get_imports
python_openssl = {}
for dependency, resolved in get_imports(_ssl.__file__):
    name = Path(dependency).name
    if name in ('libssl.3.dylib', 'libcrypto.3.dylib'):
        assert resolved and Path(resolved).is_file(), name
        assert Path(resolved).resolve().is_relative_to(Path(sys.base_prefix).resolve()), name
        python_openssl[name] = str(Path(resolved).resolve())
assert set(python_openssl) == {'libssl.3.dylib', 'libcrypto.3.dylib'}
replacements = {'libssl.dylib': 'libssl.3.dylib', 'libcrypto.dylib': 'libcrypto.3.dylib'}
a.binaries = [(destination, python_openssl[replacements.get(Path(destination).name,
               Path(destination).name)] if replacements.get(Path(destination).name,
               Path(destination).name) in python_openssl else source, kind)
              for destination, source, kind in a.binaries]
print('PYTHON_OPENSSL_PINNED', sorted(python_openssl))
a.datas = [entry for entry in a.datas if not (entry[0].replace('\\','/').startswith('av-')
           and '.dist-info/licenses/__pycache__/' in entry[0].replace('\\','/'))]
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='uchenik-core',
          debug=False, strip=False, upx=False, console=True, codesign_identity=None)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name='uchenik-core')
# Штатная раскладка PyInstaller: код в Frameworks, данные в Resources,
# относительные перекрёстные ссылки и безопасные имена каталогов с точками.
bundle = BUNDLE(coll, name='uchenik-core-runtime.app', bundle_identifier='app.uchenik.runtime',
                info_plist={'LSMinimumSystemVersion': '12.0'})
