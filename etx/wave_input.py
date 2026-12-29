"""ETX Worker source guards, read-only snapshots, and private SHM conversion."""

from contextlib import ExitStack, contextmanager
import errno
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import stat
import time


class WavePathError(RuntimeError):
    pass


WAVE_FILE_LIMIT = 16 * 1024**3  # The native FSDB reader's limit.
WAVE_MEMBER_LIMIT = 128
WAVE_SNAPSHOT_LIMIT = 2 * WAVE_FILE_LIMIT
WAVE_STABILITY_SECONDS = 2
WAVE_SCAN_TIMEOUT = 10
WAVE_SNAPSHOT_TIMEOUT = 300
SHM_CONVERT_TIMEOUT = 300
SHM_CONVERTERS = ('shm2fsdb', 'simvisdbutil+vfast', 'simvisdbutil+vcd2fsdb')


def wave_file_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def wave_source_error(error):
    return WavePathError({errno.ELOOP: 'WAVE_SYMLINK_REJECTED',
                          errno.ENOTDIR: 'WAVE_PATH_REJECTED',
                          errno.ENOENT: 'WAVE_SOURCE_NOT_FOUND'}.get(error.errno, 'WAVE_SOURCE_UNREADABLE'))


@contextmanager
def wave_parent(path):
    from session_files import parent_directory

    with ExitStack() as stack:
        try:
            directory = stack.enter_context(parent_directory(path))
        except OSError as error:
            raise wave_source_error(error) from None
        yield directory


@contextmanager
def open_wave_member(directory, name, *, is_directory=False):
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode):
            raise WavePathError('WAVE_SYMLINK_REJECTED')
        expected_type = stat.S_ISDIR if is_directory else stat.S_ISREG
        if not expected_type(info.st_mode):
            raise WavePathError('WAVE_TYPE_REJECTED')
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(name, flags | (os.O_DIRECTORY if is_directory else 0), dir_fd=directory)
    except OSError as error:
        raise wave_source_error(error) from None
    try:
        actual = os.fstat(fd)
        if not expected_type(actual.st_mode) or wave_file_identity(info) != wave_file_identity(actual):
            raise WavePathError('WAVE_SOURCE_CHANGED')
        yield fd, actual
    finally:
        os.close(fd)


def check_wave_source(path):
    path = Path(path)
    with wave_parent(path) as directory:
        with open_wave_member(directory, path.name, is_directory=path.suffix.lower() == '.shm'):
            pass


def shared_wave_lock(fd):
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError as error:
        busy = error.errno in (errno.EACCES, errno.EAGAIN)
        raise WavePathError('WAVE_NATIVE_LOCK_BUSY' if busy else 'WAVE_NATIVE_LOCK_CHECK_FAILED') from None


def copy_wave_member(fd, target, identity, deadline):
    length = identity[2]
    checksum = hashlib.sha256()
    with target.open('xb') as destination:
        os.fchmod(destination.fileno(), 0o600)
        offset = 0
        while offset < length:
            if time.monotonic() >= deadline:
                raise WavePathError('WAVE_SNAPSHOT_TIMEOUT')
            block = os.pread(fd, min(1048576, length - offset), offset)
            if not block:
                raise WavePathError('WAVE_SOURCE_CHANGED')
            destination.write(block)
            checksum.update(block)
            offset += len(block)
        destination.flush()
        os.fsync(destination.fileno())
    if wave_file_identity(os.fstat(fd)) != identity:
        raise WavePathError('WAVE_SOURCE_CHANGED')
    copied = hashlib.sha256()
    with target.open('rb') as stream:
        for block in iter(lambda: stream.read(1048576), b''):
            if time.monotonic() >= deadline:
                raise WavePathError('WAVE_SNAPSHOT_TIMEOUT')
            copied.update(block)
    if target.stat().st_size != length or copied.digest() != checksum.digest():
        raise WavePathError('WAVE_SNAPSHOT_COPY_HASH_MISMATCH')
    return copied.hexdigest()


