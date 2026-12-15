"""Нативная проверка каждого Mach-O, включая все slices universal binaries."""
from pathlib import Path
import json
import re
import subprocess
import sys


def deployment_versions(load_commands):
    """Версия ОС — только minos, либо version в старой команде min-OS."""
    versions = []
    for block in load_commands.split('Load command'):
        if re.search(r'^\s*cmd LC_BUILD_VERSION\s*$', block, re.MULTILINE):
            field = 'minos'
        elif re.search(r'^\s*cmd LC_VERSION_MIN_MACOSX\s*$', block, re.MULTILINE):
            field = 'version'
        else:
            continue
        versions.extend(re.findall(r'^\s*' + field + r'\s+(\d+\.\d+(?:\.\d+)?)\s*$',
                                   block, re.MULTILINE))
    return versions


def linked_paths(load_commands):
    """Пути загрузки, без LC_ID_DYLIB: идентификатор не является зависимостью."""
    result = []
    for block in load_commands.split('Load command'):
        match = re.search(r'^\s*cmd (LC_[A-Z_]+)\s*$', block, re.MULTILINE)
        if not match:
            continue
        command = match.group(1)
        if command == 'LC_RPATH':
            field = 'path'
        elif command in {'LC_LOAD_DYLIB', 'LC_LOAD_WEAK_DYLIB', 'LC_REEXPORT_DYLIB',
                         'LC_LOAD_UPWARD_DYLIB', 'LC_LAZY_LOAD_DYLIB'}:
            field = 'name'
        else:
            continue
        path = re.search(r'^\s*' + field + r' (.+) \(offset \d+\)\s*$', block, re.MULTILINE)
        result.append({'command': command, 'path': path.group(1) if path else None})
    return result


def audit(root, signed=False, expected_arch=None):
    root = Path(root).resolve()
    rows, failures = [], []
    magic = {bytes.fromhex(x) for x in ('cffaedfe', 'cefaedfe', 'feedfacf', 'feedface',
                                      'cafebabe', 'cafebabf', 'bebafeca', 'bfbafeca')}
    seen = set()
    for path in sorted(root.rglob('*')):
        if not path.is_file() or path.is_symlink():
            continue
        with path.open('rb') as stream:
            if stream.read(4) not in magic:
                continue
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        name = path.relative_to(root).as_posix()
        archs = subprocess.run(['lipo', '-archs', str(path)], capture_output=True, text=True)
        if archs.returncode:
            # Java class files share the FAT magic, but are not Mach-O.
            kind = subprocess.run(['file', '-b', str(path)], capture_output=True, text=True)
            if 'Java class' in kind.stdout:
                continue
            failures.append({'file': name, 'error': 'MACHO_ARCHITECTURES_UNREADABLE'})
            continue
        architectures = archs.stdout.split()
        if expected_arch and expected_arch not in architectures:
            failures.append({'file': name, 'error': 'REQUIRED_ARCHITECTURE_MISSING'})
        for arch in architectures:
            signature = None
            if signed:
                checked = subprocess.run(['codesign', '--verify', '--strict', '--all-architectures', str(path)],
                                         capture_output=True, text=True)
                described = subprocess.run(['codesign', '--display', '--arch', arch, '--verbose=4', str(path)],
                                           capture_output=True, text=True)
                details = described.stdout + described.stderr
                flags = re.search(r'\bflags=(0x[0-9a-fA-F]+)', details)
                signature = {'verified': checked.returncode == 0,
                             'details': details, 'verification_stderr': checked.stderr}
                if checked.returncode or described.returncode or not flags:
                    failures.append({'file': name, 'arch': arch, 'error': 'SIGNATURE_EVIDENCE_FAILED'})
                elif int(flags.group(1), 16) & 0x10000:
                    failures.append({'file': name, 'arch': arch, 'error': 'HARDENED_RUNTIME_ENABLED'})
            result = subprocess.run(['otool', '-arch', arch, '-l', str(path)], capture_output=True, text=True)
            dependencies = subprocess.run(['otool', '-arch', arch, '-L', str(path)], capture_output=True, text=True)
            versions = deployment_versions(result.stdout)
            vtool = subprocess.run(['xcrun', 'vtool', '-arch', arch, '-show-build', str(path)],
                                   capture_output=True, text=True)
            links = linked_paths(result.stdout)
            if signed:
                # Проверка переносимости конечного пакета; исходные wheels ещё
                # могут иметь пути, которые PyInstaller штатно переписывает.
                for link in links:
                    value = link['path']
                    relative_root = (link['command'] == 'LC_RPATH'
                                     and value in ('@loader_path', '@executable_path'))
                    if value is None or not (relative_root or value.startswith((
                            '/usr/lib/', '/System/Library/', '@loader_path/',
                            '@executable_path/', '@rpath/'))):
                        failures.append({'file': name, 'arch': arch,
                                         'error': 'NONPORTABLE_DYLIB_PATH', **link})
                if vtool.returncode or deployment_versions(vtool.stdout) != versions:
                    failures.append({'file': name, 'arch': arch, 'error': 'VTOOL_EVIDENCE_MISMATCH'})
            row = {'file': name, 'arch': arch, 'minimum_versions': versions,
                   'linked_paths': links,
                   'otool_load_commands': result.stdout,
                   'otool_dependencies': dependencies.stdout,
                   'vtool_build': vtool.stdout, 'vtool_returncode': vtool.returncode,
                   'signature': signature,
                   'dependencies': [line.strip().split(' (compatibility')[0]
                                    for line in dependencies.stdout.splitlines()[1:]],
                   'otool_ok': result.returncode == 0 and dependencies.returncode == 0}
            rows.append(row)
            if not row['otool_ok'] or not versions:
                failures.append({'file': name, 'arch': arch, 'error': 'MISSING_DEPLOYMENT_EVIDENCE'})
            for version in versions:
                numbers = tuple(map(int, version.split('.')))
                if (numbers + (0, 0, 0))[:3] > (12, 0, 0):
                    failures.append({'file': name, 'arch': arch, 'minos': version})
    if not rows:
        failures.append({'error': 'NO_MACHO_FILES'})
    return {'status': 'FAIL' if failures else 'PASS', 'mach_o_slices': rows, 'failures': failures}


if __name__ == '__main__':
    report = audit(sys.argv[1], signed='--signed' in sys.argv[3:],
                   expected_arch=next((arg.split('=', 1)[1] for arg in sys.argv[3:]
                                       if arg.startswith('--arch=')), None))
    output = Path(sys.argv[2]); output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print('Mach-O slices:', len(report['mach_o_slices']), 'incompatible:', len(report['failures']))
    for row in report['failures'][:30]:
        print(json.dumps(row, ensure_ascii=False))
    if '--strict' in sys.argv[3:] and report['status'] != 'PASS':
        raise SystemExit(1)
