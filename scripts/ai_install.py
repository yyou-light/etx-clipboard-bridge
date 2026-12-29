#!/usr/bin/env python3
"""Noninteractive installation steps. Inspection never pairs or contacts a Worker."""
import argparse
from contextlib import redirect_stdout
from copy import deepcopy
from hashlib import sha256
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import time
import zipfile

from configure import ROOT, verify_release, windows, linux, crypto
from site_config import DEFAULT, configure, validate, release_identity, wave_settings_id

sys.path[:0] = [str(ROOT), str(ROOT / 'clients')]
import etx_bridge as bridge
from common import no_links, regular, decoded
from etx_cli import Project

BUNDLE = '.private/bootstrap/etx-clipboard-bridge-setup.zip'
SESSION = '.private/x11/session'
LIMIT = 1024


def require(condition, code):
    if not condition:
        raise ValueError(code)


def exists(root, name):
    return no_links(root / name).is_file()


def stage(root, side):
    """Recognize durable evidence only. A stored peer does not prove a live connection."""
    private = no_links(root / '.private')
    client = exists(root, SESSION + '/client.json')
    server = exists(root, 'server-control-online.json')
    site = exists(root, '.private/site.json')
    bootstrap = no_links(root / 'bootstrap')
    if side == 'windows' and client and site and not server:
        if not all(exists(root, '.private/identity/' + n) for n in ('signer.pem', 'signer-key.pem')):
            return 'review_partial'
        if exists(root, SESSION + '/server-public.pem'):
            return 'verify'
        if exists(root, SESSION + '/connection.json'):
            return 'review_partial'
        return 'handoff_or_pair' if exists(root, BUNDLE) else 'check_peer'
    if side == 'linux' and site and server and not client:
        if all(exists(root, '.private/identity/' + n) for n in ('server.pem', 'server-key.pem')):
            return 'verify_or_start'
        return 'review_partial'
    if server or private.exists() or client:
        return 'review_partial'
    if side == 'windows':
        return 'review_partial' if bootstrap.exists() else 'prepare'
    if bootstrap.is_dir():
        return ('receive' if all(exists(root, 'bootstrap/' + n)
                for n in ('site.json', 'client-public.pem')) else 'review_partial')
    return 'await_bundle'


def find_openssl(side, explicit=None):
    if explicit:
        return shutil.which(explicit)
    found = shutil.which('openssl')
    if found or side != 'windows':
        return found
    programs = os.environ.get('ProgramFiles')
    if programs and Path(programs).is_absolute():
        for directory in ('mingw64/bin', 'usr/bin'):
            file = Path(programs) / 'Git' / directory / 'openssl.exe'
            if file.is_file():
                return str(file)
    return None


def dependencies(side, tool=None):
    ok = {'python': sys.version_info >= (3, 10),
          'openssl': bool(find_openssl(side, tool))}
    if side == 'windows':
        ok['powershell'] = (Path(os.environ.get('SystemRoot', r'C:\Windows')) /
                            'System32/WindowsPowerShell/v1.0/powershell.exe').is_file()
    else:
        ok['display'] = bool(os.environ.get('DISPLAY'))
        try:
            import tkinter
            ok['tkinter'] = bool(tkinter.TkVersion)
        except ImportError:
            ok['tkinter'] = False
    return ok


