"""Synthetic Confluence jobs. No clipboard, server, site credentials or simulation."""

import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch, MagicMock
import uuid

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE / 'clients'), str(BASE / 'etx')]
import confluence as cf
import confluence_read as read
import etx_cli as etx
from helpers import demo_site
from session_control import ControlWorker
from session_files import Files
from session_protocol import Rejected, canonical, digest
from site_config import release_files

CONFIG = {'allowed_roots': ['/srv/project'], 'write_roots': []}
POLICY = {'base_url': 'https://wiki.example.org/wiki', 'page_ids': ['123']}
WORKER = dict(profile='work01', id='a'*32, busy=False, parallel=True,
              command_certificate='fixture', cases=['run'])


def options():
    return dict(page_id='123', scope=digest(canonical(POLICY)), cached_sha256=None, images=[])


class LocalProject(etx.Project):
    """Use the real Worker payload, task_result gate and part reader."""

    def __init__(self, root, identity):
        super().__init__(root, identity)
        self.calls = []
        self.offsets = []
        self.fail = None
        self.lose_ack = False
        self.control = ControlWorker.__new__(ControlWorker)
        self.control.install = self.control.state = root
        self.control.config = CONFIG
        self.control.module = SimpleNamespace(TERMINAL={'exited'})
        self.control.result_files = Files.__new__(Files)
        self.control.queue = SimpleNamespace(
            job=lambda rid: root / rid,
            snapshot=lambda rid: dict(request_id=rid, worker_id=WORKER['id'], state='exited', exit_code=0))

    def seal_worker_command(self, selected, make_argv):
        argv = make_argv(None)
        spec = json.loads(argv[-1])
        assert spec['reader_sha256'] == digest((BASE / 'etx/confluence.py').read_bytes())
        return argv, 'fixture'

    def rpc(self, op, args, name=None):
        self.calls.append(op)
        if op == 'workers':
            return dict(workers=[WORKER], control=dict(
                install_root=demo_site()['remote']['install_root'], config_sha256='1'*64,
                confluence_read=cf.capability(self.root, CONFIG),
                job_sha256=release_files()['etx/session_jobs.py']))
        if op == 'submit_task':
            rid = args['request_id']
            output = self.root / rid / 'output'
            output.mkdir(parents=True)
            self.meta = cf.task(self.root, CONFIG, args['options'], rid, output)
            path = output / 'task-result.json'
            path.write_bytes(canonical(self.meta))
            (self.root / (rid + '.task.json')).write_bytes(canonical(dict(specification=args, result=str(path))))
            if self.lose_ack:
                raise etx.Failure('TRANSPORT_RECEIPT_MISSING')
            return dict(request_id=rid, worker_id=WORKER['id'], kind=cf.KIND)
        assert op == 'task_result'
        return self.control.task_result(args)

    def rpc_batch(self, batch, name):
        result = []
        for spec in batch:
            offset = spec['args']['confluence_part']
            self.offsets.append(offset)
            result.append(dict(ok=offset != self.fail, result=self.rpc(spec['op'], spec['args'])))
        return dict(items=result)