class WaveInput:
    def __init__(self, stack, path, *, managed):
        self.path = Path(path)
        self.shm = self.path.suffix.lower() == '.shm'
        self.parent = stack.enter_context(wave_parent(self.path))
        self.parent_identity = wave_file_identity(os.fstat(self.parent))[:2]
        self.directory = self.parent
        self.directory_identity = None
        if self.shm:
            self.directory, info = stack.enter_context(open_wave_member(self.parent, self.path.name, is_directory=True))
            self.directory_identity = wave_file_identity(info)[:2]
        self.members = {}
        for name in self.member_names():
            fd, info = stack.enter_context(open_wave_member(self.directory, name))
            if info.st_size > WAVE_FILE_LIMIT:
                raise WavePathError('WAVE_SOURCE_SIZE_LIMIT')
            shared_wave_lock(fd)
            self.members[name] = fd, wave_file_identity(info)
        if any(self.members[name][1][2] == 0 for name in self.members if self.shm or name == self.path.name):
            raise WavePathError('WAVE_SOURCE_EMPTY')
        self.input_mode = 'shm_conversion' if self.shm else 'snapshot'
        if managed and not self.shm and len(self.members) == 1:
            meta = os.fstat(self.members[self.path.name][0])
            if meta.st_uid == os.geteuid() and meta.st_nlink == 1:
                self.input_mode = 'direct_regression'
        self.snapshot_required = self.input_mode == 'snapshot'
        # A timed-out run may leave a usable dump. Check the locked files
        # themselves, including sidecars, even when a prior run left a log.
        time.sleep(WAVE_STABILITY_SECONDS)
        self.verify()

    def member_names(self):
        names = [] if self.shm else [self.path.name]
        deadline = time.monotonic() + WAVE_SCAN_TIMEOUT
        with os.scandir(self.directory) as entries:
            for entry in entries:
                if time.monotonic() >= deadline:
                    raise WavePathError('WAVE_DIRECTORY_SCAN_TIMEOUT')
                name = entry.name
                matches = (name.lower().endswith(('.trn', '.dsn')) if self.shm
                           else name.startswith(self.path.name + '.'))
                if matches:
                    if not self.shm and not re.fullmatch(r'[A-Za-z0-9_.-]+', name[len(self.path.name)+1:]):
                        raise WavePathError('WAVE_PATH_REJECTED')
                    if len(names) == WAVE_MEMBER_LIMIT:
                        raise WavePathError('WAVE_MEMBER_LIMIT')
                    if any(0xD800 <= ord(char) <= 0xDFFF for char in name):
                        raise WavePathError('WAVE_PATH_REJECTED')
                    names.append(name)
        names.sort()
        if self.shm and {Path(name).suffix.lower() for name in names} != {'.trn', '.dsn'}:
            raise WavePathError('SHM_COMPONENTS_REQUIRED')
        return names

    def verify(self):
        try:
            with wave_parent(self.path) as parent:
                if wave_file_identity(os.fstat(parent))[:2] != self.parent_identity:
                    raise WavePathError('WAVE_SOURCE_CHANGED')
                if self.shm:
                    info = os.stat(self.path.name, dir_fd=parent, follow_symlinks=False)
                    if not stat.S_ISDIR(info.st_mode) or wave_file_identity(info)[:2] != self.directory_identity:
                        raise WavePathError('WAVE_SOURCE_CHANGED')
                    directory = self.directory
                else:
                    directory = parent
                if self.member_names() != list(self.members):
                    raise WavePathError('WAVE_SOURCE_CHANGED')
                for name, (_, identity) in self.members.items():
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or wave_file_identity(info) != identity:
                        raise WavePathError('WAVE_SOURCE_CHANGED')
        except FileNotFoundError:
            raise WavePathError('WAVE_SOURCE_CHANGED') from None

    def copy_to(self, directory):
        if sum(identity[2] for _, identity in self.members.values()) > WAVE_SNAPSHOT_LIMIT:
            raise WavePathError('WAVE_SNAPSHOT_SIZE_LIMIT')
        directory.mkdir(mode=0o700)
        deadline = time.monotonic() + WAVE_SNAPSHOT_TIMEOUT
        hashes = {name: copy_wave_member(fd, directory / name, identity, deadline)
                  for name, (fd, identity) in self.members.items()}
        self.verify()
        return hashes


