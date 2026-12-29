"""Fixed Worker queue capabilities for the execution-enabled X11 profile."""
import getpass
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import time

from session_protocol import Rejected, require, keys, identifier, sha, digest, canonical
from session_files import Files, private_directory, file_lock, atomic_json
from session_worker import Worker
from session_jobs import job_argv
import confluence
from site_config import site, wave_settings_id
from wave_queries import validate_wave_queries, WaveQueryError


def native_options(options, config):
    keys(options, ('fsdb', 'queries'))
    settings = site()
    require('native' in settings['wave'] and config.get('wave_enabled') is True and
            options['fsdb'] in config['wave_fsdbs'] and options['fsdb'] in settings['permissions']['wave_fsdbs'],
            'FSDB_NOT_AUTHORIZED')
    require(len(canonical(options)) <= 16384, 'WAVE_REQUEST_LIMIT')
    try:
        validate_wave_queries(options['queries'])
    except WaveQueryError as exc:
        raise Rejected(str(exc).split(':')[0]) from None


class ControlWorker(Worker):
    def __init__(self, config, config_path):
        self.config=dict(config)
        self.config_path=Path(config_path).absolute()
        self.install=Path(__file__).resolve().parents[1]
        self.config_sha=digest(self.config_path.read_bytes())
        self.job_sha=digest((self.install/'etx/session_jobs.py').read_bytes())
        super().__init__(config['worker_module'],config['worker_module_sha256'],
            private_directory(Path(config['state'])/'workers'),
            coordinator_script=self.install/'etx/session_agent.py',coordinator_config=self.config_path)
        self.result_files=Files(private_directory(self.state/'result-cache'),[self.queue.root])

    def active(self):
        path=Path(self.config['activation_file'])
        if not path.exists():return False
        return Files.meta(path)=={'task_id':self.config['activation_task_id'],
            'endpoint_id':self.config['endpoint_id'],'commit':True}

    def require_active(self):
        require(self.active(),'CONTROL_ACTIVATION_PENDING')

    def reservations(self):
        active=self.module.read_json(self.queue.active)
        if not active:return {}
        ids=list(active.get('workers',{}).values()) if 'workers' in active else [active.get('request_id')]
        reservations={}
        for rid in ids:
            if not rid:continue
            request=self.module.read_json(self.queue.job(rid)/'request.json')
            state=self.queue.snapshot(rid)
            if request and state['state'] not in self.module.SAFE_TERMINAL:
                reservations[request['profile']]={'request_id':rid,'state':state['state']}
        return reservations

    def workers(self,args):
        keys(args,())
        reserved=self.reservations();values=[]
        fields=('id','profile','cases','busy','command_certificate','parallel','upload_independent',
            'execution_host','process_identity')
        for worker in self.queue.available_workers():
            item={k:worker[k] for k in fields if k in worker}
            if item['profile'] in reserved:
                item.update(busy=True,reservation=reserved[item['profile']])
            readers=self.queue.root/'readers'/item['profile']
            if readers.is_dir() and any(readers.glob('*.json')):
                item.update(busy=True,output_reader_reservation=True)
            values.append(item)
        return {'workers':values,'control':{'activation_pending':not self.active(),
            'install_root':str(self.install),'job_sha256':self.job_sha,'config_sha256':self.config_sha,
            'wave_fsdbs':self.config['wave_fsdbs'],'max_workers':5,
            'wave_native':wave_settings_id(site()) if 'native' in site()['wave'] else None,
            'confluence_read':confluence.capability(self.install,self.config)}}

    def status_many(self,args):
        keys(args,('request_ids',));ids=args['request_ids']
        require(type(ids) is list and 1<=len(ids)<=5,'STATUS_BATCH_LIMIT')
        for rid in ids:identifier(rid)
        require(len(ids)==len(set(ids)),'STATUS_BATCH_DUPLICATE')
        return dict(self.workers({}),jobs=[self.queue.snapshot(rid) for rid in ids])

    def submit_simmer(self,args):
        self.require_active()
        return super().submit_simmer(args)

    def submit_task(self,args):
        self.require_active()
        if args.get('kind') == 'wave_followup':
            return self.wave_followup(args)
        keys(args,('request_id','worker_id','profile','kind','options','command_box','launcher_sha256'))
        rid=identifier(args['request_id']);identifier(args['worker_id'])
        require(re.fullmatch('work0[1-5]',args['profile']) is not None,'BAD_WORKER_PROFILE')
        require(args['kind'] in ('selftest','wave','wave_probe',confluence.KIND),'JOB_KIND_REJECTED')
        options=args['options']
        if args['kind']==confluence.KIND:
            confluence.authorize(options,self.install,self.config)
        elif args['kind']=='selftest':
            keys(options,('hold_seconds',))
            require(type(options['hold_seconds']) is int and options['hold_seconds'] in (1,30,90),
                'SELFTEST_OPTIONS_REJECTED')
        elif args['kind']=='wave_probe':
            keys(options,())
            require(self.config.get('wave_enabled') is True,'WAVE_NOT_CONFIGURED')
        elif 'native' in site()['wave']:
            native_options(options, self.config)
        else:
            keys(options,('fsdb','queries'))
            require(options['fsdb'] in self.config['wave_fsdbs'],'FSDB_NOT_AUTHORIZED')
            require(type(options['queries']) is list and 1<=len(options['queries'])<=4,'WAVE_QUERY_LIMIT')
            for query in options['queries']:
                keys(query,('action','args'))
                require(query['action'] in ('scope.roots','scope.list','value.at','signal.changes')
                    and type(query['args']) is dict,'WAVE_QUERY_REJECTED')
            slot=Path(options['fsdb']).parent.name.rsplit('_',1)[-1]
            if re.fullmatch('work0[1-5]',slot):
                require(args['profile']==slot,'WAVE_EXECUTOR_SLOT_MISMATCH')
        argv=job_argv(str(self.install),self.job_sha,self.config_sha,args['kind'],rid,args['profile'],options)
        require(digest(canonical(argv))==sha(args['launcher_sha256']),'LAUNCHER_MISMATCH')
        self.module.checked_box(args['command_box'])
        meta=self.state/(rid+'.task.json')
        specification={k:args[k] for k in ('request_id','worker_id','profile','kind','options','launcher_sha256')}
        if args['kind'] == 'wave' and 'native' in site()['wave']:
            specification['wave_native'] = wave_settings_id(site())
        with file_lock(self.state/'submit.lock'):
            if meta.exists():
                require(Files.meta(meta)['specification']==specification,'REQUEST_ID_CONFLICT')
            else:
                atomic_json(meta,{'specification':specification,
                    'result':str(self.queue.job(rid)/'output/task-result.json')})
            with self.module.simulation_access(self.lock_root) as locks:
                require(locks is not None,'SIMULATION_RESOURCE_BUSY')
                try:
                    _,created=self.queue.reserve(rid,args['profile'],'run',1,args['worker_id'],args['command_box'])
                except self.module.Rejected as exc:
                    raise Rejected(str(exc)) from None
                state=self.queue.snapshot(rid)
                if created:self.start_coordinator(rid)
                elif state['state'] not in self.module.TERMINAL:self.require_coordinator(rid)
                return dict(self.queue.snapshot(rid),created=created,kind=args['kind'])

    def wave_followup(self, args):
        # Authenticated RPC. Append read-only rows to an already signed, live job.
        # This branch cannot schedule a process or change the selected file.
        from auto_wave import auto_admit, auto_fetch
        keys(args, ('kind', 'request_id', 'owner', 'options', 'wave_native'))
        owner, rid = identifier(args['owner']), identifier(args['request_id'])
        native_options(args['options'], self.config)
        require(rid != owner and args['wave_native'] == wave_settings_id(site()) and
                site()['wave']['native']['idle_seconds'], 'WAVE_SESSION_DISABLED')
        path = self.state / (rid + '.task.json')
        job = self.queue.job(owner)
        with file_lock(self.state / 'submit.lock'):
            origin = Files.meta(self.state / (owner + '.task.json'))['specification']
            require(origin['kind'] == 'wave' and origin['request_id'] == owner and
                    origin.get('wave_native') == args['wave_native'] and
                    origin['options']['fsdb'] == args['options']['fsdb'], 'WAVE_OWNER_MISMATCH')
            if path.exists():
                require(Files.meta(path)['specification'] == args, 'REQUEST_ID_CONFLICT')
            else:
                require(not self.queue.job(rid).exists() and
                        not (self.state / (rid + '.simulation.json')).exists(), 'REQUEST_ID_CONFLICT')
            if (self.queue.snapshot(owner)['state'] in self.module.TERMINAL or
                    not (job / 'wave-auto').is_dir() or not auto_fetch(job, owner, owner)):
                return {'accepted': path.exists()}
            accepted = auto_admit(job, owner, rid, args['options'],
                                  lambda: atomic_json(path, {'specification': args}))
            return {'accepted': accepted or path.exists()}

    def task_result(self,args):
        part='confluence_part' in args
        keys(args,('request_id','confluence_part','delta_sha256') if part else ('request_id',))
        rid=identifier(args['request_id'])
        path=self.state/(rid+'.task.json')
        require(path.exists(),'REQUEST_NOT_FOUND')
        meta=Files.meta(path)
        spec=meta['specification']
        followup = spec['kind'] == 'wave_followup'
        owner = identifier(spec['owner']) if followup else rid
        state=self.queue.snapshot(owner)
        if spec['kind'] in ('wave', 'wave_followup'):
            require(spec['request_id'] == rid and spec['options']['fsdb'] in self.config['wave_fsdbs'],
                    'FSDB_NOT_AUTHORIZED')
            if spec.get('wave_native'):
                require(not part and spec['wave_native'] == wave_settings_id(site()), 'WAVE_SETTINGS_CHANGED')
                from auto_wave import auto_fetch
                job = self.queue.job(owner)
                partial = auto_fetch(job, owner, rid) if (job / 'wave-auto').is_dir() else None
                state = dict(state, request_id=rid)
                if partial and state['state'] not in self.module.TERMINAL:
                    return dict(state, ready=False, provisional=partial, sha256=digest(canonical(partial)))
                if followup:
                    meta = Files.meta(self.state / (owner + '.task.json'))
        if spec['kind']==confluence.KIND:
            confluence.authorize(spec['options'],self.install,self.config)
            require(spec['request_id']==rid and state.get('worker_id')==spec['worker_id']
                and Path(meta['result'])==self.queue.job(rid)/'output/task-result.json',
                'CONFLUENCE_JOB_IDENTITY')
        if state['state'] not in self.module.TERMINAL:
            return dict(state,ready=False)
        result=Path(meta['result'])
        if not result.exists():return dict(state,ready=False,error='TASK_RESULT_NOT_PUBLISHED')
        data,_=self.result_files.read(result,196608)
        value=json.loads(data)
        require(value.get('request_id')==owner,'TASK_RESULT_IDENTITY_MISMATCH')
        if followup:
            wave = value.get('wave', {})
            receipts = wave.get('session_turns', {}).get('receipts', {})
            if not partial or receipts.get(rid) != digest(canonical(partial)):
                value = dict(kind='wave', request_id=rid, result='FAIL', error='WAVE_TURN_UNCONFIRMED')
            else:
                wave.update(queries=partial['queries'], query_ok=partial['query_ok'],
                            owner=owner, turn_sha256=receipts[rid], request_id=rid,
                            turn_query_s=partial['query_exec_s'])
                value['request_id'] = rid
                if not partial['query_ok']:
                    value['result'] = 'FAIL'
            data = canonical(value)
            require(len(data) <= 196608, 'WAVE_RESULT_SIZE_LIMIT')
        if part:
            return self.confluence_part(args,spec,state,result.parent,value)
        return dict(state,ready=True,bytes=len(data),sha256=digest(data),payload=value)

    def confluence_part(self,args,spec,state,output,value):
        size=value.get('delta_bytes')
        offset=args['confluence_part']
        require(spec['kind']==value.get('kind')==confluence.KIND and state.get('exit_code')==0
            and value.get('result')=='PASS' and 'inline_delta' not in value
            and value.get('page_id')==spec['options']['page_id']
            and value.get('options_sha256')==digest(canonical(spec['options']))
            and value.get('delta_sha256')==sha(args['delta_sha256'])
            and type(size) is int and confluence.INLINE<size<=confluence.DELTA_MAX
            and type(offset) is int and 0<=offset<size and offset%confluence.PART==0,
            'CONFLUENCE_PART_REJECTED')
        path=output/('page-%08d.part'%offset)
        raw,_=self.result_files.read(path,confluence.PART)
        require(len(raw)==min(size-offset,confluence.PART) and raw.isascii(),'CONFLUENCE_PART_INVALID')
        return dict(request_id=args['request_id'],offset=offset,total=size,sha256=digest(raw),
            delta_sha256=value['delta_sha256'],data=raw.decode('ascii'))

    def release_selftests(self,args):
        self.require_active();keys(args,('request_ids',));ids=args['request_ids']
        require(type(ids) is list and 1<=len(ids)<=5,'STATUS_BATCH_LIMIT')
        for rid in ids:
            identifier(rid);meta=Files.meta(self.state/(rid+'.task.json'))
            require(meta['specification']['kind']=='selftest','NOT_A_SELFTEST')
            require(self.queue.snapshot(rid)['state'] in ('running','exited'),'SELFTEST_NOT_RUNNING')
        for rid in ids:
            output=self.queue.job(rid)/'output'
            require(output.is_dir() and not output.is_symlink(),'TASK_OUTPUT_REJECTED')
            atomic_json(output/'selftest-release.json',{'request_id':rid})
        return {'released':ids}

    @staticmethod
    def _current_owner():
        if os.name == 'posix':
            import pwd
            return pwd.getpwuid(os.geteuid()).pw_name
        return getpass.getuser()

    @staticmethod
    def _lsf_available():
        return shutil.which('bjobs') is not None

    @staticmethod
    def _run_lsf(argv):
        return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=10)

    @staticmethod
    def _is_lsf_not_found(text):
        lowered = text.lower()
        return ('is not found' in lowered or 'no job found' in lowered
                or 'no unfinished job found' in lowered)

    def _lsf_health_check(self, owner):
        try:
            reply = self._run_lsf(['bjobs', '-u', owner, '-json', '-o', 'jobid stat'])
        except (OSError, subprocess.TimeoutExpired):
            raise Rejected('LSF_QUERY_FAILED') from None
        stdout = reply.stdout or b''
        stderr = reply.stderr or b''
        require(len(stdout) <= 1048576, 'LSF_QUERY_FAILED')
        if reply.returncode == 0:
            try:
                parsed = json.loads(stdout)
                if isinstance(parsed, dict) and 'RECORDS' in parsed:
                    return
            except (ValueError, TypeError):
                pass
        combined = (stdout + b'\n' + stderr).decode('utf-8', errors='replace')
        require(self._is_lsf_not_found(combined), 'LSF_QUERY_FAILED')

    def _query_lsf_records(self, argv):
        try:
            reply = self._run_lsf(argv)
        except (OSError, subprocess.TimeoutExpired):
            raise Rejected('LSF_QUERY_FAILED') from None
        stdout = reply.stdout or b''
        stderr = reply.stderr or b''
        require(len(stdout) <= 65536, 'LSF_QUERY_FAILED')
        if stdout.strip():
            try:
                rows = json.loads(stdout)['RECORDS']
                if not isinstance(rows, list):
                    raise ValueError('bad records')
            except (ValueError, KeyError, TypeError):
                combined = (stdout + b'\n' + stderr).decode('utf-8', errors='replace')
                if self._is_lsf_not_found(combined):
                    return []
                raise Rejected('LSF_QUERY_FAILED') from None
            normalized = []
            for item in rows:
                require(isinstance(item, dict), 'LSF_QUERY_FAILED')
                row = {key.lower(): str(value).strip() for key, value in item.items()}
                if 'error' in row:
                    if self._is_lsf_not_found(row['error']):
                        continue
                    raise Rejected('LSF_QUERY_FAILED')
                normalized.append(row)
            return normalized
        combined = (stdout + b'\n' + stderr).decode('utf-8', errors='replace')
        if reply.returncode == 0 or self._is_lsf_not_found(combined):
            return []
        raise Rejected('LSF_QUERY_FAILED')

    def _discover_lsf_jobs(self, rid, explicit_job_id=''):
        directory = self.queue.job(rid)
        output = directory / 'output'
        binding_job_id = None
        if output.exists():
            self.module.private_directory(output)
            binding = self.module.read_json(output / 'lsf-job.json')
            if binding is not None:
                binding_job_id = binding.get('job_id')
                require(isinstance(binding_job_id, str)
                        and re.fullmatch(r'[1-9][0-9]{0,19}', binding_job_id) is not None,
                        'LSF_JOB_BINDING_REJECTED')
        if explicit_job_id:
            require(re.fullmatch(r'[1-9][0-9]{0,19}', explicit_job_id) is not None,
                    'LSF_JOB_BINDING_REJECTED')
        if not self._lsf_available():
            require(binding_job_id is None and not explicit_job_id, 'LSF_COMMAND_UNAVAILABLE')
            return []
        owner = self._current_owner()
        fields = 'jobid stat queue:128 user:128 job_name:128'
        found = {}
        if binding_job_id is not None:
            for row in self._query_lsf_records(['bjobs', '-a', '-u', owner, '-json', '-o', fields, binding_job_id]):
                require(row.get('jobid') == binding_job_id and row.get('user') == owner
                        and row.get('job_name') == 'etx-sim-' + rid, 'LSF_JOB_IDENTITY_MISMATCH')
                found[binding_job_id] = row
        for row in self._query_lsf_records(['bjobs', '-a', '-u', owner, '-J', 'etx-sim-' + rid,
                                            '-json', '-o', fields]):
            if row.get('user') == owner and row.get('job_name') == 'etx-sim-' + rid and row.get('jobid'):
                found[row['jobid']] = row
        if explicit_job_id:
            for row in self._query_lsf_records(['bjobs', '-a', '-u', owner, '-json', '-o', fields, explicit_job_id]):
                require(row.get('jobid') == explicit_job_id and row.get('user') == owner,
                        'LSF_JOB_IDENTITY_MISMATCH')
                found[explicit_job_id] = row
        if not found:
            self._lsf_health_check(owner)
        return [found[key] for key in sorted(found)]

    def _worker_is_busy(self, worker_id):
        if not worker_id or not self.queue.worker_online(worker_id):
            return False
        heartbeat = self.module.read_json(self.queue.workers / (worker_id + '.json')) or {}
        return heartbeat.get('busy') is True

    def _prune_active_unlocked(self, rid):
        active = self.module.read_json(self.queue.active)
        if not active:
            return False
        if 'workers' in active:
            workers = active.get('workers') or {}
            updated = {wid: assigned for wid, assigned in workers.items() if assigned != rid}
            changed = len(updated) != len(workers)
            if changed:
                next_active = dict(active, workers=updated)
                self.module.put_json(self.queue.active, next_active)
                pending = self.queue.current_workers(next_active)
                self.queue.refresh_guard(self.queue.job(next_active['request_id']), pending)
            return changed
        if active.get('request_id') == rid:
            self.queue.active.unlink()
            return True
        return False

    def _make_backup_dir(self, operation, rid):
        base = self.queue.root / 'backups'
        self.module.private_directory(base, create=True)
        stamp = f'{int(time.time())}-{os.getpid()}'
        target = base / f'job-control-{operation}-{rid}-{stamp}'
        suffix = 0
        while target.exists():
            suffix += 1
            target = base / f'job-control-{operation}-{rid}-{stamp}-{suffix}'
        target.mkdir(mode=0o700)
        return target

    def _settle_job(self, rid, new_state, operation):
        with self.queue.transact():
            directory = self.queue.job(rid)
            req = self.module.read_json(directory / 'request.json')
            require(req is not None and req.get('request_id') == rid, 'REQUEST_NOT_FOUND')
            prior = self.module.read_json(directory / 'state.json') or {'state': 'queued'}
            if prior.get('state') in self.module.SAFE_TERMINAL:
                self._prune_active_unlocked(rid)
                return {'already_settled': True, 'state': prior['state'], 'backup': None}
            require(not self.queue.live(directory) and not self._worker_is_busy(req.get('worker_id')),
                    'WORKER_STILL_ACTIVE')
            backup = self._make_backup_dir(operation, rid)
            self.module.put_json(backup / 'state-before.json', prior)
            active_before = self.module.read_json(self.queue.active)
            if active_before is not None:
                self.module.put_json(backup / 'active-before.json', active_before)
            self.module.put_json(directory / 'state.json', new_state)
            self._prune_active_unlocked(rid)
            require(not self.queue.pending_request(rid), 'SETTLE_VERIFY_FAILED')
            return {'already_settled': False, 'state': new_state['state'], 'backup': str(backup)}

    def _parse_job_control_args(self, args):
        require(isinstance(args, dict) and set(args).issubset({'request_id', 'lsf_job_id'})
                and 'request_id' in args, 'BAD_ARGUMENTS')
        rid = identifier(args['request_id'])
        explicit = args.get('lsf_job_id', '')
        require(isinstance(explicit, str), 'LSF_JOB_BINDING_REJECTED')
        explicit = explicit.strip()
        if explicit:
            require(re.fullmatch(r'[1-9][0-9]{0,19}', explicit) is not None, 'LSF_JOB_BINDING_REJECTED')
        return rid, explicit

    def resolve_task(self, args):
        self.require_active()
        rid, explicit = self._parse_job_control_args(args)
        with self.queue.transact():
            directory = self.queue.job(rid)
            req = self.module.read_json(directory / 'request.json')
            require(req is not None and req.get('request_id') == rid, 'REQUEST_NOT_FOUND')
            prior = self.module.read_json(directory / 'state.json') or {'state': 'queued'}
            if prior.get('state') in self.module.SAFE_TERMINAL:
                pruned = self._prune_active_unlocked(rid)
                return {'request_id': rid, 'operation': 'resolve', 'state': prior['state'],
                        'already_resolved': True, 'active_pruned': pruned}
            require(prior.get('state') == 'needs_review', 'REQUEST_NOT_NEEDS_REVIEW')
            require(not self.queue.live(directory) and not self._worker_is_busy(req.get('worker_id')),
                    'WORKER_STILL_ACTIVE')
        records = self._discover_lsf_jobs(rid, explicit)
        for row in records:
            require(row.get('stat') in ('DONE', 'EXIT'), 'LSF_JOB_STILL_ACTIVE')
        lsf_summary = [{'job_id': row['jobid'], 'stat': row.get('stat')} for row in records]
        new_state = {
            'state': 'exited',
            'exit_code': prior.get('exit_code', 1),
            'reason': 'resolved_verified_terminal',
            'previous_state': prior.get('state'),
            'previous_reason': prior.get('reason'),
        }
        if lsf_summary:
            new_state['lsf_jobs'] = lsf_summary
        elif explicit:
            new_state['lsf_jobs'] = [{'job_id': explicit, 'stat': 'PURGED'}]
        settled = self._settle_job(rid, new_state, 'resolve')
        return {'request_id': rid, 'operation': 'resolve', 'state': settled['state'],
                'resolved': not settled['already_settled'], 'lsf_jobs': new_state.get('lsf_jobs', []),
                'backup': settled['backup']}

    def cancel_task(self, args):
        self.require_active()
        rid, explicit = self._parse_job_control_args(args)
        with self.queue.transact():
            directory = self.queue.job(rid)
            req = self.module.read_json(directory / 'request.json')
            require(req is not None and req.get('request_id') == rid, 'REQUEST_NOT_FOUND')
            worker_id = req.get('worker_id')
            prior = self.module.read_json(directory / 'state.json') or {'state': 'queued'}
            if prior.get('state') in self.module.SAFE_TERMINAL:
                pruned = self._prune_active_unlocked(rid)
                return {'request_id': rid, 'operation': 'cancel', 'state': prior['state'],
                        'already_terminal': True, 'active_pruned': pruned}
            self.module.put_json(directory / 'lease.json', {'until': 0})
            if prior.get('state') == 'queued':
                backup = self._make_backup_dir('cancel', rid)
                self.module.put_json(backup / 'state-before.json', prior)
                active_before = self.module.read_json(self.queue.active)
                if active_before is not None:
                    self.module.put_json(backup / 'active-before.json', active_before)
                cancelled = {'state': 'not_started', 'reason': 'cancelled_by_user', 'previous_state': 'queued'}
                self.module.put_json(directory / 'state.json', cancelled)
                self._prune_active_unlocked(rid)
                return {'request_id': rid, 'operation': 'cancel', 'state': 'not_started',
                        'cancelled': True, 'lsf_jobs': [], 'backup': str(backup)}
        records = self._discover_lsf_jobs(rid, explicit)
        active_ids = [row['jobid'] for row in records if row.get('stat') not in ('DONE', 'EXIT')]
        for job_id in active_ids:
            try:
                self._run_lsf(['bkill', job_id])
            except subprocess.TimeoutExpired:
                pass
            except OSError:
                raise Rejected('LSF_COMMAND_UNAVAILABLE') from None
        if active_ids:
            deadline = time.monotonic() + 60
            while True:
                records = self._discover_lsf_jobs(rid, explicit)
                if all(row.get('stat') in ('DONE', 'EXIT') for row in records):
                    break
                require(time.monotonic() < deadline, 'LSF_CANCEL_UNCONFIRMED')
                time.sleep(1)
        worker_deadline = time.monotonic() + 20
        while True:
            snapshot = self.queue.snapshot(rid)
            busy = self._worker_is_busy(worker_id)
            online = self.queue.worker_online(worker_id) if worker_id else False
            if not busy and (snapshot['state'] in self.module.TERMINAL or not online):
                break
            require(time.monotonic() < worker_deadline, 'WORKER_CANCEL_UNCONFIRMED')
            time.sleep(0.5)
        lsf_summary = [{'job_id': row['jobid'], 'stat': row.get('stat')} for row in records]
        new_state = {
            'state': 'exited',
            'exit_code': 143,
            'reason': 'cancelled_by_user',
            'previous_state': prior.get('state'),
            'previous_reason': prior.get('reason'),
        }
        if lsf_summary:
            new_state['lsf_jobs'] = lsf_summary
        settled = self._settle_job(rid, new_state, 'cancel')
        return {'request_id': rid, 'operation': 'cancel', 'state': settled['state'],
                'cancelled': not settled['already_settled'], 'killed_lsf_jobs': active_ids,
                'lsf_jobs': lsf_summary, 'backup': settled['backup']}

    def run_executor(self,profile):
        require(profile in self.config['executor_profiles'],'BAD_WORKER_PROFILE')
        self.require_active()
        require(not any(w['profile']==profile for w in self.queue.available_workers()),
            'WORKER_PROFILE_ALREADY_ONLINE')
        from session_runner_pause import identity
        queue=self.queue;original=queue.heartbeat
        def heartbeat(worker_id,definition,busy):
            original(worker_id,definition,busy)
            path=queue.workers/(worker_id+'.json');entry=self.module.read_json(path)
            entry.update(execution_host=self.config['transport_host'],process_identity=identity(os.getpid()))
            self.module.put_json(path,entry)
        queue.heartbeat=heartbeat
        stopping=[False]
        def stop(*_):stopping[0]=True
        for sig in (signal.SIGINT,signal.SIGTERM,signal.SIGHUP):signal.signal(sig,stop)
        self.module.command_worker(queue,profile,self.lock_root,
            lambda:self.module.simulation_access(self.lock_root),lambda:stopping[0])
