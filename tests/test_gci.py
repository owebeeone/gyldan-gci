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
from gyldan_gci import worker
SCRIPTS = Path(gci.__file__).parent


class WorkerResultTests(unittest.TestCase):
    def test_cleanup_failure_overrides_completed_work(self):
        request = {'target': {'name': 'local-cleanup-regression'}}
        encoded = base64.b64encode(json.dumps(request).encode()).decode()
        message = 'cleanup failed after successful work'

        def execute_then_fail_cleanup(request, result):
            try:
                result['status'] = 'passed'
            finally:
                raise RuntimeError(message)

        with mock.patch.object(worker, 'execute', side_effect=execute_then_fail_cleanup), \
                mock.patch.object(sys, 'argv', ['gci_worker.py', encoded]), \
                mock.patch('sys.stdout', new_callable=io.StringIO) as output:
            code = worker.main()

        records = [json.loads(line[len('GCI_RESULT='):]) for line in output.getvalue().splitlines()
                   if line.startswith('GCI_RESULT=')]
        self.assertEqual(code, 1)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['status'], 'failed')
        self.assertEqual(records[0]['error'], message)
        self.assertEqual(records[0]['target'], request['target']['name'])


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

    def test_dependency_bundle_preserves_working_sources_and_exclusions(self):
        dependency = self.root / 'dependency'
        dependency.mkdir()
        subprocess.run(['git', 'init', '-q', str(dependency)], check=True)
        (dependency / 'CMakeLists.txt').write_text('project(dependency)', encoding='utf-8')
        (dependency / 'header.h').write_text('uncommitted header', encoding='utf-8')
        (dependency / 'scratch').mkdir()
        (dependency / 'scratch/secret').write_text('reference only', encoding='utf-8')
        archive = self.root / 'bundle.tar.gz'
        first = gci.snapshot_bundle(self.repo, archive, {'dependency': dependency})
        with tarfile.open(archive) as bundle:
            self.assertEqual(bundle.extractfile('source/_gci_deps/dependency/header.h').read(), b'uncommitted header')
            self.assertNotIn('source/_gci_deps/dependency/scratch/secret', bundle.getnames())
        self.assertEqual(first, gci.snapshot_bundle(self.repo, archive, {'dependency': dependency}))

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