def snapshot_wave_input(source, output):
    from tempfile import TemporaryDirectory

    destination = output / 'wave-input'
    name = source.path.name
    try:
        with TemporaryDirectory(prefix='.wave-input-', dir=output) as temporary:
            bundle = Path(temporary) / 'input'
            hashes = source.copy_to(bundle)
            # Capture identity before publication. Never adopt a file found later.
            folder = bundle.lstat()
            if (not stat.S_ISDIR(folder.st_mode) or folder.st_uid != os.geteuid()
                    or not name.lower().endswith('.fsdb') or name not in hashes
                    or hashes.keys() != source.members.keys()):
                raise WavePathError('WAVE_SNAPSHOT_IDENTITY_CHANGED')
            originals = {identity[:2] for _, identity in source.members.values()}
            identities = {}
            for member in hashes:
                info = (bundle / member).lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_nlink != 1 or (info.st_dev, info.st_ino) in originals
                        or info.st_size != source.members[member][1][2]):
                    raise WavePathError('WAVE_SNAPSHOT_IDENTITY_CHANGED')
                identities[member] = wave_file_identity(info)
            os.replace(bundle, destination)
    except OSError as error:
        code = errno.errorcode.get(error.errno, 'IO_ERROR')
        raise WavePathError('WAVE_SNAPSHOT_' + code) from None
    proof = {'fsdb_sha256': hashes.pop(name), 'bytes': source.members[name][1][2],
             'native_lock_sha256': hashes.pop(name + '.lock', None),
             'sidecar_sha256': {member[len(name) + 1:]: sha for member, sha in hashes.items()}}
    owner = destination / name, (folder.st_dev, folder.st_ino), identities
    return destination / name, proof, owner


