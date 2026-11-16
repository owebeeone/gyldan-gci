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

EXCLUDED = {'.git', 'scratch', 'build', 'dist', 'node_modules', '__pycache__',
            '.venv', '.pytest_cache', '.gci'}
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


def snapshot(repo, output):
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
    if 'CMakeLists.txt' not in manifest:
        raise ValueError('Selected repository does not yet contain a CMakeLists.txt')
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
    parser.add_argument('--repo', type=Path, default=Path.cwd())
    parser.add_argument('--platforms', help='Comma-separated platform names from private config')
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
    if args.max_workers is not None and args.max_workers < 1:
        raise ValueError('--max-workers must be positive')
    if args.sequential and args.max_workers is not None:
        raise ValueError('--max-workers only applies to parallel execution')
    if args.action == 'list' or args.dry_run:
        for name, target in targets.items():
            compiler = target.get('environment', {}).get('compiler', {})
            print(name + ': ' + target.get('transport', 'ssh') + ', ' +
                  str(compiler.get('id', 'unspecified compiler')) + ' ' +
                  str(compiler.get('version', compiler.get('major', ''))) + ', presets=' +
                  ','.join(target.get('presets', ['debug', 'release'])))
        return 0
    if args.action == 'test':
        for name, target in targets.items():
            environment = target.get('environment', {})
            compiler = environment.get('compiler', {})
            missing = [key for key in ('system', 'host_arch', 'target_arch', 'generator') if not environment.get(key)]
            missing += ['compiler.' + key for key in ('id', 'cxx', 'major') if not compiler.get(key)]
            if missing:
                raise ValueError(name + ' needs explicit environment settings: ' + ', '.join(missing))
    worker = Path(__file__).with_name('worker.py').read_bytes()
    repo = args.repo.resolve()
    repository_name = safe_name(repo.name) if args.action == 'test' else 'probe'
    report_root = Path(config.get('reports', str(Path.home() / '.gci/runs'))).expanduser()
    report_root.mkdir(parents=True, exist_ok=True)
    report_dir = Path(tempfile.mkdtemp(prefix=time.strftime('%Y%m%d-%H%M%S-'), dir=report_root))
    archive = report_dir / 'source.tar.gz'
    source_hash, file_count = None, 0
    if args.action == 'test':
        source_hash, file_count = snapshot(repo, archive)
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
    results = []
    concurrency = 1 if args.sequential else args.max_workers or len(targets)
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [executor.submit(run_target, t, worker, requests[n], transport_payload, report_dir / (n + '.log'))
                   for n, t in targets.items()]
        for future in concurrent.futures.as_completed(futures):
            results.append(future.result())
    summary = {'repository': repository_name, 'snapshot': source_hash,
               'files': file_count, 'results': sorted(results, key=lambda r: r['target'])}
    (report_dir / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
    print('Reports: ' + str(report_dir))
    for result in summary['results']:
        if result.get('error'):
            print(result['target'] + ': ' + result['error'])
    return 0 if all(r['status'] == 'passed' for r in results) else 1


def entrypoint():
    try:
        return main()
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print('gci: ' + str(error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(entrypoint())
