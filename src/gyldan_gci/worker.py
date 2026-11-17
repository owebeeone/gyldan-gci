"""Standard-library-only worker, sent over SSH by gci.py; not a login-shell script."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time


def emit(message):
    print(message, flush=True)


def terminate(process):
    if os.name == 'nt':
        subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()


def command(argv, cwd, env, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError('Target deadline exceeded')
    emit('COMMAND ' + json.dumps([str(x) for x in argv]))
    process = subprocess.Popen([str(x) for x in argv], cwd=cwd, env=env,
                               stdin=subprocess.DEVNULL, start_new_session=os.name != 'nt')
    try:
        code = process.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        terminate(process)
        raise ValueError('Command timed out')
    if code:
        raise ValueError('Command failed with exit status ' + str(code))


def safe_path(base, name):
    relative = PurePosixPath(name)
    if not name or relative.is_absolute() or '..' in relative.parts or ':' in name or '\\' in name:
        raise ValueError('Unsafe snapshot path')
    path = base.joinpath(*relative.parts)
    if not path.resolve().is_relative_to(base.resolve()):
        raise ValueError('Snapshot path escapes owned cache')
    if path.is_symlink() or any(p.is_symlink() for p in path.parents if p != base.parent):
        raise ValueError('Symlink in owned cache')
    return path


def stage_source(cache, expected_hash):
    """Validate every payload before synchronizing our owned source tree."""
    with tempfile.TemporaryDirectory(prefix='incoming-', dir=cache) as temporary:
        staging = Path(temporary)
        manifest, received = None, {}
        with tarfile.open(fileobj=sys.stdin.buffer, mode='r|gz') as archive:
            for member in archive:
                if not member.isfile():
                    raise ValueError('Only regular files are allowed in snapshots')
                stream = archive.extractfile(member)
                if member.name == 'manifest.json':
                    if manifest is not None:
                        raise ValueError('Duplicate manifest')
                    manifest = json.load(stream)
                    continue
                if not member.name.startswith('source/'):
                    raise ValueError('Unknown snapshot entry')
                name = member.name[len('source/'):]
                if name in received:
                    raise ValueError('Duplicate source entry')
                destination = safe_path(staging, name)
                destination.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                with destination.open('wb') as output:
                    while True:
                        chunk = stream.read(1024 * 1024)
                        if not chunk:
                            break
                        digest.update(chunk)
                        output.write(chunk)
                received[name] = digest.hexdigest()
        if not isinstance(manifest, dict) or set(manifest) != set(received):
            raise ValueError('Snapshot manifest does not match archive')
        canonical = json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()
        if hashlib.sha256(canonical).hexdigest() != expected_hash:
            raise ValueError('Snapshot manifest hash mismatch')
        for name, item in manifest.items():
            if item['sha256'] != received[name] or item['mode'] not in (0o644, 0o755):
                raise ValueError('Snapshot content hash/mode mismatch')
        source = cache / 'source'
        source.mkdir(exist_ok=True)
        previous_file = cache / 'manifest.json'
        previous = json.loads(previous_file.read_text(encoding='utf-8')) if previous_file.exists() else {}
        # Remove only files owned by our previous source manifest, never host directories.
        for name in set(previous) - set(manifest):
            destination = safe_path(source, name)
            if destination.is_file():
                destination.unlink()
            parent = destination.parent
            while parent != source:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
        changed = 0
        for name, item in manifest.items():
            destination = safe_path(source, name)
            if destination.is_file() and hashlib.sha256(destination.read_bytes()).hexdigest() == item['sha256']:
                if os.name != 'nt':
                    destination.chmod(item['mode'])
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(safe_path(staging, name), destination)
            if os.name != 'nt':
                destination.chmod(item['mode'])
            changed += 1
        temporary_manifest = cache / 'manifest.json.new'
        temporary_manifest.write_text(json.dumps(manifest, sort_keys=True), encoding='utf-8')
        temporary_manifest.replace(previous_file)
        emit('SOURCE ' + str(len(manifest)) + ' files, ' + str(changed) + ' changed')
        return source


def compiler_metadata(build):
    files = list((build / 'CMakeFiles').glob('*/CMakeCXXCompiler.cmake'))
    if not files:
        raise ValueError('Configured project has no C++ compiler metadata')
    text = max(files, key=lambda p: p.stat().st_mtime_ns).read_text(encoding='utf-8')
    result = {}
    for key in ('CMAKE_CXX_COMPILER', 'CMAKE_CXX_COMPILER_ID', 'CMAKE_CXX_COMPILER_VERSION',
                'CMAKE_CXX_COMPILER_ARCHITECTURE_ID'):
        match = re.search(r'set\(' + key + r' "([^"]*)"\)', text)
        result[key] = match.group(1) if match else ''
    system_file = max(files, key=lambda p: p.stat().st_mtime_ns).with_name('CMakeSystem.cmake')
    system = system_file.read_text(encoding='utf-8')
    match = re.search(r'set\(CMAKE_SYSTEM_PROCESSOR "([^"]*)"\)', system)
    result['system_processor'] = match.group(1) if match else ''
    cache = (build / 'CMakeCache.txt').read_text(encoding='utf-8')
    for variable in ('CMAKE_GENERATOR', 'CMAKE_GENERATOR_PLATFORM', 'CMAKE_OSX_ARCHITECTURES'):
        match = re.search(r'^' + variable + r':[^=]+=([^\n]*)', cache, re.M)
        result[variable] = match.group(1).strip() if match else ''
    result['target_arch'] = (result['CMAKE_OSX_ARCHITECTURES'] or
                             result['CMAKE_CXX_COMPILER_ARCHITECTURE_ID'] or
                             result['CMAKE_GENERATOR_PLATFORM'] or result['system_processor'])
    return result


def normalized_arch(value):
    return {'amd64': 'x86_64', 'x64': 'x86_64', 'aarch64': 'arm64',
            'win32': 'x86', 'i386': 'x86', 'i686': 'x86'}.get(value.lower(), value.lower())


def execute(request, result):
    target = request['target']
    deadline = time.monotonic() + float(target.get('timeout', 1800))
    env = os.environ.copy()
    env.update({str(k): str(v) for k, v in target.get('env', {}).items()})
    if target.get('path_prepend'):
        env['PATH'] = os.pathsep.join(target['path_prepend']) + os.pathsep + env.get('PATH', '')
    cmake = target.get('cmake', 'cmake')
    ctest = target.get('ctest', 'ctest')
    result['environment'] = {'system': platform.system(), 'release': platform.release(),
                             'machine': platform.machine(), 'python': platform.python_version()}
    result['requested_environment'] = target.get('environment', {})
    if target.get('emulation'):
        result['emulation'] = target['emulation']
    emit('ENVIRONMENT ' + json.dumps(result['environment']))
    command([cmake, '--version'], None, env, deadline)
    command([ctest, '--version'], None, env, deadline)
    if request['action'] == 'probe':
        if target.get('compiler_probe'):
            command(target['compiler_probe'], None, env, deadline)
        result['status'] = 'passed'
        return
    for name in (request['repository'], target['name']):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', name):
            raise ValueError('Unsafe cache name')
    root = Path(target.get('cache', '~/.gci/cache')).expanduser().resolve()
    # A compiler/configuration change must not silently reuse CMake's old compiler.
    settings = {key: target.get(key) for key in
                ('env', 'path_prepend', 'cmake', 'ctest', 'configure_args', 'expect')}
    settings_hash = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:16]
    cache = root / request['repository'] / target['name'] / settings_hash
    cache.mkdir(parents=True, exist_ok=True)
    marker = cache / '.gci-owned'
    identity = json.dumps([request['repository'], target['name'], settings_hash])
    if marker.exists():
        if marker.read_text(encoding='utf-8') != identity:
            raise ValueError('Cache ownership mismatch')
    elif any(cache.iterdir()):
        raise ValueError('Refusing to use a nonempty cache without an ownership marker')
    else:
        marker.write_text(identity, encoding='utf-8')
    lock = cache / '.lock'
    try:
        lock.mkdir()
    except FileExistsError:
        raise ValueError('Target cache is busy or has a stale lock: ' + str(lock))
    try:
        (lock / 'owner.json').write_text(json.dumps({'pid': os.getpid(), 'host': platform.node(),
                                                   'started': time.time()}), encoding='utf-8')
        source = stage_source(cache, request['snapshot'])
        if request.get('project'):
            # A collection: its repositories sit side by side; build the project's.
            source = safe_path(source, request['project'])
            if not (source / 'CMakeLists.txt').is_file():
                raise ValueError('The collection project has no CMakeLists.txt: ' + request['project'])
        result['snapshot'] = request['snapshot']
        result['presets'] = []
        for preset in target.get('presets', ['debug', 'release']):
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', preset):
                raise ValueError('Unsafe preset name')
            build = cache / 'build' / preset
            args = [cmake, '--preset', preset, '-S', source, '-B', build,
                    '-DCMAKE_CXX_STANDARD=23', '-DCMAKE_CXX_EXTENSIONS=OFF']
            args += target.get('configure_args', [])
            if (source / '_gci_deps').is_dir():
                args.append('-DGYLDAN_DEPENDENCY_ROOT=' + str(source / '_gci_deps'))
            command(args, source, env, deadline)
            metadata = compiler_metadata(build)
            emit('COMPILER ' + json.dumps(metadata))
            expected = target.get('expect', {})
            for key, actual in (('compiler_id', metadata['CMAKE_CXX_COMPILER_ID']),
                                ('compiler_major', metadata['CMAKE_CXX_COMPILER_VERSION'].split('.')[0]),
                                ('compiler_version', metadata['CMAKE_CXX_COMPILER_VERSION']),
                                ('compiler_path', metadata['CMAKE_CXX_COMPILER']),
                                ('target_arch', metadata['target_arch']),
                                ('system', platform.system()), ('machine', platform.machine())):
                wanted = str(expected.get(key, ''))
                if key in ('target_arch', 'machine'):
                    wanted, actual = normalized_arch(wanted), normalized_arch(actual)
                if key == 'compiler_path':
                    wanted, actual = os.path.normcase(os.path.realpath(wanted)), os.path.normcase(os.path.realpath(actual))
                if key in expected and wanted != actual:
                    raise ValueError('CI environment mismatch for ' + key + ': expected ' +
                                     str(expected[key]) + ', got ' + actual)
            configuration = target.get('configurations', {}).get(preset, preset.capitalize())
            jobs = int(target.get('build_jobs', 2))
            if jobs < 1:
                raise ValueError('build_jobs must be positive')
            command([cmake, '--build', build, '--config', configuration,
                     '--parallel', str(jobs)], source, env, deadline)
            command([ctest, '--test-dir', build, '--build-config', configuration,
                     '--output-on-failure', '--no-tests=error', '--parallel', str(jobs),
                     '--output-junit', str(build / 'gci-tests.xml')], source, env, deadline)
            if target.get('install', True):
                command([cmake, '--install', build, '--config', configuration,
                         '--prefix', cache / 'install' / preset / request['snapshot']], source, env, deadline)
            result['presets'].append({'name': preset, 'compiler': metadata, 'status': 'passed'})
        result['status'] = 'passed'
    finally:
        (lock / 'owner.json').unlink(missing_ok=True)
        lock.rmdir()


def main():
    result = {'status': 'failed'}
    try:
        request = json.loads(base64.b64decode(sys.argv[1]))
        result['target'] = request['target']['name']
        execute(request, result)
    except Exception as error:
        result['status'] = 'failed'
        result['error'] = str(error)
        emit('ERROR ' + str(error))
    emit('GCI_RESULT=' + json.dumps(result))
    return 0 if result['status'] == 'passed' else 1


if __name__ == '__main__':
    sys.exit(main())