def retire_snapshot(owner, started, result):
    """Retire only copies tracked before publication and released by this request."""
    if started:
        if not isinstance(result, dict) or not isinstance(result.get('lsf'), dict):
            return 'retained_unconfirmed'
        lsf = result['lsf']
        release = result.get('resource_release')
        if lsf.get('submitted') is not False and not (
                isinstance(release, dict) and release.get('confirmed') is True
                and lsf.get('terminal_confirmed') is True):
            return 'retained_unconfirmed'
    path, parent, identities = owner
    import fcntl
    removed = 0
    try:
        with ExitStack() as stack:
            directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            stack.callback(os.close, directory)
            folder = os.fstat(directory)
            if (folder.st_dev, folder.st_ino) != parent or folder.st_uid != os.geteuid():
                return 'retained_identity'
            # Preflight the whole bundle before unlinking anything. Never scan
            # for additional files. Native readers may rewrite their own locks.
            held = {}
            for member, identity in identities.items():
                mutable_lock = member in (path.name + '.lock', path.name + '.slock')
                try:
                    info = os.stat(member, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    if mutable_lock:
                        continue
                    raise
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
                    return 'retained_identity'
                observed = wave_file_identity(info)
                if observed != identity and (not mutable_lock or observed[:2] != identity[:2]):
                    return 'retained_identity'
                fd = os.open(member, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
                stack.callback(os.close, fd)
                if wave_file_identity(os.fstat(fd)) != observed:
                    return 'retained_identity'
                # ETX readers use POSIX locks. A second flock conflicts on NFS.
                fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if observed == identity:
                    held[member] = fd
            for member, fd in held.items():
                info = os.stat(member, dir_fd=directory, follow_symlinks=False)
                if (wave_file_identity(info) != identities[member]
                        or wave_file_identity(os.fstat(fd)) != identities[member]
                        or not os.path.samestat(folder, path.parent.lstat())):
                    return 'partial_identity' if removed else 'retained_identity'
                os.unlink(member, dir_fd=directory)
                removed += 1
            return 'removed' if removed == len(identities) else 'partial_native_lock'
    except OSError as error:
        return ('partial_' if removed else 'retained_') + errno.errorcode.get(error.errno, 'IO_ERROR')


def installed_wave_tool(name, home, directories):
    root = home.resolve()
    for directory in directories:
        if directory.is_absolute() and directory.resolve().is_relative_to(root):
            tool = shutil.which(name, path=str(directory))
            if tool and Path(tool).resolve().is_relative_to(root):
                return tool
    return None


def primary_shm_transition(source):
    design = [item for item in source.iterdir() if item.suffix.lower() == '.dsn']
    transitions = [item for item in source.iterdir() if item.suffix.lower() == '.trn']
    if len(design) == 1:
        if len(transitions) == 1:
            return transitions[0]
        primary = [item for item in transitions if item.stem.casefold() == design[0].stem.casefold()]
        if len(primary) == 1:
            return primary[0]
    design_stems = {item.stem.casefold() for item in design}
    hw_primary = [item for item in transitions
                  if item.stem.casefold().endswith('_hw') and item.stem.casefold() in design_stems]
    if len(hw_primary) == 1:
        return hw_primary[0]
    raise WavePathError('SHM_PRIMARY_TRANSITION_UNRESOLVED')


def run_conversion(argv, directory, env, stream, deadline, error_code):
    import signal
    import subprocess

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise WavePathError('SHM_CONVERT_TIMEOUT')
    with subprocess.Popen(argv, cwd=directory, env=env, stdin=subprocess.DEVNULL,
                          stdout=stream, stderr=subprocess.STDOUT, start_new_session=True) as process:
        try:
            if process.wait(timeout=remaining):
                raise WavePathError(error_code)
        except BaseException as error:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
            if isinstance(error, subprocess.TimeoutExpired):
                raise WavePathError('SHM_CONVERT_TIMEOUT') from None
            raise


def classify_shm_convert_error(log, default_code):
    try:
        tail = log.read_bytes()[-8192:].decode('utf-8', errors='replace')
    except OSError:
        return default_code
    if 'Bad end time: End time is 0' in tail or 'End time is 0' in tail:
        return 'SHM_END_TIME_ZERO'
    if '*F,LCFAIL' in tail or 'Unable to obtain a license' in tail:
        return 'SHM_LICENSE_FAILED'
    return default_code


def run_shm_converter(backend, site, source, target, log):
    deadline = time.monotonic() + SHM_CONVERT_TIMEOUT
    with log.open('xb') as stream:
        original_env = backend.child_environment(site)
        env, _ = backend.wave_runtime_environment(site, original_env)
        # The xdebug ABI preload is specific to the xdebug engine.
        env.pop('LD_PRELOAD', None)
        tool_home = Path(env['VERDI_HOME'])
        vendor_bins = [tool_home / 'bin', tool_home / 'share/bin',
                       tool_home / 'platform/linux64/bin']
        tool = installed_wave_tool('shm2fsdb', tool_home, vendor_bins)
        if tool:
            run_conversion([tool, str(source), '-o', str(target)], target.parent, env,
                           stream, deadline, 'SHM_CONVERT_FAILED')
            return 'shm2fsdb'

        if not site['wave']['native']['shm_home']:
            raise WavePathError('SHM_EXPORT_NOT_AVAILABLE')
        cadence_home = Path(site['wave']['native']['shm_home'])
        exporter = installed_wave_tool('simvisdbutil', cadence_home,
            [cadence_home / item for item in ('tools/bin', 'tools.lnx86/bin', 'bin')])
        if not exporter:
            stream.write(b'simvisdbutil is unavailable in the selected Xcelium installation.\n')
            raise WavePathError('SHM_EXPORT_NOT_AVAILABLE')
        fsdb_tool = installed_wave_tool('vfast', tool_home, vendor_bins)
        fsdb_name = 'vfast' if fsdb_tool else 'vcd2fsdb'
        if not fsdb_tool:
            fsdb_tool = installed_wave_tool(fsdb_name, tool_home, vendor_bins)
        if not fsdb_tool:
            stream.write(b'No VCD conversion utility in the selected Verdi release.\n')
            raise WavePathError('VCD_TO_FSDB_NOT_AVAILABLE')

        temporary_vcd = target.parent / 'trace.vcd'
        cadence_env = dict(original_env)
        cadence_env['PATH'] = str(Path(exporter).parent) + os.pathsep + cadence_env.get('PATH', os.defpath)
        if 'CDS_LIC_FILE' in os.environ:
            cadence_env['CDS_LIC_FILE'] = os.environ['CDS_LIC_FILE']
        library = cadence_home / 'tools.lnx86/lib/64bit'
        if library.is_dir():
            cadence_env['LD_LIBRARY_PATH'] = str(library) + os.pathsep + cadence_env.get('LD_LIBRARY_PATH', '')
        stream.write(('SHM export using simvisdbutil followed by ' + fsdb_name + '.\n').encode('ascii'))
        stream.flush()
        try:
            run_conversion([exporter, str(primary_shm_transition(source)), '-vcd', '-reginput',
                            '-output', str(temporary_vcd)], target.parent, cadence_env, stream, deadline, 'SHM_TO_VCD_FAILED')
        except WavePathError as error:
            if str(error) == 'SHM_TO_VCD_FAILED':
                stream.flush()
                raise WavePathError(classify_shm_convert_error(log, 'SHM_TO_VCD_FAILED')) from None
            raise
        if not temporary_vcd.is_file() or temporary_vcd.is_symlink() or not temporary_vcd.stat().st_size:
            raise WavePathError('SHM_VCD_OUTPUT_MISSING')
        if temporary_vcd.stat().st_size > WAVE_SNAPSHOT_LIMIT:
            raise WavePathError('SHM_VCD_OUTPUT_SIZE_LIMIT')
        names = ['-orig_scopename', '-orig_varname'] if fsdb_name == 'vfast' else []
        run_conversion([fsdb_tool, str(temporary_vcd), *names, '-o', str(target)], target.parent, env,
                       stream, deadline, 'VCD_TO_FSDB_FAILED')
        return 'simvisdbutil+' + fsdb_name


def valid_cached_fsdb(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077):
        raise WavePathError('SHM_CACHE_FILE_REJECTED')
    if info.st_size > WAVE_FILE_LIMIT:
        raise WavePathError('WAVE_SOURCE_SIZE_LIMIT')
    return info.st_size > 0


def converted_shm(source, cache_root, backend, site):
    from session_files import atomic_json, file_lock, private_directory, sync_directory
    from tempfile import TemporaryDirectory

    components = [(name, *identity[1:]) for name, (_, identity) in source.members.items()]
    key_data = json.dumps([site['wave'],str(source.path), components],sort_keys=True, separators=(',', ':')).encode('ascii')
    key = hashlib.sha256(key_data).hexdigest()
    cache = private_directory(private_directory(cache_root) / key)
    target = cache / 'trace.fsdb'
    method_path = cache / 'conversion.json'
    with file_lock(cache / 'convert.lock', timeout=2 * SHM_CONVERT_TIMEOUT):
        source.verify()
        hit = valid_cached_fsdb(target)
        elapsed = 0.0
        if hit:
            converter = 'shm2fsdb'
            if method_path.exists() or method_path.is_symlink():
                with wave_parent(method_path) as directory:
                    with open_wave_member(directory, method_path.name) as (fd, info):
                        if info.st_size > 1024:
                            raise WavePathError('SHM_CACHE_METHOD_REJECTED')
                        try:
                            converter = json.loads(os.pread(fd, 1024, 0)).get('converter')
                        except (AttributeError, ValueError):
                            raise WavePathError('SHM_CACHE_METHOD_REJECTED') from None
        else:
            with TemporaryDirectory(prefix='.convert-', suffix='.tmp', dir=cache) as temporary:
                temporary = Path(temporary)
                snapshot = temporary / source.path.name
                source.copy_to(snapshot)
                output = temporary / 'trace.fsdb'
                log = temporary / 'shm_convert.log'
                started = time.monotonic()
                try:
                    converter = run_shm_converter(backend, site, snapshot, output, log)
                finally:
                    if log.is_file():
                        os.replace(log, cache / log.name)
                elapsed = round(time.monotonic() - started, 3)
                if output.exists() or output.is_symlink():
                    with wave_parent(output) as directory:
                        with open_wave_member(directory, output.name) as (fd, info):
                            if info.st_uid != os.geteuid() or info.st_nlink != 1:
                                raise WavePathError('SHM_CACHE_FILE_REJECTED')
                            os.fchmod(fd, 0o600)
                if not valid_cached_fsdb(output):
                    raise WavePathError('SHM_CONVERT_OUTPUT_MISSING')
                source.verify()
                if converter not in SHM_CONVERTERS:
                    raise WavePathError('SHM_CACHE_METHOD_REJECTED')
                atomic_json(method_path, {'converter': converter})
                os.replace(output, target)
                sync_directory(cache)
    if converter not in SHM_CONVERTERS:
        raise WavePathError('SHM_CACHE_METHOD_REJECTED')
    return target, {'format': 'shm', 'cache_hit': hit, 'cache_key': key, 'convert_s': elapsed, 'converter': converter}
