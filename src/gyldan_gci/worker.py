"""Standard-library-only worker, sent over SSH by gci.py; not a login-shell script."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import secrets
import shutil
import signal
import struct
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


def test_environments(target):
    environments = target.get('test_environments')
    if environments is None and 'test_environments' not in target:
        return {}
    if not isinstance(environments, dict) or not environments:
        raise ValueError(target['name'] + ' needs a nonempty test_environments mapping')
    for name, settings in environments.items():
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', name):
            raise ValueError(target['name'] + ' has an invalid test environment name')
        if (not isinstance(settings, dict) or settings.keys() != {'fixture_root', 'filesystem'}
                or not all(isinstance(value, str) and value.strip() for value in settings.values())):
            raise ValueError(target['name'] + '/' + name + ' needs fixture_root and filesystem strings')
    return environments


def mount_info(path, columns, env, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError('Target deadline exceeded')
    mount = subprocess.run(['findmnt', '--noheadings', '--output', columns, '--target', str(path)],
                           env=env, capture_output=True, text=True, timeout=remaining, check=True)
    return mount.stdout.strip()


def require_build_storage(mount, directories, env, deadline):
    checked = {mount}
    for directory in directories:
        existing = directory.resolve()
        if not existing.is_relative_to(mount):
            raise ValueError('Build storage escapes the configured mount: ' + str(directory))
        # findmnt needs an existing path. A directory not yet made will
        # inherit the mount of its nearest existing ancestor.
        while not existing.exists():
            existing = existing.parent
        if existing not in checked:
            if mount_info(existing, 'TARGET', env, deadline) != str(mount):
                raise ValueError('Build storage is on a different mount: ' + str(directory))
            checked.add(existing)


@contextmanager
def build_slot(root, required_mount, deadline):
    if not required_mount:
        yield
        return
    import fcntl

    with (root / '.build-slot').open('a') as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError('Target deadline exceeded waiting for the build slot') from None
                time.sleep(min(remaining, 0.25))
        yield


def run_fixture_tests(args, source, env, deadline, settings, result, junit):
    root = Path(settings['fixture_root']).expanduser()
    if not root.is_absolute() or not root.is_dir():
        raise ValueError('Fixture root must be an existing absolute directory: ' + str(root))
    actual = mount_info(root.resolve(), 'FSTYPE', env, deadline)
    result['filesystem'] = actual
    expected = settings['filesystem']
    if actual != expected:
        raise ValueError('Expected fixture filesystem ' + expected + ', got ' + actual + ' at ' + str(root))
    with tempfile.TemporaryDirectory(prefix='gci-', dir=root) as fixture:
        path = Path(fixture).resolve()
        test_env = dict(env, TMPDIR=str(path), TEMP=str(path), TMP=str(path),
                        GYLDAN_FILES_EXPECT_FILESYSTEM=expected, GCI_TEST_REPORT=str(junit))
        command(args, source, test_env, deadline)


def safe_path(base, name):
    relative = PurePosixPath(name)
    if (not relative.parts or relative.as_posix() != name or relative.is_absolute()
            or '..' in relative.parts or ':' in name or '\\' in name):
        raise ValueError('Unsafe snapshot path')
    path = base.joinpath(*relative.parts)
    if not path.resolve().is_relative_to(base.resolve()):
        raise ValueError('Snapshot path escapes owned cache')
    if path.is_symlink() or any(p.is_symlink() for p in path.parents if p != base.parent):
        raise ValueError('Symlink in owned cache')
    return path


def write_cache_json(path, content):
    temporary = path.with_suffix('.json.new')
    temporary.write_text(json.dumps(content, sort_keys=True), encoding='utf-8')
    temporary.replace(path)


PROBE_PREFIX = '.gci-path-check-'
PROBE_RECORD = '.gci-path-check.json'


def remove_cache_probe(source):
    record = source.parent / PROBE_RECORD
    if not record.exists():
        return
    name = json.loads(record.read_text(encoding='utf-8'))
    if not isinstance(name, str):
        raise ValueError('Invalid source cache probe record')
    probe = safe_path(source, name)
    if not re.fullmatch(re.escape(PROBE_PREFIX) + '[0-9a-f]{16}', probe.name):
        raise ValueError('Invalid source cache probe record')
    if probe.exists():
        shutil.rmtree(probe)
    record.unlink()


@contextmanager
def source_cache_probe(source, parent):
    record = source.parent / PROBE_RECORD
    while True:
        probe = parent / (PROBE_PREFIX + secrets.token_hex(8))
        if not os.path.lexists(probe):
            break
    # A killed worker can leave this directory under the live source path.
    # Record its ownership outside source before creating any placeholders.
    write_cache_json(record, probe.relative_to(source).as_posix())
    try:
        probe.mkdir(mode=0o700)
    except FileExistsError:
        record.unlink()
        raise
    try:
        yield probe
    finally:
        remove_cache_probe(source)


def verify_cache_paths(source, directories, manifest, previous):
    """Check incoming names against the directory policies in the live cache."""
    if source.is_symlink():
        raise ValueError('Symlink in owned cache')
    if not source.is_dir():
        return set(), []

    children = {directory: {} for directory in directories}
    for directory in sorted(directories):
        if directory.parts:
            children[directory.parent][directory.name] = True
    for name in manifest:
        path = PurePosixPath(name)
        children[path.parent][path.name] = False

    retained = set()
    replaced = []
    previous_directories = None

    def check_owned_subtree(directory):
        if directory.relative_to(source).as_posix() not in previous_directories:
            return False
        for entry in directory.iterdir():
            if entry.is_symlink():
                return False
            if entry.is_dir():
                if not check_owned_subtree(entry):
                    return False
            elif not entry.is_file() or entry.relative_to(source).as_posix() not in previous:
                return False
        return True

    def verify_directory_replacement(child, status, existing):
        nonlocal previous_directories
        # Match the alias by identity; the filesystem determines which names
        # alias, while enumeration gives the spelling recorded by the cache.
        matches = [child.parent / name for name in existing
                   if os.path.samestat((child.parent / name).lstat(), status)]
        if previous_directories is None:
            previous_directories = {parent.as_posix() for name in previous
                                    for parent in PurePosixPath(name).parents}
        if len(matches) != 1 or not check_owned_subtree(matches[0]):
            raise ValueError('Cannot change spelling of unowned source cache directory: ' +
                             child.relative_to(source).as_posix())
        replaced.append(child)

    def verify_directory(relative, destination, live):
        entries = children[relative]
        existing = {entry.name for entry in destination.iterdir()} if live else set()
        future = {}
        for name, directory in entries.items():
            if live and directory:
                child = safe_path(destination, name)
                if child.is_dir():
                    status = child.stat()
                    if name in existing:
                        retained.add((status.st_dev, status.st_ino))
                        verify_directory(relative / name, child, live=True)
                        continue
                    # Remove the old wholly owned subtree through stale-file
                    # cleanup. Probe the new directory as a fresh child.
                    verify_directory_replacement(child, status, existing)
            if directory:
                future[name] = relative / name

        # Directory listings prove that exact names already coexist. Probe
        # new siblings in a scratch child to inherit the directory's policy.
        if future or entries.keys() - existing:
            if live:
                with source_cache_probe(source, destination) as probe:
                    create_probe_entries(probe, relative, future)
            else:
                create_probe_entries(destination, relative, future)

    def create_probe_entries(probe, relative, future):
        for name, directory in children[relative].items():
            entry = probe / name
            try:
                if directory:
                    entry.mkdir()
                else:
                    with entry.open('xb'):
                        pass
            except FileExistsError as error:
                raise ValueError('Colliding snapshot path in source cache: ' +
                                 (relative / name).as_posix()) from error
        for name, path in future.items():
            verify_directory(path, probe / name, live=False)

    verify_directory(PurePosixPath('.'), source, live=True)
    return retained, replaced


def stage_source(cache, expected_hash):
    """Validate every payload before synchronizing our owned source tree."""
    source = cache / 'source'
    remove_cache_probe(source)
    with tempfile.TemporaryDirectory(prefix='incoming-', dir=cache) as temporary:
        staging = Path(temporary)
        manifest, received = None, {}
        directories = {PurePosixPath('.')}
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
                digest = hashlib.sha256()
                # Create each distinct logical entry exclusively. The worker
                # filesystem decides whether two spellings alias.
                try:
                    for parent in reversed(PurePosixPath(name).parents):
                        if parent not in directories:
                            staging.joinpath(*parent.parts).mkdir()
                            directories.add(parent)
                    with destination.open('xb') as output:
                        while True:
                            chunk = stream.read(1024 * 1024)
                            if not chunk:
                                break
                            digest.update(chunk)
                            output.write(chunk)
                except FileExistsError as error:
                    raise ValueError('Colliding snapshot path: ' + name) from error
                received[name] = digest.hexdigest()
        if not isinstance(manifest, dict) or set(manifest) != set(received):
            raise ValueError('Snapshot manifest does not match archive')
        canonical = json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()
        if hashlib.sha256(canonical).hexdigest() != expected_hash:
            raise ValueError('Snapshot manifest hash mismatch')
        for name, item in manifest.items():
            if item['sha256'] != received[name] or item['mode'] not in (0o644, 0o755):
                raise ValueError('Snapshot content hash/mode mismatch')
        previous_file = cache / 'manifest.json'
        previous = json.loads(previous_file.read_text(encoding='utf-8')) if previous_file.exists() else {}
        retained, replaced = verify_cache_paths(source, directories, manifest, previous)
        source.mkdir(exist_ok=True)
        # Claim incoming paths before moving bytes into the live tree. An
        # interrupted run then leaves enough ownership information for retry.
        if set(manifest) - set(previous):
            write_cache_json(previous_file, previous | manifest)
        # Remove only files claimed by our cache, never host directories.
        for name in set(previous) - set(manifest):
            destination = safe_path(source, name)
            if destination.is_file():
                destination.unlink()
            parent = destination.parent
            while parent != source:
                try:
                    status = parent.stat()
                    if (status.st_dev, status.st_ino) in retained:
                        break
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
        for directory in replaced:
            if os.path.lexists(directory):
                raise ValueError('Could not remove old spelling of source cache directory: ' +
                                 directory.relative_to(source).as_posix())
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
        write_cache_json(previous_file, manifest)
        emit('SOURCE ' + str(len(manifest)) + ' files, ' + str(changed) + ' changed')
        return source


ELF_TARGETS = {
    (3, 32): 'x86',
    (8, 32): 'mips',
    (8, 64): 'mips64',
    (20, 32): 'ppc',
    (21, 64): 'ppc64',
    (22, 32): 's390',
    (22, 64): 's390x',
    (40, 32): 'arm',
    (62, 32): 'x86_64-x32',
    (62, 64): 'x86_64',
    (183, 32): 'arm64-ilp32',
    (183, 64): 'arm64',
    (243, 32): 'riscv32',
    (243, 64): 'riscv64',
    (258, 32): 'loongarch32',
    (258, 64): 'loongarch64',
}

COFF_TARGETS = {
    0x014c: ('x86', 32),
    0x01c0: ('arm', 32),
    0x01c4: ('arm', 32),
    0x8664: ('x86_64', 64),
    0xaa64: ('arm64', 64),
}

MACH_TARGETS = {
    7: ('x86', 32),
    12: ('arm', 32),
    18: ('ppc', 32),
    0x01000007: ('x86_64', 64),
    0x0100000c: ('arm64', 64),
    0x01000012: ('ppc64', 64),
    0x0200000c: ('arm64_32', 32),
}


def mach_target(cpu, subtype):
    target = MACH_TARGETS[cpu]
    if cpu == 0x0100000c and subtype & 0xffffff == 2:
        return 'arm64e', 64
    if cpu == 0x01000007 and subtype & 0xffffff == 8:
        return 'x86_64h', 64
    return target


def archive_targets(data):
    targets = set()
    offset = 8
    while offset < len(data):
        header = data[offset:offset + 60]
        if header[58:60] != b'`\n':
            raise ValueError('Invalid compiler ABI archive member')
        name = header[:16].strip()
        size = int(header[48:58])
        start = offset + 60
        end = start + size
        offset = end + (size & 1)
        if size < 0 or offset > len(data):
            raise ValueError('Invalid compiler ABI archive member size')
        if name.startswith(b'#1/'):
            length = int(name[3:])
            if not 0 < length <= size:
                raise ValueError('Invalid compiler ABI archive member name')
            name = data[start:start + length].rstrip(b'\0')
            start += length
        if name in (b'/', b'//', b'/SYM64/') or name.startswith(b'__.SYMDEF'):
            continue
        targets.update(artifact_targets(data[start:end]))
    return targets


def artifact_targets(data):
    """Read machine and ABI width from CMake's compiled compiler-ABI artifact."""
    magic = data[:4]
    if magic == b'\x7fELF':
        width = {1: 32, 2: 64}[data[4]]
        endian = {1: '<', 2: '>'}[data[5]]
        machine, = struct.unpack_from(endian + 'H', data, 18)
        return {(ELF_TARGETS[machine, width], width)}
    if magic in (b'\xfe\xed\xfa\xce', b'\xfe\xed\xfa\xcf',
                 b'\xce\xfa\xed\xfe', b'\xcf\xfa\xed\xfe'):
        endian = '>' if magic[0] == 0xfe else '<'
        cpu, subtype = struct.unpack_from(endian + 'II', data, 4)
        return {mach_target(cpu, subtype)}
    if magic in (b'\xca\xfe\xba\xbe', b'\xca\xfe\xba\xbf',
                 b'\xbe\xba\xfe\xca', b'\xbf\xba\xfe\xca'):
        endian = '>' if magic[0] == 0xca else '<'
        record = struct.Struct(endian + ('IIQQII' if 0xbf in magic else 'IIIII'))
        count, = struct.unpack_from(endian + 'I', data, 4)
        if not 0 < count <= (len(data) - 8) // record.size:
            raise ValueError('Invalid universal compiler ABI architecture table')
        targets = set()
        for index in range(count):
            cpu, subtype, start, size, *_ = record.unpack_from(data, 8 + index * record.size)
            if not 0 < start < start + size <= len(data):
                raise ValueError('Invalid universal compiler ABI slice size')
            target = mach_target(cpu, subtype)
            if artifact_targets(data[start:start + size]) != {target}:
                raise ValueError('Compiler ABI slice disagrees with its architecture table')
            targets.add(target)
        return targets
    if data.startswith(b'!<arch>\n'):
        return archive_targets(data)
    if data.startswith(b'MZ'):
        pe_offset, = struct.unpack_from('<I', data, 0x3c)
        if data[pe_offset:pe_offset + 4] != b'PE\0\0':
            raise ValueError('Invalid PE compiler ABI signature')
        machine, = struct.unpack_from('<H', data, pe_offset + 4)
        optional_magic, = struct.unpack_from('<H', data, pe_offset + 24)
        target = COFF_TARGETS[machine]
        if target[1] != {0x10b: 32, 0x20b: 64}[optional_magic]:
            raise ValueError('Compiler ABI PE machine and pointer width disagree')
        return {target}
    machine, sections = struct.unpack_from('<HH', data)
    if len(data) >= 20 and sections:
        return {COFF_TARGETS[machine]}
    raise ValueError('Unrecognized C++ compiler ABI artifact')