class CollectionTests(unittest.TestCase):
    """Several repositories sent side by side, as they sit in a workspace."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.app = self.make_repo('app', {'CMakeLists.txt': 'project(app)', 'main.cpp': 'uncommitted main'})
        self.lib = self.make_repo('lib', {'CMakeLists.txt': 'project(lib)', 'lib.h': 'uncommitted header',
                                          'scratch/reference.cpp': 'reference only', 'build/output': 'binary'})
        self.docs = self.make_repo('docs', {'README.md': 'no CMake here'})

    def tearDown(self):
        self.temporary.cleanup()

    def make_repo(self, name, files):
        repo = self.root / name
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        for relative, text in files.items():
            path = repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
        return repo

    def test_repositories_sit_side_by_side_under_their_names(self):
        project, members = gci.collection_members([self.app, self.lib, self.docs])
        self.assertEqual(project, 'app')
        archive = self.root / 'collection.tar.gz'
        digest, count = gci.snapshot_collection(project, members, archive)
        with tarfile.open(archive) as bundle:
            names = bundle.getnames()
            self.assertEqual(bundle.extractfile('source/app/main.cpp').read(), b'uncommitted main')
            self.assertEqual(bundle.extractfile('source/lib/lib.h').read(), b'uncommitted header')
            self.assertIn('source/docs/README.md', names)
            self.assertFalse(any('/scratch/' in n or '/build/' in n for n in names))
            self.assertEqual(count, len(names) - 1)
        self.assertEqual(gci.snapshot_collection(project, members, self.root / 'again.tar.gz'), (digest, count))
        # The order the repositories are given in does not change the snapshot.
        _, reordered = gci.collection_members([self.docs, self.lib, self.app], 'app')
        self.assertEqual(gci.snapshot_collection('app', reordered, self.root / 'reordered.tar.gz'), (digest, count))

    def test_only_the_project_needs_a_cmakelists(self):
        project, members = gci.collection_members([self.app, self.docs])
        gci.snapshot_collection(project, members, self.root / 'ok.tar.gz')
        project, members = gci.collection_members([self.app, self.docs], 'docs')
        with self.assertRaises(ValueError):
            gci.snapshot_collection(project, members, self.root / 'bad.tar.gz')

    def test_project_selection_and_refusals(self):
        self.assertEqual(gci.collection_members([self.app, self.lib], 'lib')[0], 'lib')
        with self.assertRaises(ValueError):
            gci.collection_members([self.app, self.lib], 'missing')
        other_app = self.root / 'elsewhere'
        other_app.mkdir()
        same_name = self.make_repo('elsewhere/app', {'CMakeLists.txt': 'project(app)'})
        with self.assertRaises(ValueError):
            gci.collection_members([self.app, same_name])
        nested = self.make_repo('app/vendor', {'CMakeLists.txt': 'project(vendor)'})
        with self.assertRaises(ValueError):
            gci.collection_members([self.app, nested])
        with self.assertRaises(ValueError):
            gci.collection_members([])

    def test_a_collection_has_its_own_cache(self):
        _, single = gci.collection_members([self.app])
        _, pair = gci.collection_members([self.app, self.lib])
        _, three = gci.collection_members([self.app, self.lib, self.docs])
        names = {gci.collection_cache_name('app', single), gci.collection_cache_name('app', pair),
                 gci.collection_cache_name('app', three)}
        self.assertEqual(len(names), 3)
        self.assertEqual(gci.collection_cache_name('app', single), 'app')
        for name in names:
            gci.safe_name(name)

    def test_dependencies_go_under_the_project(self):
        project, members = gci.collection_members([self.app, self.docs])
        archive = self.root / 'with-deps.tar.gz'
        gci.snapshot_collection(project, members, archive, {'lib': self.lib})
        with tarfile.open(archive) as bundle:
            self.assertEqual(bundle.extractfile('source/app/_gci_deps/lib/lib.h').read(), b'uncommitted header')
        with self.assertRaises(ValueError):
            gci.snapshot_collection(project, members, archive, {'docs': self.docs})

    def test_worker_stages_every_repository(self):
        project, members = gci.collection_members([self.app, self.lib])
        archive = self.root / 'collection.tar.gz'
        digest, _ = gci.snapshot_collection(project, members, archive)
        code = (SCRIPTS / 'worker.py').read_text(encoding='utf-8').split("if __name__ == '__main__':")[0]
        code += ('\ncache=Path(sys.argv[1]); cache.mkdir(); source=stage_source(cache,sys.argv[2]); '
                 'print(safe_path(source, sys.argv[3]))\n')
        cache = self.root / 'cache'
        with archive.open('rb') as source:
            result = subprocess.run([sys.executable, '-c', code, str(cache), digest, project], stdin=source,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual((cache / 'source/lib/lib.h').read_text(encoding='utf-8'), 'uncommitted header')
        self.assertTrue((cache / 'source/app/CMakeLists.txt').is_file())
        self.assertEqual(Path(result.stdout.decode().strip().splitlines()[-1]), (cache / 'source/app').resolve())

    def run_main(self, argv):
        config = {'reports': str(self.root / 'reports'), 'platforms': {'a': {
            'transport': 'local', 'environment': {
                'system': 'Linux', 'host_arch': 'x86_64', 'target_arch': 'x86_64', 'generator': 'Ninja',
                'compiler': {'id': 'GNU', 'cxx': '/usr/bin/g++', 'major': 14}}}}}
        requests = []
        def run(target, worker, request, *args):
            requests.append(request)
            return {'target': target['name'], 'status': 'passed'}
        with mock.patch.object(sys, 'argv', ['gyldan-gci', *argv]), \
                mock.patch.object(gci, 'read_config', return_value=config), \
                mock.patch.object(gci, 'run_target', side_effect=run), mock.patch('sys.stdout', new_callable=io.StringIO):
            code = gci.main()
        return code, requests

    def test_main_sends_a_collection_and_names_the_project(self):
        code, requests = self.run_main(['--repo', str(self.lib), '--repo', str(self.app), '--project', 'app'])
        self.assertEqual(code, 0)
        self.assertEqual(requests[0]['project'], 'app')
        self.assertTrue(requests[0]['repository'].startswith('app.with-'))
        summary = json.loads(next((self.root / 'reports').glob('*/summary.json')).read_text())
        self.assertEqual(summary['members'], ['app', 'lib'])
        self.assertEqual(summary['project'], 'app')

    def test_main_with_one_repository_is_unchanged(self):
        code, requests = self.run_main(['--repo', str(self.app)])
        self.assertEqual(code, 0)
        self.assertNotIn('project', requests[0])
        self.assertEqual(requests[0]['repository'], 'app')
        archive = self.root / 'single.tar.gz'
        self.assertEqual(requests[0]['snapshot'], gci.snapshot(self.app, archive)[0])

    def test_project_needs_a_collection(self):
        with mock.patch('sys.stderr', new_callable=io.StringIO):
            with self.assertRaises(ValueError):
                self.run_main(['--repo', str(self.app), '--project', 'app'])


if __name__ == '__main__':
    unittest.main()
