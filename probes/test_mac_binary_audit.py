"""Регрессия: версия ld и SDK не является минимальной версией macOS."""
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('mac_audit', Path(__file__).with_name('mac-binary-audit.py'))
audit_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit_module)


def commands(minimum='12.0'):
    return f'''Load command 1
      cmd LC_BUILD_VERSION
  cmdsize 32
 platform 1
    minos {minimum}
      sdk 26.0
   ntools 1
     tool 3
  version 1230.1
Load command 2
      cmd LC_ID_DYLIB
  current version 999.0.0
'''


class DeploymentAuditTests(unittest.TestCase):
    def test_build_version_ignores_sdk_and_linker(self):
        self.assertEqual(audit_module.deployment_versions(commands()), ['12.0'])

    def test_legacy_version_ignores_dylib_version(self):
        text = '''Load command 1
      cmd LC_VERSION_MIN_MACOSX
  cmdsize 16
  version 10.15
      sdk 12.3
Load command 2
      cmd LC_ID_DYLIB
  current version 999.0.0
'''
        self.assertEqual(audit_module.deployment_versions(text), ['10.15'])

    def test_no_deployment_evidence_is_not_inferred_from_sdk(self):
        self.assertEqual(audit_module.deployment_versions('Load command 1\n cmd LC_BUILD_VERSION\n sdk 12.0\n version 1230.1\n'), [])

    def run_audit(self, minimum, signed=False, runtime_arch=None, extra_commands='', vtool_code=0):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'native').write_bytes(bytes.fromhex('cffaedfe'))
            def run(args, **kwargs):
                if args[0] == 'lipo':
                    text = 'x86_64 arm64\n'
                elif args[0] == 'codesign':
                    arch = args[args.index('--arch') + 1] if '--arch' in args else None
                    text = 'CodeDirectory flags=' + ('0x10002(runtime)' if arch == runtime_arch and runtime_arch else '0x2(adhoc)')
                elif '-l' in args:
                    text = commands('12.0' if args[2] == 'x86_64' else minimum) + extra_commands
                elif '-L' in args:
                    text = 'native:\n /usr/lib/libSystem.B.dylib (compatibility version 1.0.0)\n'
                else:
                    text = commands(minimum)
                return subprocess.CompletedProcess(args, vtool_code if args[0] == 'xcrun' else 0, text, '')
            with patch.object(audit_module.subprocess, 'run', side_effect=run):
                return audit_module.audit(folder, signed=signed)

    def test_dependency_ids_are_not_loaded_paths(self):
        text = '''Load command 1
 cmd LC_ID_DYLIB
 name /build-machine/library.dylib (offset 24)
Load command 2
 cmd LC_LOAD_DYLIB
 name @loader_path/library.dylib (offset 24)
Load command 3
 cmd LC_RPATH
 path @executable_path/../Frameworks (offset 12)
'''
        self.assertEqual(audit_module.linked_paths(text), [
            {'command': 'LC_LOAD_DYLIB', 'path': '@loader_path/library.dylib'},
            {'command': 'LC_RPATH', 'path': '@executable_path/../Frameworks'},
        ])

    def test_packaged_dependency_paths_fail_closed(self):
        for value in ('/build-machine/lib.dylib', 'lib.dylib', None):
            with self.subTest(value=value):
                extra = '\nLoad command 3\n cmd LC_LOAD_DYLIB\n'
                if value is not None:
                    extra += ' name ' + value + ' (offset 24)\n'
                result = self.run_audit('12.0', signed=True, extra_commands=extra)
                self.assertEqual(result['status'], 'FAIL')
                self.assertTrue(all(row['error'] == 'NONPORTABLE_DYLIB_PATH' for row in result['failures']))
        for value in ('/usr/lib/libSystem.B.dylib', '/System/Library/Frameworks/CoreAudio.framework/CoreAudio',
                      '@loader_path/lib.dylib', '@executable_path/_internal/lib.dylib', '@rpath/lib.dylib'):
            with self.subTest(value=value):
                extra = '\nLoad command 3\n cmd LC_LOAD_DYLIB\n name ' + value + ' (offset 24)\n'
                self.assertEqual(self.run_audit('12.0', signed=True, extra_commands=extra)['status'], 'PASS')

    def test_relative_rpath_root_is_valid_but_not_bare_dependency(self):
        for value in ('@loader_path', '@executable_path'):
            with self.subTest(value=value):
                rpath = '\nLoad command 3\n cmd LC_RPATH\n path ' + value + ' (offset 12)\n'
                self.assertEqual(self.run_audit('12.0', signed=True, extra_commands=rpath)['status'], 'PASS')
                dependency = '\nLoad command 3\n cmd LC_LOAD_DYLIB\n name ' + value + ' (offset 24)\n'
                self.assertEqual(self.run_audit('12.0', signed=True, extra_commands=dependency)['status'], 'FAIL')

    def test_absolute_compiler_rpath_is_rejected(self):
        extra = '\nLoad command 3\n cmd LC_RPATH\n path /opt/compiler/lib (offset 12)\n'
        result = self.run_audit('12.0', signed=True, extra_commands=extra)
        self.assertEqual(result['status'], 'FAIL')
        self.assertTrue(all(row['error'] == 'NONPORTABLE_DYLIB_PATH' for row in result['failures']))

    def test_packaged_vtool_failure_is_not_ignored(self):
        result = self.run_audit('12.0', signed=True, vtool_code=1)
        self.assertEqual(result['status'], 'FAIL')
        self.assertTrue(all(row['error'] == 'VTOOL_EVIDENCE_MISMATCH' for row in result['failures']))

    def test_signature_is_checked_for_each_universal_slice(self):
        self.assertEqual(self.run_audit('12.0', signed=True)['status'], 'PASS')
        result = self.run_audit('12.0', signed=True, runtime_arch='arm64')
        self.assertEqual(result['failures'], [{'file': 'native', 'arch': 'arm64', 'error': 'HARDENED_RUNTIME_ENABLED'}])

    def test_all_universal_slices_pass_only_for_compatible_os(self):
        result = self.run_audit('12.0')
        self.assertEqual(result['status'], 'PASS')
        self.assertEqual(len(result['mach_o_slices']), 2)
        self.assertIn('version 1230.1', result['mach_o_slices'][0]['otool_load_commands'])

    def test_newer_os_in_second_slice_fails(self):
        for minimum in ('12.1', '12.0.1', '13.0', '14.0'):
            with self.subTest(minimum=minimum):
                result = self.run_audit(minimum)
                self.assertEqual(result['status'], 'FAIL')
                self.assertEqual(result['failures'], [{'file': 'native', 'arch': 'arm64', 'minos': minimum}])


if __name__ == '__main__':
    unittest.main()