def wave_environment(settings, source=None, verdi=None, compiler=None):
    """Presence checks only. Do not source scripts, import vendor code or consume licenses."""
    wave = settings['wave']
    remote = settings['remote']
    origin = 'argument'
    if not source:
        if 'native' in wave:
            origin = 'selected_release'
            source = Path(wave['root']) / 'releases' / wave['release']
        else:
            source = os.environ.get('XVERIF_HOME')
            origin = 'XVERIF_HOME' if source else 'missing'
    tool = verdi or wave.get('native', {}).get('verdi_home') or os.environ.get('VERDI_HOME')
    def has(base, relative):
        return bool(base and Path(base).is_absolute() and (Path(base) / relative).is_file())
    from wave_runtime import REQUIRED, EXECUTABLES
    tree = (all(has(source, name) for name in REQUIRED) and
            all(os.access(Path(source) / name, os.X_OK) for name in EXECUTABLES))
    build = has(source, 'xdebug/Makefile')
    tools = dict(source_origin=origin, xverif_source=build, xverif_tree=tree,
                verdi=has(tool, 'bin/verdi'),
                npi=all(has(tool, 'share/NPI/lib/LINUX64/' + name)
                        for name in ('libNPI.so', 'libnpiL1.so', 'libvfs.so')),
                compiler=bool(shutil.which(compiler or 'g++')),
                make=bool(shutil.which('make')), nm=bool(shutil.which('nm')),
                lsf=bool(shutil.which('bsub', path=remote['eda_bin'] or None)),
                configured='native' in wave, authorized_files=len(settings['permissions']['wave_fsdbs']))
    tools['missing_runtime'] = [k for k in ('verdi', 'npi', 'lsf') if not tools[k]]
    tools['missing_build'] = [k for k in ('compiler', 'make', 'nm', 'npi') if not tools[k]]
    if tree:
        action = 'check_linkage' if origin == 'selected_release' else 'stage_prebuilt'
    elif build:
        action = 'resolve_build_tools' if tools['missing_build'] else 'build_from_trusted_source'
    else:
        action = 'locate_site_xverif'
    return dict(tools, next_action=action)


def private_paths(root):
    folder = root / '.private'
    inherited = bool(root.stat().st_mode & stat.S_ISGID)
    for path in (folder, folder / 'state', folder / 'queue', folder / 'locks', folder / 'identity'):
        if path.is_symlink():
            return 'review_existing'
        if path.exists():
            info = path.stat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o700):
                return 'review_existing'
    if not folder.exists() and inherited:
        return 'normalize_new_setgid'
    return 'ok'


def inspect(root, side, args):
    step = stage(root, side)
    settings = DEFAULT
    if step in ('verify', 'handoff_or_pair', 'check_peer', 'verify_or_start'):
        settings = configure(root / '.private/site.json')
    tool = args.openssl
    if not tool and side == 'windows' and step in ('verify', 'handoff_or_pair', 'check_peer'):
        tool = decoded(regular(root / SESSION / 'client.json', 65536).read_bytes()).get('openssl')
    if not tool and side == 'linux':
        tool = settings['remote']['openssl']
    checks = dependencies(side, tool)
    mode = private_paths(root) if side == 'linux' and os.name == 'posix' else None
    if mode:
        checks['private_directories'] = mode != 'review_existing'
    missing = [key for key, value in checks.items() if not value]
    info = dict(side=side, state=step, prerequisites=checks, missing=missing,
                next_action='review_partial' if step == 'review_partial' else
                            'resolve_prerequisites' if missing else step, verified=False)
    if mode:
        info['private_directory_action'] = mode
    if args.wave:
        if side == 'linux':
            info['wave'] = wave_environment(settings, args.source, args.verdi_home, args.compiler)
        else:
            info['wave'] = dict(transport=exists(root, SESSION + '/xverif-transport.json'),
                                codex_cli=bool(shutil.which('codex')), configured='native' in settings['wave'],
                                authorized_files=len(settings['permissions']['wave_fsdbs']))
    return info


def readonly_settings(user, install, python, project, results=None):
    for path in (install, python, project, results or project):
        bridge.remote_file(path)
    tree = PurePosixPath(install)
    scope = PurePosixPath(project)
    require(not tree.is_relative_to(scope) and not scope.is_relative_to(tree), 'INSTALL_SCOPE_OVERLAP')
    dest = PurePosixPath(results or project)
    require(not tree.is_relative_to(dest) and not dest.is_relative_to(tree), 'INSTALL_SCOPE_OVERLAP')
    site = deepcopy(DEFAULT)
    site['remote'].update(user=user, install_root=install, python=python, project_root=project,
                          regression_root=results or project,
                          queue_root=str(tree / '.private/queue'), lock_root=str(tree / '.private/locks'))
    site['permissions']['read_roots'] = [project]
    return validate(site)


