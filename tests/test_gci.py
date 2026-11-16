"""Controller/worker regression tests. No network or C++ compiler required."""
from __future__ import annotations

import base64
import gzip
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock

from gyldan_gci import cli as gci
SCRIPTS = Path(gci.__file__).parent


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.repo = self.root / 'source repo'
        self.repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        (self.repo / 'CMakeLists.txt').write_text('project(example)', encoding='utf-8')
        (self.repo / '.gitignore').write_text('ignored.txt\n', encoding='utf-8')
        (self.repo / 'ignored.txt').write_text('private', encoding='utf-8')
        (self.repo / 'scratch').mkdir()
        (self.repo / 'scratch/reference.cpp').write_text('reference', encoding='utf-8')
        (self.repo / 'build').mkdir()
        (self.repo / 'build/output').write_text('binary', encoding='utf-8')
        (self.repo / 'tracked.txt').write_text('old', encoding='utf-8')
        (self.repo / 'deleted.txt').write_text('remove me', encoding='utf-8')
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        (self.repo / 'tracked.txt').write_text('uncommitted', encoding='utf-8')
        (self.repo / 'deleted.txt').unlink()
        (self.repo / 'new file.txt').write_text('untracked', encoding='utf-8')

    def tearDown(self):
        self.temporary.cleanup()

    def test_snapshot_captures_working_bytes_and_excludes_generated_and_scratch(self):
        archive = self.root / 'source.tar.gz'
        digest, count = gci.snapshot(self.repo, archive)
        with tarfile.open(archive) as stream:
            names = stream.getnames()
            self.assertIn('source/new file.txt', names)
            self.assertEqual(stream.extractfile('source/tracked.txt').read(), b'uncommitted')
            self.assertNotIn('source/deleted.txt', names)
            self.assertNotIn('source/ignored.txt', names)
            self.assertFalse(any('/scratch/' in n or '/build/' in n for n in names))
            self.assertEqual(count, len(names) - 1)
        other = self.root / 'repeat.tar.gz'
        self.assertEqual(gci.snapshot(self.repo, other), (digest, count))
        self.assertEqual(archive.read_bytes(), other.read_bytes())

    def test_worker_sync_preserves_unchanged_files_and_removes_deleted_files(self):
        worker_source = (SCRIPTS / 'worker.py').read_text(encoding='utf-8')
        # Execute stage_source without running the command-line entry point.
        module_source = worker_source.split("if __name__ == '__main__':")[0]
        harness = module_source + '\n' + (
            "cache=Path(sys.argv[1]); cache.mkdir(exist_ok=True); "
            "stage_source(cache,sys.argv[2])\n")
        archive = self.root / 'source.tar.gz'
        digest, _ = gci.snapshot(self.repo, archive)
        cache = self.root / 'cache'
        def sync():
            with archive.open('rb') as source:
                return subprocess.run([sys.executable, '-c', harness, str(cache), digest],
                                      stdin=source, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        result = sync()
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        unchanged = cache / 'source/tracked.txt'
        timestamp = unchanged.stat().st_mtime_ns
        (self.repo / 'new file.txt').unlink()
        digest, _ = gci.snapshot(self.repo, archive)
        result = sync()
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(unchanged.stat().st_mtime_ns, timestamp)
        self.assertFalse((cache / 'source/new file.txt').exists())

    def test_worker_rejects_tampered_payload_before_updating_source(self):
        archive = self.root / 'source.tar.gz'
        digest, _ = gci.snapshot(self.repo, archive)
        entries = []
        with tarfile.open(archive) as incoming:
            for member in incoming:
                data = incoming.extractfile(member).read()
                if member.name == 'source/tracked.txt':
                    data = b'tampered'
                entries.append((member.name, data))
        with tarfile.open(archive, 'w:gz') as outgoing:
            for name, data in entries:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                outgoing.addfile(info, io.BytesIO(data))
        code = (SCRIPTS / 'worker.py').read_text(encoding='utf-8').split("if __name__ == '__main__':")[0]
        code += '\ncache=Path(sys.argv[1]); cache.mkdir(); stage_source(cache,sys.argv[2])\n'
        cache = self.root / 'cache'
        with archive.open('rb') as source:
            result = subprocess.run([sys.executable, '-c', code, str(cache), digest], stdin=source,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((cache / 'source').exists())

    def test_unsafe_remote_host_is_rejected(self):
        with self.assertRaises(ValueError):
            gci.launch_command({'host': '-oProxyCommand=bad'}, b'pass', {})

    def test_platform_resolution_selects_explicit_toolchain_and_separate_login(self):
        config = {'platforms': {'rpi': {
            'host': 'pi.example', 'login': {'user': 'builder', 'port': 2222},
            'environment': {'system': 'Linux', 'host_arch': 'aarch64', 'target_arch': 'aarch64',
                            'generator': 'Unix Makefiles',
                            'compiler': {'id': 'GNU', 'cxx': '/usr/bin/g++-14', 'major': 14}}
        }}}
        target = gci.resolved_targets(config, ['rpi'])['rpi']
        self.assertIn('-DCMAKE_CXX_COMPILER=/usr/bin/g++-14', target['configure_args'])
        self.assertEqual(target['expect']['compiler_major'], 14)
        command = gci.launch_command(target, b'pass', {})
        self.assertIn('builder', command)
        self.assertIn('2222', command)
        self.assertIn('pi.example', command)
        self.assertLess(len(command[-1]), 8192)

    def test_parallel_and_sequential_modes(self):
        for sequential, expected_peak in ((False, 2), (True, 1)):
            reports = self.root / ('sequential' if sequential else 'parallel')
            config = {'reports': str(reports), 'platforms': {
                'a': {'transport': 'local'}, 'b': {'transport': 'local'}}}
            active, peak = 0, 0
            lock = threading.Lock()
            def run(target, *args):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.05)
                with lock:
                    active -= 1
                return {'target': target['name'], 'status': 'passed'}
            argv = ['gyldan-gci', 'probe', '--platforms', 'a,b',
                    '--sequential' if sequential else '--parallel']
            with mock.patch.object(sys, 'argv', argv), mock.patch.object(gci, 'read_config', return_value=config), \
                    mock.patch.object(gci, 'run_target', side_effect=run), mock.patch('sys.stdout', new_callable=io.StringIO):
                self.assertEqual(gci.main(), 0)
            self.assertEqual(peak, expected_peak)

    def test_failed_platform_does_not_hide_other_results(self):
        config = {'reports': str(self.root/'reports'), 'platforms': {
            'a': {'transport': 'local'}, 'b': {'transport': 'local'}}}
        def run(target, *args):
            return {'target': target['name'], 'status': 'failed' if target['name'] == 'a' else 'passed'}
        with mock.patch.object(sys, 'argv', ['gyldan-gci', 'probe']), \
                mock.patch.object(gci, 'read_config', return_value=config), \
                mock.patch.object(gci, 'run_target', side_effect=run), mock.patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(gci.main(), 1)
        summary = json.loads(next((self.root/'reports').glob('*/summary.json')).read_text())
        self.assertEqual(len(summary['results']), 2)

    def test_execution_flags_are_mutually_exclusive(self):
        with mock.patch.object(sys, 'argv', ['gyldan-gci', '--parallel', '--sequential']), \
                mock.patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit) as caught:
            gci.main()
        self.assertEqual(caught.exception.code, 2)


if __name__ == '__main__':
    unittest.main()
