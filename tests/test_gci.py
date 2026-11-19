"""Controller/worker regression tests. A local GNU compiler check is optional."""
from __future__ import annotations

import base64
from contextlib import nullcontext
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import platform
import shutil
import struct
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


def stage_archive(cache, archive, digest, *project):
    # Load the standalone worker without putting its source on the command line.
    code = """
import runpy
import sys
from pathlib import Path

worker = runpy.run_path(sys.argv[1])
cache = Path(sys.argv[2])
cache.mkdir(exist_ok=True)
source = worker['stage_source'](cache, sys.argv[3])
if len(sys.argv) > 4:
    print(worker['safe_path'](source, sys.argv[4]))
"""
    with archive.open('rb') as source:
        return subprocess.run([sys.executable, '-c', code, worker.__file__, str(cache), digest, *project],
                              stdin=source, capture_output=True)


class WorkerResultTests(unittest.TestCase):
    def test_empty_test_presets_stop_the_worker_before_commands(self):
        request = {'action': 'test', 'target': {'name': 'empty', 'presets': []}}
        with mock.patch.object(worker, 'command') as command:
            with self.assertRaisesRegex(ValueError, 'empty needs a nonempty presets list'):
                worker.execute(request, {})
        command.assert_not_called()

    def test_one_build_runs_each_named_environment_even_after_a_fixture_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            names = ('xfs', 'unmounted', 'btrfs')
            for name in names:
                (root / name).mkdir()
            request = {'action': 'test', 'repository': 'fixture', 'snapshot': 'test',
                       'target': {'name': 'pi', 'cache': directory, 'presets': ['debug'],
                                  'test_environments': {
                                      name: {'fixture_root': str(root / name),
                                             'filesystem': 'btrfs' if name == 'unmounted' else name}
                                      for name in names}}}
            for mismatch in (True, False):
                with self.subTest(mismatch=mismatch):
                    result = {}
                    filesystems = ['xfs', 'ext4' if mismatch else 'btrfs', 'btrfs']
                    with mock.patch.object(worker, 'stage_source', return_value=root), \
                            mock.patch.object(worker, 'compiler_metadata', return_value={}), \
                            mock.patch.object(worker, 'verify_environment'), \
                            mock.patch.object(worker, 'mount_info', side_effect=filesystems), \
                            mock.patch.object(worker, 'emit'), mock.patch.object(worker, 'command') as run:
                        worker.execute(request, result)
                    calls = run.call_args_list
                    self.assertEqual(sum('--build' in call.args[0] for call in calls), 1)
                    tests = [call for call in calls if '--test-dir' in call.args[0]]
                    tested_names = [name for name in names if not mismatch or name != 'unmounted']
                    self.assertEqual([Path(call.args[0][-1]).name for call in tests],
                                     ['gci-tests-' + name + '.xml' for name in tested_names])
                    self.assertEqual([Path(call.args[2]['TMPDIR']).parent for call in tests],
                                     [root / name for name in tested_names])
                    statuses = ['passed', 'failed' if mismatch else 'passed', 'passed']
                    self.assertEqual(
                        [row['status'] for row in result['presets'][0]['test_environments']], statuses)
                    self.assertEqual(result['status'], 'failed' if mismatch else 'passed')
                    self.assertEqual(sum('--install' in call.args[0] for call in calls),
                                     0 if mismatch else 1)

    def test_missing_build_mount_refuses_to_create_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / 'cache'
            target = {'name': 'pi', 'cache': str(cache), 'build_mount': str(root)}
            request = {'action': 'test', 'repository': 'fixture', 'target': target}
            with mock.patch.object(worker, 'mount_info', return_value='/'), \
                    mock.patch.object(worker, 'emit'), mock.patch.object(worker, 'command'):
                with self.assertRaisesRegex(ValueError, 'non-system mount'):
                    worker.execute(request, {})
            self.assertFalse(cache.exists())

    def test_build_storage_checks_effective_mount_before_creating_destinations(self):
        for nested in ('cache', 'scratch', None):
            with self.subTest(nested=nested), tempfile.TemporaryDirectory() as directory:
                mount = Path(directory).resolve()
                cache = mount / 'cache'
                scratch = cache / 'tmp'
                submount = None
                if nested is not None:
                    submount = cache if nested == 'cache' else scratch
                    submount.mkdir(parents=True)
                request = {'action': 'test', 'repository': 'fixture', 'snapshot': 'test',
                           'target': {'name': 'pi', 'cache': str(cache),
                                      'build_mount': str(mount), 'presets': ['debug']}}

                def mounted(path, columns, env, deadline):
                    if columns == 'MAJ:MIN':
                        return '8:1' if Path(path) == mount else '8:0'
                    existing = Path(path)
                    self.assertTrue(existing.exists())
                    if submount is not None and existing.is_relative_to(submount):
                        return str(submount)
                    return str(mount)

                result = {}
                with mock.patch.object(worker, 'mount_info', side_effect=mounted), \
                        mock.patch.object(worker, 'build_slot', return_value=nullcontext()), \
                        mock.patch.object(worker, 'stage_source', return_value=mount) as stage, \
                        mock.patch.object(worker, 'compiler_metadata', return_value={}), \
                        mock.patch.object(worker, 'verify_environment'), \
                        mock.patch.object(worker, 'emit'), mock.patch.object(worker, 'command') as run:
                    if submount is None:
                        worker.execute(request, result)
                        self.assertEqual(result['status'], 'passed')
                        build = next(call for call in run.call_args_list if '--build' in call.args[0])
                        self.assertEqual(build.args[2]['TMPDIR'], str(scratch))
                    else:
                        with self.assertRaisesRegex(ValueError, 'Build storage is on a different mount'):
                            worker.execute(request, result)
                        stage.assert_not_called()
                        self.assertFalse((cache / 'fixture').exists())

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


