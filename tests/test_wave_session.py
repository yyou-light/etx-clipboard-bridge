"""Check X11 request identity, provisional reads, final receipts and replay."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json
import os
import sys
import tempfile
import unittest

from helpers import BASE, demo_site
sys.path[:0] = [str(BASE / 'etx'), str(BASE / 'clients')]
import site_config
from session_jobs import canonical, digest, require_no_other_writer
from session_control import ControlWorker
from session_files import atomic_json
from xverif_client import X11Client, BridgeError
from wave_session import turn_check_id, turn_hash, WaveTurnError

OWNER, RID = 'b'*32, 'c'*32
PATH = '/srv/test/results/demo_work01/trace.fsdb'
OPTIONS = dict(fsdb=PATH, queries=[dict(action='scope.roots', args={})])


class SessionClient(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.client = object.__new__(X11Client)
        self.client.root = self.root
        peer = self.root / '.private/x11/session/server-public.pem'
        peer.parent.mkdir(parents=True)
        peer.write_bytes(b'synthetic')
        peer.chmod(0o600)
        self.client.records = self.root / 'requests'
        self.client.records.mkdir()
        self.client.output = self.root
        self.client.waveforms = {PATH}
        self.settings = demo_site()
        self.settings['wave'] = json.loads((BASE / 'config/wave.example.json').read_bytes())
        self.settings['wave']['release'] = 'a'*64
        self.settings['wave']['native']['idle_seconds'] = 30
        self.settings['permissions']['wave_fsdbs'] = [PATH]
        self.binding = site_config.wave_settings_id(self.settings)
        self.partial = dict(request_id=OWNER, owner=OWNER, fsdb=PATH, query_ok=True)
        self.record = dict(kind='wave', request_id=OWNER, options=OPTIONS, state='submitted', native=self.binding)
        atomic_json(self.client.records / (OWNER + '.json'), self.record)

    def test_owner_identity(self):
        for invalid in ('', '../', 'z'*32, 1):
            with self.assertRaises(WaveTurnError):
                turn_check_id(invalid)
        self.assertEqual(turn_hash(dict(b=2, a=1)), turn_hash(dict(a=1, b=2)))

    def test_provisional_bound_to_final(self):
        proof = turn_hash(self.partial)
        pending = dict(ready=False, provisional=self.partial, sha256=proof)
        data = dict(request_id=OWNER, result='PASS', wave=dict(query_ok=True,
            lsf=dict(terminal_confirmed=True), resource_release=dict(confirmed=True),
            session_turns=dict(receipts={OWNER: proof})))
        raw = canonical(data)
        done = dict(ready=True, payload=data, state='exited', exit_code=0, sha256=digest(raw), bytes=len(raw))
        with patch.object(self.client, 'rpc', side_effect=[pending, done]) as rpc:
            self.assertFalse(self.client.result(OWNER)['verified'])
            self.assertTrue(self.client.result(OWNER)['verified'])
            self.assertTrue(self.client.result(OWNER)['verified'])
            self.assertEqual(rpc.call_count, 2)
        self.client.waveforms.clear()
        with self.assertRaises(BridgeError):
            self.client.result(OWNER)

    def test_reuse_does_not_resubmit_on_unknown(self):
        pending = dict(ready=False, provisional=self.partial, sha256=turn_hash(self.partial))
        with patch.object(site_config, '_loaded', self.settings), \
                patch.object(self.client, 'rpc', side_effect=[pending, BridgeError('LOST')]) as rpc:
            self.client.result(OWNER)
            with self.assertRaises(BridgeError):
                self.client.submit('query', OPTIONS)
            queued = self.client.submit('query', OPTIONS)
            self.assertTrue(queued['reused_request'])
            record = json.loads((self.client.records / (queued['request_id'] + '.json')).read_bytes())
            self.assertEqual(record['peer_sha256'], digest(b'synthetic'))
            self.assertEqual(record['bridge_release'], site_config.release_identity())
            self.assertEqual(rpc.call_count, 2)
            self.assertEqual(rpc.call_args.args[2]['owner'], OWNER)

    def test_reject_tamper(self):
        pending = dict(ready=False, provisional=self.partial, sha256='e'*64)
        with patch.object(self.client, 'rpc', return_value=pending), self.assertRaises(BridgeError):
            self.client.result(OWNER)

    def test_followup_final_digest_and_access(self):
        control = object.__new__(ControlWorker)
        control.state = self.root
        control.config = dict(wave_fsdbs=[PATH])
        control.queue = SimpleNamespace(snapshot=lambda rid: dict(state='exited', exit_code=0),
                                        job=lambda rid: self.root / rid)
        control.module = SimpleNamespace(TERMINAL={'exited'})
        (self.root / OWNER / 'wave-auto').mkdir(parents=True)
        atomic_json(self.root / (RID + '.task.json'), dict(specification=dict(kind='wave_followup',
                    request_id=RID, owner=OWNER, wave_native=self.binding, options=OPTIONS)))
        result_path = self.root / OWNER / 'output/task-result.json'
        result_path.parent.mkdir()
        atomic_json(self.root / (OWNER + '.task.json'), dict(result=str(result_path)))
        part = dict(self.partial, request_id=RID, queries=[], query_exec_s=1)
        reply = dict(request_id=OWNER, result='PASS', wave=dict(session_turns=dict(receipts={RID: turn_hash(part)})))
        control.result_files = SimpleNamespace(read=lambda file, limit: (file.read_bytes(), {}))
        with patch.object(site_config, '_loaded', self.settings), patch('auto_wave.auto_fetch', return_value=part):
            missing = control.task_result(dict(request_id=RID))
            self.assertFalse(missing['ready'])
            self.assertEqual(missing['error'], 'TASK_RESULT_NOT_PUBLISHED')
            atomic_json(result_path, reply)
            result = control.task_result(dict(request_id=RID))
            self.assertEqual(result['payload']['request_id'], RID)
            self.assertEqual(result['payload']['result'], 'PASS')
            part['queries'] = ['changed']
            self.assertEqual(control.task_result(dict(request_id=RID))['payload']['result'], 'FAIL')

    @unittest.skipUnless(os.name == 'posix', 'Worker filesystem')
    def test_active_writer_and_other_reader(self):
        atomic_json(self.root / 'active.json', {'workers': {'work01': OWNER}})
        job = self.root / 'jobs' / OWNER
        (job / 'output').mkdir(parents=True)
        atomic_json(job / 'state.json', {'state': 'running'})
        atomic_json(job / 'output/fsdb-write.json', dict(request_id=OWNER, fsdb=PATH))
        with self.assertRaisesRegex(RuntimeError, 'FSDB_ACTIVE_WRITER'):
            require_no_other_writer(self.root, Path(PATH), RID, 'work01', self.root)
        (job / 'output/fsdb-write.json').unlink()
        atomic_json(self.root / (OWNER + '.task.json'), dict(specification=self.record))
        require_no_other_writer(self.root, Path(PATH), RID, 'work01', self.root)
