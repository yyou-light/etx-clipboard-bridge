"""Checks for the embedded ETX shared-session queue."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"etx"))
import auto_wave as pool


@unittest.skipUnless(os.name == 'posix', 'native Worker file locking')
class AutoWaveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.owner = 'a' * 32
        self.job = Path(temp.name).resolve() / self.owner
        self.job.mkdir()
        self.path = self.job / 'waves.fsdb'
        self.path.write_bytes(b'wave')
        self.identity = pool.auto_candidate(self.path)
        self.assertTrue(self.identity)
        self.folder = pool.auto_init(self.job, self.owner, self.path, self.identity)
        self.bound = []
        self.executed = []

    def admit(self, rid, name):
        options = dict(fsdb=str(self.path), queries=[dict(action=name, args={})])
        return pool.auto_admit(self.job, self.owner, rid, options, lambda: self.bound.append(rid))

    def run_queue(self):
        def execute(queries):
            self.executed.append(queries[0]['action'])
            return [dict(q, response=dict(ok=q['action'] != 'bad')) for q in queries]
        first = dict(queries=[dict(response=dict(ok=False))], timings=dict(query_exec_s=1))
        with patch.dict(os.environ, LSB_JOBID='2222'):
            return pool.serve_auto_wave(self.folder, self.owner, 'etx_wave_' + self.owner,
                self.path, self.path.stat(), first, time.monotonic() + 3, lambda q: q, execute, 0.01)

    def test_concurrent_clients_replay_and_idle(self):
        ids = ['b' * 32, 'c' * 32, 'd' * 32]
        with ThreadPoolExecutor(3) as workers:
            self.assertTrue(all(workers.map(self.admit, ids, ('first', 'bad', 'last'))))
        self.assertTrue(self.admit(ids[0], 'first'))
        self.assertCountEqual(ids, self.bound)
        with self.assertRaisesRegex(pool.WaveTurnError, 'CONFLICT'):
            self.admit(ids[0], 'different')
        summary = self.run_queue()
        self.assertEqual(summary['reason'], 'idle')
        self.assertFalse(summary['all_ok'])
        self.assertEqual(self.executed, [dict(zip(ids, ['first', 'bad', 'last']))[i] for i in self.bound])
        for rid, ok in zip(ids, (True, False, True)):
            answer = pool.auto_fetch(self.job, self.owner, rid)
            self.assertIs(answer['query_ok'], ok)
            self.assertEqual(summary['receipts'][rid], pool.turn_hash(answer))
            self.assertEqual(answer['request_id'], rid)
        self.assertFalse(self.admit('e' * 32, 'late'))

    def test_replaced_input_and_foreign_owner(self):
        with self.assertRaisesRegex(pool.WaveTurnError, 'PATH_INVALID'):
            pool.auto_fetch(self.job, 'b' * 32, 'c' * 32)
        self.admit('c' * 32, 'already_pending')
        self.path.unlink()
        self.path.write_bytes(b'different wave')
        with self.assertRaisesRegex(pool.WaveTurnError, 'SOURCE_CHANGED'):
            self.admit('b' * 32, 'new')
        with self.assertRaisesRegex(pool.WaveTurnError, 'SOURCE_CHANGED'):
            self.run_queue()
        self.assertFalse(self.executed)
        self.assertIsNone(pool.auto_fetch(self.job, self.owner, 'c' * 32))

    def test_device_numbers_are_host_local_but_inode_must_match(self):
        self.admit('b' * 32, 'ok')
        state = pool.auto_state(self.folder)
        state['identity'][0] += 7
        pool.auto_commit(self.folder, state)
        summary = self.run_queue()
        self.assertEqual(summary['reason'], 'idle')
        devices = summary['mount_devices']
        self.assertEqual(devices['etx'], devices['lsf'] + 7)
        self.assertEqual(self.executed, ['ok'])
        state['identity'][1] += 1
        pool.auto_commit(self.folder, state)
        with self.assertRaisesRegex(pool.WaveTurnError, 'SOURCE_CHANGED'):
            self.run_queue()
        self.assertEqual(self.executed, ['ok'])

    def test_sidecars_and_admission_limit(self):
        self.path.with_suffix('.fsdb.lock').touch()
        self.assertIsNone(pool.auto_candidate(self.path))
        self.path.with_suffix('.fsdb.lock').unlink()
        for index in range(pool.AUTO_LIMIT):
            self.assertTrue(self.admit('%032x' % index, 'q'))
        self.assertFalse(self.admit('e' * 32, 'over'))
        self.assertEqual(self.run_queue()['reason'], 'limit')

    def test_negative_lookup_does_not_hide_event(self):
        rid = 'f' * 32
        self.assertTrue(self.admit(rid, 'new'))
        self.assertIsNone(pool.auto_fetch(self.job, self.owner, rid))
        summary = self.run_queue()
        original = pool.turn_read
        def delayed(path, *args):
            return None if path.name == rid + '.result' else original(path, *args)
        with patch.object(pool, 'turn_read', delayed):
            value, trace = pool.auto_receive(self.job, self.owner, rid)
        self.assertEqual(summary['receipts'][rid], pool.turn_hash(value))
        self.assertFalse(trace['legacy_visible_at_first_read'])
        self.assertTrue(trace['listed_after_miss'])
        self.assertEqual(trace['channel'], 'locked_event')
        self.assertIn('etx_posted_at', trace)
        self.assertIn('lsf_taken_at', trace)
        self.assertLessEqual(trace['lsf_native_start_at'], trace['lsf_native_end_at'])
        self.assertLessEqual(trace['lsf_native_end_at'], trace['lsf_published_at'])
        value2, trace2 = pool.auto_receive(self.job, self.owner, rid)
        self.assertEqual(value, value2)
        self.assertEqual(trace2['etx_seen_at'], trace['etx_seen_at'])
        self.assertTrue(trace2['legacy_visible_now'])
        self.assertEqual(self.executed, ['new'])

    def test_channel_corruption_is_not_a_cache_miss(self):
        rid = 'e' * 32
        self.admit(rid, 'q')
        self.run_queue()
        path = self.folder / (rid + '.event')
        with path.open('r+b') as stream:
            stream.write(b'!')
        with self.assertRaisesRegex(pool.WaveTurnError, 'EVENT_HASH_MISMATCH'):
            pool.auto_fetch(self.job, self.owner, rid)
        with self.assertRaisesRegex(pool.WaveTurnError, 'EVENT_SIZE_LIMIT'):
            pool.auto_stream(path, pool.EVENT_LIMIT, dict(extra=True))

    def test_legacy_receipt_still_available(self):
        rid = 'e' * 32
        pool.turn_write(self.folder / (rid + '.result'), dict(request_id=rid))
        self.assertEqual(pool.auto_receive(self.job, self.owner, rid), (dict(request_id=rid), {}))

    def test_legacy_receipt_with_different_content_is_rejected(self):
        rid = 'c' * 32
        self.admit(rid, 'q')
        self.run_queue()
        pool.turn_write(self.folder / (rid + '.result'), dict(request_id=rid))
        with self.assertRaisesRegex(pool.WaveTurnError, 'EVENT_RESULT_MISMATCH'):
            pool.auto_fetch(self.job, self.owner, rid)