class ReadTests(unittest.TestCase):
    def setUp(self):
        parent = BASE / '.work'
        parent.mkdir(exist_ok=True)
        tmp = TemporaryDirectory(dir=parent)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.policy = dict(POLICY)
        self.policy_path = self.root / '.private/confluence.json'
        self.policy_path.parent.mkdir()
        self.policy_path.touch()
        self.image = '<ac:image><ri:attachment ri:filename="A B.png"/></ac:image>'
        body = ('<table><tr><td>Cell</td></tr></table>' + self.image*2
                + '<ri:attachment ri:filename="extra.png"/><ac:image><ri:url ri:value="https://example.org"/></ac:image>'
                + '<script>alert(1)</script><img src="https://example.org" onerror="bad()">')
        self.page = dict(id='123', type='page', status='current', title='Example', space=dict(key='TEST'),
                         version=dict(number=2, when='today'), body=dict(storage=dict(value=body)))
        self.item = dict(id='456', type='attachment', title='A B.png', version=dict(number=1),
                         extensions=dict(fileSize=4096, mediaType='image/png'),
                         _links=dict(download='/wiki/download/attachments/123/A%20B.png?ignored=1'))
        self.listing = {'results': [self.item, {'title': 'extra.png'}]}
        self.requests = []
        for mock in [patch.object(cf, '_private', side_effect=self.private),
                     patch.object(cf.Reader, 'get', side_effect=self.get),
                     patch.object(read, 'site', return_value=demo_site())]:
            mock.start()
            self.addCleanup(mock.stop)

    def private(self, path, limit):
        if path == self.policy_path:
            return canonical(self.policy)
        self.assertEqual(path, self.root / '.private/confluence.pat')
        return b'fixture'

    def get(self, path, limit, media='application/json'):
        self.requests.append(path)
        if path.startswith('/rest/api/content/123?'):
            return self.page
        if path.startswith('/rest/api/content/123/child/attachment?'):
            return self.listing
        self.assertEqual(path, '/download/attachments/123/A%20B.png?version=' + str(self.item['version']['number']))
        self.assertEqual(media, 'image/png')
        return b'x' * limit

    def client(self):
        return read.PageRead(uuid.uuid4().hex, self.root, LocalProject)

    def test_plain_text_and_verified_local_resume(self):
        self.page['body']['storage']['value'] = '<p>Hello</p>'
        client = self.client()
        result = client.run('123')
        self.assertEqual(result['image_count'], 0)
        self.assertIn('Hello', Path(result['preview']).read_text('utf-8'))
        self.assertTrue(client.run()['ready'])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.client().run('123')['transfer_bytes'], 0)

    def test_scope_fails_closed(self):
        for bad in [dict(page_id='999'), dict(page_id='../123'), dict(host='example.org'),
                    dict(images=['a'*43]*2), dict(scope='0'*64)]:
            with self.assertRaises(Rejected):
                cf.authorize(dict(options(), **bad), self.root, CONFIG)
        for url in ['http://example.org', 'https://name@host', 'https://host/../etc', 'https://host?q=1']:
            self.policy['base_url'] = url
            self.assertIsNone(cf.capability(self.root, CONFIG))
        self.policy = dict(POLICY)
        self.assertIsNone(cf.capability(self.root, dict(CONFIG, allowed_roots=[str(self.root)])))
        self.policy_path.unlink()
        with self.assertRaisesRegex(etx.Failure, 'CONFLUENCE_DISABLED'):
            self.client().run('123')
        self.assertEqual(self.requests, [])

    def test_safe_preview_and_one_copy_per_unique_reference(self):
        result = self.client().run('123')
        self.assertTrue(result['ready'])
        html = Path(result['preview']).read_text('utf-8')
        self.assertEqual(html.count('<img '), 2)
        self.assertIn('<table>', html)
        for forbidden in ['onerror', 'script>', 'example.org', 'extra.png']:
            self.assertNotIn(forbidden, html)
        self.assertEqual(len([p for p in self.requests if p.startswith('/download')]), 1)
        self.assertNotIn('fixture', json.dumps(result))

    def test_independent_cache_and_fresh(self):
        self.client().run('123')
        self.assertEqual(self.client().run('123')['transfer_bytes'], 0)
        self.item['version']['number'] += 1
        result = self.client().run('123')
        self.assertTrue(result['cache_hit'])
        self.assertEqual(result['transfer_bytes'], 4096)
        self.page['version']['number'] += 1
        result = self.client().run('123')
        self.assertEqual(result['image_cache_hits'], 1)
        self.assertFalse(result['cache_hit'])
        self.assertEqual(self.client().run('123', fresh=True)['image_cache_hits'], 0)
        self.policy['base_url'] = 'https://other.example.org/wiki'
        self.assertFalse(self.client().run('123')['cache_hit'])

    def test_corrupt_cache_refetch(self):
        client = self.client()
        manifest = etx.read_json(client.run('123')['image_manifest'])
        Path(manifest['images'][0]['local']).write_bytes(b'y'*4096)
        with self.assertRaisesRegex(etx.Failure, 'IMAGE_HASH'):
            client.run()
        self.assertEqual(self.client().run('123')['transfer_bytes'], 4096)

    def test_ambiguous_and_cross_page_attachments(self):
        with self.assertRaisesRegex(Rejected, 'CROSS_PAGE'):
            cf.image_titles('<ac:image><ri:attachment ri:filename="a.png"><ri:page/></ri:attachment></ac:image>')
        self.listing['results'].append(self.item)
        with self.assertRaisesRegex(Rejected, 'NOT_UNIQUE'):
            self.client().run('123')
        self.listing['results'].pop()
        for bad in ['https://example.org/x.png', '//host/x.png', '/download/attachments/999/A%20B.png',
                    '/download/attachments/123/a.png', '/download/attachments/123/../A%20B.png']:
            self.item['_links']['download'] = bad
            with self.assertRaisesRegex(Rejected, 'METADATA_INVALID'):
                self.client().run('123')
        self.assertFalse(any(p.startswith('/download') for p in self.requests))

    def test_snapshot_changed(self):
        with patch.object(cf.Reader, 'snapshot', side_effect=[self.page, dict(self.page, title='New')]):
            with self.assertRaisesRegex(Rejected, 'SNAPSHOT_CHANGED'):
                self.client().run('123')

    def test_offline_large_resume_only_missing_chunk(self):
        self.item['extensions']['fileSize'] = 4*1024*1024
        client = self.client()
        client.project.fail = cf.PART
        with self.assertRaisesRegex(etx.Failure, 'PART_PENDING'):
            client.run('123')
        self.assertEqual(client.record['state'], 'delta_pending')
        client.project.fail = None
        (client.project.result / 'image-part-00000000.json').write_bytes(b'invalid')
        saved = set(client.project.offsets) - {0, cf.PART}
        client.project.offsets = []
        result = client.run()
        self.assertTrue(result['ready'])
        self.assertEqual(result['data_transport'], 'x11')
        self.assertEqual(result['transfer_bytes'], result['bytes'] + 4*1024*1024)
        self.assertFalse(saved.intersection(client.project.offsets))
        self.assertIn(0, client.project.offsets)
        self.assertIn(cf.PART, client.project.offsets)
        self.assertEqual(client.project.calls.count('submit_task'), 1)

    def test_part_must_match_original_task(self):
        self.item['extensions']['fileSize'] = cf.PART
        client = self.client()
        client.run('123')
        args = dict(request_id=client.id, confluence_part=0, delta_sha256=client.project.meta['delta_sha256'])
        for bad in [dict(confluence_part=-1), dict(confluence_part=12), dict(delta_sha256='0'*64)]:
            with self.assertRaisesRegex(Rejected, 'PART_REJECTED'):
                client.project.control.task_result(dict(args, **bad))
        self.policy['page_ids'] = ['999']
        with self.assertRaisesRegex(Rejected, 'SCOPE_REJECTED'):
            client.project.control.task_result(args)

    def test_uncertain_submission_is_never_repeated(self):
        client = self.client()
        client.project.lose_ack = True
        with self.assertRaisesRegex(etx.Failure, 'RECEIPT_MISSING'):
            client.run('123')
        self.assertTrue(client.run()['ready'])
        self.assertEqual(client.project.calls.count('submit_task'), 1)