def compiled_targets(compiler_file):
    artifact = compiler_file.with_name('CMakeDetermineCompilerABI_CXX.bin')
    try:
        data = artifact.read_bytes()
        targets = artifact_targets(data)
        if not targets:
            raise ValueError('Compiler ABI artifact contains no targets')
        recorded_widths = {8 * int(size) for size in re.findall(rb'INFO:sizeof_dptr\[([0-9]+)\]', data)}
        if recorded_widths and recorded_widths != {width for _, width in targets}:
            raise ValueError('Compiler ABI pointer-size markers disagree with the binary headers')
    except (OSError, IndexError, KeyError, struct.error, ValueError) as error:
        raise ValueError(f'Cannot determine C++ target architecture from {artifact.name}: {error}') from error
    return dict(sorted(targets))


def compiler_metadata(build):
    files = list((build / 'CMakeFiles').glob('*/CMakeCXXCompiler.cmake'))
    if not files:
        raise ValueError('Configured project has no C++ compiler metadata')
    compiler_file = max(files, key=lambda p: p.stat().st_mtime_ns)
    text = compiler_file.read_text(encoding='utf-8')
    result = {}
    for key in ('CMAKE_CXX_COMPILER', 'CMAKE_CXX_COMPILER_ID', 'CMAKE_CXX_COMPILER_VERSION',
                'CMAKE_CXX_COMPILER_ARCHITECTURE_ID'):
        match = re.search(r'set\(' + key + r' (?:"([^"]*)"|([^"\s)]+))\)', text)
        result[key] = (match.group(1) or match.group(2) or '') if match else ''
    system_file = compiler_file.with_name('CMakeSystem.cmake')
    system = system_file.read_text(encoding='utf-8')
    match = re.search(r'set\(CMAKE_SYSTEM_PROCESSOR "([^"]*)"\)', system)
    result['system_processor'] = match.group(1) if match else ''
    cache = (build / 'CMakeCache.txt').read_text(encoding='utf-8')
    for variable in ('CMAKE_GENERATOR', 'CMAKE_GENERATOR_PLATFORM', 'CMAKE_OSX_ARCHITECTURES'):
        match = re.search(r'^' + variable + r':[^=]+=([^\n]*)', cache, re.M)
        result[variable] = match.group(1).strip() if match else ''
    targets = compiled_targets(compiler_file)
    result['target_arch'] = ';'.join(targets)
    result['target_pointer_bits'] = targets
    return result


