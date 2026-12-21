"""Read or resume one authorized Confluence page using only the paired clipboard."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import time
import uuid

import etx_cli as etx
import confluence as cf
import confluence_images as images
from session_jobs import job_argv
from session_protocol import Rejected
from site_config import release_files, site

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def _request_lock(path):
    path = etx.under(path, path.parent)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    with os.fdopen(os.open(path, flags, 0o600), 'r+b', buffering=0) as lock:
        if os.name == 'nt':
            import msvcrt
            if os.fstat(lock.fileno()).st_size == 0:
                lock.write(b'0')
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise etx.Failure('CONFLUENCE_REQUEST_BUSY') from None
        else:
            import fcntl
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise etx.Failure('CONFLUENCE_REQUEST_BUSY') from None
        yield


class PageRead:
    def __init__(self, request_id, root=ROOT, factory=etx.Project):
        self.root = Path(root).absolute()
        self.id = request_id
        self.project = factory(self.root, self.id)
        self.journal = etx.under(self.project.requests / 'confluence-read.json', self.root)
        self.snapshot = etx.under(self.project.result / 'page.json', self.root)

    def update(self, **changes):
        self.record.update(changes)
        etx.save(self.journal, self.record)

    def previous(self, identity):
        etx.check(isinstance(identity, str) and re.fullmatch('[0-9a-f]{32}', identity),
                  'CONFLUENCE_CACHE_ID')
        return etx.under(self.root / '.work/x11/session' / identity / 'page.json', self.root)

    def index(self):
        scope = self.record['options']['scope']
        etx.check(re.fullmatch('[0-9a-f]{64}', scope), 'CONFLUENCE_CACHE_SCOPE')
        return etx.under(self.root / '.work/x11/confluence/cache' / (scope + '-' + self.page + '.json'),
                         self.root)

    def cached_page(self, identity, expected):
        path = self.previous(identity)
        etx.check(0 < path.stat().st_size <= cf.PAGE_MAX, 'CONFLUENCE_CACHE_SIZE')
        raw = path.read_bytes()
        etx.check(etx.sha(raw) == expected, 'CONFLUENCE_CACHE_HASH')
        page = json.loads(raw)
        etx.check(cf.snapshot(page, self.page) == page, 'CONFLUENCE_CACHE_SHAPE')
        return raw

    def reuse(self):
        try:
            entry = etx.read_json(self.index())
            self.cached_page(entry['id'], entry['sha256'])
            rows = images.verified_images(self.root, self.page, self.previous(entry['id']),
                                          entry['image_manifest_sha256'])
        except (OSError, ValueError, KeyError, TypeError, etx.Failure, Rejected):
            return
        self.record.update(previous_id=entry['id'], known_images={k: r['sha256'] for k, r in rows.items()})
        self.record['options'].update(cached_sha256=entry['sha256'], images=sorted(rows))

    def complete(self, raw, cached, version):
        etx.save_bytes(self.snapshot, raw)
        checksum = etx.sha(raw)
        self.cached_page(self.id, checksum)
        path = self.index()
        path.parent.mkdir(parents=True, exist_ok=True)
        etx.save(path, dict(id=self.id, sha256=checksum,
                            image_manifest_sha256=self.record['image_manifest_sha256']))
        self.update(state='complete', version=version, bytes=len(raw), sha256=checksum,
                    cache_hit=cached, snapshot=str(self.snapshot))

    def submit(self, fresh):
        p = self.project
        observed = p.rpc('workers', {}, 'confluence-workers')
        control = observed.get('control') or {}
        capability = control.get('confluence_read') or {}
        etx.check(capability.get('version') == 2, 'CONFLUENCE_DISABLED')
        etx.check(not control.get('activation_pending'), 'CONTROL_ACTIVATION_PENDING')
        etx.check(control['install_root'] == site(required=True)['remote']['install_root']
                  and control['job_sha256'] == release_files()['etx/session_jobs.py'],
                  'CONFLUENCE_INSTALLATION_MISMATCH')
        workers = [w for w in observed['workers'] if not w['busy'] and w.get('parallel')
                   and not w.get('reservation') and w.get('command_certificate') and 'run' in w['cases']
                   and re.fullmatch('work0[1-5]', w['profile'])]
        etx.check(workers, 'NO_MATCHING_IDLE_WORKER')
        worker = min(workers, key=lambda w: (w['profile'], w['id']))
        options = dict(scope=capability['scope'], page_id=self.page, cached_sha256=None, images=[])
        self.record.update(options=options, known_images={})
        if not fresh:
            self.reuse()
        argv = job_argv(control['install_root'], control['job_sha256'], control['config_sha256'],
                        cf.KIND, self.id, worker['profile'], options)
        _, box = p.seal_worker_command(worker, lambda _: argv)
        args = dict(request_id=self.id, worker_id=worker['id'], profile=worker['profile'], kind=cf.KIND,
                    options=options, command_box=box, launcher_sha256=etx.sha(etx.json_bytes(argv)))
        self.update(state='dispatch_uncertain', worker=worker['profile'], worker_id=worker['id'])
        ack = p.rpc('submit_task', args, 'submit-confluence-read')
        etx.check(ack['request_id'] == self.id and ack['kind'] == cf.KIND
                  and ack['worker_id'] == worker['id'], 'CONFLUENCE_SUBMISSION_MISMATCH')
        self.update(state='submitted')

    def receive(self):
        result = self.project.rpc('task_result', {'request_id': self.id})
        etx.check(result.get('request_id') == self.id and result.get('worker_id') == self.record['worker_id'],
                  'CONFLUENCE_JOB_IDENTITY')
        if not result['ready']:
            if result.get('error'):
                self.update(state='failed', error='CONFLUENCE_RESULT_MISSING')
            return
        meta = result['payload']
        raw = etx.json_bytes(meta)
        etx.check(len(raw) == result['bytes'] and etx.sha(raw) == result['sha256']
                  and meta['request_id'] == self.id and meta['kind'] == cf.KIND, 'CONFLUENCE_RESULT_INVALID')
        if meta['result'] != 'PASS' or result.get('exit_code') != 0:
            code = meta.get('error', '')
            self.update(state='failed', error=code if re.fullmatch('CONFLUENCE_[A-Z0-9_]{1,64}', code)
                        else 'CONFLUENCE_READ_FAILED')
            return
        etx.check(meta['page_id'] == self.page and meta['options_sha256'] ==
                  etx.sha(etx.json_bytes(self.record['options'])), 'CONFLUENCE_OPTIONS_MISMATCH')
        images.receive_delta(self, meta)

    def run(self, page=None, fresh=False, wait=0):
        start = time.monotonic()
        with _request_lock(self.project.requests / 'confluence-read.lock'):
            if page is not None:
                etx.check(cf.page_id(page), 'CONFLUENCE_PAGE_ID')
                etx.check(not self.journal.exists(), 'CONFLUENCE_REQUEST_EXISTS')
                self.record = dict(request_id=self.id, page_id=page, state='prepared', fresh=fresh)
                etx.save(self.journal, self.record)
            else:
                self.record = etx.read_json(self.journal)
            self.page = self.record['page_id']
            etx.check(self.record['request_id'] == self.id and cf.page_id(self.page),
                      'CONFLUENCE_REQUEST_MISMATCH')
            state = self.record['state']
            if state == 'complete':
                self.cached_page(self.id, self.record['sha256'])
                images.verified_images(self.root, self.page, self.snapshot,
                                       self.record['image_manifest_sha256'], strict=True)
            elif state == 'delta_pending':
                images.receive_delta(self, self.record['delta_meta'])
            elif state != 'failed':
                if state == 'prepared':
                    self.submit(self.record['fresh'])
                etx.check(self.record['state'] in ('dispatch_uncertain', 'submitted'),
                          'CONFLUENCE_REQUEST_STATE')
                while True:
                    self.receive()
                    if self.record['state'] not in ('submitted', 'dispatch_uncertain') or time.monotonic()-start >= wait:
                        break
                    time.sleep(1)
            result = {k: v for k, v in self.record.items() if k not in
                      ('options', 'worker_id', 'known_images', 'previous_id', 'delta_meta')}
            return dict(result, ready=result['state'] == 'complete', ok='error' not in result,
                        transport='x11', seconds=round(time.monotonic()-start, 4))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest='action', required=True)
    read = actions.add_parser('read')
    read.add_argument('page_id')
    read.add_argument('--fresh', action='store_true')
    resume = actions.add_parser('resume')
    resume.add_argument('request_id')
    args = parser.parse_args()
    identity = args.request_id if args.action == 'resume' else uuid.uuid4().hex
    try:
        client = PageRead(identity)
        result = client.run(args.page_id, args.fresh, wait=60) if args.action == 'read' else client.run(wait=60)
    except Exception as exc:
        code = str(exc) if isinstance(exc, (etx.Failure, Rejected)) else ''
        result = dict(request_id=identity if re.fullmatch('[0-9a-f]{32}', identity) else None,
                      ok=False, ready=False, error=code if re.fullmatch('[A-Z][A-Z0-9_]{1,80}', code)
                      else 'CONFLUENCE_CLIENT_ERROR')
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
