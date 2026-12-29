"""Pin a site-built xverif tree and select its native environment."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile

EXECUTABLES = ('tools/xdebug', 'xdebug/xdebug', 'xdebug/libexec/xdebug-engine')
REQUIRED = (*EXECUTABLES, 'xverif_mcp/pyproject.toml', 'xverif_mcp/src/xverif_mcp/server.py',
            'xverif_mcp/src/xverif_loop/config.py',
            'xdebug/schemas/v1/actions/session.close.response.schema.json',
            'xdebug/schemas/v1/actions/signal.changes.response.schema.json',
            'xdebug/examples/requests/value.at.basic.json',
            'xdebug/examples/requests/signal.changes.basic.json')
TREES = ('xdebug/examples', 'xdebug/schemas', 'xdebug/specs', 'xverif_mcp/src',
         'third_party/xif_agent', 'xentry/src', 'xbit/src', 'xloc', 'xsva', 'xdebug/mcp')


def require(condition, code):
    if not condition:
        raise RuntimeError(code)


def private(path, create=False):
    require(path.is_absolute() and '..' not in path.parts and
            not any(p.is_symlink() for p in (path, *path.parents)), 'WAVE_STORE_PATH')
    if create:
        from site_config import ensure_private_directory
        ensure_private_directory(path)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o700, 'WAVE_STORE_PERMISSIONS')
    return path


def selected(source, building=False):
    yield 'xverif_mcp/pyproject.toml'
    if building:
        yield 'tools/xdebug'
        yield 'xdebug/Makefile'
    else:
        yield from EXECUTABLES
    for name in ('pyproject.toml', 'xdebug/help.txt', 'xdebug/__init__.py'):
        if (source / name).is_file():
            yield name
    build_dirs = ('mk', 'xdebug/src', 'xdebug/tools', 'xdebug/third_party', 'xdebug/include')
    for prefix in TREES + (build_dirs if building else ()):
        root = source / prefix
        require(not root.is_symlink(), 'WAVE_SOURCE_LINK')
        for path in sorted(root.rglob('*')):
            relative = path.relative_to(source)
            if any(p.startswith('.') or p == '__pycache__' for p in relative.parts):
                continue
            if prefix in ('xloc', 'xsva') and ('tests' in relative.parts or
                    path.suffix not in ('.py', '.yaml', '.json')):
                continue
            if prefix == 'xdebug/examples' and path.suffix != '.json':
                continue
            require(not path.is_symlink(), 'WAVE_SOURCE_LINK')
            if not path.is_dir() and path.suffix not in ('.pyc', '.pyo', '.pem', '.key', '.log'):
                yield relative.as_posix()


def inventory(root):
    private(root)
    entries = []
    total = 0
    for path in sorted(root.rglob('*')):
        info = path.lstat()
        require(info.st_uid == os.geteuid() and not (info.st_mode & 0o022), 'WAVE_STORE_UNSAFE')
        if stat.S_ISDIR(info.st_mode):
            continue
        total += info.st_size
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 268435456
                and len(entries) < 30000 and total <= 2**30, 'WAVE_STORE_FILE')
        with path.open('rb') as stream:
            h = sha256()
            for block in iter(lambda: stream.read(1048576), b''):
                h.update(block)
        entries.append([path.relative_to(root).as_posix(), stat.S_IMODE(info.st_mode), h.hexdigest()])
    require(set(REQUIRED).issubset({e[0] for e in entries}) and
            all(os.access(root / name, os.X_OK) for name in EXECUTABLES), 'WAVE_INSTALL_INCOMPLETE')
    meta = (root / 'xverif_mcp/pyproject.toml').read_text(encoding='utf8')
    version = re.search(r"""(?m)^version\s*=\s*['"](\d+\.\d+\.\d+)['"]""", meta)
    require(version, 'WAVE_VERSION_UNKNOWN')
    return sha256(json.dumps(entries, separators=(',', ':')).encode()).hexdigest(), version[1]


def pinned(wave):
    release = wave['release']
    require(re.fullmatch('[0-9a-f]{64}', release), 'WAVE_PIN_REQUIRED')
    folder = private(Path(wave['root'])) / 'releases' / release
    digest, version = inventory(folder)
    require(digest == release, 'WAVE_INSTALL_CHANGED')
    return folder, version


