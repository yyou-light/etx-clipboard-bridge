"""Portable settings tests and synthetic Linux Worker → LSF → stdio tests."""
from contextlib import ExitStack
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helpers import BASE, demo_site
sys.path[:0] = [str(BASE / d) for d in ('scripts', 'worker-runtime', 'clients', 'etx')]
import site_config
import wave_runtime as runtime
import wave_queue
import wave_input
import wave_mcp
import wave_toolchain
from session_control import native_options
from session_protocol import Rejected
from session_jobs import job_argv, canonical, digest, native_fingerprint

RID = 'c' * 32
QUERY = {'action': 'scope.roots', 'args': {}}


def settings():
    value = demo_site()
    value['wave'] = json.loads((BASE / 'config/wave.example.json').read_bytes())
    value['wave']['release'] = 'a' * 64
    value['permissions']['wave_fsdbs'] = ['/srv/test/results/run_work01/demo.fsdb']
    return value


class Configuration(unittest.TestCase):
    def test_optional_and_strict(self):
        site_config.validate(demo_site())
        value = settings()
        value['permissions']['wave_fsdbs'].append('/srv/test/results/demo.shm')
        site_config.validate(value)
        for k, v in [('open_seconds', True), ('large_lsf_seconds', 605), ('idle_seconds', -1),
                     ('library_dirs', ['/usr/lib:/other']), ('verdi_home', '/opt/tool;cmd'),
                     ('shm_home', '/bin/../bin'), ('command', '/bin/tool')]:
            with self.subTest(field=k), self.assertRaises(ValueError):
                other = deepcopy(value)
                other['wave']['native'][k] = v
                site_config.validate(other)
        value['wave'].pop('native')
        with self.assertRaises(ValueError):
            site_config.validate(value)

    def test_signed_scope_and_command_budget(self):
        value = settings()
        files = value['permissions']['wave_fsdbs']
        cfg = dict(wave_enabled=True, wave_fsdbs=files)
        options = dict(fsdb=files[0], queries=[QUERY] * 16)
        with patch.object(site_config, '_loaded', value):
            native_options(options, cfg)
            args = job_argv('/srv/bridge', 'b'*64, 'c'*64, 'wave', RID, 'work03', options)
            self.assertLess(len(canonical(args)), 8192)
            self.assertEqual(json.loads(args[-1])['options'], digest(canonical(options)))
            with self.assertRaises(Rejected):
                native_options(dict(options, fsdb=files[0] + '.other'), cfg)
            with self.assertRaises(Rejected):
                native_options(dict(options, queries=[QUERY] * 17), cfg)
            value['wave']['native']['idle_seconds'] = 3
            self.assertNotEqual(json.loads(args[-1])['driver'], native_fingerprint(value))

    def test_close_is_separate_from_termination(self):
        sid = 'etx_wave_' + RID
        record = dict(session_id=sid, backend='xdebug', ownership='managed',
                      ownership_confirmed=True, launcher='direct')
        term = dict(launcher='direct', ok=True, process=dict(ok=True, status='terminated'),
                    scheduler=dict(status='not_applicable'))
        close = dict(ok=False, error=dict(code='SESSION_CLEANUP_PARTIAL_FAILURE', session=record,
            cleanup=dict(termination=term, errors=dict(backend_close={}), terminate='ok', manager_record='evicted')))
        proof = wave_mcp.release_evidence(close, sid, dict(session=record), False)
        self.assertTrue(proof['confirmed'])
        self.assertFalse(proof['backend_close_ok'])
        record['ownership_confirmed'] = False
        self.assertFalse(wave_mcp.release_evidence(close, sid, dict(session=record), False)['confirmed'])
        self.assertFalse(wave_mcp.release_evidence({'ok': True, 'session': {'session_id': 'other'}},
                                                   sid, {}, False)['confirmed'])

    def test_lsf_timeout_never_releases(self):
        value = settings()
        value['remote']['install_root'] = str(BASE)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, ETX_X11_SITE='demo'), \
                patch('shutil.which', return_value=sys.executable), \
                patch('subprocess.run', side_effect=subprocess.TimeoutExpired('bsub', 1)):
            reply = wave_queue.submit(value, dict(request_id=RID, driver='d'), Path(tmp))
            self.assertFalse(reply['lsf']['terminal_confirmed'])
            self.assertFalse(reply['resource_release']['confirmed'])