def normalized_arch(value):
    aliases = {'amd64': 'x86_64', 'x64': 'x86_64', 'aarch64': 'arm64', 'win32': 'x86',
               'i386': 'x86', 'i686': 'x86'}
    names = (part.strip().lower() for part in value.split(';'))
    return ';'.join(sorted(aliases.get(name, name) for name in names))


def verify_environment(metadata, expected):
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


def execute(request, result):
    target = request['target']
    presets = target.get('presets', ['debug', 'release'])
    if request['action'] == 'test' and (not isinstance(presets, list) or not presets):
        raise ValueError(target['name'] + ' needs a nonempty presets list for tests')
    environments = test_environments(target) if request['action'] == 'test' else {}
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
    for preset in presets:
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', preset):
            raise ValueError('Unsafe preset name')
    root = Path(target.get('cache', '~/.gci/cache')).expanduser().resolve()
    required_mount = target.get('build_mount')
    # A compiler/configuration change must not silently reuse CMake's old compiler.
    settings = {key: target.get(key) for key in
                ('env', 'path_prepend', 'cmake', 'ctest', 'configure_args', 'expect')}
    generator = result['requested_environment'].get('generator', '')
    multi_config = generator in ('Xcode', 'Ninja Multi-Config') or generator.startswith('Visual Studio ')
    configurations = target.get('configurations', {})
    if multi_config:
        settings['abi_configurations'] = configurations
    settings_hash = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:16]
    cache = root / request['repository'] / target['name'] / settings_hash
    install = target.get('install', True)
    if required_mount:
        mount = Path(required_mount).expanduser().resolve()
        if (not mount.is_dir() or not root.is_relative_to(mount)
                or mount_info(mount, 'TARGET', env, deadline) != str(mount)
                or mount_info(mount, 'MAJ:MIN', env, deadline)
                == mount_info('/', 'MAJ:MIN', env, deadline)):
            raise ValueError('Build cache must be on the configured non-system mount: ' + str(mount))
        # Keep build tools that honor the standard scratch and cache variables
        # on the build mount even when the login defaults point at the OS disk.
        scratch, tool_cache, pip_cache = (root / name for name in ('tmp', 'tool-cache', 'pip-cache'))
        destinations = [root, scratch, tool_cache, pip_cache, cache, cache / 'source']
        destinations.extend(cache / 'build' / preset for preset in presets)
        if install:
            destinations.extend(cache / 'install' / preset / request['snapshot'] for preset in presets)
        require_build_storage(mount, destinations, env, deadline)
        scratch.mkdir(parents=True, exist_ok=True)
        env.update(TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch),
                   XDG_CACHE_HOME=str(tool_cache), PIP_CACHE_DIR=str(pip_cache))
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
        for preset in presets:
            build = cache / 'build' / preset
            configuration = configurations.get(preset, preset.capitalize())
            args = [cmake, '--preset', preset, '-S', source, '-B', build,
                    '-DCMAKE_CXX_STANDARD=23', '-DCMAKE_CXX_EXTENSIONS=OFF']
            args += target.get('configure_args', [])
            if multi_config:
                args.append('-DCMAKE_TRY_COMPILE_CONFIGURATION=' + configuration)
            if (source / '_gci_deps').is_dir():
                args.append('-DGYLDAN_DEPENDENCY_ROOT=' + str(source / '_gci_deps'))
            jobs = int(target.get('build_jobs', 2))
            if jobs < 1:
                raise ValueError('build_jobs must be positive')
            with build_slot(root, required_mount, deadline):
                command(args, source, env, deadline)
                metadata = compiler_metadata(build)
                emit('COMPILER ' + json.dumps(metadata))
                verify_environment(metadata, target.get('expect', {}))
                command([cmake, '--build', build, '--config', configuration,
                         '--parallel', str(jobs)], source, env, deadline)
            test_args = [ctest, '--test-dir', build, '--build-config', configuration,
                         '--output-on-failure', '--no-tests=error', '--parallel', str(jobs)]
            preset_result = {'name': preset, 'compiler': metadata, 'status': 'passed'}
            if environments:
                preset_result['test_environments'] = []
                for name, settings in environments.items():
                    junit = build / ('gci-tests-' + name + '.xml')
                    run = {'name': name, 'status': 'failed', 'expected_filesystem': settings['filesystem']}
                    preset_result['test_environments'].append(run)
                    emit('TEST ENVIRONMENT ' + preset + '/' + name)
                    try:
                        junit.unlink(missing_ok=True)
                        run_fixture_tests(test_args + ['--output-junit', str(junit)],
                                          source, env, deadline, settings, run, junit)
                        run['status'] = 'passed'
                    except (ValueError, OSError, subprocess.SubprocessError) as error:
                        run['error'] = str(error)
                        preset_result['status'] = 'failed'
                        emit('ERROR ' + preset + '/' + name + ': ' + str(error))
                    if junit.is_file():
                        run['junit'] = str(junit)
            else:
                command(test_args + ['--output-junit', str(build / 'gci-tests.xml')], source, env, deadline)
            result['presets'].append(preset_result)
            if install and preset_result['status'] == 'passed':
                command([cmake, '--install', build, '--config', configuration,
                         '--prefix', cache / 'install' / preset / request['snapshot']], source, env, deadline)
        result['status'] = ('passed' if all(row['status'] == 'passed' for row in result['presets'])
                            else 'failed')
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
