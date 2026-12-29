"""Bridge the signed Worker, FSDB read guards and a single blocking LSF submission."""
from contextlib import ExitStack
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

import wave_runtime
from session_jobs import check, digest, canonical, require_no_other_writer
from session_files import private_directory, atomic_json
from wave_input import WaveInput, converted_shm, snapshot_wave_input, retire_snapshot
from wave_queries import validate_wave_queries
from wave_session import turn_read, turn_identity
from auto_wave import auto_init


def submit(site, spec, output, path=None, queries=None, direct=False):
    remote = site['remote']
    cfg = site['wave']['native']
    rid = spec['request_id']
    identity = turn_identity(path.lstat())[1:] if path else None
    large = bool(identity and identity[1] >= cfg['large_bytes'])
    total = cfg['large_lsf_seconds' if large else 'lsf_seconds']
    binary = shutil.which('bsub', path=remote['eda_bin'] or os.environ.get('PATH', os.defpath))
    check(binary and os.path.isabs(binary), 'LSF_BSUB_UNAVAILABLE')
    root = Path(remote['install_root'])
    check(root == Path(__file__).resolve().parents[1], 'WAVE_INSTALL_PATH_MISMATCH')
    job = dict(request_id=rid, driver=spec['driver'], site=os.environ['ETX_X11_SITE'],
               fsdb=str(path) if path else None, queries=queries, direct=direct,
               identity=identity, large=large, expires=time.time() + total)
    control = output / 'wave-job.json'
    raw = canonical(job)
    check(len(raw) <= 65536, 'WAVE_JOB_LIMIT')
    with control.open('xb') as stream:
        stream.write(raw)
    command = [binary, '-K', '-J', 'etx-wave-' + rid, '-q', remote['lsf_queue'], '-n', '1',
               '-W', str(math.ceil(total / 60)), '-o', str(output / 'lsf.log'),
               remote['python'], '-E', '-s', '-B', str(root / 'etx/wave_native.py'),
               str(control), digest(raw)]
    lsf = dict(submitted=None, terminal_confirmed=False, budget_s=total)
    failed = dict(query_ok=False, lsf=lsf, resource_release={'confirmed': False})
    started = time.monotonic()
    with (output / 'bsub.log').open('xb') as log:
        try:
            process = subprocess.run(command, cwd=output, stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=subprocess.STDOUT, timeout=total + 10)
        except subprocess.TimeoutExpired:
            return dict(failed, error='LSF_TIMEOUT_NEEDS_REVIEW')
        except OSError:
            lsf['submitted'] = False
            return dict(failed, error='LSF_LAUNCH_FAILED')
    lsf['elapsed_s'] = round(time.monotonic() - started, 6)
    with (output / 'bsub.log').open('rb') as stream:
        ids = re.findall(rb'Job <([1-9][0-9]{0,19})>', stream.read(65536))
    if not ids or len(set(ids)) != 1:
        return dict(failed, error='LSF_ID_UNCONFIRMED')
    lsf.update(job_id=ids[0].decode(), submitted=True)
    if process.returncode:
        return dict(failed, error='LSF_EXIT_NEEDS_REVIEW')
    lsf['terminal_confirmed'] = True
    reply = turn_read(output / 'wave-reply.json', 196608)
    if not reply:
        return dict(failed, error='WAVE_RECEIPT_MISSING')
    data = reply['data']
    check(data['request_id'] == rid and data['job_id'] == lsf['job_id'] and
          digest(canonical(data)) == reply['sha256'], 'WAVE_CHILD_IDENTITY')
    return dict(data, lsf=lsf)


def read_wave(site, spec, output, options, metadata):
    from fsdb_access import fsdb_access, fsdb_slot
    from sim_control import transaction

    path = Path(options['fsdb'])
    queries = validate_wave_queries(options['queries'])
    remote = site['remote']
    queue, locks = Path(remote['queue_root']), Path(remote['lock_root'])
    rid = spec['request_id']
    readers = private_directory(private_directory(queue / 'fsdb-readers') / digest(str(path).encode()))
    lease = readers / (rid + '.json')
    result = snapshot = None
    started = False
    with ExitStack() as stack:
        stack.enter_context(fsdb_access(path))
        with transaction(locks):
            require_no_other_writer(queue, path, rid, fsdb_slot(path), metadata)
            check(not lease.exists(), 'WAVE_READER_ALREADY_REGISTERED')
            atomic_json(lease, dict(request_id=rid, fsdb=str(path)))
        try:
            source = WaveInput(stack, path, managed=True)
            effective, proof = path, {}
            direct = source.input_mode == 'direct_regression'
            if source.shm:
                effective, proof = converted_shm(source, queue / 'shm-cache', wave_runtime, site)
            elif source.snapshot_required:
                effective, proof, snapshot = snapshot_wave_input(source, output)
            elif site['wave']['native']['idle_seconds']:
                auto_init(output.parent, rid, path, turn_identity(path.lstat()))
            source.verify()
            try:
                result = submit(site, spec, output, effective, queries, direct)
                started = True
            except BaseException:
                started = (output / 'bsub.log').exists()
                raise
            result.update(input_mode=source.input_mode, input_proof=proof)
            source.verify()
            result['source_checked'] = True
            return result
        finally:
            if snapshot:
                status = retire_snapshot(snapshot, started, result)
                if result:
                    result['snapshot_cleanup'] = status
            if (not started or (result and (result['lsf']['submitted'] is False or
                    (result['lsf']['terminal_confirmed'] and result['resource_release']['confirmed'] is True)))):
                lease.unlink()


def dispatch(config, spec, output, site):
    rid = spec['request_id']
    wave = site['wave']
    check(config['wave_enabled'] and (config['wave_root'], config['wave_release'], config['wave_fsdbs']) ==
          (wave['root'], wave['release'], site['permissions']['wave_fsdbs']), 'WAVE_SITE_MISMATCH')
    metadata = Path(config['state']) / 'workers'
    saved = turn_read(metadata / (rid + '.task.json'), 65536)['specification']
    options = saved['options']
    check(all(spec[k] == saved[k] for k in ('kind', 'request_id', 'profile')) and
          digest(canonical(options)) == spec['options'], 'WAVE_OPTIONS_CHANGED')
    if spec['kind'] == 'wave_probe':
        check(options == {}, 'WAVE_PROBE_OPTIONS')
        data = submit(site, spec, output)
    else:
        check(set(options) == {'fsdb', 'queries'} and options['fsdb'] in config['wave_fsdbs'],
              'FSDB_NOT_AUTHORIZED')
        data = read_wave(site, spec, output, options, metadata)
    ok = data['query_ok'] and data['lsf']['terminal_confirmed'] and data['resource_release']['confirmed']
    return dict(kind=spec['kind'], request_id=rid, result='PASS' if ok else 'FAIL', wave=data)