def stage(source, root, builder=None):
    source = source.absolute()
    require(source.resolve() == source and not root.resolve().is_relative_to(source), 'WAVE_SOURCE_PATH')
    releases = private(private(root, True) / 'releases', True)
    with tempfile.TemporaryDirectory(dir=releases) as tmp:
        work = private(Path(tmp) / 'tree', True)
        total = 0
        for count, name in enumerate(selected(source, bool(builder))):
            src = source / name
            require(src.resolve() == src and src.is_file(), 'WAVE_SOURCE_FILE')
            size = src.stat().st_size
            total += size
            require(size <= 268435456 and count < 30000 and total <= 2**30, 'WAVE_SOURCE_SIZE')
            dst = work / name
            dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            dst.chmod(0o700 if name == 'tools/xdebug' or os.access(src, os.X_OK) else 0o600)
        if builder:
            builder(work)
            return stage(work, root)
        digest, version = inventory(work)
        target = releases / digest
        if not target.exists():
            work.rename(target)
        require(inventory(target) == (digest, version), 'WAVE_INSTALL_CHANGED')
        return {'release': digest, 'version': version}


def child_environment(site):
    names = ('PATH', 'HOME', 'USER', 'LOGNAME', 'LANG', 'LC_ALL', 'TMPDIR', 'LM_LICENSE_FILE',
             'SNPSLMD_LICENSE_FILE', 'NOVAS_LICENSE_FILE', 'CDS_LIC_FILE', 'LSB_JOBID',
             'LSF_ENVDIR', 'LSF_SERVERDIR', 'LSF_BINDIR', 'LSF_LIBDIR')
    return {k: os.environ[k] for k in names if k in os.environ}


def wave_runtime_environment(site, original):
    wave = site['wave']
    config = wave['native']
    tool = Path(config['verdi_home'])
    npi = tool / 'share/NPI/lib/LINUX64'
    libs = [npi / name for name in ('libNPI.so', 'libnpiL1.so', 'libvfs.so')]
    require(all(p.is_file() for p in libs), 'NPI_LIBRARY_MISSING')
    home, version = pinned(wave)
    python = site['remote']['python']
    env = dict(original, VERDI_HOME=str(tool), NOVAS_HOME=str(tool), XVERIF_HOME=str(home),
               XVERIF_PYTHON=python, PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1',
               PYTHONPATH=f'{home}/xverif_mcp/src:{home}',
               PATH=f"{home}/tools:{tool}/bin:{original.get('PATH', os.defpath)}",
               LD_PRELOAD=':'.join(map(str, libs)),
               LD_LIBRARY_PATH=':'.join([str(npi), *config['library_dirs']]))
    return env, version


def check_linkage(env):
    engine = Path(env['XVERIF_HOME']) / EXECUTABLES[-1]
    result = subprocess.run(['/usr/bin/ldd', str(engine)], env=env, timeout=15,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    listing = result.stdout.decode('utf8', errors='replace')
    require(not result.returncode and 'not found' not in listing and 'cannot be preloaded' not in listing
            and all(name in listing for name in env['LD_PRELOAD'].split(':')), 'WAVE_ABI_OR_NPI_MISMATCH')
    # A global pip install must not override the selected MCP and tool wrapper.
    program = ("from xverif_mcp.import_paths import ensure_tool_import_paths;"
               "ensure_tool_import_paths();import xverif_mcp.server as s;"
               "import xverif_loop.config as c;from pathlib import Path;"
               "print(Path(s.__file__).resolve());print(Path(c.default_tool_path('xdebug')).resolve())")
    probe = subprocess.run([env['XVERIF_PYTHON'], '-B', '-c', program], cwd=env['HOME'], env=env,
                           timeout=20, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    home = Path(env['XVERIF_HOME'])
    require(not probe.returncode and probe.stdout.decode('utf8', 'replace').splitlines()[-2:] ==
            [str(home / 'xverif_mcp/src/xverif_mcp/server.py'), str(home / 'tools/xdebug')],
            'WAVE_PYTHON_OR_TOOL_MISMATCH')