class TransportTests(unittest.TestCase):
    def test_get_rejects_redirect_and_keeps_token_off_argv(self):
        process = MagicMock()
        process.__enter__.return_value = process
        process.stdin = io.BytesIO()
        process.stdin.close = lambda: None
        process.stdout = io.BytesIO(b'forbidden\n302 text/html')
        process.wait.return_value = 0
        reader = cf.Reader.__new__(cf.Reader)
        reader.headers = b'header = "Authorization: Bearer fixture"\n'
        reader.deadline = cf.time.monotonic() + 120
        reader.base = POLICY['base_url']
        with patch.object(cf.subprocess, 'Popen', return_value=process) as popen:
            with self.assertRaisesRegex(Rejected, 'CONFLUENCE_HTTP_302'):
                reader.get('/rest/api/content/123', 128)
        self.assertNotIn('fixture', repr(popen.call_args))
        self.assertIn('fixture', process.stdin.getvalue().decode())
        self.assertNotIn('--location', popen.call_args.args[0])

    @unittest.skipUnless(os.name == 'posix', 'Linux ETX file permissions')
    def test_fixed_worker_launcher_no_real_http(self):
        """Exercise the signed job entry and its pinned reader with a synthetic curl reply."""
        import session_jobs as jobs
        from contextlib import redirect_stdout

        with TemporaryDirectory(dir=BASE) as tmp:
            root = Path(tmp)
            rid = uuid.uuid4().hex
            site = demo_site()
            site['remote']['queue_root'] = str(root)
            output = root / 'jobs' / rid / 'output'
            # The real queue creates this directory before starting the signed job.
            output.mkdir(mode=0o700, parents=True)
            config = root / 'server-control-online.json'
            config.write_bytes(canonical(CONFIG))
            page = dict(id='123', type='page', status='current', title='Example', space=dict(key='TEST'),
                        version=dict(number=1, when='today'), body=dict(storage=dict(value='Private text')))
            data = canonical(page) + b'\n200 application/json; charset=utf-8'
            process = MagicMock()
            process.__enter__.return_value = process
            process.stdout = io.BytesIO(data)
            process.wait.return_value = 0
            argv = jobs.job_argv('/srv/test', '2'*64, digest(config.read_bytes()), cf.KIND, rid,
                                 'work01', options())
            spec = json.loads(argv[-1])
            self.assertNotIn('Private text', argv[-1])
            self.assertEqual(spec['reader_sha256'], digest((BASE / 'etx/confluence.py').read_bytes()))
            folder = root / '.private'
            folder.mkdir()
            (folder / 'confluence.json').write_bytes(canonical(POLICY))
            (folder / 'confluence.pat').write_bytes(b'fixture')
            for path in folder.iterdir():
                path.chmod(0o600)
            capture = io.StringIO()
            with patch.object(jobs, 'ordinary', side_effect=Path), \
                    patch.object(jobs, 'deployment_site', return_value=site), \
                    patch.object(sys, 'argv', ['job', str(config), argv[-2], argv[-1]]), \
                    patch.dict(os.environ, ETX_SIM_REQUEST_ID=rid, ETX_SIM_OUTPUT_DIR=str(output)), \
                    patch.object(jobs.os, 'umask'), \
                    patch.object(cf.subprocess, 'Popen', return_value=process), redirect_stdout(capture):
                self.assertEqual(jobs.main(), 0)
                receipt = etx.read_json(output / 'task-result.json')
                self.assertEqual(receipt['request_id'], rid)
                self.assertEqual(receipt['result'], 'PASS')
                self.assertNotIn('Private text', capture.getvalue())
                self.assertNotIn('fixture', capture.getvalue())
                sys.argv[-1] = json.dumps(dict(spec, reader_sha256='0'*64))
                self.assertEqual(jobs.main(), 1)
                self.assertEqual(etx.read_json(output / 'task-result.json')['result'], 'FAIL')

    @unittest.skipUnless(os.name == 'posix', 'Linux ETX file permissions')
    def test_private_permissions(self):
        with TemporaryDirectory(dir=BASE) as temp:
            path = Path(temp) / 'fixture'
            path.write_bytes(b'fixture')
            path.chmod(0o600)
            self.assertEqual(cf._private(path, 16), b'fixture')
            path.chmod(0o644)
            with self.assertRaises(Rejected):
                cf._private(path, 16)
            link = Path(temp) / 'link'
            link.symlink_to(path)
            with self.assertRaises(Rejected):
                cf._private(link, 16)
