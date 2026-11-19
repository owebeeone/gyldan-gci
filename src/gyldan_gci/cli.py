#!/usr/bin/env python3
"""Run one CMake project's current working source on concurrent local/SSH/WSL targets."""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import socket
import subprocess
import sys
import tarfile
import tempfile
import time

from gyldan_gci.worker import test_environments

EXCLUDED = {'.git', 'scratch', 'build', 'dist', 'node_modules', '__pycache__',
            '.venv', '.pytest_cache', '.gci', '_gci_deps'}
RESULT_PREFIX = 'GCI_RESULT='


def read_config(path):
    try:
        import yaml
    except ImportError as error:
        raise ValueError('Install the controller dependency: python -m pip install PyYAML') from error
    with path.open(encoding='utf-8-sig') as stream:
        try:
            config = yaml.safe_load(stream)
        except yaml.YAMLError as error:
            raise ValueError('Invalid YAML configuration: ' + str(error)) from error
    if not isinstance(config, dict) or config.get('version') != 1:
        raise ValueError('Configuration must be a mapping with version: 1')
    if not isinstance(config.get('platforms'), dict) or not config['platforms']:
        raise ValueError('Configuration needs a nonempty platforms mapping')
    return config


def safe_name(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', value):
        raise ValueError('Names must contain only letters, digits, dots, underscores or hyphens')
    return value


def snapshot(repo, output, require_cmake=True):
    """Capture working bytes once, including untracked non-ignored files; no Git mutation."""
    listed = subprocess.run(['git', '-C', str(repo), 'ls-files', '-z', '--cached',
                             '--others', '--exclude-standard'], check=True, stdout=subprocess.PIPE).stdout
    index = subprocess.run(['git', '-C', str(repo), 'ls-files', '-z', '--stage'],
                           check=True, stdout=subprocess.PIPE).stdout
    modes = {}
    for entry in index.split(b'\0'):
        if entry:
            metadata, filename = entry.split(b'\t', 1)
            mode, _, stage = metadata.split()
            if stage != b'0':
                raise ValueError('Resolve Git index conflicts before creating a snapshot')
            modes[os.fsdecode(filename).replace('\\', '/')] = mode
    manifest = {}
    with output.open('wb') as raw:
        with gzip.GzipFile(filename='', fileobj=raw, mode='wb', mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode='w|') as archive:
                for encoded in sorted(set(listed.split(b'\0')) - {b''}):
                    name = os.fsdecode(encoded).replace('\\', '/')
                    relative = PurePosixPath(name)
                    if relative.is_absolute() or '..' in relative.parts or ':' in name:
                        raise ValueError('Unsafe source path: ' + name)
                    if any(part in EXCLUDED or part.startswith('.venv-') for part in relative.parts):
                        continue
                    path = repo.joinpath(*relative.parts)
                    if path.is_symlink() or any(p.is_symlink() for p in path.parents if p != repo.parent):
                        raise ValueError('Symlinks are not supported in source snapshots: ' + name)
                    if not path.exists():
                        continue  # A tracked file deleted in the working tree.
                    if not path.is_file():
                        raise ValueError('Submodules/directories require explicit packaging: ' + name)
                    before = path.stat()
                    content = path.read_bytes()
                    after = path.stat()
                    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                        raise ValueError('Source changed while being captured; retry: ' + name)
                    executable = modes.get(name) == b'100755' or (name not in modes and before.st_mode & 0o111)
                    mode = 0o755 if executable else 0o644
                    manifest[name] = {'sha256': hashlib.sha256(content).hexdigest(), 'mode': mode}
                    info = tarfile.TarInfo('source/' + name)
                    info.size, info.mode, info.mtime = len(content), mode, 0
                    archive.addfile(info, io.BytesIO(content))
                payload = json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()
                info = tarfile.TarInfo('manifest.json')
                info.size, info.mtime = len(payload), 0
                archive.addfile(info, io.BytesIO(payload))
    if require_cmake and 'CMakeLists.txt' not in manifest:
        raise ValueError('Selected repository does not yet contain a CMakeLists.txt: ' + str(repo))
    return hashlib.sha256(payload).hexdigest(), len(manifest)


def snapshot_bundle(repo, output, dependencies):
    """Explicitly bundle sibling working sources; never populate a repo's scratch tree."""
    if not dependencies:
        return snapshot(repo, output)
    parts = [('', repo, True)]
    for name, path in sorted(dependencies.items()):
        safe_name(name)
        if path.resolve() == repo.resolve():
            raise ValueError('A project cannot be its own dependency')
        parts.append(('_gci_deps/' + name + '/', path.resolve(), True))
    return combine_snapshots(parts, output)


def collection_members(repos, project=None):
    """Name each repository of a collection by its directory, the project first.

    The names are the directories the repositories have in the snapshot, side
    by side, as they sit in a workspace. The project is the one built: the one
    named by `project`, or else the first given."""
    members = {}
    for path in repos:
        resolved = path.resolve()
        name = safe_name(resolved.name)
        if name in members:
            raise ValueError('Two repositories in a collection share the directory name ' + name)
        for other in members.values():
            if resolved.is_relative_to(other) or other.is_relative_to(resolved):
                raise ValueError('Repositories in a collection must not contain one another: ' + name)
        members[name] = resolved
    if not members:
        raise ValueError('A collection needs at least one repository')
    chosen = project if project is not None else next(iter(members))
    if chosen not in members:
        raise ValueError('--project ' + str(chosen) + ' is not one of the repositories given')
    return chosen, members


def snapshot_collection(project, members, output, dependencies=None):
    """Snapshot several repositories side by side: `NAME/...` for each.

    Only the project must have a CMakeLists.txt. Dependencies named with
    --dependency still go to the project's own `_gci_deps/NAME`."""
    parts = [(name + '/', path, name == project) for name, path in sorted(members.items())]
    for name, path in sorted((dependencies or {}).items()):
        safe_name(name)
        if any(path.resolve() == member for member in members.values()):
            raise ValueError('A repository of the collection cannot also be a dependency: ' + name)
        parts.append((project + '/_gci_deps/' + name + '/', path.resolve(), True))
    return combine_snapshots(parts, output)


def collection_cache_name(project, members):
    """The cache a collection's snapshot is kept in on each worker: apart from
    the project's single-repository cache, and from other collections."""
    if len(members) == 1:
        return project
    digest = hashlib.sha256(','.join(sorted(members)).encode()).hexdigest()[:8]
    return project + '.with-' + digest


def combine_snapshots(parts, output):
    """One archive and manifest from several snapshots, each under its prefix."""
    manifest = {}
    with tempfile.TemporaryDirectory(prefix='bundle-', dir=output.parent) as temporary:
        archives = []
        for index, (prefix, path, require_cmake) in enumerate(parts):
            archive = Path(temporary) / ('part-' + str(index) + '.tar.gz')
            snapshot(path, archive, require_cmake)
            archives.append((prefix, archive))
        with output.open('wb') as raw, gzip.GzipFile(filename='', fileobj=raw, mode='wb', mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode='w|') as combined:
                for prefix, archive in archives:
                    with tarfile.open(archive) as incoming:
                        inner = json.load(incoming.extractfile('manifest.json'))
                        for name, metadata in sorted(inner.items()):
                            destination = prefix + name
                            if destination in manifest:
                                raise ValueError('Duplicate dependency bundle path')
                            manifest[destination] = metadata
                            member = incoming.getmember('source/' + name)
                            member.name = 'source/' + destination
                            combined.addfile(member, incoming.extractfile(member))
                payload = json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()
                member = tarfile.TarInfo('manifest.json')
                member.size = len(payload)
                combined.addfile(member, io.BytesIO(payload))
    return hashlib.sha256(payload).hexdigest(), len(manifest)


def resolved_targets(config, selected):
    names = selected or [n for n, t in config['platforms'].items() if t.get('enabled', True)]
    targets = {}
    for name in names:
        safe_name(name)
        if name not in config['platforms']:
            raise ValueError('Unknown platform: ' + name)
        target = dict(config.get('defaults', {}))
        item = config['platforms'][name]
        if not isinstance(item, dict):
            raise ValueError('Platform must be a mapping: ' + name)
        profile_name = item.get('profile')
        if profile_name:
            profiles = config.get('profiles', {})
            if profile_name not in profiles:
                raise ValueError('Unknown profile: ' + str(profile_name))
            target.update(profiles[profile_name])
        target.update(item)
        target['name'] = name
        environment = target.get('environment', {})
        compiler = environment.get('compiler', {})
        # Compiler selection is explicit, independent of interactive shell defaults.
        expected = dict(target.get('expect', {}))
        for source, destination in (('system', 'system'), ('host_arch', 'machine'),
                                    ('target_arch', 'target_arch')):
            if source in environment:
                expected[destination] = environment[source]
        for source, destination in (('id', 'compiler_id'), ('major', 'compiler_major'),
                                    ('version', 'compiler_version'), ('cxx', 'compiler_path')):
            if source in compiler:
                expected[destination] = compiler[source]
        target['expect'] = expected
        configure = list(target.get('configure_args', []))
        if environment.get('generator'):
            configure += ['-G', environment['generator']]
        if environment.get('generator_architecture'):
            configure += ['-A', environment['generator_architecture']]
        if environment.get('toolset'):
            configure += ['-T', environment['toolset']]
        for key, variable in (('cxx', 'CMAKE_CXX_COMPILER'), ('cc', 'CMAKE_C_COMPILER')):
            if compiler.get(key):
                configure.append('-D' + variable + '=' + compiler[key])
        if environment.get('osx_architectures'):
            configure.append('-DCMAKE_OSX_ARCHITECTURES=' + ';'.join(environment['osx_architectures']))
        target['configure_args'] = configure
        local_names = {n.lower() for n in target.get('local_names', [])}
        if socket.gethostname().lower() in local_names:
            target['transport'] = 'wsl' if target.get('executor') == 'wsl' else 'local'
        if target.get('transport', 'ssh') not in ('ssh', 'local', 'wsl'):
            raise ValueError('Unsupported transport for ' + name)
        targets[name] = target
    if not targets:
        raise ValueError('No targets selected')
    return targets


def launch_command(target, worker, request):
    # Stream worker code before the tar payload. Windows SSH shells truncate
    # long command lines, so the command itself stays small on every platform.
    bootstrap = 'import sys;exec(compile(sys.stdin.buffer.read(int(sys.stdin.buffer.readline())),"gci_worker.py","exec"))'
    encoded_request = base64.b64encode(json.dumps(request).encode()).decode('ascii')
    transport = target.get('transport', 'ssh')
    if transport == 'local':
        return [sys.executable, '-u', '-c', bootstrap, encoded_request]
    python = target.get('python', 'python3')
    if transport == 'wsl':
        if os.name != 'nt':
            raise ValueError('WSL transport requires a Windows controller; use local or SSH on Linux')
        command = [target.get('wsl', 'wsl.exe')]
        if target.get('distribution'):
            command += ['--distribution', target['distribution']]
        return command + ['--exec', python, '-u', '-c', bootstrap, encoded_request]
    host = target.get('host')
    if not isinstance(host, str) or not host or host.startswith('-') or any(c.isspace() for c in host):
        raise ValueError('SSH target requires a host alias or user@host')
    login = target.get('login', {})
    login_args = []
    if login.get('user'):
        login_args += ['-l', str(login['user'])]
    if login.get('port'):
        login_args += ['-p', str(login['port'])]
    if login.get('identity_file'):
        login_args += ['-i', str(Path(login['identity_file']).expanduser())]
    if login.get('proxy_jump'):
        login_args += ['-J', str(login['proxy_jump'])]
    # All configured remote login shells must support POSIX quoting (including Git Bash).
    remote_argv = [python, '-u', '-c', bootstrap, encoded_request]
    if target.get('executor') == 'wsl':
        prefix = [target.get('wsl', 'wsl.exe')]
        if target.get('distribution'):
            prefix += ['--distribution', target['distribution']]
        remote_argv = prefix + ['--exec', *remote_argv]
    remote = shlex.join(remote_argv)
    return [target.get('ssh', 'ssh'), '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15',
            *login_args, *target.get('ssh_options', []), host, remote]


def run_target(target, worker, request, archive, log_path):
    start = time.monotonic()
    name = target['name']
    result = {'target': name, 'status': 'failed', 'log': str(log_path)}
    try:
        command = launch_command(target, worker, request)
        print('[' + name + '] dispatched', flush=True)
        with log_path.open('wb') as log, archive.open('rb') as source:
            process = subprocess.Popen(command, stdin=source, stdout=log, stderr=subprocess.STDOUT)
            try:
                returncode = process.wait(timeout=float(target.get('timeout', 1800)) + 120)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise ValueError('Transport timed out; inspect log and remote lock before retrying')
        text = log_path.read_text(encoding='utf-8', errors='replace')
        final = [line[len(RESULT_PREFIX):] for line in text.splitlines() if line.startswith(RESULT_PREFIX)]
        if final:
            result.update(json.loads(final[-1]))
        if returncode != 0:
            result['status'] = 'failed'
            result.setdefault('error', 'Worker or transport exited with status ' + str(returncode))
        elif not final:
            result['error'] = 'Worker returned no result'
    except (OSError, ValueError) as error:
        result['error'] = str(error)
    result['seconds'] = round(time.monotonic() - start, 2)
    print('[' + name + '] ' + result['status'] + ' (' + str(result['seconds']) + 's)', flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version='%(prog)s 0.1.0')
    parser.add_argument('action', nargs='?', default='test', choices=('list', 'probe', 'test'))
    parser.add_argument('--config', type=Path, default=Path.home() / '.gci/config.yml')
    parser.add_argument('--repo', type=Path, action='append', default=None,
                        help='A repository to send; repeat for a collection sent side by side '
                             '(default: the current directory)')
    parser.add_argument('--project', metavar='NAME',
                        help='The repository of a collection to build, by directory name (default: the first --repo)')
    parser.add_argument('--dependency', action='append', default=[], metavar='NAME=PATH',
                        help='Include an explicit dependency working tree; repeat as needed')
    parser.add_argument('--platforms', help='Comma-separated platform names from private config')
    parser.add_argument('--test-environments', help='Comma-separated test environments on each selected platform')
    execution = parser.add_mutually_exclusive_group()
    execution.add_argument('--parallel', action='store_true', help='Run selected platforms concurrently (default)')
    execution.add_argument('--sequential', action='store_true', help='Run one platform at a time')
    parser.add_argument('--max-workers', type=int, help='Limit concurrent platforms')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    config = read_config(args.config.expanduser())
    selected = None
    if args.platforms is not None:
        selected = list(dict.fromkeys(n.strip() for n in args.platforms.split(',')))
        if not all(selected):
            raise ValueError('--platforms must be a nonempty comma-separated list')
    targets = resolved_targets(config, selected)
    selected_environments = None
    if args.test_environments is not None:
        if args.action != 'test':
            raise ValueError('--test-environments applies to test runs')
        selected_environments = list(dict.fromkeys(n.strip() for n in args.test_environments.split(',')))
        if not all(selected_environments):
            raise ValueError('--test-environments must be a nonempty comma-separated list')
    if args.max_workers is not None and args.max_workers < 1:
        raise ValueError('--max-workers must be positive')
    if args.sequential and args.max_workers is not None:
        raise ValueError('--max-workers only applies to parallel execution')
    if args.action == 'test':
        for name, target in targets.items():
            environments = test_environments(target)
            if selected_environments is not None:
                missing = [item for item in selected_environments if item not in environments]
                if missing:
                    raise ValueError(name + ' has no test environment: ' + ', '.join(missing))
                target['test_environments'] = {item: environments[item] for item in selected_environments}
            presets = target.get('presets', ['debug', 'release'])
            if not isinstance(presets, list) or not presets:
                raise ValueError(name + ' needs a nonempty presets list for tests')
            try:
                for preset in presets:
                    safe_name(preset)
            except ValueError as error:
                raise ValueError(name + ' has an invalid test preset: ' + str(error)) from error
    if args.action == 'list' or args.dry_run:
        for name, target in targets.items():
            compiler = target.get('environment', {}).get('compiler', {})
            print(name + ': ' + target.get('transport', 'ssh') + ', ' +
                  str(compiler.get('id', 'unspecified compiler')) + ' ' +
                  str(compiler.get('version', compiler.get('major', ''))) + ', presets=' +
                  ','.join(target.get('presets', ['debug', 'release'])) +
                  (', test environments=' + ','.join(target['test_environments'])
                   if target.get('test_environments') else ''))
        return 0
    if args.action == 'test':
        for name, target in targets.items():
            environment = target.get('environment', {})
            compiler = environment.get('compiler', {})
            missing = [key for key in ('system', 'host_arch', 'target_arch', 'generator') if not environment.get(key)]
            missing += ['compiler.' + key for key in ('id', 'cxx', 'major') if not compiler.get(key)]
            if missing:
                raise ValueError(name + ' needs explicit environment settings: ' + ', '.join(missing))
    dependencies = {}
    for item in args.dependency:
        name, separator, path = item.partition('=')
        if not separator or not path or name in dependencies:
            raise ValueError('Each --dependency must have a unique NAME=PATH')
        dependencies[safe_name(name)] = Path(path).expanduser().resolve()
    worker = Path(__file__).with_name('worker.py').read_bytes()
    repos = args.repo if args.repo else [Path.cwd()]
    collection = len(repos) > 1
    if args.project is not None and not collection:
        raise ValueError('--project selects one repository of a collection: give --repo more than once')
    project, members = collection_members(repos, args.project)
    repo = members[project]
    repository_name = collection_cache_name(project, members) if args.action == 'test' else 'probe'
    report_root = Path(config.get('reports', str(Path.home() / '.gci/runs'))).expanduser()
    report_root.mkdir(parents=True, exist_ok=True)
    report_dir = Path(tempfile.mkdtemp(prefix=time.strftime('%Y%m%d-%H%M%S-'), dir=report_root))
    archive = report_dir / 'source.tar.gz'
    source_hash, file_count = None, 0
    if args.action == 'test':
        if collection:
            source_hash, file_count = snapshot_collection(project, members, archive, dependencies)
            print('Snapshot: ' + ', '.join(sorted(members)) + '; building ' + project, flush=True)
        else:
            source_hash, file_count = snapshot_bundle(repo, archive, dependencies)
        print('Snapshot: ' + str(file_count) + ' files; ' + source_hash[:12], flush=True)
    else:
        archive.write_bytes(b'')
    transport_payload = report_dir / 'transport.bin'
    with transport_payload.open('wb') as output, archive.open('rb') as source:
        output.write(str(len(worker)).encode('ascii') + b'\n')
        output.write(worker)
        while True:
            chunk = source.read(1024 * 1024)
            if not chunk:
                break
            output.write(chunk)
    requests = {}
    for name, target in targets.items():
        requests[name] = {'action': args.action, 'repository': repository_name,
                          'snapshot': source_hash, 'target': target}
        if collection:
            requests[name]['project'] = project
    results = []
    concurrency = 1 if args.sequential else args.max_workers or len(targets)
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [executor.submit(run_target, t, worker, requests[n], transport_payload, report_dir / (n + '.log'))
                   for n, t in targets.items()]
        for future in concurrent.futures.as_completed(futures):
            results.append(future.result())
    summary = {'repository': repository_name, 'snapshot': source_hash,
               'files': file_count, 'results': sorted(results, key=lambda r: r['target'])}
    if collection:
        summary['project'] = project
        summary['members'] = sorted(members)
    (report_dir / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
    print('Reports: ' + str(report_dir))
    for result in summary['results']:
        if result.get('error'):
            print(result['target'] + ': ' + result['error'])
        for preset in result.get('presets', []):
            for run in preset.get('test_environments', []):
                label = '/'.join((result['target'], preset['name'], run['name']))
                print(label + ': ' + run['status'] + (': ' + run['error'] if 'error' in run else ''))
    return 0 if all(r['status'] == 'passed' for r in results) else 1


def entrypoint():
    try:
        return main()
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print('gci: ' + str(error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(entrypoint())
