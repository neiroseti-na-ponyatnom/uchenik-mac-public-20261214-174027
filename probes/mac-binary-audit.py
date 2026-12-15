"""Нативная проверка каждого Mach-O, включая все slices universal binaries."""
from pathlib import Path
import json
import re
import subprocess
import sys


def audit(root):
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
        for arch in archs.stdout.split():
            result = subprocess.run(['otool', '-arch', arch, '-l', str(path)], capture_output=True, text=True)
            dependencies = subprocess.run(['otool', '-arch', arch, '-L', str(path)], capture_output=True, text=True)
            versions = re.findall(r'\b(?:minos|version)\s+(\d+\.\d+(?:\.\d+)?)',
                                  '\n'.join(block for block in result.stdout.split('Load command')
                                            if 'LC_BUILD_VERSION' in block or 'LC_VERSION_MIN_MACOSX' in block))
            row = {'file': name, 'arch': arch, 'minimum_versions': versions,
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
    report = audit(sys.argv[1])
    output = Path(sys.argv[2]); output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print('Mach-O slices:', len(report['mach_o_slices']), 'incompatible:', len(report['failures']))
    for row in report['failures'][:30]:
        print(json.dumps(row, ensure_ascii=False))
    if '--strict' in sys.argv[3:] and report['status'] != 'PASS':
        raise SystemExit(1)