class CompilerTargetTests(unittest.TestCase):
    def compiler_fixture(self, root):
        compiler = root / 'CMakeFiles' / '3.25'
        compiler.mkdir(parents=True)
        (compiler / 'CMakeCXXCompiler.cmake').write_text(
            'set(CMAKE_CXX_COMPILER "/usr/bin/g++")\n'
            'set(CMAKE_CXX_COMPILER_ID "GNU")\n'
            'set(CMAKE_CXX_COMPILER_VERSION "12.2")\n', encoding='utf-8')
        (compiler / 'CMakeSystem.cmake').write_text(
            'set(CMAKE_SYSTEM_PROCESSOR "x86_64")\n', encoding='utf-8')
        (root / 'CMakeCache.txt').write_text('CMAKE_GENERATOR:INTERNAL=Unix Makefiles\n',
                                            encoding='utf-8')
        return compiler / 'CMakeDetermineCompilerABI_CXX.bin'

    def test_gnu_target_uses_elf_abi_instead_of_host_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact = self.compiler_fixture(root)
            elf32 = bytearray(52)
            elf32[:6] = b'\x7fELF\x01\x01'
            for machine, arch in ((3, 'x86'), (62, 'x86_64-x32')):
                with self.subTest(arch=arch):
                    struct.pack_into('<H', elf32, 18, machine)
                    artifact.write_bytes(elf32)
                    metadata = worker.compiler_metadata(root)
                    self.assertEqual(metadata['system_processor'], 'x86_64')
                    self.assertEqual(metadata['target_arch'], arch)
                    self.assertEqual(metadata['target_pointer_bits'], {arch: 32})
                    with self.assertRaisesRegex(ValueError, 'expected x86_64, got ' + arch):
                        worker.verify_environment(metadata, {'target_arch': 'x86_64'})

    def test_missing_compiler_abi_has_no_host_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.compiler_fixture(root)
            with self.assertRaisesRegex(ValueError, r'Cannot determine C\+\+ target architecture'):
                worker.compiler_metadata(root)

    def test_universal_mach_requires_both_compiled_slices(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact = self.compiler_fixture(root)
            slices = [(0x01000007, 3), (0x0100000c, 0)]
            mach_header = [struct.pack('<III20x', 0xfeedfacf, cpu, subtype) for cpu, subtype in slices]
            fat_header = struct.pack('>II', 0xcafebabe, len(slices))
            fat_header += b''.join(struct.pack('>IIIII', cpu, subtype, 48 + index * 32, 32, 0)
                                   for index, (cpu, subtype) in enumerate(slices))
            artifact.write_bytes(fat_header + b''.join(mach_header))
            metadata = worker.compiler_metadata(root)
            self.assertEqual(metadata['target_pointer_bits'], {'arm64': 64, 'x86_64': 64})
            worker.verify_environment(metadata, {'target_arch': 'x64;aarch64'})
            with self.assertRaisesRegex(ValueError, 'CI environment mismatch for target_arch'):
                worker.verify_environment(metadata, {'target_arch': 'arm64'})

    def test_pe_machine_with_optional_header_width(self):
        pe = bytearray(128)
        pe[:2] = b'MZ'
        struct.pack_into('<I', pe, 0x3c, 64)
        pe[64:68] = b'PE\0\0'
        struct.pack_into('<H', pe, 68, 0xaa64)
        struct.pack_into('<H', pe, 88, 0x20b)
        self.assertEqual(worker.artifact_targets(pe), {('arm64', 64)})
        struct.pack_into('<H', pe, 88, 0x10b)
        with self.assertRaisesRegex(ValueError, 'machine and pointer width disagree'):
            worker.artifact_targets(pe)

    def test_multi_config_build_uses_same_configuration_for_compiler_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source'
            request = {'action': 'test', 'repository': 'fixture', 'snapshot': 'test',
                       'target': {'name': 'windows', 'cache': directory, 'presets': ['custom'],
                                  'environment': {'generator': 'Visual Studio 17 2022'},
                                  'configurations': {'custom': 'RelWithDebInfo'}, 'install': False}}
            metadata = {'CMAKE_CXX_COMPILER_ID': 'MSVC', 'CMAKE_CXX_COMPILER_VERSION': '19.44',
                        'CMAKE_CXX_COMPILER': 'cl.exe', 'target_arch': 'x86_64'}
            result = {}
            with mock.patch.object(worker, 'stage_source', return_value=source), \
                    mock.patch.object(worker, 'compiler_metadata', return_value=metadata), \
                    mock.patch.object(worker, 'emit'), mock.patch.object(worker, 'command') as run:
                worker.execute(request, result)
            configure, build = (run.call_args_list[index].args[0] for index in (2, 3))
            self.assertIn('-DCMAKE_TRY_COMPILE_CONFIGURATION=RelWithDebInfo', configure)
            self.assertEqual(build[build.index('--config') + 1], 'RelWithDebInfo')
            self.assertEqual(result['status'], 'passed')

    @unittest.skipUnless(platform.system() == 'Linux' and platform.machine() == 'x86_64'
                         and shutil.which('cmake') and shutil.which('g++') and shutil.which('make'),
                         'requires Linux x86_64 with CMake, GNU C++ and Make')
    def test_real_gnu_32_bit_compiler_probe_on_64_bit_host(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'CMakeLists.txt').write_text(
                'cmake_minimum_required(VERSION 3.25)\nproject(Abi LANGUAGES CXX)\n', encoding='utf-8')
            # A static try-compile needs no 32-bit runtime linker or libraries.
            build = root / 'build'
            result = subprocess.run(
                ['cmake', '-G', 'Unix Makefiles', '-S', str(root), '-B', str(build),
                 '-DCMAKE_CXX_COMPILER=' + shutil.which('g++'),
                 '-DCMAKE_CXX_FLAGS=-m32', '-DCMAKE_TRY_COMPILE_TARGET_TYPE=STATIC_LIBRARY'],
                capture_output=True, text=True, timeout=60)
            if result.returncode:
                self.skipTest('GNU C++ cannot configure a 32-bit static ABI probe: ' + result.stderr)
            metadata = worker.compiler_metadata(build)
            self.assertEqual(metadata['system_processor'], 'x86_64')
            worker.verify_environment(metadata, {'target_arch': 'x86'})
            with self.assertRaisesRegex(ValueError, 'expected x86_64, got x86'):
                worker.verify_environment(metadata, {'target_arch': 'x86_64'})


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
        archive = self.root / 'source.tar.gz'
        digest, _ = gci.snapshot(self.repo, archive)
        cache = self.root / 'cache'
        result = stage_archive(cache, archive, digest)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        unchanged = cache / 'source/tracked.txt'
        timestamp = unchanged.stat().st_mtime_ns
        (self.repo / 'new file.txt').unlink()
        digest, _ = gci.snapshot(self.repo, archive)
        result = stage_archive(cache, archive, digest)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(unchanged.stat().st_mtime_ns, timestamp)
        self.assertFalse((cache / 'source/new file.txt').exists())

    def test_worker_retry_removes_files_claimed_before_an_interruption(self):
        archive = self.root / 'source.tar.gz'
        cache = self.root / 'cache'
        cache.mkdir()
        orphan = cache / 'source/partial.cpp'

        def sync():
            digest, _ = gci.snapshot(self.repo, archive)
            with archive.open('rb') as source, mock.patch.object(
                worker.sys, 'stdin', mock.Mock(buffer=source)
            ):
                return worker.stage_source(cache, digest)

        source = sync()
        untouched = source / 'tracked.txt'
        timestamp = untouched.stat().st_mtime_ns
        extra = self.repo / orphan.name
        extra.write_text('int partial;', encoding='utf-8')
        replace = os.replace

        def interrupt_after_move(old, new):
            replace(old, new)
            if Path(new) == orphan:
                raise OSError('interrupted source update')

        with mock.patch.object(worker.os, 'replace', side_effect=interrupt_after_move):
            with self.assertRaisesRegex(OSError, 'interrupted source update'):
                sync()
        self.assertTrue(orphan.is_file())
        extra.unlink()
        sync()
        self.assertFalse(orphan.exists())
        self.assertEqual(untouched.stat().st_mtime_ns, timestamp)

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
        cache = self.root / 'cache'
        result = stage_archive(cache, archive, digest)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((cache / 'source').exists())

    def stage_payloads(self, cache, payloads):
        archive = io.BytesIO()
        manifest = {name: {'sha256': hashlib.sha256(data).hexdigest(), 'mode': 0o644}
                    for name, data in payloads.items()}
        canonical = json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()
        with tarfile.open(fileobj=archive, mode='w:gz') as stream:
            entries = [('source/' + name, data) for name, data in payloads.items()]
            entries.append(('manifest.json', canonical))
            for name, data in entries:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                stream.addfile(info, io.BytesIO(data))
        archive.seek(0)
        digest = hashlib.sha256(canonical).hexdigest()
        with mock.patch.object(worker.sys, 'stdin', mock.Mock(buffer=archive)):
            return worker.stage_source(cache, digest)

    def test_worker_uses_staging_filesystem_to_validate_distinct_path_names(self):
        (self.root / 'CaseCheck').touch()
        insensitive = (self.root / 'casecheck').exists()
        for names in (('include/Header.h', 'include/header.h'),
                      ('Assets/front.txt', 'assets/back.txt')):
            with self.subTest(names=names), tempfile.TemporaryDirectory(dir=self.root) as directory:
                cache = Path(directory)
                retained = Path(names[0]).parent
                prior = {'notes.txt': b'prior notes', (retained / 'old.txt').as_posix(): b'old'}
                source = self.stage_payloads(cache, prior)
                directory_id = (source / retained).stat().st_ino
                manifest = cache / 'manifest.json'
                prior_manifest = manifest.read_bytes()
                payloads = dict(zip(names, (b'first', b'second')))
                if insensitive:
                    with self.assertRaisesRegex(ValueError, 'Colliding snapshot path'):
                        self.stage_payloads(cache, payloads)
                    self.assertEqual(manifest.read_bytes(), prior_manifest)
                else:
                    self.stage_payloads(cache, payloads)
                    self.assertEqual((source / retained).stat().st_ino, directory_id)
                self.assertEqual(
                    {path.relative_to(source).as_posix(): path.read_bytes()
                     for path in source.rglob('*') if path.is_file()},
                    prior if insensitive else payloads)

    def test_worker_checks_warm_destination_policies_before_refresh(self):
        (self.root / 'CaseCheck').touch()
        if (self.root / 'casecheck').exists():
            self.skipTest('Needs case-sensitive staging')
        for parent, names in (
                ('.', ('Header.h', 'header.h')),
                ('include', ('include/Header.h', 'include/header.h')),
                ('include', ('include/new/Assets/front.txt', 'include/new/assets/back.txt'))):
            with self.subTest(parent=parent, names=names), tempfile.TemporaryDirectory(dir=self.root) as directory:
                cache = Path(directory)
                prior = {(Path(parent) / 'old.txt').as_posix(): b'prior content'}
                source = self.stage_payloads(cache, prior)
                live_parent = source / parent
                manifest = cache / 'manifest.json'
                prior_manifest = manifest.read_bytes()
                open_path, make_directory = Path.open, Path.mkdir

                def lookup(path):
                    # Model one destination directory whose new children
                    # inherit case-insensitive lookup, unlike staging.
                    if path.is_relative_to(live_parent):
                        parts = path.relative_to(live_parent).parts
                        if parts and parts[0].startswith('.gci-path-check-'):
                            return live_parent.joinpath(parts[0], *(name.lower() for name in parts[1:]))
                    return path

                with mock.patch.object(Path, 'open', lambda path, *a, **kw: open_path(lookup(path), *a, **kw)), \
                        mock.patch.object(Path, 'mkdir',
                                          lambda path, *a, **kw: make_directory(lookup(path), *a, **kw)):
                    with self.assertRaisesRegex(ValueError, 'Colliding snapshot path in source cache'):
                        self.stage_payloads(cache, dict(zip(names, (b'first', b'second'))))
                self.assertEqual(manifest.read_bytes(), prior_manifest)
                self.assertEqual([item.name for item in live_parent.iterdir()], ['old.txt'])
                self.assertEqual((live_parent / 'old.txt').read_bytes(), b'prior content')

    def test_worker_can_change_a_cached_path_between_file_and_directory(self):
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            cache = Path(directory)
            source = self.stage_payloads(cache, {'include': b'original file'})
            self.stage_payloads(cache, {'include/header.h': b'header content'})
            self.assertEqual((source / 'include/header.h').read_bytes(), b'header content')
            self.stage_payloads(cache, {'include': b'replacement file'})
            self.assertEqual((source / 'include').read_bytes(), b'replacement file')

    def test_worker_warm_rename_matches_cold_source_spelling(self):
        warm, cold = self.root / 'warm', self.root / 'cold'
        warm.mkdir()
        cold.mkdir()
        retained = {'include/Kept/MixedCase.h': b'kept'}
        source = self.stage_payloads(warm, retained | {
            'include/Widget/Stable.h': b'unchanged bytes',
            'include/Widget/Nested/Stale.h': b'removed',
        })
        sibling = source / 'include/Kept/MixedCase.h'
        timestamp = sibling.stat().st_mtime_ns
        payloads = retained | {
            'include/widget/Stable.h': b'unchanged bytes',
            'include/widget/nested/New.h': b'added',
        }
        self.stage_payloads(warm, payloads)
        fresh = self.stage_payloads(cold, payloads)

        def names_and_bytes(tree):
            return {path.relative_to(tree).as_posix(): path.read_bytes() if path.is_file() else None
                    for path in tree.rglob('*')}

        self.assertEqual(names_and_bytes(source), names_and_bytes(fresh))
        self.assertEqual(sibling.stat().st_mtime_ns, timestamp)
        self.assertEqual((warm / 'manifest.json').read_bytes(), (cold / 'manifest.json').read_bytes())

    def test_worker_refuses_case_alias_replacement_with_unowned_entries(self):
        cache = self.root / 'cache'
        cache.mkdir()
        source = self.stage_payloads(cache, {'include/Widget/old.h': b'prior content'})
        if not (source / 'include/widget').is_dir():
            self.skipTest('Needs case-insensitive cache lookup')
        previous = (cache / 'manifest.json').read_bytes()
        extra = source / 'include/Widget/LocalOnly'
        extra.mkdir()
        with self.assertRaisesRegex(ValueError, 'Cannot change spelling of unowned source cache directory'):
            self.stage_payloads(cache, {'include/widget/new.h': b'new content'})
        self.assertEqual((cache / 'manifest.json').read_bytes(), previous)
        self.assertEqual({entry.name for entry in (source / 'include').iterdir()}, {'Widget'})
        self.assertEqual({entry.name for entry in extra.parent.iterdir()}, {'old.h', 'LocalOnly'})
        self.assertEqual((extra.parent / 'old.h').read_bytes(), b'prior content')

    def test_worker_retries_case_alias_replacement_after_install_interruption(self):
        cache = self.root / 'cache'
        cache.mkdir()
        source = self.stage_payloads(cache, {'include/Widget/a.h': b'old content'})
        if not (source / 'include/widget').is_dir():
            self.skipTest('Needs case-insensitive cache lookup')
        renamed = {'include/widget/a.h': b'new content', 'include/widget/b.h': b'added'}
        replace = os.replace

        def interrupt_after_move(old, new):
            replace(old, new)
            if new == source / 'include/widget/a.h':
                raise OSError('interrupted source update')

        with mock.patch.object(worker.os, 'replace', side_effect=interrupt_after_move):
            with self.assertRaisesRegex(OSError, 'interrupted source update'):
                self.stage_payloads(cache, renamed)
        self.assertEqual({entry.name for entry in (source / 'include').iterdir()}, {'widget'})
        self.assertEqual((source / 'include/widget/a.h').read_bytes(), b'new content')

        self.stage_payloads(cache, renamed)
        self.assertEqual({entry.name for entry in (source / 'include').iterdir()}, {'widget'})
        self.assertEqual({path.relative_to(source).as_posix(): path.read_bytes()
                          for path in source.rglob('*') if path.is_file()}, renamed)
        self.assertEqual(set(json.loads((cache / 'manifest.json').read_text(encoding='utf-8'))), set(renamed))

    def test_worker_recovers_only_its_interrupted_source_probe(self):
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            cache = Path(directory)
            source_name = 'include/.gci-path-check-0123456789abcdef/notes.txt'
            prior = {'include/old.txt': b'prior content', source_name: b'repository file'}
            source = self.stage_payloads(cache, prior)
            manifest = cache / 'manifest.json'
            prior_manifest = manifest.read_bytes()
            record = cache / worker.PROBE_RECORD
            remove = worker.remove_cache_probe

            def interrupt_cleanup(path):
                if record.exists():
                    raise SystemExit('probe interrupted before cleanup')
                remove(path)

            with mock.patch.object(worker, 'remove_cache_probe', side_effect=interrupt_cleanup), \
                    mock.patch.object(worker.secrets, 'token_hex',
                                      side_effect=['0123456789abcdef', 'fedcba9876543210']):
                with self.assertRaisesRegex(SystemExit, 'probe interrupted'):
                    self.stage_payloads(cache, prior | {'include/new.txt': b'new source'})

            probe = source / json.loads(record.read_text(encoding='utf-8'))
            self.assertTrue((probe / 'new.txt').is_file())
            self.assertEqual(manifest.read_bytes(), prior_manifest)
            self.assertFalse((source / 'include/new.txt').exists())
            self.stage_payloads(cache, prior)
            self.assertFalse(probe.exists())
            self.assertFalse(record.exists())
            self.assertEqual(manifest.read_bytes(), prior_manifest)
            self.assertEqual({name: (source / name).read_bytes() for name in prior}, prior)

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

    def test_test_run_rejects_empty_presets_before_snapshot_or_launch(self):
        reports = self.root / 'reports'
        config = self.root / 'config.yml'
        config.write_text(json.dumps({
            'version': 1, 'reports': str(reports),
            'profiles': {'empty': {'presets': []}},
            'platforms': {'without-presets': {'transport': 'local', 'profile': 'empty'}},
        }), encoding='utf-8')
        for options in ([], ['--dry-run']):
            with self.subTest(options=options):
                argv = ['gyldan-gci', '--config', str(config), '--repo', str(self.root), *options]
                with mock.patch.object(sys, 'argv', argv), \
                        mock.patch.object(gci, 'snapshot_bundle') as snapshot, \
                        mock.patch.object(gci, 'run_target') as run, \
                        mock.patch('sys.stderr', new_callable=io.StringIO) as stderr:
                    self.assertEqual(gci.entrypoint(), 2)
                self.assertIn('without-presets needs a nonempty presets list', stderr.getvalue())
                snapshot.assert_not_called()
                run.assert_not_called()
                self.assertFalse(reports.exists())

    def test_listing_shows_empty_and_default_presets(self):
        config = {'platforms': {'empty': {'transport': 'local', 'presets': []},
                                'default': {'transport': 'local'}}}
        with mock.patch.object(sys, 'argv', ['gyldan-gci', 'list']), \
                mock.patch.object(gci, 'read_config', return_value=config), \
                mock.patch('sys.stdout', new_callable=io.StringIO) as stdout:
            self.assertEqual(gci.entrypoint(), 0)
        self.assertEqual(stdout.getvalue().splitlines(),
                         ['empty: local, unspecified compiler , presets=',
                          'default: local, unspecified compiler , presets=debug,release'])

    def test_probe_accepts_empty_presets(self):
        config = {'reports': str(self.root / 'reports'),
                  'platforms': {'empty': {'transport': 'local', 'presets': []}}}
        argv = ['gyldan-gci', 'probe', '--repo', str(self.root)]
        result = {'target': 'empty', 'status': 'passed'}
        with mock.patch.object(sys, 'argv', argv), \
                mock.patch.object(gci, 'read_config', return_value=config), \
                mock.patch.object(gci, 'snapshot_bundle') as snapshot, \
                mock.patch.object(gci, 'run_target', return_value=result) as run, \
                mock.patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(gci.entrypoint(), 0)
        snapshot.assert_not_called()
        run.assert_called_once()
        self.assertEqual(run.call_args.args[2]['target']['presets'], [])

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
        cache = self.root / 'cache'
        result = stage_archive(cache, archive, digest, project)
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