def prepare(args):
    require(os.name == 'nt', 'WINDOWS_REQUIRED')
    require(stage(ROOT, 'windows') == 'prepare', 'PRESERVE_EXISTING_SETUP')
    require(all(dependencies('windows', args.openssl).values()), 'WINDOWS_PREREQUISITES')
    args.openssl = find_openssl('windows', args.openssl)
    require(args.openssl, 'OPENSSL_NOT_FOUND')
    settings = readonly_settings(args.user, args.install_root, args.python, args.read_root, args.results)
    with redirect_stdout(io.StringIO()):
        windows(args, readonly_site=settings)
    file = regular(ROOT / BUNDLE)
    with zipfile.ZipFile(file) as archive:
        manifest = json.loads((ROOT / 'config/release.json').read_bytes())
        names = set(manifest['files']) | {'config/release.json', 'bootstrap/client-public.pem',
                                          'bootstrap/site.json'}
        require(set(archive.namelist()) == names and len(archive.namelist()) == len(names)
                and not archive.testzip() and json.loads(archive.read('bootstrap/site.json')) == settings
                and archive.read('bootstrap/client-public.pem') ==
                (ROOT / '.private/identity/signer.pem').read_bytes(), 'BOOTSTRAP_CONTENT_MISMATCH')
        for name in names - {'bootstrap/client-public.pem', 'bootstrap/site.json'}:
            require(archive.read(name) == (ROOT / name).read_bytes(), 'BOOTSTRAP_CONTENT_MISMATCH')
    return dict(state='handoff_or_pair', bundle=BUNDLE, sha256=sha256(file.read_bytes()).hexdigest(),
                writes_enabled=False, wave_enabled=False, verified=False)


def sample_path(site, sample):
    path = PurePosixPath(bridge.remote_file(sample))
    allowed = site['permissions']['read_roots']
    require(any(PurePosixPath(root) in path.parents for root in allowed), 'SAMPLE_OUTSIDE_READ_SCOPE')
    remote = site['remote']
    blocked = [remote[key] for key in ('install_root', 'queue_root', 'lock_root')]
    if site['wave']['root']:
        blocked.append(site['wave']['root'])
    require(not any(path.is_relative_to(root) for root in blocked)
            and path.suffix.lower() not in bridge.DOCUMENTS | {'.fsdb', '.shm', '.pem', '.key', '.pfx'},
            'SAMPLE_PATH_REJECTED')
    return path


def sample_hash(settings, sample):
    from session_files import parent_directory
    path = Path(sample_path(settings, sample))
    with parent_directory(path) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= LIMIT, 'SMALL_SAMPLE_REQUIRED')
            data = stream.read(LIMIT + 1)
            after = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            require(len(data) == info.st_size == after.st_size and os.path.samestat(info, after)
                    and info.st_mtime_ns == after.st_mtime_ns and b'\0' not in data, 'SAMPLE_CHANGED_OR_BINARY')
            data.decode('utf8')
    return sha256(data).hexdigest()


def receive(args):
    require(os.name == 'posix' and stage(ROOT, 'linux') == 'receive', 'FRESH_LINUX_BOOTSTRAP_REQUIRED')
    require(all(dependencies('linux').values()), 'LINUX_PREREQUISITES')
    require(private_paths(ROOT) != 'review_existing', 'PRIVATE_DIRECTORY_MODE')
    bootstrap = ROOT / 'bootstrap'
    site = validate(decoded(regular(bootstrap / 'site.json', 65536).read_bytes()))
    require(not site['permissions']['write_roots'] and not site['wave']['enabled'], 'READ_ONLY_SETUP_REQUIRED')
    require(Path(site['remote']['python']).samefile(sys.executable), 'WRONG_PYTHON')
    import pwd
    require(site['remote']['user'] == pwd.getpwuid(os.geteuid()).pw_name and
            Path(site['remote']['install_root']) == ROOT, 'WRONG_INSTALLATION_TARGET')
    require(site == readonly_settings(site['remote']['user'], str(ROOT), site['remote']['python'],
            site['remote']['project_root'], site['remote']['regression_root']), 'BOOTSTRAP_SETTINGS_CHANGED')
    regular(bootstrap / 'client-public.pem', 8192)
    expected = sample_hash(site, args.sample)
    with redirect_stdout(io.StringIO()):
        linux(argparse.Namespace(bootstrap=bootstrap))
    cert = ROOT / '.private/identity/server.pem'
    fingerprint = sha256(crypto('openssl', ['x509', '-in', str(cert), '-outform', 'DER'])).hexdigest()
    return dict(state='configured', next_action='start_endpoint', server_fingerprint=fingerprint,
                sample_sha256=expected, verified=False)


