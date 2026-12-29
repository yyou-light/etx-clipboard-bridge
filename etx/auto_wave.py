"""Bounded automatic reuse of a single authorized open FSDB on the same LSF job."""

import os
from pathlib import Path
import re
import stat
import time
from wave_session import (WaveTurnError, turn_bytes, turn_check_id, turn_hash,
                          turn_identity, turn_lock, turn_read, turn_require,
                          turn_verify, turn_write)

# Every folder belongs to one signed Worker job. The endpoint verifies the owner before admission.
AUTO_LIMIT = 16
AUTO_IDLE_SECONDS = 75


# Version 2 uses stable, private inodes. Every append is made by the same
# queue owner under turn_lock, or by the single LSF publisher for one reply.
# A file lock on the actual stream protects the length/hash trailer on NFS.
EVENT_LIMIT = 181248
STATE_LIMIT = 32768
EVENT_TRAILER = 72


def auto_stamp():
    return round(time.time(), 6)


def auto_filesystem(folder):
    """Expose only the filesystem type for this job directory, never mount paths."""
    try:
        dev = folder.stat().st_dev
        number = ('%d:%d' % (os.major(dev), os.minor(dev))).encode()
        with open('/proc/self/mountinfo', 'rb') as stream:
            for line in stream.read(262144).splitlines():
                head, _, tail = line.partition(b' - ')
                fields = head.split()
                if len(fields) >= 5 and fields[2] == number and tail:
                    kind = tail.split()[0]
                    return kind.decode() if re.fullmatch(b'[a-z0-9._-]{1,24}', kind) else 'unknown'
    except OSError:
        pass
    return 'unknown'


def auto_stream(path, limit, value=None, create=False):
    """Read the newest complete record or append a bounded checksummed record."""
    import fcntl
    import hashlib
    import json
    writing = create or value is not None
    flags = (os.O_RDWR | os.O_APPEND) if writing else os.O_RDONLY
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(str(path), flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        turn_require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                     and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600,
                     'WAVE_EVENT_FILE_INVALID')
        end = time.monotonic() + 1
        while True:
            try:
                mode = fcntl.LOCK_EX if writing else fcntl.LOCK_SH
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                turn_require(time.monotonic() < end, 'WAVE_EVENT_LOCK_BUSY')
                time.sleep(0.01)
        size = os.fstat(fd).st_size
        bound = (1 if limit == EVENT_LIMIT else 2 * AUTO_LIMIT + 6) * (limit + EVENT_TRAILER)
        turn_require(size <= bound, 'WAVE_EVENT_SIZE_LIMIT')
        if value is not None:
            raw = turn_bytes(value)
            frame = raw + ('%08x' % len(raw)).encode() + hashlib.sha256(raw).hexdigest().encode()
            turn_require(len(raw) <= limit and size + len(frame) <= bound
                         and (limit != EVENT_LIMIT or size == 0), 'WAVE_EVENT_SIZE_LIMIT')
            turn_require(os.write(fd, frame) == len(frame), 'WAVE_EVENT_SHORT_WRITE')
            os.fsync(fd)
            return
        if not size:
            turn_require(limit == EVENT_LIMIT, 'WAVE_EVENT_EMPTY')
            return None
        turn_require(size > EVENT_TRAILER, 'WAVE_EVENT_TRUNCATED')
        trailer = os.pread(fd, EVENT_TRAILER, size - EVENT_TRAILER)
        turn_require(re.fullmatch(b'[a-f0-9]{72}', trailer), 'WAVE_EVENT_TRAILER_INVALID')
        length = int(trailer[:8], 16)
        offset = size - EVENT_TRAILER - length
        turn_require(0 < length <= limit and offset >= 0 and (limit != EVENT_LIMIT or offset == 0),
                     'WAVE_EVENT_SIZE_LIMIT')
        raw = os.pread(fd, length, offset)
        turn_require(len(raw) == length and hashlib.sha256(raw).hexdigest().encode() == trailer[8:],
                     'WAVE_EVENT_HASH_MISMATCH')
        return json.loads(raw)
    finally:
        os.close(fd)


def auto_state(folder):
    try:
        return auto_stream(folder / 'queue.events', STATE_LIMIT)
    except FileNotFoundError:
        # A job opened by the previous release keeps its original format.
        state = turn_read(folder / 'state')
        turn_require(not state or not state.get('events'), 'WAVE_EVENT_CHANNEL_MISSING')
        return state


def auto_commit(folder, state, create=False):
    """Called only while holding the session queue lock."""
    if state.get('events'):
        auto_stream(folder / 'queue.events', STATE_LIMIT, state, create=create)
    # Keep the old atomic snapshot as a non-authoritative visibility witness.
    turn_write(folder / 'state', state)


def auto_legacy_pending(folder, rid):
    try:
        legacy = turn_read(folder / 'state')
        return bool(legacy and rid in legacy['pending'])
    except (OSError, ValueError):
        return None


