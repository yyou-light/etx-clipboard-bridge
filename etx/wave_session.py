"""Shared FSDB identity checks, private atomic receipts and follow-up locks."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from contextlib import contextmanager


class WaveTurnError(ValueError):
    pass


def turn_require(condition, message):
    if not condition:
        raise WaveTurnError(message)


def turn_bytes(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(',', ':')).encode('utf-8')


def turn_hash(value):
    return hashlib.sha256(turn_bytes(value)).hexdigest()


def turn_check_id(value):
    turn_require(type(value) is str and re.fullmatch('[0-9a-f]{32}', value), 'WAVE_TURN_ID_INVALID')


def turn_read(path, limit=32768):
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        meta = os.fstat(fd)
        turn_require(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.geteuid()
                     and meta.st_nlink == 1 and meta.st_size <= limit, 'WAVE_TURN_FILE_INVALID')
        raw = stream.read(limit + 1)
        turn_require(len(raw) == meta.st_size, 'WAVE_TURN_FILE_INVALID')
        return json.loads(raw)


def turn_write(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(turn_bytes(value))
    try:
        os.replace(stream.name, path)
    finally:
        Path(stream.name).unlink(missing_ok=True)


@contextmanager
def turn_lock(folder):
    import fcntl
    fd = os.open(str(folder / 'lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        turn_require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                     and info.st_uid == os.geteuid(), 'WAVE_TURN_FILE_INVALID')
        until = time.monotonic() + 1
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                turn_require(time.monotonic() < until, 'WAVE_TURN_LOCK_BUSY')
                time.sleep(0.025)
        yield
    finally:
        os.close(fd)


def turn_identity(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def turn_verify(path, expected):
    turn_require(not any(p.is_symlink() for p in (path, *path.parents)), 'WAVE_SOURCE_CHANGED')
    info = path.lstat()
    turn_require(stat.S_ISREG(info.st_mode) and turn_identity(info) == expected, 'WAVE_SOURCE_CHANGED')
    with os.scandir(path.parent) as entries:
        stop = time.monotonic() + 2
        for entry in entries:
            turn_require(time.monotonic() < stop and not entry.name.startswith(path.name + '.'),
                         'WAVE_SOURCE_CHANGED')