def verify_receiver(root):
    import uuid
    info = Project(root, uuid.uuid4().hex).rpc('hello', {}, 'verify-release')
    endpoint = info.get('endpoint') or {}
    require(endpoint.get('release') == release_identity(), 'UPGRADE_INCOMPLETE')
    return endpoint


def accept(root, site, sample, expected, rid, resume=False):
    require(re.fullmatch('[0-9a-f]{32}', rid), 'BAD_REQUEST_ID')
    require(re.fullmatch('[0-9a-fA-F]{64}', expected), 'BAD_SAMPLE_SHA256')
    sample_path(site, sample)
    state = no_links(root / '.work/bridge-read')
    journal = no_links(state / 'install-check' / rid / 'request.json')
    project = dict(version=1, id='install-check', state_dir=str(state), read_roots=[], read_paths=[sample])
    channel = dict(version=1, clipboard=True, runner=None)
    spec = dict(path=sample, mode='offline', kind='text', expected_bytes=None, timeout_seconds=120)
    if resume:
        require(journal.is_file(), 'NO_ORIGINAL_JOURNAL')
        previous = decoded(regular(journal, 65536).read_bytes())
        require(previous['spec'] == spec and previous['transport'] == 'clipboard'
                and previous['request_id'] == rid, 'ACCEPTANCE_CONTEXT_CHANGED')
    else:
        require(not journal.exists() and not no_links(root / '.work/x11/session' / rid).exists(),
                'REQUEST_EXISTS_USE_RESUME')
    verify_receiver(root)
    result = bridge.execute(channel, project, rid, None if resume else spec)
    require(result.get('ok') is True and result['request_id'] == rid and result['source'] == sample
            and result['transport'] == 'clipboard', 'ACCEPTANCE_IDENTITY_MISMATCH')
    path = root / '.work/x11/session' / rid / 'file.txt'
    require(Path(result['local']) == path, 'ACCEPTANCE_LOCAL_PATH')
    data = regular(path, LIMIT).read_bytes()
    require(0 < len(data) == result['bytes'] and sha256(data).hexdigest() ==
            result['sha256'] == expected.lower(), 'ACCEPTANCE_HASH_MISMATCH')
    return dict(state='accepted', request_id=rid, sha256=result['sha256'],
                bytes=len(data), transport='clipboard', verified=True)


def check_mcp(root, settings):
    """Check only local stdio initialization and tools/list. No query, scheduler or registration."""
    require('native' in settings['wave'] and settings['permissions']['wave_fsdbs'], 'WAVE_NOT_CONFIGURED')
    config = regular(root / SESSION / 'xverif-transport.json', 65536)
    require(decoded(config.read_bytes()) == dict(transport='x11', project_root=str(root),
            install_root=settings['remote']['install_root']), 'MCP_INSTALL_MISMATCH')
    command = [sys.executable, '-B', str(root / 'clients/xverif_mcp.py'), '--config', str(config)]
    messages = [
        dict(jsonrpc='2.0', id=1, method='initialize', params=dict(protocolVersion='2025-06-18',
             capabilities={}, clientInfo=dict(name='installation-check', version='1'))),
        dict(jsonrpc='2.0', method='notifications/initialized'),
        dict(jsonrpc='2.0', id=2, method='tools/list', params={})]
    env = dict(os.environ, ETX_X11_SITE=str(root / '.private/site.json'))
    reply = subprocess.run(command, input=b''.join(json.dumps(m).encode() + b'\n' for m in messages),
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=root, env=env, timeout=20)
    require(not reply.returncode and len(reply.stdout) <= 1048576, 'MCP_START_FAILED')
    responses = [decoded(line) for line in reply.stdout.splitlines()]
    require([r.get('id') for r in responses] == [1, 2] and
            responses[0]['result']['serverInfo']['version'] == release_identity()['version'],
            'MCP_HANDSHAKE_FAILED')
    tools = {t['name']: t for t in responses[1]['result']['tools']}
    require(set(tools) == {'xverif_bridge_probe', 'xverif_wave_query', 'xverif_bridge_result',
                           'xverif_bridge_status'}, 'MCP_TOOLS_MISSING')
    properties = tools['xverif_wave_query']['inputSchema']['properties']
    require(properties['queries']['maxItems'] == 16, 'MCP_NATIVE_LIMIT_MISMATCH')
    files = properties['fsdb']['enum']
    require(sorted(files) == sorted(settings['permissions']['wave_fsdbs']), 'MCP_SCOPE_MISMATCH')
    return dict(state='local_mcp_ready', tools=sorted(tools), registered=False, verified=False)