def auto_receive(job, owner, rid):
    """Observe both paths without issuing another query or blocking publication."""
    turn_check_id(rid)
    folder = auto_folder(job, owner)
    original = folder / (rid + '.result')
    legacy = turn_read(original, 180224)
    try:
        event = auto_stream(folder / (rid + '.event'), EVENT_LIMIT)
    except FileNotFoundError:
        event = None
    if event is None:
        # The immutable receipt remains sufficient for legacy clients and
        # for recovery if publication was interrupted before the signal.
        if not legacy or 'milestones' not in legacy:
            return legacy, {}
        return legacy, dict(legacy['milestones'], channel='atomic_file')
    value = event['value']
    turn_require(value['owner'] == owner and value['request_id'] == rid,
                 'WAVE_EVENT_BINDING_CHANGED')
    now = auto_stamp()
    if legacy is None:
        legacy = turn_read(original, 180224)
    if legacy is not None:
        turn_require(turn_hash(legacy) == turn_hash(value), 'WAVE_EVENT_RESULT_MISMATCH')
    trace = dict(value['milestones'], lsf_published_at=event['published_at'],
                 etx_seen_at=now, legacy_visible_at_first_read=legacy is not None,
                 etx_filesystem=auto_filesystem(folder), channel='locked_event')
    if legacy is None:
        # A completed write followed by a successful event read gives causal
        # ordering even if the two system clocks disagree. Check enumeration
        # separately from name lookup in this private, bounded directory.
        import itertools
        with os.scandir(folder) as items:
            trace['listed_after_miss'] = any(item.name == original.name for item in itertools.islice(items, 128))
        again = turn_read(original, 180224)
        trace['visible_after_list'] = again is not None
        if again is not None:
            turn_require(turn_hash(again) == turn_hash(value), 'WAVE_EVENT_RESULT_MISMATCH')
    witness = folder / (rid + '.seen')
    first = turn_read(witness)
    if not first:
        with turn_lock(folder):
            first = turn_read(witness)
            if not first:
                first = dict(trace, sha256=turn_hash(value))
                turn_write(witness, first)
    turn_require(first.get('sha256') == turn_hash(value), 'WAVE_EVENT_RESULT_MISMATCH')
    return value, dict(first, legacy_visible_now=legacy is not None)


def auto_folder(job, owner):
    turn_check_id(owner)
    folder = job / 'wave-auto'
    turn_require(job.name == owner and not any(p.is_symlink() for p in (folder, *folder.parents)),
                 'WAVE_AUTO_PATH_INVALID')
    if folder.exists():
        info = folder.stat()
        turn_require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                     and stat.S_IMODE(info.st_mode) == 0o700, 'WAVE_AUTO_PATH_INVALID')
    return folder


def auto_candidate(source):
    if source.suffix.lower() != '.fsdb':
        return None
    try:
        identity = turn_identity(source.lstat())
        turn_verify(source, identity)
        return identity
    except (OSError, WaveTurnError):
        # An ordinary one-shot request still goes through WaveInput, including
        # its complete writer, member, stability and native file checks.
        return None


def auto_init(job, owner, path, identity):
    folder = auto_folder(job, owner)
    folder.mkdir(mode=0o700, exist_ok=True)
    with turn_lock(folder):
        state = auto_state(folder)
        if state is None:
            state = dict(owner=owner, fsdb=str(path), identity=identity, open=True,
                         pending=[], accepted={}, until=None, reason=None, events=1, posted={})
            auto_stream(folder / (owner + '.event'), EVENT_LIMIT, create=True)
            auto_commit(folder, state, create=True)
        turn_require(state['owner'] == owner and state['fsdb'] == str(path)
                     and state['identity'] == identity, 'WAVE_SOURCE_CHANGED')
    return folder


def auto_admit(job, owner, rid, options, bind):
    """Serialize admissions with the child's idle exit and request consumption."""
    turn_check_id(rid)
    turn_require(owner != rid, 'WAVE_TURN_ID_INVALID')
    folder = auto_folder(job, owner)
    if not folder.is_dir():
        return False
    with turn_lock(folder):
        state = auto_state(folder)
        if not state or state['owner'] != owner or state['fsdb'] != options['fsdb']:
            return False
        ask = dict(owner=owner, request_id=rid, queries=options['queries'])
        check = turn_hash(ask)
        if rid in state['accepted']:
            turn_require(state['accepted'][rid] == check, 'WAVE_TURN_CONFLICT')
            return True
        if (not state['open'] or len(state['accepted']) >= AUTO_LIMIT
                or (state['until'] is not None and time.time() + 5 >= state['until'])):
            return False
        turn_verify(Path(state['fsdb']), state['identity'])
        turn_require(len(turn_bytes(ask)) <= 33792, 'WAVE_TURN_SIZE_LIMIT')
        turn_write(folder / (rid + '.request'), ask)
        if state.get('events'):
            auto_stream(folder / (rid + '.event'), EVENT_LIMIT, create=True)
        # Persist the link before making work visible. A lost transport reply
        # is resolved by request ID, never by submitting the queries again.
        bind()
        state['accepted'][rid] = check
        state['pending'].append(rid)
        if state.get('events'):
            state['posted'][rid] = auto_stamp()
        auto_commit(folder, state)
        return True


