"""Bounded stdio adapter for the local xverif MCP. No caller-supplied tools."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import time

from wave_runtime import require
from wave_batch import compact_release_evidence, startup_excerpt

TOOLS = {'xverif_debug_session_open', 'xverif_debug_session_close', 'xverif_debug_query',
         'xverif_debug_session_list'}


class Client:
    def __init__(self, env, deadline):
        self.deadline = deadline
        self.serial = 0
        self.buffer = bytearray()
        self.process = subprocess.Popen([env['XVERIF_PYTHON'], '-B', '-m', 'xverif_mcp.server'],
            cwd=env['HOME'], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0)
        os.set_blocking(self.process.stdin.fileno(), False)
        os.set_blocking(self.process.stdout.fileno(), False)

    def shutdown(self):
        self.process.stdin.close()
        self.process.stdout.close()
        for stop in (None, self.process.terminate, self.process.kill):
            if stop:
                stop()
            try:
                self.process.wait(timeout=2)
                return True
            except subprocess.TimeoutExpired:
                pass
        return False

    def initialize(self):
        self.call('initialize', {'protocolVersion': '2024-11-05', 'capabilities': {},
            'clientInfo': {'name': 'etx-wave', 'version': '1'}}, timeout=20)
        self.call('notifications/initialized', {}, notify=True)
        names = {v['name'] for v in self.call('tools/list', {})['tools']}
        require(TOOLS <= names, 'MCP_TOOLS_UNAVAILABLE')

    def tool(self, name, args):
        return self.call('tools/call', {'name': name, 'arguments': args})

    def call(self, method, params, timeout=30, notify=False):
        require(method in ('initialize', 'notifications/initialized', 'tools/list') or
                (method == 'tools/call' and params.get('name') in TOOLS), 'MCP_METHOD_DENIED')
        self.serial += 1
        obj = dict(jsonrpc='2.0', method=method, params=params)
        if not notify:
            obj['id'] = self.serial
        data = memoryview(json.dumps(obj, allow_nan=False).encode() + b'\n')
        end = min(self.deadline, time.monotonic() + timeout)
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdin, selectors.EVENT_WRITE)
            while data:
                if not selector.select(max(0, end - time.monotonic())):
                    raise TimeoutError('MCP_TIMEOUT')
                data = data[os.write(self.process.stdin.fileno(), data):]
            if notify:
                return
            selector.unregister(self.process.stdin)
            selector.register(self.process.stdout, selectors.EVENT_READ)
            while time.monotonic() < end:
                if b'\n' not in self.buffer:
                    if not selector.select(max(0, end - time.monotonic())):
                        break
                    block = os.read(self.process.stdout.fileno(), 65536)
                    require(block, 'MCP_PIPE_CLOSED')
                    self.buffer.extend(block)
                    require(len(self.buffer) <= 4194304, 'MCP_REPLY_LIMIT')
                    continue
                line, _, self.buffer = self.buffer.partition(b'\n')
                reply = json.loads(line)
                if reply.get('id') != self.serial:
                    continue
                require('result' in reply and 'error' not in reply, 'MCP_RPC_ERROR')
                return reply['result']
        raise TimeoutError('MCP_TIMEOUT')


def unwrap(reply):
    value = reply.get('structuredContent')
    if not isinstance(value, dict) or 'ok' not in value:
        value = json.loads(reply['content'][0]['text'])
    require(isinstance(value, dict), 'MCP_TOOL_RESPONSE')
    return value


SENSITIVE = re.compile(r'(?i)password|passwd|authorization|token|credential|private.key|secret|cookie|licen[sc]e|bearer')


def public(value):
    if isinstance(value, dict):
        return {k: public(v) for k, v in value.items()
                if not SENSITIVE.search(k) and k not in ('env', 'stderr', 'stdout', 'stack', 'traceback', 'command')}
    if isinstance(value, list):
        return [public(v) for v in value]
    if isinstance(value, str) and SENSITIVE.search(value):
        return '[REDACTED]'
    return value


def startup(rid, env):
    """Return recognized stage names only. Never echo a vendor log line."""
    header = '=== xdebug NPI startup diagnostics session=etx_wave_' + rid + ' ==='
    logs = []
    for relative in ('.xverif/xdebug/engine/sessions', '.xdebug/engine/sessions'):
        root = Path(env['HOME']) / relative
        if root.resolve() != root:
            continue
        for path in root.glob('etx_wave_*/owners/*/logs/npi_startup.log'):
            if path.resolve() != path:
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or
                        info.st_nlink != 1 or not 0 < info.st_size <= 1048576):
                    continue
                data = stream.read(1048577)
            if len(data) != info.st_size or not data.startswith(header.encode()):
                continue
            stages = re.findall(r'(?i)\b(?:npi_init_failed|npi_init|npi_fsdb_open|fsdb_open|verdi|'
                                r'loading|loaded|success|failed|error|timeout|denied|ready)\b',
                                data[len(header):].decode('utf8', 'replace'))[:64]
            logs.append(dict(bytes=len(data), sha256=sha256(data).hexdigest(),
                             content_redacted=header + '\n' + ' '.join(s.lower() for s in stages)))
            if len(logs) == 2:
                return logs
    return logs


def release_evidence(closed, sid, opened, owner):
    if closed.get('ok') is True and closed.get('session', {}).get('session_id', sid) == sid:
        return dict(confirmed=True, method='session.close', backend_close_ok=True)
    proof = compact_release_evidence(closed, sid, opened, owner)
    proof.pop('tombstone', None)
    if proof['confirmed']:
        return proof
    try:
        error = closed['error']
        session, cleanup = error['session'], error['cleanup']
        term = cleanup['termination']
        if (closed.get('ok') is False and error['code'] == 'SESSION_CLEANUP_PARTIAL_FAILURE'
                and session['session_id'] == opened['session']['session_id'] == sid
                and session['backend'] == 'xdebug' and session['ownership'] == 'managed'
                and session['ownership_confirmed'] is True and session['launcher'] == 'direct'
                and cleanup['manager_record'] == 'evicted' and cleanup['terminate'] == 'ok'
                and set(cleanup['errors']) == {'backend_close'} and term['launcher'] == 'direct'
                and term['ok'] is True and term['process']['ok'] is True
                and term['process']['status'] == 'terminated' and term['scheduler']['status'] == 'not_applicable'):
            return dict(confirmed=True, method='managed_process_termination', backend_close_ok=False,
                        warning=error['code'], ownership_source='managed_session')
    except (KeyError, TypeError, AttributeError):
        pass
    return {'confirmed': False}