def receipt_check(root, settings, rid, kind):
    """Read only a completed local receipt for this peer, release and wave configuration."""
    require(re.fullmatch('[0-9a-f]{32}', rid), 'BAD_REQUEST_ID')
    directory = root / SESSION
    request = directory / 'bridge-state-x11/requests' / (rid + '.json')
    record = decoded(regular(request, 65536, True).read_bytes())
    require(record.get('request_id') == rid and record.get('kind') == kind, 'RECEIPT_KIND_MISMATCH')
    peer = regular(directory / 'server-public.pem', 8192, True)
    require(record.get('peer_sha256') == sha256(peer.read_bytes()).hexdigest() and
            record.get('bridge_release') == release_identity() and
            'native' in settings['wave'] and record.get('native') == wave_settings_id(settings),
            'RECEIPT_CONTEXT_MISMATCH')
    if record.get('state') != 'complete':
        return 'pending'
    if record.get('error'):
        return 'failed'
    cache = root / '.work/x11/xverif' / (rid + '.result.json')
    raw = regular(cache, 262144, True).read_bytes()
    require(sha256(raw).hexdigest() == record.get('result_cache_sha256'), 'CACHED_RESULT_HASH_MISMATCH')
    result = decoded(raw)
    require(result.get('request_id') == rid and result.get('transport') == 'x11', 'RECEIPT_ID_MISMATCH')
    if kind == 'wave':
        require(result.get('fsdb') == record['options']['fsdb'] and
                result['fsdb'] in settings['permissions']['wave_fsdbs'], 'RECEIPT_SCOPE_MISMATCH')
        if (result.get('resource_release', {}).get('confirmed') is not True or
                result.get('result', {}).get('lsf', {}).get('terminal_confirmed') is not True or
                result.get('result', {}).get('query_ok') is not True):
            return 'failed'
    return 'verified_receipt' if result.get('verified') is True and result.get('status') == 'exited' else 'failed'


def worker_check(settings, profile):
    directory = no_links(Path(settings['remote']['queue_root']) / 'workers')
    now = time.time()
    matches = []
    for path in directory.glob('*.json'):
        item = decoded(regular(path, 65536, True).read_bytes())
        if (item.get('profile') == profile and item.get('id') == path.stem and
                item.get('parallel') is True and item.get('command_certificate') and
                0 <= now - item.get('at', 0) < 15):
            matches.append('busy' if item.get('busy') else 'idle')
    return matches[0] if len(matches) == 1 else 'ambiguous' if matches else 'no_fresh_heartbeat'


