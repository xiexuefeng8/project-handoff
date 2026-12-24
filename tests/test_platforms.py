"""Portable packet tests, including a native PowerShell round trip on Windows."""
import errno
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

script = Path(__file__).resolve().parents[1] / 'scripts/handoff.py'
spec = importlib.util.spec_from_file_location('handoff', script)
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


class PlatformTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()

    def test_private_bytes_and_no_overwrite(self):
        target = self.home / "中文 ' $text"
        app.write_private(target, '你好\nline two\n')
        with self.assertRaises(OSError):
            app.write_private(target, 'changed')
        self.assertEqual(target.read_bytes(), '你好\nline two\n'.encode())

    def test_windows_quotes_metacharacters(self):
        actual = app.verify_command("O'Brien/$app", 'A & (B)', "C:/Program Files/python.exe", True)
        self.assertEqual(actual, "& 'C:/Program Files/python.exe' '-X' 'utf8' '-B' 'O''Brien/$app' 'verify' '--bundle' 'A & (B)'")

    def test_lock_released_after_failure_or_contention(self):
        with self.assertRaisesRegex(ValueError, 'Another checkpoint'):
            with app.store_lock(self.home):
                with app.store_lock(self.home):
                    self.fail('second writer should be blocked')
        with app.store_lock(self.home):
            pass

    def test_byte_lock_without_reading_contended_byte(self):
        api = mock.Mock(LK_NBLCK=2, LK_UNLCK=0)
        with mock.patch.dict(sys.modules, msvcrt=api), mock.patch.object(app.os, 'name', 'nt'), mock.patch.object(
                app.stat, 'IO_REPARSE_TAG_MOUNT_POINT', 0xa0000003, create=True):
            with app.store_lock(self.home):
                pass
            self.assertEqual([c.args[1:] for c in api.locking.call_args_list], [(2, 1), (0, 1)])
            api.locking.side_effect = OSError(errno.EACCES, 'locked')
            with self.assertRaisesRegex(ValueError, 'Another checkpoint'):
                with app.store_lock(self.home):
                    self.fail('double writer')

    def test_full_roundtrip_with_bom_and_spaces(self):
        project = self.home / '项目 (演示)'
        project.mkdir()
        draft = self.home / 'packet.json'
        store = self.home / "交接 O'Brien & $env"
        def cli(*args, code=0):
            run = subprocess.run([sys.executable, '-B', str(script), *map(str, args)],
                                 capture_output=True, timeout=30)
            self.assertEqual(run.returncode, code, run.stderr + run.stdout)
            return json.loads(run.stdout)
        cli('template', '--project', project, '--output', draft)
        packet = json.loads(draft.read_bytes())
        packet.update(objective='试用', source='测试', next_steps=['下一步'], verification=['未测试'])
        draft.write_text(json.dumps(packet, ensure_ascii=False), encoding='utf-8-sig')
        file = project / '数据.txt'
        file.write_bytes(b'one\r\n')
        def save():
            return cli('save', '--packet', draft, '--store', store, '--file', file)
        first = save()
        saved = save()
        self.assertNotEqual(first['bundle'], saved['bundle'])
        latest = cli('latest', '--project', project, '--store', store)
        self.assertEqual(latest['bundle'], saved['bundle'])
        self.assertEqual(cli('verify', '--bundle', saved['bundle'])['integrity'], 'ok')
        if os.name == 'nt':
            run = subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',
                                  saved['verify_command'] + '; exit $LASTEXITCODE'], capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
        file.write_bytes(b'two')
        self.assertTrue(cli('verify', '--bundle', saved['bundle'], code=2)['changes'])
