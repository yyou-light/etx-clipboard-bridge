#!/usr/bin/env python3
"""Local administrator entry. No downloads, credentials, or remotely supplied build options."""
import argparse
import copy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

from configure import ROOT, verify_release, write
from site_config import configure, validate, wave_settings_id
from wave_runtime import (stage, pinned, require, check_linkage, child_environment,
                          wave_runtime_environment)


def build(tree, compiler, verdi, jobs, abi):
    for path in (tree, compiler, verdi, Path(sys.executable)):
        require(path.is_absolute() and re.fullmatch(r'/[A-Za-z0-9_+./@-]+', str(path)), 'WAVE_BUILD_PATH')
    require(1 <= jobs <= 32 and compiler.is_file(), 'WAVE_BUILD_OPTIONS')
    lib = verdi / 'share/NPI/lib/LINUX64'
    if abi == 'auto':
        out = subprocess.run(['nm', '-D', '-C', str(lib / 'libnpiL1.so')], timeout=30,
                             check=True, stdout=subprocess.PIPE).stdout
        variants = {int(b'__cxx11' in row) for row in out.splitlines() if b'npi_fsdb_sig_value_at(' in row}
        require(len(variants) == 1, 'NPI_ABI_AMBIGUOUS')
        abi = str(variants.pop())
    cwd = tree / 'xdebug'
    header = cwd / 'build/build_info.h'
    header.parent.mkdir(mode=0o700)
    schema = sha256((cwd / 'specs/actions/actions.yaml').read_bytes()).hexdigest()
    header.write_text('#pragma once\n#define XDEBUG_GIT_REVISION "unknown"\n'
                      f'#define XDEBUG_SCHEMA_REVISION "{schema}"\n#define XDEBUG_BUILD_ID "local-{schema}"\n')
    env = dict(os.environ, VERDI_HOME=str(verdi), NOVAS_HOME=str(verdi), XVERIF_HOME=str(tree),
               PATH=f"{compiler.parent}:{Path(sys.executable).parent}:{os.environ['PATH']}",
               LD_LIBRARY_PATH=str(lib) + ':' + os.environ.get('LD_LIBRARY_PATH', ''),
               PYTHONDONTWRITEBYTECODE='1')
    args = ['make', '-j' + str(jobs), '-o', 'build/build_info.h', 'CXX=' + str(compiler),
            'PYTHON=' + sys.executable, 'VERDI_HOME=' + str(verdi),
            'CXXSTD=-std=c++11 -D_GLIBCXX_USE_CXX11_ABI=' + abi, 'COVERAGE_CXXFLAGS=-O1 -g0']
    for goal in ('npi-toolchain-check', 'all'):
        subprocess.run([*args, goal], cwd=cwd, env=env, stdin=subprocess.DEVNULL, timeout=1800, check=True)


def activate(root, desired, linux):
    path = root / '.private/site.json'
    before = path.read_bytes()
    current = configure(path)
    validate(desired)
    new = copy.deepcopy(current)
    new['wave'] = desired['wave']
    new['permissions']['wave_fsdbs'] = desired['permissions']['wave_fsdbs']
    require(new == desired, 'ONLY_WAVE_SETTINGS_ALLOWED')
    changes = [(path, before, new)]
    if linux:
        if 'native' in new['wave']:
            pinned(new['wave'])
        server = root / 'server-control-online.json'
        require(not server.is_symlink(), 'CONTROL_LINK_REJECTED')
        original = server.read_bytes()
        control = json.loads(original)
        require(control['site_config'] == str(path) and
                Path(current['remote']['install_root']) == root, 'WAVE_INSTALL_PATH_MISMATCH')
        control.update(wave_fsdbs=new['permissions']['wave_fsdbs'],
                       **{'wave_' + k: new['wave'][k] for k in ('enabled', 'root', 'release')})
        changes.append((server, original, control))
    changes = [(p, raw, data) for p, raw, data in changes if json.loads(raw) != data]
    after = wave_settings_id(new)
    if not changes:
        return dict(changed=False, wave_native=after)
    store = root / '.private/wave-backups' / uuid.uuid4().hex
    require(not store.parent.is_symlink(), 'WAVE_BACKUP_LINK')
    store.mkdir(mode=0o700, parents=True)
    installed = []
    try:
        for target, baseline, data in changes:
            write(store / target.name, baseline)
            require((store / target.name).read_bytes() == baseline, 'WAVE_BACKUP_FAILED')
            require(not target.is_symlink() and target.read_bytes() == baseline, 'WAVE_CONFIG_CHANGED')
            write(target, data)
            installed.append((target, baseline, data))
            require(json.loads(target.read_bytes()) == data, 'WAVE_CONFIG_VERIFY')
    except Exception:
        for target, baseline, data in reversed(installed):
            if json.loads(target.read_bytes()) == data:
                write(target, baseline)
        raise
    return dict(changed=True, backup=store.name, wave_native=after)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='op', required=True)
    install = commands.add_parser('stage')
    install.add_argument('--root', required=True, type=Path)
    install.add_argument('--source', required=True, type=Path)
    install.add_argument('--build', action='store_true')
    install.add_argument('--compiler', type=Path)
    install.add_argument('--verdi-home', type=Path)
    install.add_argument('--jobs', type=int, default=4)
    install.add_argument('--abi', choices=('0', '1', 'auto'), default='auto')
    commands.add_parser('check')
    apply = commands.add_parser('apply')
    apply.add_argument('--site', required=True, type=Path)
    args = parser.parse_args()
    verify_release()
    if args.op == 'apply':
        require(args.site.stat().st_size <= 65536, 'SITE_SIZE_LIMIT')
        desired = configure(args.site)
        if os.name == 'posix':
            from session_files import file_lock
            with file_lock(ROOT / '.private/state/restart.lock'):
                return activate(ROOT, desired, True)
        return activate(ROOT, desired, False)
    require(os.name == 'posix', 'WAVE_LINUX_REQUIRED')
    if args.op == 'stage':
        builder = None
        if args.build:
            require(args.compiler and args.verdi_home, 'WAVE_BUILD_OPTIONS')
            def builder(tree):
                build(tree, args.compiler, args.verdi_home, args.jobs, args.abi)
        return stage(args.source, args.root, builder)
    settings = configure()
    env, version = wave_runtime_environment(settings, child_environment(settings))
    check_linkage(env)
    return dict(version=version, release=settings['wave']['release'], npi_linked=True,
                wave_native=wave_settings_id(settings))


if __name__ == '__main__':
    try:
        print(json.dumps(main()))
    except Exception as exc:
        print('WAVE_SETUP_FAILED ' + (str(exc) if isinstance(exc, (RuntimeError, ValueError))
              else type(exc).__name__), file=sys.stderr)
        raise SystemExit(1)