def audit(root, side, args):
    """No dispatch. Live hello and local vendor loading require explicit flags."""
    state = stage(root, side)
    result = dict(side=side, state=state, verified=False, pairing='not_checked', live_release='not_checked',
                  receiver='not_checked', worker='not_checked', local_mcp='not_checked',
                  npi='not_checked', backend='not_checked', waveform='not_checked')
    if side == 'windows':
        require(not args.worker and not args.check_linkage, 'LINUX_REQUIRED')
        paired = state == 'verify'
        result['pairing'] = 'peer_saved' if paired else 'not_paired'
        require(paired or not (args.online or args.probe_id or args.wave_id), 'PAIRED_WINDOWS_REQUIRED')
        if state not in ('verify', 'handoff_or_pair', 'check_peer'):
            return result
        settings = configure(root / '.private/site.json')
        if 'native' in settings['wave'] and settings['permissions']['wave_fsdbs']:
            result['local_mcp'] = check_mcp(root, settings)['state']
        else:
            result['local_mcp'] = 'wave_not_configured'
        if args.online:
            endpoint = verify_receiver(root)
            result['live_release'] = 'matched'
            if 'native' in settings['wave']:
                require(endpoint.get('wave_native') == wave_settings_id(settings), 'WAVE_SITE_MISMATCH')
        if args.probe_id:
            result['backend'] = receipt_check(root, settings, args.probe_id, 'wave_probe')
        if args.wave_id:
            result['waveform'] = receipt_check(root, settings, args.wave_id, 'wave')
        result['verified'] = (result['live_release'] == 'matched' and
                              result['local_mcp'] == 'local_mcp_ready' and
                              result['backend'] == result['waveform'] == 'verified_receipt')
    else:
        require(not (args.online or args.probe_id or args.wave_id), 'WINDOWS_REQUIRED')
        if state != 'verify_or_start':
            return result
        from session_agent import endpoint_snapshot, receiver_ready, load_config
        from session_runner_pause import identity
        config = load_config(root / 'server-control-online.json')
        settings = configure(root / '.private/site.json')
        snapshot = endpoint_snapshot(no_links(Path(config['state'] + '-status')))
        child = snapshot['receiver']
        native = wave_settings_id(settings) if 'native' in settings['wave'] else None
        result['receiver'] = 'not_ready'
        if receiver_ready(config, snapshot, identity, time.time()):
            matches = child.get('release') == release_identity() and child.get('wave_native') == native
            result['receiver'] = 'ready' if matches else 'reload_required'
        if args.worker:
            result['worker'] = worker_check(settings, args.worker)
        if args.check_linkage:
            from wave_runtime import wave_runtime_environment, check_linkage, child_environment
            require(native, 'WAVE_NOT_CONFIGURED')
            env, _ = wave_runtime_environment(settings, child_environment(settings))
            check_linkage(env)
            result['npi'] = 'linked'
    return result


def arguments():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='action', required=True)
    check = commands.add_parser('inspect', allow_abbrev=False)
    check.add_argument('--wave', action='store_true')
    for key in ('openssl', 'source', 'verdi-home', 'compiler'):
        check.add_argument('--' + key)
    win = commands.add_parser('prepare', allow_abbrev=False)
    for key in ('user', 'install-root', 'python', 'read-root'):
        win.add_argument('--' + key, required=True)
    win.add_argument('--results')
    win.add_argument('--openssl')
    commands.add_parser('receive', allow_abbrev=False).add_argument('--sample', required=True)
    verify = commands.add_parser('accept', allow_abbrev=False)
    for key in ('sample', 'sha256', 'request-id'):
        verify.add_argument('--' + key, required=True)
    verify.add_argument('--resume', action='store_true')
    commands.add_parser('mcp-check', allow_abbrev=False)
    report = commands.add_parser('audit', allow_abbrev=False)
    report.add_argument('--online', action='store_true')
    report.add_argument('--probe-id')
    report.add_argument('--wave-id')
    report.add_argument('--worker', choices=['work%02d' % n for n in range(1, 6)])
    report.add_argument('--check-linkage', action='store_true')
    return parser.parse_args()


def main():
    args = arguments()
    os.umask(0o077)
    try:
        verify_release()
        if args.action == 'inspect':
            result = inspect(ROOT, 'windows' if os.name == 'nt' else 'linux', args)
        elif args.action == 'audit':
            result = audit(ROOT, 'windows' if os.name == 'nt' else 'linux', args)
        elif args.action == 'prepare':
            result = prepare(args)
        elif args.action == 'receive':
            result = receive(args)
        else:
            require(os.name == 'nt' and stage(ROOT, 'windows') == 'verify', 'PAIRED_WINDOWS_REQUIRED')
            settings = configure(ROOT / '.private/site.json')
            if args.action == 'accept':
                result = accept(ROOT, settings, args.sample, args.sha256, args.request_id, args.resume)
            else:
                result = check_mcp(ROOT, settings)
        print(json.dumps(dict(ok=True, release=release_identity()['version'], **result)))
        return 0
    except Exception as exc:
        message = str(exc).split(':', 1)[0]
        code = message if re.fullmatch('[A-Z][A-Z_0-9]{1,80}', message) else type(exc).__name__
        error = dict(ok=False, action=args.action, error=code, verified=False)
        if args.action == 'accept' and re.fullmatch('[a-f0-9]{32}', args.request_id):
            error['request_id'] = args.request_id
            error['journal_present'] = (ROOT / '.work/bridge-read/install-check' /
                                        args.request_id / 'request.json').is_file()
        print(json.dumps(error))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