SERVER = """
import sys, json
for line in sys.stdin:
    req = json.loads(line)
    if 'id' not in req:
        continue
    p = req['params']
    if req['method'] == 'initialize':
        answer = {}
    elif req['method'] == 'tools/list':
        answer = dict(tools=[dict(name='xverif_debug_'+s) for s in
                      ('session_open', 'session_list', 'session_close', 'query')])
    else:
        args = p['arguments']
        if p['name'].endswith('session_open'):
            result = dict(ok=True, session=dict(session_id=args['name'], ownership='managed'))
        elif p['name'].endswith('query'):
            result = dict(ok=True, data=dict(roots=['demo']))
        else:
            result = dict(ok=True)
        answer = dict(content=[dict(type='text', text=json.dumps(result))])
    print(json.dumps(dict(id=req['id'], jsonrpc='2.0', result=answer)), flush=True)
"""


@unittest.skipUnless(os.name == 'posix', 'Linux filesystem and native pipes')
class LinuxAdapter(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.store = root / 'store'
        self.src = root / 'src'
        self.path = root / 'run_work01' / 'waves.fsdb'
        self.path.parent.mkdir()
        self.path.write_bytes(b'wave')
        self.cfg = settings()
        self.cfg['remote'].update(install_root=str(BASE), regression_root=str(root), queue_root=str(root / 'queue'),
                                  lock_root=str(root / 'locks'), python=sys.executable, eda_bin=str(root))
        self.cfg['permissions']['wave_fsdbs'] = [str(self.path)]
        self.cfg['wave']['root'] = str(self.store)
        self.output = root / 'queue/jobs' / RID / 'output'
        self.output.mkdir(parents=True)
        for name in runtime.REQUIRED:
            file = self.src / name
            file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            file.write_text('version = "1.0.14"\n' if name.endswith('.toml') else
                            SERVER if name.endswith('server.py') else '{}')
            file.chmod(0o700 if name in runtime.EXECUTABLES else 0o600)
        self.cfg['wave']['release'] = runtime.stage(self.src, self.store)['release']
        self.sitefile = root / 'site.json'
        self.sitefile.write_bytes(canonical(self.cfg))
        self.sitefile.chmod(0o600)
        stack.enter_context(patch.object(site_config, '_loaded', self.cfg))
        stack.enter_context(patch.object(site_config, '_loaded_path', self.sitefile))
        stack.enter_context(patch.dict(os.environ, ETX_X11_SITE=str(self.sitefile)))
        stack.enter_context(patch.object(wave_input, 'WAVE_STABILITY_SECONDS', 0))

    def test_private_build_and_runtime_imports(self):
        for name in ('xdebug/Makefile', 'xdebug/specs/actions/actions.yaml',
                     'xdebug/help.txt', 'third_party/xif_agent/loader.py', 'xentry/src/start.py'):
            file = self.src / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text('synthetic')
        calls = []

        def tool(argv, **kwargs):
            if argv[0] == 'nm':
                return subprocess.CompletedProcess(argv, 0, b'npi_fsdb_sig_value_at(std::__cxx11)')
            calls.append(argv[-1])
            self.assertIn('CXXSTD=-std=c++11 -D_GLIBCXX_USE_CXX11_ABI=1', argv)
            if argv[-1] == 'all':
                for name in runtime.EXECUTABLES[1:]:
                    file = kwargs['cwd'].parent / name
                    file.parent.mkdir(exist_ok=True)
                    file.write_bytes(b'synthetic engine')
                    file.chmod(0o700)
            return subprocess.CompletedProcess(argv, 0)

        with patch('subprocess.run', side_effect=tool):
            result = runtime.stage(self.src, self.store, lambda tree: wave_toolchain.build(
                tree, Path(sys.executable), self.root, 2, 'auto'))
        self.assertEqual(calls, ['npi-toolchain-check', 'all'])
        home = self.store / 'releases' / result['release']
        self.assertTrue((home / 'third_party/xif_agent/loader.py').is_file())
        self.assertFalse((home / 'xdebug/build').exists())
        self.assertFalse((self.src / 'xdebug/build').exists())

    def test_stage_select_rollback_and_tamper(self):
        current, version = runtime.pinned(self.cfg['wave'])
        self.assertEqual(version, '1.0.14')
        self.assertEqual(runtime.stage(self.src, self.store)['release'], current.name)
        (self.src / 'xverif_mcp/pyproject.toml').write_text('version = "1.0.8"')
        previous = runtime.stage(self.src, self.store)
        self.assertNotEqual(previous['release'], current.name)
        self.assertEqual(runtime.pinned(dict(self.cfg['wave'], release=previous['release']))[1], '1.0.8')
        (current / 'xverif_mcp/src/extra.py').write_text('# unexpected')
        with self.assertRaises(RuntimeError):
            runtime.pinned(self.cfg['wave'])

    def test_settings_upgrade_backup_and_restrictions(self):
        private = self.root / '.private'
        private.mkdir(mode=0o700)
        path = private / 'site.json'
        new = deepcopy(self.cfg)
        new['remote']['install_root'] = str(self.root)
        old = deepcopy(new)
        old['wave'] = demo_site()['wave']
        old['permissions']['wave_fsdbs'] = []
        wave_toolchain.write(path, old)
        control = self.root / 'server-control-online.json'
        wave_toolchain.write(control, dict(site_config=str(path), endpoint_id=RID))
        result = wave_toolchain.activate(self.root, new, True)
        self.assertEqual(json.loads(control.read_bytes())['endpoint_id'], RID)
        backup = private / 'wave-backups' / result['backup'] / 'site.json'
        self.assertEqual(json.loads(backup.read_bytes()), old)
        self.assertFalse(wave_toolchain.activate(self.root, new, True)['changed'])
        new['remote']['user'] = 'alternate'
        with self.assertRaises(RuntimeError):
            wave_toolchain.activate(self.root, new, True)
        wave_toolchain.activate(self.root, old, True)
        self.assertEqual(json.loads(path.read_bytes()), old)

    def test_log_allowlist_both_layouts(self):
        for prefix in ('.xdebug', '.xverif/xdebug'):
            log = self.root / prefix / 'engine/sessions/etx_wave_demo/owners/a/logs/npi_startup.log'
            log.parent.mkdir(parents=True)
            log.write_text('=== xdebug NPI startup diagnostics session=etx_wave_' + RID +
                           ' ===\nsecret=hidden\n/home/example/sensitive\nNPI_INIT_FAILED')
        logs = wave_mcp.startup(RID, {'HOME': str(self.root)})
        self.assertEqual(len(logs), 2)
        self.assertNotIn('hidden', str(logs))
        self.assertNotIn('sensitive', str(logs))
        self.assertIn('npi_init_failed', str(logs))
        self.assertFalse(wave_mcp.startup('f'*32, {'HOME': str(self.root)}))

    def test_snapshot_and_source_guard(self):
        side = self.path.with_suffix('.fsdb.lock')
        side.write_bytes(b'aux')
        with ExitStack() as stack:
            source = wave_input.WaveInput(stack, self.path, managed=True)
            self.assertTrue(source.snapshot_required)
            copy, proof, owner = wave_input.snapshot_wave_input(source, self.output)
            self.assertEqual(digest(copy.read_bytes()), proof['fsdb_sha256'])
            self.assertEqual(wave_input.retire_snapshot(owner, True, {}), 'retained_unconfirmed')
            self.assertEqual(wave_input.retire_snapshot(owner, False, None), 'removed')
            side.write_bytes(b'changed')
            with self.assertRaises(wave_input.WavePathError):
                source.verify()
        side.unlink()
        side.symlink_to(self.path)
        with ExitStack() as stack, self.assertRaises(wave_input.WavePathError):
            wave_input.WaveInput(stack, self.path, managed=True)

    def test_shm_cache(self):
        path = self.root / 'demo.shm'
        path.mkdir()
        for name in ('demo.trn', 'demo.dsn'):
            (path / name).write_bytes(b'data')
        def convert(backend, site, src, target, log):
            target.write_bytes(b'wave')
            return 'shm2fsdb'
        with ExitStack() as stack, patch.object(wave_input, 'run_shm_converter', side_effect=convert) as run:
            source = wave_input.WaveInput(stack, path, managed=True)
            for hit in (False, True):
                _, proof = wave_input.converted_shm(source, self.root / 'cache', runtime, self.cfg)
                self.assertEqual(proof['cache_hit'], hit)
            self.assertEqual(run.call_count, 1)

    def test_signed_job_to_lsf_and_mcp_without_stdout(self):
        # Run the actual child and stdio parser. Only the scheduler and vendor linkage are fixtures.
        bsub = self.root / 'bsub'
        bsub.write_text('#!' + sys.executable + '\n' + """
import os, sys
from pathlib import Path
print('Job <73> is submitted', flush=True)
sys.path.insert(0, str(Path(sys.argv[-3]).parent))
import wave_native as child
def fake(site, env):
    home, version = child.wave_runtime_environment_original(site)
    return dict(env, XVERIF_PYTHON=sys.executable, PYTHONPATH=str(home / 'xverif_mcp/src')), version
from wave_runtime import pinned
child.wave_runtime_environment_original = lambda site: pinned(site['wave'])
child.wave_runtime_environment = fake
child.check_linkage = lambda env: None
os.environ['LSB_JOBID'] = '73'
sys.argv = sys.argv[-3:]
child.main()
""")
        bsub.chmod(0o700)
        options = dict(fsdb=str(self.path), queries=[QUERY] * 16)
        state = self.root / 'state'
        meta = state / 'workers' / (RID + '.task.json')
        metadata = dict(kind='wave', request_id=RID, profile='work02', options=options)
        wave_toolchain.write(meta, dict(specification=metadata))
        control = dict(state=str(state), wave_enabled=True, wave_root=str(self.store),
                       wave_release=self.cfg['wave']['release'], wave_fsdbs=[str(self.path)])
        spec = dict(metadata, options=digest(canonical(options)), driver=native_fingerprint(self.cfg))
        reply = wave_queue.dispatch(control, spec, self.output, self.cfg)
        self.assertEqual(reply['result'], 'PASS', (reply, (self.output/'bsub.log').read_text()[-500:]))
        data = reply['wave']
        self.assertTrue(data['session_closed'] and data['source_checked'])
        self.assertEqual(len(data['queries']), 16)
        self.assertEqual(data['lsf']['job_id'], '73')
        self.assertFalse(list((self.root / 'queue/fsdb-readers').rglob('*.json')))

    def test_path_specific_unconfirmed_guard(self):
        from fsdb_access import fsdb_access, FsdbInUse
        guard = self.root / 'queue/fsdb-readers' / digest(str(self.path).encode())
        guard.mkdir(parents=True)
        (guard / (RID + '.json')).write_text('{}')
        with self.assertRaises(FsdbInUse), fsdb_access(self.path, write=True):
            pass
        with fsdb_access(self.path.with_name('other.fsdb'), write=True):
            pass
