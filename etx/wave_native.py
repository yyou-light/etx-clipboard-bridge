"""Fixed LSF child. Only the signed queue adapter creates a job description."""
import json
import os
from pathlib import Path
import re
import sys
import time

from session_jobs import ordinary, digest, canonical
from site_config import configure
from wave_runtime import child_environment, wave_runtime_environment, check_linkage, require
from wave_mcp import Client, unwrap, public, startup, release_evidence
from wave_session import turn_write, turn_identity
from auto_wave import serve_auto_wave
from wave_queries import validate_wave_queries
from wave_batch import (new_wave_home, retire_wave_home, compact_session_owner, run_wave_queries,
                        capture_wave_startup, startup_excerpt, finalize_wave_result, wave_open_environment)


def failure(exc):
    code = str(exc)
    return code if re.fullmatch('[A-Z][A-Z0-9_]{1,79}', code) else type(exc).__name__


def run(site, job, output):
    rid = job['request_id']
    job_id = os.environ['LSB_JOBID']
    require(re.fullmatch(r'[1-9][0-9]{0,19}', job_id), 'LSF_ID_REJECTED')
    cfg = site['wave']['native']
    timings = {}
    start = time.monotonic()
    end = start + job['expires'] - time.time()
    result = dict(request_id=rid, job_id=job_id, timings=timings, query_ok=False, session_closed=False,
                  resource_release={'confirmed': True, 'method': 'not_opened'})
    env = {}
    client = home = sid = None
    opened = {}
    owner = False
    phase = 'runtime'
    try:
        require(end - start > 40, 'WAVE_QUEUE_TIMEOUT')
        home = new_wave_home(rid)
        env, version = wave_runtime_environment(site, child_environment(site))
        env['HOME'] = str(home[0])
        env['TMPDIR'] = str(home[0])
        result.update(version=version, release=site['wave']['release'])
        check_linkage(env)
        prefix = 'large_' if job['large'] else ''
        opening = cfg[prefix + 'open_seconds']
        env.update(wave_open_environment(0, opening))
        phase = 'initialize'
        client = Client(env, end - 35)
        client.initialize()
        timings['initialize_s'] = round(time.monotonic() - start, 6)
        result['readiness'] = {'mcp_connected': True, 'npi_linked': True}
        if not job['fsdb']:
            result['query_ok'] = True
        else:
            path = Path(job['fsdb'])
            before = ordinary(path, 16 * 1024**3).stat()
            require(turn_identity(before)[1:] == job['identity'], 'WAVE_SOURCE_CHANGED')
            queries = validate_wave_queries(job['queries'])
            name = 'etx_wave_' + rid
            phase = 'open'
            ts = time.monotonic()
            require(end - ts > 40, 'WAVE_QUEUE_TIMEOUT')
            result.update(open_dispatched=True, resource_release={'confirmed': False})
            try:
                args = {'name': name, 'fsdb': str(path), 'queue': site['remote']['lsf_queue']}
                opened = unwrap(client.call('tools/call', {'name': 'xverif_debug_session_open',
                                                           'arguments': args}, timeout=opening))
            finally:
                timings['open_s'] = round(time.monotonic() - ts, 6)
                capture_wave_startup(result, rid, env, startup)
            if opened.get('ok') is not True:
                code = opened.get('error', {}).get('code', '')
                raise RuntimeError(code if re.fullmatch('[A-Z_]{2,64}', code) else 'WAVE_OPEN_FAILED')
            require(opened['session']['session_id'] == name, 'WAVE_SESSION_MISMATCH')
            sid = name
            result['session_opened'] = True
            owner = compact_session_owner(client, unwrap, opened, rid, path, before)
            phase = 'query'

            def execute(items):
                return run_wave_queries(client, sid, items, unwrap, public,
                                        large_wave=job['large'], timeout_error=(TimeoutError,))

            ts = time.monotonic()
            result['queries'] = execute(queries)
            timings['query_exec_s'] = round(time.monotonic() - ts, 6)
            ok = all(q['response'].get('ok') is True for q in result['queries'])
            if ok and cfg['idle_seconds'] and job['direct']:
                phase = 'followup'
                turns = serve_auto_wave(output.parent / 'wave-auto', rid, sid, path, before, result, end - 40,
                    validate_wave_queries, execute, idle=cfg['idle_seconds'])
                result['session_turns'] = turns or result['session_turns']
            require(turn_identity(path.lstat()) == turn_identity(before), 'WAVE_SOURCE_CHANGED')
            result['query_ok'] = ok
    except Exception as exc:
        result.update(error=failure(exc), failure_phase=phase)
    finally:
        if sid:
            ts = time.monotonic()
            try:
                client.deadline = end - 5
                closed = unwrap(client.tool('xverif_debug_session_close',
                                            {'session_id': sid, 'mode': 'graceful'}))
                proof = release_evidence(closed, sid, opened, owner)
                result.update(session_closed=proof.get('backend_close_ok') is True, resource_release=proof)
                if not result['session_closed']:
                    result['close_error'] = proof.get('warning', 'SESSION_CLOSE_UNCONFIRMED')
            except Exception as exc:
                result['close_error'] = failure(exc)
            timings['close_s'] = round(time.monotonic() - ts, 6)
        if client and not client.shutdown():
            result['resource_release'] = {'confirmed': False}
        excerpt = startup_excerpt(result, rid)
        result.pop('engine_npi_startup', None)
        result.update(excerpt)
        if home:
            result['home_cleanup'] = retire_wave_home(home, result['resource_release'])
    timings['child_s'] = round(time.monotonic() - start, 6)
    finalize_wave_result(result)
    return result


def main():
    os.umask(0o077)
    path, expected = sys.argv[1:]
    raw = ordinary(path, 65536).read_bytes()
    require(digest(raw) == expected, 'WAVE_JOB_CHANGED')
    job = json.loads(raw)
    site = configure(job['site'])
    from session_jobs import native_fingerprint
    require(native_fingerprint(site) == job['driver'], 'WAVE_DRIVER_CHANGED')
    rid = job['request_id']
    require(re.fullmatch('[0-9a-f]{32}', rid), 'WAVE_REQUEST_ID')
    output = Path(site['remote']['queue_root']) / 'jobs' / rid / 'output'
    require(Path(path) == output / 'wave-job.json', 'WAVE_OUTPUT_PATH')
    result = run(site, job, output)
    turn_write(output / 'wave-reply.json', dict(data=result, sha256=digest(canonical(result))))


if __name__ == '__main__':
    main()