def auto_fetch(job, owner, rid):
    return auto_receive(job, owner, rid)[0]


def serve_auto_wave(folder, owner, session, source, before, first, deadline, validate, execute,
                    idle=AUTO_IDLE_SECONDS):
    """One native session, a bounded FIFO of independently hashed read requests."""
    jobid = os.environ['LSB_JOBID']
    turn_require(re.fullmatch('[1-9][0-9]{0,19}', jobid), 'WAVE_TURN_JOB_INVALID')
    state = auto_state(folder)
    turn_require(state and state['owner'] == owner and state['open'], 'WAVE_AUTO_OWNER_INVALID')
    original, identity = Path(state['fsdb']), state['identity']
    filesystem = auto_filesystem(folder)
    summary = dict(automatic=True, receipts={}, reason='aborted', all_ok=True)
    first['session_turns'] = summary

    def verify():
        turn_verify(original, local_identity)
        if source != original:
            turn_verify(source, turn_identity(before))
        else:
            turn_require(turn_identity(before) == local_identity, 'WAVE_SOURCE_CHANGED')

    def publish(rid, rows, seconds, marks=None):
        verify()
        ok = bool(rows) and all(q['response'].get('ok') is True for q in rows)
        value = dict(request_id=rid, owner=owner, session_id=session, job_id=jobid,
                     fsdb=str(original), identity=identity, query_ok=ok, queries=rows,
                     source_checked=True, query_exec_s=round(seconds, 6))
        if state.get('events'):
            value['milestones'] = dict(marks or {}, lsf_filesystem=filesystem,
                                       lsf_publish_start_at=auto_stamp())
        if len(turn_bytes(value)) > 180224:
            value.update(queries=[], query_ok=False, error='WAVE_TURN_RESULT_LIMIT')
        summary['receipts'][rid] = turn_hash(value)
        summary['all_ok'] &= value['query_ok']
        turn_write(folder / (rid + '.result'), value)
        if state.get('events'):
            event = dict(value=value, published_at=auto_stamp())
            auto_stream(folder / (rid + '.event'), EVENT_LIMIT, event)
        # A late native response must never be consumed as another request.
        return not ok and any(code in turn_bytes(rows) for code in
                              (b'"MCP_TIMEOUT"', b'"WAVE_QUERY_BUDGET_EXHAUSTED"'))

    try:
        # The ETX host and LSF execution host mount the same NFS export with
        # different kernel device numbers. Pin both full identities locally.
        # Across hosts the exact path, inode, size, mtime and ctime must agree.
        local_identity = turn_identity(original.lstat())
        summary['mount_devices'] = dict(etx=identity[0], lsf=local_identity[0])
        turn_require(local_identity[1:] == identity[1:], 'WAVE_SOURCE_CHANGED')
        with turn_lock(folder):
            state = auto_state(folder)
            state['until'] = time.time() + max(0, deadline - time.monotonic())
            auto_commit(folder, state)
        if publish(owner, first['queries'], first['timings']['query_exec_s']):
            summary['reason'] = 'native_timeout'
            return
        expires = time.monotonic() + idle
        while True:
            state = auto_state(folder)
            if not state['pending'] and time.monotonic() < min(deadline, expires):
                time.sleep(0.08)
                continue
            with turn_lock(folder):
                state = auto_state(folder)
                turn_require(state['owner'] == owner and state['open'], 'WAVE_AUTO_OWNER_INVALID')
                if time.monotonic() >= deadline or not state['pending']:
                    summary['reason'] = 'deadline' if time.monotonic() >= deadline else 'idle'
                    state.update(open=False, reason=summary['reason'])
                    auto_commit(folder, state)
                    break
                rid = state['pending'].pop(0)
                turn_check_id(rid)
                token = state['accepted'][rid]
                received = auto_stamp()
                marks = dict(etx_posted_at=state.get('posted', {}).get(rid),
                             lsf_taken_at=received, legacy_pending=auto_legacy_pending(folder, rid))
                auto_commit(folder, state)
            ask = turn_read(folder / (rid + '.request'), 33792)
            turn_require(ask and ask['owner'] == owner and ask['request_id'] == rid
                         and turn_hash(ask) == token, 'WAVE_TURN_CONFLICT')
            verify()
            queries = validate(ask['queries'])
            marks['lsf_native_start_at'] = auto_stamp()
            start = time.monotonic()
            rows = execute(queries)
            seconds = time.monotonic() - start
            marks['lsf_native_end_at'] = auto_stamp()
            if publish(rid, rows, seconds, marks):
                summary['reason'] = 'native_timeout'
                break
            if len(summary['receipts']) == AUTO_LIMIT + 1:
                summary['reason'] = 'limit'
                break
            expires = time.monotonic() + idle
    except WaveTurnError as error:
        summary['failure'] = str(error)
        raise
    finally:
        with turn_lock(folder):
            state = auto_state(folder)
            state.update(open=False, reason=summary['reason'])
            auto_commit(folder, state)
    return summary
