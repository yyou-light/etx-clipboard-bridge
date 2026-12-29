"""Isolated installer checks. Never contact an actual desktop or an EDA service."""
from argparse import Namespace
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from helpers import BASE, demo_site
sys.path.insert(0, str(BASE / 'scripts'))
import ai_install as ai
from configure import create_identity, write
from test_portable_configuration import openssl_path


class InstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.sample = '/srv/test/project/check.txt'
        self.rid = 'a' * 32
        self.data = b'example'
        self.digest = sha256(self.data).hexdigest()

    def touch(self, name):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def test_fresh_inspect_is_local_and_redacted(self):
        with patch.object(ai, 'Project', side_effect=AssertionError), \
                patch('subprocess.run', side_effect=AssertionError), \
                patch.dict(os.environ, XVERIF_HOME='/private-name', VERDI_HOME='/private-name'):
            report = ai.inspect(self.root, 'linux', Namespace(openssl=None, wave=True, source=None,
                                                             verdi_home=None, compiler=None))
        self.assertNotIn('private-name', json.dumps(report))
        self.assertEqual(report['state'], 'await_bundle')
        self.assertFalse(report['verified'])
        self.assertFalse(any(self.root.iterdir()))

    @unittest.skipUnless(os.name == 'posix', 'Linux private directories')
    def test_setgid_cleared_only_on_created_leaf(self):
        from site_config import ensure_private_directory
        self.root.chmod(0o2700)
        self.assertEqual(ai.private_paths(self.root), 'normalize_new_setgid')
        leaf = ensure_private_directory(self.root / '.private')
        self.assertEqual(leaf.stat().st_mode & 0o7777, 0o700)
        self.assertEqual(self.root.stat().st_mode & 0o7777, 0o2700)
        leaf.chmod(0o2700)
        self.assertEqual(ai.private_paths(self.root), 'review_existing')
        with self.assertRaisesRegex(ValueError, 'PRIVATE_DIRECTORY_MODE'):
            ensure_private_directory(leaf)
        self.assertEqual(leaf.stat().st_mode & 0o7777, 0o2700)
        link = self.root / 'store'
        link.symlink_to(leaf)
        with self.assertRaisesRegex(ValueError, 'PRIVATE_DIRECTORY_LINK'):
            ensure_private_directory(link)

    def test_wave_advice_does_not_execute_tools(self):
        import wave_runtime
        with patch('subprocess.run', side_effect=AssertionError), patch('shutil.which', return_value=None):
            check = lambda: ai.wave_environment(demo_site(), self.root, self.root)
            self.assertEqual(check()['next_action'], 'locate_site_xverif')
            self.touch('xdebug/Makefile')
            self.assertEqual(check()['next_action'], 'resolve_build_tools')
            for name in wave_runtime.REQUIRED:
                self.touch(name).chmod(0o700)
            status = check()
            self.assertEqual(status['next_action'], 'stage_prebuilt')
            self.assertEqual(status['missing_runtime'], ['verdi', 'npi', 'lsf'])
            self.assertNotIn(str(self.root), json.dumps(status))

    def test_audit_does_not_pair_or_probe(self):
        args = Namespace(worker=None, check_linkage=False, online=False, probe_id=None, wave_id=None)
        with patch.object(ai, 'Project', side_effect=AssertionError), \
                patch.object(ai, 'stage', return_value='handoff_or_pair'), \
                patch.object(ai, 'configure', return_value=demo_site()):
            result = ai.audit(self.root, 'windows', args)
            self.assertEqual(result['pairing'], 'not_paired')
            self.assertEqual(result['backend'], 'not_checked')
            self.assertFalse(result['verified'])
            args.online = True
            with self.assertRaisesRegex(ValueError, 'PAIRED_WINDOWS_REQUIRED'):
                ai.audit(self.root, 'windows', args)

    def test_audit_receipt_bound_to_kind_peer_site_release_and_cache(self):
        site = demo_site()
        site['wave'] = json.loads((BASE / 'config/wave.example.json').read_bytes())
        site['wave']['release'] = 'b' * 64
        file = '/srv/test/results/example.fsdb'
        site['permissions']['wave_fsdbs'] = [file]
        session = self.root / ai.SESSION
        write(session / 'server-public.pem', b'example')
        request = session / 'bridge-state-x11/requests' / (self.rid + '.json')
        result = self.root / '.work/x11/xverif' / (self.rid + '.result.json')
        write(result, dict(request_id=self.rid, transport='x11', verified=True, status='exited',
                           fsdb=file, resource_release=dict(confirmed=True),
                           result=dict(query_ok=True, lsf=dict(terminal_confirmed=True))))
        record = dict(request_id=self.rid, kind='wave', options=dict(fsdb=file),
                      native=ai.wave_settings_id(site), bridge_release=ai.release_identity(),
                      peer_sha256=sha256(b'example').hexdigest(), state='submitted',
                      result_cache_sha256=sha256(result.read_bytes()).hexdigest())
        def check():
            write(request, record)
            return ai.receipt_check(self.root, site, self.rid, 'wave')
        self.assertEqual(check(), 'pending')
        record['state'] = 'complete'
        self.assertEqual(check(), 'verified_receipt')
        with self.assertRaisesRegex(ValueError, 'KIND_MISMATCH'):
            ai.receipt_check(self.root, site, self.rid, 'wave_probe')
        for key in ('bridge_release', 'native', 'peer_sha256'):
            with patch.dict(record, {key: 'old'}), self.assertRaisesRegex(ValueError, 'CONTEXT_MISMATCH'):
                check()
        write(result, {})
        with self.assertRaisesRegex(ValueError, 'CACHED_RESULT_HASH_MISMATCH'):
            check()

    def test_audit_worker_uses_recent_matching_registration(self):
        site = demo_site()
        site['remote']['queue_root'] = str(self.root)
        path = self.root / 'workers' / (self.rid + '.json')
        info = dict(profile='work01', id=self.rid, parallel=True, command_certificate='synthetic',
                    at=ai.time.time(), busy=False)
        write(path, info)
        self.assertEqual(ai.worker_check(site, 'work01'), 'idle')
        self.assertEqual(ai.worker_check(site, 'work02'), 'no_fresh_heartbeat')
        write(path, dict(info, at=info['at'] - 120))
        self.assertEqual(ai.worker_check(site, 'work01'), 'no_fresh_heartbeat')

    def test_openssl_fallback_does_not_override_explicit_choice(self):
        file = self.touch('Git/mingw64/bin/openssl.exe')
        with patch.dict(os.environ, ProgramFiles=str(self.root)), patch('shutil.which', return_value=None):
            self.assertEqual(ai.find_openssl('windows'), str(file))
            self.assertIsNone(ai.find_openssl('windows', 'missing-openssl'))
            self.assertIsNone(ai.find_openssl('linux'))

    def test_windows_existing_identity_never_reinitializes(self):
        self.assertEqual(ai.stage(self.root, 'windows'), 'prepare')
        for item in ('.private/site.json', ai.SESSION + '/client.json', '.private/identity/signer.pem'):
            self.touch(item)
            self.assertEqual(ai.stage(self.root, 'windows'), 'review_partial')
        self.touch('.private/identity/signer-key.pem')
        self.assertEqual(ai.stage(self.root, 'windows'), 'check_peer')
        self.touch(ai.BUNDLE)
        self.assertEqual(ai.stage(self.root, 'windows'), 'handoff_or_pair')
        self.touch(ai.SESSION + '/server-public.pem')
        self.assertEqual(ai.stage(self.root, 'windows'), 'verify')
        self.assertEqual(ai.stage(self.root, 'linux'), 'review_partial')

    def test_readonly_never_expands_to_results(self):
        value = ai.readonly_settings('demo', '/srv/bridge', '/opt/python', '/srv/demo', '/srv/results')
        self.assertEqual(value['permissions'], dict(read_roots=['/srv/demo'], write_roots=[], wave_fsdbs=[]))
        self.assertFalse(value['wave']['enabled'])
        self.assertEqual(value['remote']['regression_root'], '/srv/results')
        for invalid in ('/', '/srv', '/srv/bridge', '/srv/bridge/project', '/srv/../outside'):
            with self.assertRaises((ValueError, ai.bridge.BridgeError)):
                ai.readonly_settings('demo', '/srv/bridge', '/opt/python', invalid)

    def test_wave_presence_does_not_start_vendor_tools(self):
        self.touch('tool/xdebug/Makefile')
        self.touch('eda/bin/verdi')
        with patch('subprocess.run', side_effect=AssertionError):
            status = ai.wave_environment(demo_site(), self.root / 'tool', self.root / 'eda')
        self.assertTrue(status['verdi'] and status['xverif_source'])
        self.assertFalse(status['npi'] or status['xverif_tree'])

    def test_verification_requires_matching_release(self):
        with patch.object(ai, 'Project') as project:
            project.return_value.rpc.return_value = {'endpoint': {'release': {}}}
            with self.assertRaisesRegex(ValueError, 'UPGRADE_INCOMPLETE'):
                ai.verify_receiver(self.root)

    def test_read_receipt_resume_and_tamper(self):
        journal = '.work/bridge-read/install-check/' + self.rid + '/request.json'
        def read(site, project, rid, spec):
            self.assertEqual(site, {'version': 1, 'clipboard': True, 'runner': None})
            self.assertEqual(project['read_paths'], [self.sample])
            if spec:
                self.assertEqual(spec['mode'], 'offline')
                write(self.root / journal, dict(request_id=rid, transport='clipboard', spec=spec))
            local = self.root / '.work/x11/session' / rid / 'file.txt'
            if not local.exists():
                write(local, self.data)
            return dict(ok=True, request_id=rid, source=self.sample, local=str(local),
                        sha256=self.digest, bytes=len(self.data), transport='clipboard')
        args = (self.root, demo_site(), self.sample, self.digest, self.rid)
        with patch.object(ai, 'verify_receiver'), patch.object(ai.bridge, 'execute', side_effect=read) as mock:
            with self.assertRaisesRegex(ValueError, 'NO_ORIGINAL_JOURNAL'):
                ai.accept(*args, resume=True)
            self.assertTrue(ai.accept(*args)['verified'])
            with self.assertRaisesRegex(ValueError, 'REQUEST_EXISTS_USE_RESUME'):
                ai.accept(*args)
            with self.assertRaisesRegex(ValueError, 'ACCEPTANCE_CONTEXT_CHANGED'):
                ai.accept(self.root, demo_site(), self.sample + '.other', self.digest, self.rid, resume=True)
            self.assertTrue(ai.accept(*args, resume=True)['verified'])
            self.assertIsNone(mock.call_args.args[-1])
            (self.root / '.work/x11/session' / self.rid / 'file.txt').write_bytes(b'replace')
            with self.assertRaisesRegex(ValueError, 'HASH_MISMATCH'):
                ai.accept(*args, resume=True)

    def test_out_of_scope_never_contacts_remote(self):
        with patch.object(ai, 'verify_receiver', side_effect=AssertionError):
            for path in ('/srv/test/other/file.txt', '/srv/test/project/f.fsdb', '/srv/test/project/f.key'):
                with self.assertRaises(ValueError):
                    ai.accept(self.root, demo_site(), path, self.digest, self.rid)

    @unittest.skipUnless(os.name == 'posix', 'Linux descriptor checks')
    def test_sample_rejects_link_and_over_limit(self):
        project = self.root / 'samples'
        project.mkdir()
        site = ai.readonly_settings('demo', str(self.root / 'install'), sys.executable, str(project))
        sample = project / 'test.txt'
        sample.write_bytes(self.data)
        self.assertEqual(ai.sample_hash(site, str(sample)), self.digest)
        link = project / 'indirect.txt'
        link.symlink_to(sample)
        with self.assertRaises(OSError):
            ai.sample_hash(site, str(link))
        sample.write_bytes(b'a' * 1025)
        with self.assertRaisesRegex(ValueError, 'SMALL_SAMPLE'):
            ai.sample_hash(site, str(sample))

    def copy_package(self):
        files = json.loads((BASE / 'config/release.json').read_bytes())['files']
        for name in [*files, 'config/release.json']:
            shutil.copyfile(BASE / name, self.touch(name))

    def test_mcp_catalog_without_dispatch_or_registration(self):
        self.copy_package()
        settings = demo_site()
        settings['wave'] = json.loads((BASE / 'config/wave.example.json').read_bytes())
        settings['wave']['release'] = 'c' * 64
        settings['permissions']['wave_fsdbs'] = ['/srv/test/results/test.fsdb']
        write(self.root / '.private/site.json', settings)
        write(self.root / ai.SESSION / 'client.json', {})
        config = self.root / ai.SESSION / 'xverif-transport.json'
        write(config, dict(transport='x11', project_root=str(self.root),
                           install_root=settings['remote']['install_root']))
        reply = ai.check_mcp(self.root, settings)
        self.assertEqual(len(reply['tools']), 4)
        self.assertFalse(reply['registered'] or reply['verified'])
        self.assertFalse((self.root / '.private/queue').exists())
        write(config, {})
        with self.assertRaisesRegex(ValueError, 'MCP_INSTALL_MISMATCH'):
            ai.check_mcp(self.root, settings)

    @unittest.skipUnless(os.name == 'nt', 'Windows ACL and OpenSSL')
    def test_windows_prepare_private_bundle_and_replay(self):
        tool = openssl_path()
        if not tool:
            self.skipTest('OpenSSL unavailable')
        self.copy_package()
        cmd = [sys.executable, '-B', str(self.root / 'scripts/ai_install.py'), 'prepare',
               '--user', 'demo', '--install-root', '/srv/bridge', '--python', '/usr/bin/python3',
               '--read-root', '/srv/project', '--results', '/srv/results', '--openssl', tool]
        result = subprocess.run(cmd, capture_output=True, timeout=65)
        self.assertEqual(result.returncode, 0, result.stdout)
        info = json.loads(result.stdout)
        self.assertFalse(info['verified'])
        file = self.root / info['bundle']
        self.assertEqual(sha256(file.read_bytes()).hexdigest(), info['sha256'])
        with zipfile.ZipFile(file) as bundle:
            site = json.loads(bundle.read('bootstrap/site.json'))
            self.assertEqual(site['permissions']['read_roots'], ['/srv/project'])
            self.assertEqual(site['permissions']['write_roots'], [])
            self.assertFalse(any(s.startswith('.private/') or s.endswith('-key.pem') for s in bundle.namelist()))
        again = subprocess.run(cmd, capture_output=True, timeout=30)
        self.assertEqual(json.loads(again.stdout)['error'], 'PRESERVE_EXISTING_SETUP')
        self.assertEqual(sha256(file.read_bytes()).hexdigest(), info['sha256'])

    @unittest.skipUnless(os.name == 'posix', 'Linux identity creation')
    def test_linux_receive_never_launches_endpoint(self):
        import pwd
        tool = openssl_path()
        if not tool:
            self.skipTest('OpenSSL unavailable')
        self.copy_package()
        target = self.root / 'installation'
        target.mkdir()
        sample = self.touch('samples/ok.txt')
        sample.write_bytes(self.data)
        site = ai.readonly_settings(pwd.getpwuid(os.geteuid()).pw_name, str(target),
                                    sys.executable, str(sample.parent))
        write(target / 'bootstrap/site.json', site)
        cert, _ = create_identity(self.root / 'sender', 'signer', tool)
        shutil.copyfile(cert, target / 'bootstrap/client-public.pem')
        import configure as setup
        import site_config
        with patch.object(ai, 'ROOT', target), patch.object(setup, 'ROOT', target), \
                patch.object(ai, 'dependencies', return_value={'openssl': True}), \
                patch.object(site_config, '_loaded'), patch.object(site_config, '_loaded_path'), \
                patch.dict(os.environ):
            report = ai.receive(Namespace(sample=str(sample)))
            self.assertEqual(report['sample_sha256'], self.digest)
            self.assertEqual(ai.stage(target, 'linux'), 'verify_or_start')
            self.assertFalse((target / '.private/state/control-status/receiver.json').exists())
            with self.assertRaisesRegex(ValueError, 'FRESH_LINUX_BOOTSTRAP_REQUIRED'):
                ai.receive(Namespace(sample=str(sample)))
