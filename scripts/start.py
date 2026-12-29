#!/usr/bin/env python3
"""Short restart entries for an existing graphical ETX and foreground Workers."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import sys
import time
import uuid

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'etx'),str(ROOT/'clients')]
from site_config import site,configure,release_identity
from configure import verify_release,write


def supervisor_change(config, before, parent, child):
    """Use a new supervisor for a changed wave control file or a legacy upgrade."""
    from session_agent import control_scope
    if parent.get('endpoint_id') != config['endpoint_id']:
        raise ValueError('ENDPOINT_PROCESS_CHANGED')
    if 'control_sha256' not in parent:
        # Older supervisors cannot adopt a new control baseline.
        return child.get('release') != release_identity() or child.get('wave_native') != native_id()
    if parent['control_sha256'] == hashlib.sha256(before).hexdigest():
        return False
    if parent.get('control_scope') != control_scope(config):
        raise ValueError('CONFIG_CHANGED_RESTART_REQUIRED')
    return True


def native_id():
    from site_config import wave_settings_id
    settings = site(required=True)
    return wave_settings_id(settings) if 'native' in settings['wave'] else None


def endpoint(reload=False):
    if os.name!='posix' or not os.environ.get('DISPLAY'):raise ValueError('USE_AN_EXISTING_GRAPHICAL_ETX_TERMINAL')
    from session_runner_pause import identity,same_process
    from session_files import Files,file_lock
    from session_agent import (endpoint_status_directory, endpoint_snapshot, load_config,
                               process_live, receiver_ready, start_files)
    host=socket.gethostname().split('.')[0];display=os.environ['DISPLAY']
    with file_lock(ROOT/'.private/state/restart.lock',timeout=2):
        path=ROOT/'server-control-online.json'
        if path.is_symlink():raise ValueError('CONFIG_REJECTED')
        before=path.read_bytes();config=json.loads(before)
        status=endpoint_status_directory(config)
        for name in ('supervisor','receiver'):
            report=status/(name+'.json')
            saved=Files.meta(report) if report.exists() else {}
            process=saved.get('process_identity') or {}
            stamp=saved.get('heartbeat_at',saved.get('updated_at',0))
            if process.get('host') not in (None,host) and 0<=time.time()-stamp<30:
                raise ValueError('ENDPOINT_ACTIVE_ON_OTHER_HOST')
        changed=config['display']!=display or config['transport_host']!=host
        replace_parent=False
        if reload and not changed:
            config=load_config(path)
            snapshot=endpoint_snapshot(status)
            parent=snapshot['supervisor']
            if process_live(parent,identity) and supervisor_change(config,before,parent,snapshot['receiver']):
                if not receiver_ready(config,snapshot,identity,time.time()):
                    raise ValueError('ENDPOINT_NOT_READY_FOR_RELOAD')
                replace_parent=True
        if changed or replace_parent:
            # TERM lets the parent drain its own receiver. Never signal a replacement.
            targets=(('supervisor','maintain-files'),)
            if changed:targets+=(('receiver','serve'),)
            for name,operation in targets:
                report=status/(name+'.json')
                saved=Files.meta(report).get('process_identity') if report.exists() else None
                if not saved:continue
                if saved.get('host')!=host:
                    stamp=Files.meta(report).get('heartbeat_at',Files.meta(report).get('updated_at',0))
                    if 0<=time.time()-stamp<30:raise ValueError('ENDPOINT_ACTIVE_ON_OTHER_HOST')
                    continue
                if not same_process(saved,identity(saved['pid'])):continue
                if replace_parent and saved!=parent['process_identity']:
                    raise ValueError('ENDPOINT_PROCESS_CHANGED')
                argv=(Path('/proc')/str(saved['pid'])/'cmdline').read_bytes().split(b'\0')
                expected=[str(ROOT/'etx/session_agent.py').encode(),operation.encode(),b'--config',str(path).encode()]
                if (not any(argv[i:i+4]==expected for i in range(len(argv))) or
                        not same_process(saved,identity(saved['pid'])) or path.read_bytes()!=before):
                    raise ValueError('ENDPOINT_PROCESS_CHANGED')
                try:os.kill(saved['pid'],signal.SIGTERM)
                except ProcessLookupError:pass
                deadline=time.monotonic()+45
                while same_process(saved,identity(saved['pid'])) and time.monotonic()<deadline:time.sleep(0.2)
                if same_process(saved,identity(saved['pid'])):raise ValueError('ENDPOINT_STILL_STOPPING')
        if changed:
            backup=ROOT/'.private/state/config-backups'/uuid.uuid4().hex/'server-control-online.json'
            write(backup,before)
            config.update(transport_host=host,display=display)
            if path.read_bytes()!=before:raise ValueError('CONFIGURATION_CHANGED')
            write(path,config)
            print(json.dumps({'backup':str(backup),'before_sha256':hashlib.sha256(before).hexdigest(),
                'after_sha256':hashlib.sha256(path.read_bytes()).hexdigest()}),flush=True)
        elif path.read_bytes()!=before:
            raise ValueError('CONFIGURATION_CHANGED')
        # One bounded startup. After the initial 45 s keep observing the same
        # supervisor and receiver for up to 135 s more, without another spawn.
        result=start_files(load_config(path),path,reload=reload,attempts=720)
        print(json.dumps(result),flush=True)
        return 0 if result['state']=='ready' else 2


def worker(profile):
    if os.name!='posix':raise ValueError('LINUX_REQUIRED')
    settings=site(required=True)['remote']
    os.execv('/bin/bash',['bash',str(ROOT/'scripts/worker-env.sh'),settings['project_root'],
        settings['environment_script'],settings['lsf_module'],settings['python'],
        str(ROOT/'worker-runtime/sim_control.py'),profile])


def verify():
    from etx_cli import Project

    local_release = release_identity()
    result = Project(ROOT, uuid.uuid4().hex).rpc('hello', {}, 'verify-release')
    remote_release = (result.get('endpoint') or {}).get('release')
    matched = local_release == remote_release
    print(json.dumps({'state': 'verified' if matched else 'upgrade_incomplete',
        'windows_release': local_release, 'etx_release': remote_release}))
    return 0 if matched else 1


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    commands=parser.add_subparsers(dest='command',required=True)
    start=commands.add_parser('endpoint')
    start.add_argument('--reload',action='store_true',help='reload an active receiver from an older release')
    run=commands.add_parser('worker');run.add_argument('profile',choices=['work01','work02','work03','work04','work05'])
    pair=commands.add_parser('pair');pair.add_argument('fingerprint')
    commands.add_parser('verify',help='compare the Windows release with the paired ETX receiver')
    args=parser.parse_args();os.umask(0o077);verify_release();configure()
    if args.command=='endpoint':return endpoint(args.reload)
    if args.command=='worker':return worker(args.profile)
    if args.command=='verify':return verify()
    from etx_cli import Project
    value=Project(ROOT,uuid.uuid4().hex).pair(args.fingerprint)
    print(json.dumps({'paired':True,'endpoint':value.get('endpoint')}))
    return 0


if __name__=='__main__':
    try:raise SystemExit(main())
    except Exception as error:
        print('START_FAILED: '+str(error),file=sys.stderr)
        raise SystemExit(1)
