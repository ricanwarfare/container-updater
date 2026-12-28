"""Behavioral regression tests; never invoke a real Docker daemon."""
import fcntl
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'updater.sh'
FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
with open(os.environ['CALLS'], 'a') as f:
    f.write(json.dumps({'cwd': os.getcwd(), 'args': args,
                        'parallel_limit': os.environ.get('COMPOSE_PARALLEL_LIMIT')}) + '\n')
mode = os.environ.get('MODE', '')
if args == ['info']:
    if mode == 'hold': time.sleep(2)
    sys.exit(1 if mode == 'daemon_fail' else 0)
if args == ['compose', 'version']: sys.exit(1 if mode == 'compose_fail' else 0)
# cid -> (name, restart policy, autostart label)
EXITED = {'cid-opted': ('opted', 'always', 'true'),
          'cid-unlabelled': ('unlabelled', 'always', '<no value>')}
if args[:2] == ['compose', 'ps']:
    if mode == 'ps_fail': sys.exit(1)
    fmt = args[args.index('--format')+1] if '--format' in args else ''
    if '{{' in fmt:
        # Synology ContainerManager's Compose build rejects every template field.
        print('format value "%s" could not be parsed: parsing failed' % fmt, file=sys.stderr)
        sys.exit(1)
    status = args[args.index('--status')+1]
    quiet = '-q' in args or '--quiet' in args
    if status == 'exited':
        print('\n'.join(EXITED if quiet else (v[0] for v in EXITED.values())))
    elif status == 'running' and mode != 'empty':
        if quiet:
            svc = args[-1] if args and not args[-1].startswith('-') and args[-1] != status else 'web'
            print('cid-' + svc)
        else:
            print('web\nbuilt' if mode == 'build_only' else 'web')
            print('a warning on stderr', file=sys.stderr)
    elif status == 'restarting' and mode == 'duplicates':
        print('cid-web\ncid-worker' if quiet else 'web\nworker')
    sys.exit(0)
if args[0] == 'inspect':
    fmt = args[args.index('--format')+1]
    target = args[-1]
    if '.Config.Image' in fmt:
        print(os.environ.get('IMAGE_REF', 'example/app:latest'))
        sys.exit(0)
    name, policy, label = EXITED.get(target, (target, 'always', '<no value>'))
    if mode == 'multiline_label' and target == 'cid-opted': label = 'true\njunk'
    if mode == 'trailing_newline_label' and target == 'cid-opted': label = 'true\n'
    print('/%s|%s|%s' % (name, policy, label) if '{{.Name}}' in fmt else '%s|%s' % (policy, label))
    sys.exit(0)
if args[0] == 'start': sys.exit(1 if mode == 'start_fail' else 0)
if args[:2] == ['compose', 'config'] and '--format' in args:
    if mode == 'config_images_fail': sys.exit(1)
    ref = os.environ.get('IMAGE_REF', 'example/app:latest')
    services = {'web': {'image': ref}, 'worker': {'image': ref},
                'db': {'image': 'postgres:16'}}
    if mode == 'build_only': services['built'] = {'build': {'context': '.'}}
    print(json.dumps({'services': services}))
    sys.exit(0)
if args[:2] == ['compose', 'pull']:
    counter = Path(os.environ['CALLS'] + '.counter')
    n = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(n))
    sys.exit(1 if mode == 'pull_fail' or (mode == 'retry' and n == 1) else 0)
if args[:2] == ['compose', 'up']:
    if mode == 'hang': time.sleep(300)
    sys.exit(1 if mode == 'up_fail' else 0)
if args[0] in ('container','image'):
    ids=['sha256:'+str(i)*64 for i in range(1,7)]
    stage=int(os.environ.get('STAGE','1'))
    current=ids[stage-1]
    if args[:2]==['container','ls']:
        if mode=='prune_fail': sys.exit(1)
        print('a'*64)
        if mode=='stopped' and '-a' in args: print('b'*64)
    elif args[:2]==['container','inspect']:
        print(current)
        if 'b'*64 in args: print(ids[0])
    elif args[:2]==['image','ls']:
        print('\n'.join(ids[:stage-1]+[ids[-1]]))
    elif args[:2]==['image','inspect']:
        if '--format' in args and 'RepoDigests' in args[args.index('--format')+1]:
            if mode == 'local': sys.exit(0)
            ref = os.environ.get('IMAGE_REF', 'example/app:latest')
            repo = ref.split('@', 1)[0]
            if ':' in repo.rsplit('/', 1)[-1]: repo = repo.rsplit(':', 1)[0]
            for prefix in ('docker.io/', 'index.docker.io/', 'registry-1.docker.io/', 'library/'):
                if repo.startswith(prefix): repo = repo[len(prefix):]
            print('%s@sha256:%s' % (repo, 'd' * 64))
            sys.exit(0)
        def image(i):
            tags=['example/app:latest'] if i==current else []
            if mode=='retag' and i==ids[0]: tags=['example/app:rollback']
            return dict(Id=i, RepoTags=tags, RepoDigests=[] if mode=='local' or not tags else ['example/app@'+i],Config={'Labels':{}})
        print(json.dumps([image(i) for i in args if i in ids]))
    elif args[:2]==['image','rm']:
        sys.exit(1 if mode=='rm_fail' else 0)
    else: sys.exit(2)
    sys.exit(0)
print('unexpected arguments', args, file=sys.stderr)
sys.exit(2)
'''


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='updater test ')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        shutil.copy2(SCRIPT, self.root / 'updater.sh')
        self.base = self.root / 'stacks'
        self.stack = self.base / 'app'
        self.stack.mkdir(parents=True)
        (self.stack / 'compose.yaml').write_text('services: {}\n')
        self.docker = self.root / 'docker'
        self.docker.write_text(FAKE_DOCKER)
        self.docker.chmod(0o755)
        self.env = {k: v for k, v in os.environ.items() if k in ('PATH', 'HOME', 'LANG')}
        self.env.update(BASE_DIR=str(self.base), DOCKER_BIN=str(self.docker),
                        LOG_FILE='logs/run.log', LOCK_FILE='locks/run.lock',
                        PULL_RETRY_DELAYS='0', AUTOSTART_RETRY_DELAY='0',
                        CALLS=str(self.root / 'calls'))

    def run_updater(self, args=(), **env):
        return subprocess.run(['bash', str(self.root / 'updater.sh'), *args],
                              env={**self.env, **env}, cwd=self.root,
                              capture_output=True, text=True, timeout=10)

    def calls(self, prefix=()):
        path = self.root / 'calls'
        calls = [json.loads(s) for s in path.read_text().splitlines()] if path.exists() else []
        return [c for c in calls if c['args'][:len(prefix)] == list(prefix)]

    def test_updates_only_active_services_with_bounded_wait(self):
        result = self.run_updater(MODE='duplicates')
        self.assertEqual(result.returncode, 0, result.stderr)
        up = self.calls(('compose', 'up'))[0]
        self.assertEqual(up['cwd'], str(self.stack))
        self.assertEqual(up['args'], ['compose', 'up', '-d', '--wait',
                                     '--wait-timeout', '300', 'web', 'worker'])
        self.assertEqual(self.calls(('compose', 'pull'))[0]['args'], ['compose', 'pull', '--ignore-buildable', 'web', 'worker'])
        self.assertTrue((self.root / 'logs/run.log').exists())
        self.assertFalse((self.stack / 'logs').exists())

    def test_inline_dry_run_overrides_config_and_does_not_mutate(self):
        (self.root / '.env').write_text('DRY_RUN=false\nBASE_DIR=/does/not/exist\n')
        result = self.run_updater(DRY_RUN='true', AUTOSTART='true')
        self.assertEqual(result.returncode, 0, result.stderr)
        for prefix in [('start',), ('compose', 'pull'), ('compose', 'up'), ('image',)]:
            self.assertFalse(self.calls(prefix))
        log = (self.root / 'logs/run.log').read_text()
        self.assertIn('[DRY RUN] Inspection started', log)
        self.assertIn('[DRY RUN] Inspection finished: no updates, image pruning, hooks, or webhooks were applied', log)
        self.assertNotIn('Global Update finished', log)

    def test_failures_are_nonzero_and_continue_to_next_stack(self):
        other = self.base / 'second'
        other.mkdir()
        (other / 'docker-compose.yml').touch()
        result = self.run_updater(MODE='up_fail')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(self.calls(('compose', 'up'))), 2)
        self.assertFalse(self.calls(('image',)))

    def test_pull_failure_retries_without_up_or_prune(self):
        self.assertEqual(self.run_updater(MODE='pull_fail', PULL_RETRIES='2').returncode, 1)
        self.assertEqual(len(self.calls(('compose', 'pull'))), 2)
        self.assertFalse(self.calls(('compose', 'up')))
        self.assertFalse(self.calls(('image',)))

    def test_ordinary_failure_is_not_mislabelled_as_a_timeout(self):
        # Regression: timeout_hint() used to append "(hit STACK_TIMEOUT=...;
        # the Docker call likely hung)" to EVERY failure, because it only
        # checked that the cap was enabled -- not whether timeout(1) had
        # actually fired. A plain pull failure (bad tag, 429, network) was
        # therefore reported to the failure webhook as a hung Docker call.
        self.assertEqual(self.run_updater(MODE='pull_fail', PULL_RETRIES='1').returncode, 1)
        log = (self.root / 'logs/run.log').read_text()
        self.assertIn('Failed to pull images after 1 attempts', log)
        self.assertNotIn('likely hung', log)
        self.assertNotIn('STACK_TIMEOUT', log)

    def test_real_timeout_is_still_labelled_as_a_timeout(self):
        # The hint must still appear when the cap genuinely fired.
        result = self.run_updater(MODE='hang', STACK_TIMEOUT='2')
        self.assertEqual(result.returncode, 1)
        log = (self.root / 'logs/run.log').read_text()
        self.assertIn('STACK_TIMEOUT', log)
        self.assertIn('likely hung', log)

    def test_transient_pull_failure_recovers(self):
        self.assertEqual(self.run_updater(MODE='retry').returncode, 0)
        self.assertEqual(len(self.calls(('compose', 'pull'))), 2)
        self.assertEqual(len(self.calls(('compose', 'up'))), 1)

    def test_compose_parallel_limit_defaults_to_one_and_is_exported(self):
        result = self.run_updater()
        self.assertEqual(result.returncode, 0, result.stderr)
        for call in self.calls(('compose',)):
            self.assertEqual(call['parallel_limit'], '1')

    def test_compose_parallel_limit_from_config_is_exported(self):
        (self.root / '.env').write_text('COMPOSE_PARALLEL_LIMIT=2\n')
        result = self.run_updater()
        self.assertEqual(result.returncode, 0, result.stderr)
        for call in self.calls(('compose',)):
            self.assertEqual(call['parallel_limit'], '2')

    def test_caller_parallel_limit_overrides_config(self):
        (self.root / '.env').write_text('export COMPOSE_PARALLEL_LIMIT=1\n')
        result = self.run_updater(COMPOSE_PARALLEL_LIMIT='4')
        self.assertEqual(result.returncode, 0, result.stderr)
        for call in self.calls(('compose',)):
            self.assertEqual(call['parallel_limit'], '4')

    def test_invalid_parallel_limit_fails_before_docker(self):
        for value in ('0', '-1', '01', 'abc', '1.5', '1000000000'):
            with self.subTest(value=value):
                result = self.run_updater(COMPOSE_PARALLEL_LIMIT=value)
                self.assertEqual(result.returncode, 1)
                self.assertIn('COMPOSE_PARALLEL_LIMIT', result.stderr)
                self.assertFalse(self.calls())

    def sleep_recorder(self):
        bindir = self.root / 'bin'
        bindir.mkdir(exist_ok=True)
        sleep = bindir / 'sleep'
        sleep.write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$CALLS.sleep"\n')
        sleep.chmod(0o755)
        return bindir

    def recorded_sleeps(self):
        path = self.root / 'calls.sleep'
        return path.read_text().splitlines() if path.exists() else []

    def test_pull_retry_backoff_defaults_to_staged_schedule(self):
        self.env.pop('PULL_RETRY_DELAYS')
        bindir = self.sleep_recorder()
        result = self.run_updater(MODE='pull_fail', PATH=f"{bindir}:{self.env['PATH']}")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(len(self.calls(('compose', 'pull'))), 3)
        self.assertEqual(self.recorded_sleeps(), ['15', '45'])

    def test_custom_backoff_schedule_repeats_its_final_value(self):
        bindir = self.sleep_recorder()
        result = self.run_updater(MODE='pull_fail', PULL_RETRIES='5', PULL_RETRY_DELAYS='1 2',
                                  PATH=f"{bindir}:{self.env['PATH']}")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(len(self.calls(('compose', 'pull'))), 5)
        self.assertEqual(self.recorded_sleeps(), ['1', '2', '2', '2'])

    def test_caller_backoff_overrides_env_file(self):
        (self.root / '.env').write_text('PULL_RETRY_DELAYS=60\n')
        result = self.run_updater(MODE='retry', PULL_RETRY_DELAYS='0')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls(('compose', 'pull'))), 2)

    def test_deprecated_single_delay_is_ignored(self):
        self.env.pop('PULL_RETRY_DELAYS')
        bindir = self.sleep_recorder()
        result = self.run_updater(MODE='pull_fail', PULL_RETRY_DELAY='99',
                                  PATH=f"{bindir}:{self.env['PATH']}")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.recorded_sleeps(), ['15', '45'])
        self.assertIn('PULL_RETRY_DELAY is deprecated', result.stderr)

    def test_malformed_backoff_schedule_fails_before_docker(self):
        for value in (' ', '15 abc', '-1', '1.5'):
            with self.subTest(value=value):
                result = self.run_updater(PULL_RETRY_DELAYS=value)
                self.assertEqual(result.returncode, 1)
                self.assertIn('PULL_RETRY_DELAYS', result.stderr)
                self.assertFalse(self.calls())

    def test_glob_backoff_is_rejected_before_docker(self):
        # The old validation expands this to a valid numeric filename.
        (self.root / '15').touch()
        result = self.run_updater(PULL_RETRY_DELAYS='[0-9]*')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('[FATAL] PULL_RETRY_DELAYS', result.stderr)
        self.assertFalse(self.calls())

    def test_explicit_empty_backoff_is_fatal(self):
        result = self.run_updater(PULL_RETRY_DELAYS='')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('[FATAL] PULL_RETRY_DELAYS must not be empty', result.stderr)
        self.assertFalse(self.calls())

    def test_multiline_autostart_details_are_rejected(self):
        result = self.run_updater(AUTOSTART='true', MODE='multiline_label')
        self.assertFalse(self.calls(('start',)))
        self.assertEqual(result.returncode, 1)
        self.assertIn('[ERROR] cid-opted: Invalid multiline autostart details',
                      (self.root / 'logs/run.log').read_text())

    def recorded_lock_contention(self, start, mtime=None, pid=None):
        lock = self.root / 'locks/run.lock'
        lock.parent.mkdir(exist_ok=True)
        pid = os.getpid() if pid is None else pid
        lock.write_text(f'{pid} {start}\n')
        if mtime is not None:
            os.utime(lock, (mtime, mtime))
        with lock.open('a') as holder:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.run_updater(LOCK_STALE_SECONDS='60')
        self.assertEqual(result.returncode, 1)
        self.assertIn('already running', result.stderr)
        return result

    def test_fresh_holder_record_overrides_old_file_mtime(self):
        now = int(time.time())
        result = self.recorded_lock_contention(now, mtime=now - 7200)
        self.assertNotIn('[ERROR]', result.stderr)

    def test_long_held_record_reports_pid_and_correct_age(self):
        start = int(time.time()) - 7200
        result = self.recorded_lock_contention(start)
        self.assertIn('[ERROR]', result.stderr)
        self.assertIn(f'PID {os.getpid()}', result.stderr)
        match = re.search(r'Lock held for (\d+)s', result.stderr)
        self.assertIsNotNone(match, result.stderr)
        assert match is not None
        self.assertGreaterEqual(int(match[1]), 7200)
        self.assertLessEqual(int(match[1]), int(time.time()) - start)
        self.assertIn(result.stderr.splitlines()[-1],
                      (self.root / 'logs/run.log').read_text())

    def test_previous_holder_record_does_not_trigger_a_stale_alarm(self):
        """A contender can read the previous holder's record after the new
        holder acquired flock but before it published its own: the dead PID
        must not be reported as the current holder."""
        result = self.recorded_lock_contention(int(time.time()) - 7200, pid=99999999)
        self.assertNotIn('[ERROR]', result.stderr)
        self.assertNotIn('Lock held for', result.stderr)

    def test_trailing_newline_label_is_rejected(self):
        result = self.run_updater(AUTOSTART='true', MODE='trailing_newline_label')
        self.assertFalse(self.calls(('start',)))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Invalid multiline autostart details',
                      (self.root / 'logs/run.log').read_text())

    def test_new_holder_refreshes_previous_run_lock_record(self):
        lock = self.root / 'locks/run.lock'
        lock.parent.mkdir()
        old = int(time.time()) - 7200
        lock.write_text(f'99999999 {old}\n')
        os.utime(lock, (old, old))
        before = int(time.time())
        process = subprocess.Popen(['bash', str(self.root / 'updater.sh')],
                                   env={**self.env, 'MODE': 'hold'}, cwd=self.root,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 3
            while not self.calls() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(self.calls())
            result = self.run_updater(LOCK_STALE_SECONDS='60')
            self.assertEqual(result.returncode, 1)
            self.assertNotIn('[ERROR]', result.stderr)
            pid, start = map(int, lock.read_text().split())
            self.assertEqual(pid, process.pid)
            self.assertGreaterEqual(start, before)
            self.assertLessEqual(start, int(time.time()))
            self.assertEqual(process.wait(timeout=6), 0)
        finally:
            if process.poll() is None: process.kill()
            process.communicate()

    def test_status_failure_is_nonzero(self):
        self.assertEqual(self.run_updater(MODE='ps_fail').returncode, 1)
        self.assertFalse(self.calls(('compose', 'pull')))

    def test_daemon_failure_is_nonzero(self):
        self.assertEqual(self.run_updater(MODE='daemon_fail').returncode, 1)
        self.assertEqual(len(self.calls()), 1)

    def test_prune_failure_is_nonzero(self):
        self.assertEqual(self.run_updater(PRUNE_IMAGES='true', MODE='prune_fail').returncode, 1)

    def test_pruning_is_opt_in(self):
        self.assertEqual(self.run_updater().returncode, 0)
        self.assertFalse(self.calls(('image',)))
        self.run_updater(PRUNE_IMAGES='true', MODE='up_fail')
        self.assertFalse(self.calls(('image',)))

    def seed_pruning(self):
        state = self.root / 'locks/run.lock.images.json'
        for n in range(1, 5):
            result = self.run_updater(args=['--prune'], STAGE=str(n))
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(state.read_text())
            if n < 4:
                continue
            for key, item in data.items():
                if item['since']:
                    item['since'] -= (34 - int(key[-1])) * 86400
            state.write_text(json.dumps(data))
        self.assertFalse(self.calls(('image', 'rm')))
        return state

    def test_guarded_pruning(self):
        state = self.seed_pruning()
        old = state.read_bytes()
        self.assertEqual(self.run_updater(args=['--dry-run','--prune'], STAGE='4').returncode, 0)
        self.assertEqual(state.read_bytes(), old)
        self.assertFalse(self.calls(('image','rm')))
        self.assertEqual(self.run_updater(PRUNE_IMAGES='true', STAGE='4').returncode, 0)
        self.assertEqual([c['args'] for c in self.calls(('image','rm'))],
                         [['image','rm','--no-prune','sha256:'+'1'*64]])

    def test_prune_protections(self):
        state = self.seed_pruning()
        old = state.read_bytes()
        for mode in ('stopped','retag','local'):
            state.write_bytes(old)
            self.assertEqual(self.run_updater(PRUNE_IMAGES='true', STAGE='4', MODE=mode).returncode, 0)
            self.assertFalse(self.calls(('image','rm')))
        state.write_bytes(old)
        self.assertEqual(self.run_updater(PRUNE_IMAGES='true', STAGE='4', MODE='rm_fail').returncode, 1)
        state.write_text('broken')
        self.assertEqual(self.run_updater(PRUNE_IMAGES='true', STAGE='4').returncode, 1)
        self.assertEqual(len(self.calls(('image','rm'))), 1)


    def test_no_active_services_are_not_started(self):
        self.assertEqual(self.run_updater(MODE='empty').returncode, 0)
        self.assertFalse(self.calls(('compose', 'pull')))
        self.assertFalse(self.calls(('compose', 'up')))
        self.assertFalse(self.calls(('start',)))

    def test_exclusion_also_applies_to_autostart(self):
        self.assertEqual(self.run_updater(EXCLUDE_DIRS='app', AUTOSTART='true').returncode, 0)
        self.assertFalse(self.calls(('compose', 'ps')))
        self.assertFalse(self.calls(('start',)))
        self.assertFalse(self.calls(('image',)))

    def test_autostart_requires_explicit_label(self):
        self.assertEqual(self.run_updater(AUTOSTART='true').returncode, 0)
        self.assertEqual([c['args'] for c in self.calls(('start',))], [['start', 'opted']])

    def test_autostart_never_uses_compose_format_templates(self):
        """Synology ContainerManager's Compose build fails every --format '{{...}}'
        query, which used to abort the autostart scan and count a phantom failure."""
        result = self.run_updater(AUTOSTART='true', DRY_RUN='true')
        self.assertEqual(result.returncode, 0, result.stderr)
        ps_calls = [c['args'] for c in self.calls(('compose', 'ps'))]
        self.assertEqual(ps_calls[0], ['compose', 'ps', '--all', '--status', 'exited', '-q'])
        for call in ps_calls:
            self.assertFalse([arg for arg in call if '{{' in arg], call)
        log = (self.root / 'logs/run.log').read_text()
        self.assertIn('[DRY RUN] Would start: opted', log)
        self.assertNotIn('Cannot list exited containers', log)

    def test_autostart_failure_retries_and_is_nonzero(self):
        self.assertEqual(self.run_updater(AUTOSTART='true', MODE='start_fail').returncode, 1)
        self.assertEqual(len(self.calls(('start',))), 2)

    def test_invalid_configuration_fails_before_docker(self):
        for key, value in [('DRY_RUN', 'yes'), ('PULL_RETRIES', '0'),
                           ('PULL_RETRIES', '08'), ('WAIT_TIMEOUT', '-1'),
                           ('LOG_MAX_SIZE_KB', 'abc')]:
            with self.subTest(key=key, value=value):
                self.assertEqual(self.run_updater(**{key: value}).returncode, 1)
                self.assertFalse(self.calls())

    def test_lock_recovers_from_stale_contents(self):
        (self.root / 'locks').mkdir()
        (self.root / 'locks/run.lock').write_text('99999999\n')
        (self.root / 'locks/run.lock.d').mkdir()
        self.assertEqual(self.run_updater().returncode, 0)
        self.assertEqual(self.run_updater().returncode, 0)

    def test_concurrent_run_is_rejected(self):
        process = subprocess.Popen(['bash', str(self.root / 'updater.sh')],
                                   env={**self.env, 'MODE': 'hold'}, cwd=self.root,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 3
            while not self.calls() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(self.calls())
            result = self.run_updater()
            self.assertEqual(result.returncode, 1)
            self.assertIn('already running', result.stderr)
            self.assertEqual(process.wait(timeout=6), 0)
        finally:
            if process.poll() is None: process.kill()
            process.communicate()

    def test_killed_run_releases_lock_after_children_exit(self):
        process = subprocess.Popen(['bash', str(self.root / 'updater.sh')],
                                   env={**self.env, 'MODE': 'hold'}, cwd=self.root,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 3
            while not self.calls() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(self.calls())
            process.kill()
            process.communicate(timeout=5)
            # The in-flight Docker child intentionally retains the lock until exit.
            released = subprocess.run(['flock', '-w', '5',
                                       str(self.root / 'locks/run.lock'), 'true'],
                                      timeout=6)
            self.assertEqual(released.returncode, 0)
            self.assertEqual(self.run_updater().returncode, 0)
        finally:
            if process.poll() is None: process.kill()
            process.communicate()

    def test_missing_compose_fails_before_updates(self):
        self.assertEqual(self.run_updater(MODE='compose_fail').returncode, 1)
        self.assertFalse(self.calls(('compose', 'ps')))

    def test_dry_run_failure_does_not_send_webhook(self):
        bindir = self.root / 'bin'
        bindir.mkdir()
        curl = bindir / 'curl'
        curl.write_text('#!/bin/bash\ntouch "$CALLS.webhook"\n')
        curl.chmod(0o755)
        result = self.run_updater(DRY_RUN='true', MODE='ps_fail',
                                  NOTIFY_FAILURE_WEBHOOK='https://example.invalid',
                                  PATH=str(bindir) + ':' + self.env['PATH'])
        self.assertEqual(result.returncode, 1)
        self.assertFalse((self.root / 'calls.webhook').exists())

    def test_log_and_lock_cannot_share_path(self):
        result = self.run_updater(LOG_FILE='shared', LOCK_FILE='shared')
        self.assertEqual(result.returncode, 1)
        self.assertIn('must be different', result.stderr)
        self.assertFalse(self.calls())

    def test_cli_overrides_configuration(self):
        result = self.run_updater(args=['--dry-run', '--no-prune', '--wait-timeout', '45'])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.calls(('compose', 'pull')))
        self.assertIn('--wait-timeout 45', (self.root / 'logs/run.log').read_text())

    def test_stdout_enabled_by_default_and_quiet_suppresses(self):
        result_default = self.run_updater()
        self.assertEqual(result_default.returncode, 0)
        self.assertIn('Global Update started', result_default.stdout)
        result_quiet = self.run_updater(args=['-q'])
        self.assertEqual(result_quiet.returncode, 0)
        self.assertEqual(result_quiet.stdout, '')
        result_no_verbose = self.run_updater(args=['--no-verbose'])
        self.assertEqual(result_no_verbose.returncode, 0)
        self.assertEqual(result_no_verbose.stdout, '')

    def test_cli_help_and_errors_need_no_docker(self):
        self.assertEqual(self.run_updater(args=['--help'], BASE_DIR='/missing').returncode, 0)
        for args in [['--unknown'], ['--base-dir'], ['--wait-timeout', 'no']]:
            self.assertEqual(self.run_updater(args=args).returncode, 1)
        self.assertFalse(self.calls())

    def test_ignore_file_excludes_autostart_and_updates(self):
        (self.stack / '.updaterignore').touch()
        self.assertEqual(self.run_updater(AUTOSTART='true').returncode, 0)
        self.assertFalse(self.calls(('compose', 'ps')))

    def test_hooks_run_and_pre_hook_failure_aborts_update(self):
        (self.stack / 'pre-update.sh').write_text('touch pre-ran\n')
        (self.stack / 'post-update.sh').write_text('touch post-ran\n')
        self.assertEqual(self.run_updater().returncode, 0)
        self.assertTrue((self.stack / 'pre-ran').exists())
        self.assertTrue((self.stack / 'post-ran').exists())
        (self.stack / 'pre-update.sh').write_text('exit 1\n')
        before = len(self.calls(('compose', 'pull')))
        self.assertEqual(self.run_updater().returncode, 1)
        self.assertEqual(len(self.calls(('compose', 'pull'))), before)

    def test_dry_run_and_no_hooks_do_not_execute_hooks(self):
        (self.stack / 'pre-update.sh').write_text('exit 1\n')
        (self.stack / 'post-update.sh').write_text('exit 1\n')
        self.assertEqual(self.run_updater(DRY_RUN='true').returncode, 0)
        self.assertEqual(self.run_updater(args=['--no-hooks']).returncode, 0)

    def test_post_hook_failure_is_reported(self):
        (self.stack / 'post-update.sh').write_text('exit 1\n')
        self.assertEqual(self.run_updater().returncode, 1)
        self.assertFalse(self.calls(('image',)))

    def test_cli_exclude_flag_skips_stacks(self):
        other = self.base / 'other'
        other.mkdir()
        (other / 'compose.yaml').write_text('services: {}\n')
        self.assertEqual(self.run_updater(args=['-e', 'app']).returncode, 0)
        ups = self.calls(('compose', 'up'))
        self.assertEqual(len(ups), 1)
        self.assertEqual(ups[0]['cwd'], str(other))

    def test_symlinked_script_resolves_env(self):
        bindir = self.root / 'bin'
        bindir.mkdir()
        symlink = bindir / 'updater.sh'
        symlink.symlink_to(self.root / 'updater.sh')
        (self.root / '.env').write_text('WAIT_TIMEOUT=75\n')
        res = subprocess.run(['bash', str(symlink)],
                             env=self.env, cwd=bindir,
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, res.stderr)
        up = self.calls(('compose', 'up'))[0]
        self.assertEqual(up['args'][up['args'].index('--wait-timeout') + 1], '75')

    def test_hook_receives_stack_environment_context(self):
        (self.stack / 'pre-update.sh').write_text('echo "$STACK_NAME|$STACK_DIR|$ACTIVE_SERVICES" > hook_out\n')
        self.assertEqual(self.run_updater().returncode, 0)
        out = (self.stack / 'hook_out').read_text().strip()
        self.assertEqual(out, f'app|{self.stack}|web')

    def test_executable_hook_runs_directly(self):
        hook = self.stack / 'pre-update.sh'
        hook.write_text('#!/usr/bin/env python3\nfrom pathlib import Path\nPath("py_hook_ran").touch()\n')
        hook.chmod(0o755)
        self.assertEqual(self.run_updater().returncode, 0)
        self.assertTrue((self.stack / 'py_hook_ran').exists())

    def test_crlf_config_and_legacy_wait_setting(self):
        (self.root / '.env').write_bytes(b'COMPOSE_WAIT_TIMEOUT=45\r\n')
        self.assertEqual(self.run_updater().returncode, 0)
        args = self.calls(('compose', 'up'))[0]['args']
        self.assertEqual(args[args.index('--wait-timeout') + 1], '45')

    def test_success_webhook_summary_and_dry_run_suppression(self):
        bindir = self.root / 'bin'
        bindir.mkdir()
        curl = bindir / 'curl'
        curl.write_text('#!/usr/bin/env python3\nimport os, json, sys\n'
                        'from pathlib import Path\n'
                        'Path(os.environ["CALLS"]+".success").write_text(json.dumps(sys.argv[1:]))\n')
        curl.chmod(0o755)
        config = dict(NOTIFY_SUCCESS_WEBHOOK='https://example.invalid',
                      PATH=str(bindir) + ':' + self.env['PATH'])
        self.assertEqual(self.run_updater(DRY_RUN='true', **config).returncode, 0)
        capture = self.root / 'calls.success'
        self.assertFalse(capture.exists())
        self.assertEqual(self.run_updater(**config).returncode, 0)
        args = json.loads(capture.read_text())
        payload = json.loads(args[args.index('--data') + 1])
        self.assertEqual(payload['updated'], 1)
        self.assertEqual(payload['status'], 'success')
        self.assertEqual(payload['text'], payload['content'])

    def test_rotation_with_spaces_keeps_five_archives(self):
        logs = self.root / 'logs'
        logs.mkdir()
        (logs / 'run.log').write_text('x' * 2048)
        for n in range(7): (logs / f'run.log.2020010100000{n}.gz').touch()
        self.assertEqual(self.run_updater(LOG_MAX_SIZE_KB='1').returncode, 0)
        self.assertEqual(len(list(logs.glob('run.log.*.gz'))), 5)

    def test_webhook_escapes_controls_and_has_timeout(self):
        special = self.base / 'quote"slash\\tab\tline\n'
        self.stack.rename(special)
        bindir = self.root / 'bin'
        bindir.mkdir()
        curl = bindir / 'curl'
        curl.write_text('#!/usr/bin/env python3\nimport os, json, sys\n'
                        'from pathlib import Path\n'
                        'Path(os.environ["CALLS"]+".curl").write_text(json.dumps(sys.argv[1:]))\n')
        curl.chmod(0o755)
        result = self.run_updater(MODE='up_fail', NOTIFY_FAILURE_WEBHOOK='https://example.invalid',
                                  PATH=str(bindir) + ':' + self.env['PATH'])
        self.assertEqual(result.returncode, 1, result.stderr)
        args = json.loads((self.root / 'calls.curl').read_text())
        payload = json.loads(args[args.index('--data') + 1])
        self.assertEqual(payload['service'], str(special))
        self.assertIn('--max-time', args)
        self.assertIn('--fail', args)

    def test_stuck_compose_call_is_bounded_not_hung(self):
        # A Docker call that never returns must not hang the run until reboot.
        start = time.monotonic()
        result = self.run_updater(MODE='hang', STACK_TIMEOUT='2')
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 8, f'run hung for {elapsed:.1f}s')
        self.assertEqual(result.returncode, 1)
        log = (self.root / 'logs/run.log').read_text()
        self.assertIn('STACK_TIMEOUT', log)

    def test_stack_timeout_zero_disables_the_cap(self):
        # With the cap disabled the helper must not inject a timeout wrapper.
        result = self.run_updater(STACK_TIMEOUT='0')
        self.assertEqual(result.returncode, 0, result.stderr)
        up = self.calls(('compose', 'up'))[0]['args']
        self.assertNotIn('timeout', up)

    def test_run_timeout_is_not_offered(self):
        # Deliberately absent: a run-wide cap cannot reliably tear down a nested
        # Compose child from bash, so shipping it would give false assurance.
        result = self.run_updater(args=['--run-timeout', '5'])
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.calls())

    def test_stale_lock_is_reported_loudly(self):
        locks = self.root / 'locks'
        locks.mkdir()
        lock = locks / 'run.lock'
        lock.write_text('')
        stale = time.time() - 7200
        os.utime(lock, (stale, stale))
        holder = subprocess.Popen(
            ['flock', str(lock), 'sleep', '15'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                probe = subprocess.run(['flock', '-n', str(lock), 'true'])
                if probe.returncode != 0:
                    break
                time.sleep(.02)
            result = self.run_updater(LOCK_STALE_SECONDS='60')
            self.assertEqual(result.returncode, 1)
            self.assertIn('already running', result.stderr)
            self.assertIn('LOCK_STALE_SECONDS', result.stderr)
            self.assertIn('LOCK_STALE_SECONDS', (self.root / 'logs/run.log').read_text())
        finally:
            holder.kill()
            holder.wait(timeout=5)

    def test_fresh_lock_is_not_reported_as_stale(self):
        locks = self.root / 'locks'
        locks.mkdir()
        lock = locks / 'run.lock'
        lock.write_text('')
        holder = subprocess.Popen(
            ['flock', str(lock), 'sleep', '15'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                probe = subprocess.run(['flock', '-n', str(lock), 'true'])
                if probe.returncode != 0:
                    break
                time.sleep(.02)
            result = self.run_updater(LOCK_STALE_SECONDS='99999')
            self.assertEqual(result.returncode, 1)
            self.assertNotIn('LOCK_STALE_SECONDS', result.stderr)
        finally:
            holder.kill()
            holder.wait(timeout=5)

    def test_new_numeric_settings_are_validated(self):
        for key in ('STACK_TIMEOUT', 'LOCK_STALE_SECONDS'):
            with self.subTest(key=key):
                self.assertEqual(self.run_updater(**{key: 'abc'}).returncode, 1)
                self.assertFalse(self.calls())

    def test_version_flag(self):
        result = self.run_updater(args=['--version'])
        self.assertEqual(result.returncode, 0)
        declared = SCRIPT.read_text().split('VERSION="', 1)[1].split('"', 1)[0]
        self.assertEqual(result.stdout.strip(), 'container-updater ' + declared)

    def test_self_update_boolean_setting_validated(self):
        result = self.run_updater(SELF_UPDATE='invalid')
        self.assertEqual(result.returncode, 1)
        self.assertIn('SELF_UPDATE must be true or false', result.stderr)

    def test_docker_missing_fails_fatally(self):
        env_without_docker = {k: v for k, v in self.env.items() if k not in ('DOCKER_BIN', 'PATH')}
        empty_bin = self.root / 'empty_bin'
        empty_bin.mkdir()
        flock_path = shutil.which('flock')
        flock_dir = str(Path(flock_path).parent) if flock_path else '/usr/bin'
        env_without_docker['PATH'] = f"{empty_bin}:{flock_dir}:/bin"
        if not shutil.which('docker'):
            result = self.run_updater(**env_without_docker)
            self.assertEqual(result.returncode, 1)
            self.assertIn('Docker executable not found', result.stderr)

    def test_docker_autodetection_from_path(self):
        bindir = self.root / 'usr_local_bin'
        bindir.mkdir()
        fake_docker = bindir / 'docker'
        fake_docker.write_text(FAKE_DOCKER)
        fake_docker.chmod(0o755)
        env_without_docker = {k: v for k, v in self.env.items() if k not in ('DOCKER_BIN', 'PATH')}
        env_without_docker['PATH'] = f"{bindir}:{self.env['PATH']}"
        result = self.run_updater(**env_without_docker)
        self.assertEqual(result.returncode, 0, result.stderr)

    def _setup_fake_curl(self):
        fake_curl = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
mode = os.environ.get('CURL_MODE', '')

out_file = None
if '-o' in args:
    out_file = args[args.index('-o') + 1]

url = [a for a in args if a.startswith('http')][-1] if any(a.startswith('http') for a in args) else ''

if 'releases/latest' in url:
    if mode == 'rate_limit':
        data = json.dumps({'message': 'API rate limit exceeded'})
    elif mode == 'not_found':
        sys.exit(22)
    elif mode == 'no_asset':
        data = json.dumps({'tag_name': 'v2.0.0', 'assets': []})
    elif mode == 'older':
        data = json.dumps({'tag_name': 'v0.9.0', 'assets': []})
    else:
        data = json.dumps({
            'tag_name': 'v2.0.0',
            'assets': [{
                'name': 'updater.sh',
                'browser_download_url': 'https://example.invalid/download/updater.sh'
            }]
        })
    print(data)
    sys.exit(0)

if out_file:
    if mode == 'syntax_error':
        content = "#!/bin/bash\nif then fi\n"
    elif mode == 'bad_shebang':
        content = "<html>500 Error</html>\n"
    else:
        content = "#!/bin/bash\necho 'new version 2.0.0'\n"
    with open(out_file, 'w') as f:
        f.write(content)
    sys.exit(0)

sys.exit(0)
'''
        bindir = self.root / 'bin'
        bindir.mkdir(exist_ok=True)
        curl = bindir / 'curl'
        curl.write_text(fake_curl)
        curl.chmod(0o755)
        return bindir

    def test_self_update_standalone_already_up_to_date(self):
        bindir = self._setup_fake_curl()
        result = self.run_updater(args=['--self-update'], CURL_MODE='older',
                                 PATH=f"{bindir}:{self.env['PATH']}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Already up to date', result.stdout)

    def test_self_update_standalone_with_asset(self):
        bindir = self._setup_fake_curl()
        result = self.run_updater(args=['--self-update'],
                                 PATH=f"{bindir}:{self.env['PATH']}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Successfully updated container-updater to v2.0.0', result.stdout)
        new_content = (self.root / 'updater.sh').read_text()
        self.assertIn('new version 2.0.0', new_content)

    def test_self_update_standalone_fallback_to_raw(self):
        bindir = self._setup_fake_curl()
        result = self.run_updater(args=['--self-update'], CURL_MODE='no_asset',
                                 PATH=f"{bindir}:{self.env['PATH']}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Successfully updated container-updater to v2.0.0', result.stdout)
        new_content = (self.root / 'updater.sh').read_text()
        self.assertIn('new version 2.0.0', new_content)

    def test_self_update_dry_run_does_not_mutate(self):
        bindir = self._setup_fake_curl()
        orig_content = (self.root / 'updater.sh').read_text()
        result = self.run_updater(args=['-d', '--self-update'],
                                 PATH=f"{bindir}:{self.env['PATH']}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('[DRY RUN] Newer version v2.0.0 is available', result.stdout)
        self.assertEqual((self.root / 'updater.sh').read_text(), orig_content)

    def test_self_update_corrupt_download_rejected(self):
        bindir = self._setup_fake_curl()
        orig_content = (self.root / 'updater.sh').read_text()
        result = self.run_updater(args=['--self-update'], CURL_MODE='syntax_error',
                                 PATH=f"{bindir}:{self.env['PATH']}")
        self.assertEqual(result.returncode, 1)
        self.assertEqual((self.root / 'updater.sh').read_text(), orig_content)

    def test_self_update_scheduled_in_regular_run(self):
        bindir = self._setup_fake_curl()
        marker = self.root / 'updated_marker'
        curl_script = (bindir / 'curl').read_text()
        curl_script = curl_script.replace(
            "content = \"#!/bin/bash\\necho 'new version 2.0.0'\\n\"",
            f"content = \"#!/bin/bash\\ntouch '{marker}'\\nexit 0\\n\""
        )
        (bindir / 'curl').write_text(curl_script)

        env = {k: v for k, v in self.env.items() if k != 'PATH'}
        env['PATH'] = f"{bindir}:{self.env['PATH']}"
        result = self.run_updater(SELF_UPDATE='true', **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(marker.exists())

    # --- status/metrics ---

    def write_policy(self, lines):
        policy = self.root / 'signature-policy.conf'
        policy.write_text('\n'.join(lines) + '\n')
        return policy

    def fake_cosign(self):
        cosign = self.root / 'fake-cosign'
        calls = self.root / 'cosign-calls'
        cosign.write_text(
            '#!/bin/bash\n'
            f'printf "%s\\n" "$*" >> "{calls}"\n'
            'exit "${COSIGN_RC:-0}"\n'
        )
        cosign.chmod(0o755)
        return cosign, calls

    def test_status_and_metrics_written(self):
        result = self.run_updater()
        self.assertEqual(result.returncode, 0, result.stderr)
        status_path = self.root / 'logs/updater.status.json'
        metrics_path = self.root / 'logs/updater.metrics.prom'
        status = json.loads(status_path.read_text())
        self.assertTrue(status['success'])
        self.assertFalse(status['dry_run'])
        self.assertEqual(status['stacks_total'], 1)
        self.assertEqual(status['stacks_updated'], 1)
        self.assertEqual(status['stacks_skipped'], 0)
        self.assertEqual(status['failures'], 0)
        self.assertEqual(status['signature_failures'], 0)
        self.assertEqual(status['errors'], [])
        self.assertEqual(status['host'], os.uname().nodename)
        version = re.search(r'^VERSION="([^"]+)"', SCRIPT.read_text(), re.M).group(1)
        self.assertEqual(status['version'], version)
        metrics = metrics_path.read_text()
        host = os.uname().nodename
        self.assertIn(f'container_updater_last_run_success{{host="{host}"}} 1', metrics)
        self.assertIn(f'container_updater_stacks_updated{{host="{host}"}} 1', metrics)
        self.assertIn(f'container_updater_failures{{host="{host}"}} 0', metrics)
        self.assertIn(f'container_updater_info{{version="{version}",host="{host}"}} 1', metrics)

    def test_status_records_failures(self):
        result = self.run_updater(MODE='up_fail')
        self.assertEqual(result.returncode, 1)
        status = json.loads((self.root / 'logs/updater.status.json').read_text())
        self.assertFalse(status['success'])
        self.assertEqual(status['failures'], 1)
        self.assertTrue(any('Containers failed to start' in e for e in status['errors']))
        metrics = (self.root / 'logs/updater.metrics.prom').read_text()
        self.assertRegex(metrics, r'container_updater_last_run_success\{host="[^"]+"\} 0')
        self.assertRegex(metrics, r'container_updater_failures\{host="[^"]+"\} 1')

    def test_daemon_failure_writes_status(self):
        result = self.run_updater(MODE='daemon_fail')
        self.assertEqual(result.returncode, 1)
        status = json.loads((self.root / 'logs/updater.status.json').read_text())
        self.assertFalse(status['success'])
        self.assertTrue(any('Daemon is unavailable' in e for e in status['errors']))

    def test_dry_run_does_not_write_status_or_metrics(self):
        result = self.run_updater(DRY_RUN='true')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / 'logs/updater.status.json').exists())
        self.assertFalse((self.root / 'logs/updater.metrics.prom').exists())

    def test_status_flag_prints_last_run_without_docker(self):
        self.assertEqual(self.run_updater().returncode, 0)
        before = len(self.calls())
        result = self.run_updater(args=['--status'])
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(result.stdout)
        self.assertTrue(status['success'])
        self.assertEqual(len(self.calls()), before)

    def test_serve_status_endpoints(self):
        import socket
        import urllib.error
        import urllib.request
        self.assertEqual(self.run_updater().returncode, 0)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        proc = subprocess.Popen(
            ['bash', str(self.root / 'updater.sh'), '--serve-status', f'127.0.0.1:{port}'],
            env={**self.env, 'STATUS_TOKEN': 'test-token'}, cwd=self.root,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            base = f'http://127.0.0.1:{port}'
            for _ in range(50):
                try:
                    with urllib.request.urlopen(base + '/healthz', timeout=1) as response:
                        self.assertEqual(response.status, 200)
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail('status server did not start')
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(base + '/status', timeout=2)
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()
            request = urllib.request.Request(base + '/status',
                                             headers={'Authorization': 'test-token'})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=2)
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()
            request = urllib.request.Request(base + '/status',
                                             headers={'Authorization': 'Bearer test-token'})
            with urllib.request.urlopen(request, timeout=2) as response:
                status = json.loads(response.read())
            self.assertTrue(status['success'])
            request = urllib.request.Request(base + '/metrics',
                                             headers={'Authorization': 'Bearer test-token'})
            with urllib.request.urlopen(request, timeout=2) as response:
                self.assertIn('container_updater_last_run_success', response.read().decode())
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    def test_serve_status_without_token_allows_reads(self):
        import socket
        import urllib.request
        self.assertEqual(self.run_updater().returncode, 0)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        env = {k: v for k, v in self.env.items() if k != 'STATUS_TOKEN'}
        proc = subprocess.Popen(
            ['bash', str(self.root / 'updater.sh'), '--serve-status', f'127.0.0.1:{port}'],
            env=env, cwd=self.root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            url = f'http://127.0.0.1:{port}/status'
            for _ in range(50):
                try:
                    with urllib.request.urlopen(url, timeout=1) as response:
                        status = json.loads(response.read())
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail('status server did not start')
            self.assertTrue(status['success'])
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    # --- image signature verification ---

    def test_signature_verified_before_update(self):
        policy = self.write_policy(['example/app:latest enforce --key /keys/cosign.pub'])
        cosign, calls = self.fake_cosign()
        result = self.run_updater(SIGNATURE_POLICY_FILE=str(policy), COSIGN_BIN=str(cosign))
        self.assertEqual(result.returncode, 0, result.stderr)
        invoked = calls.read_text()
        self.assertIn('verify --key /keys/cosign.pub example/app@sha256:', invoked)
        self.assertEqual(len(self.calls(('compose', 'up'))), 1)
        log = (self.root / 'logs/run.log').read_text()
        self.assertIn('Signature verified: example/app:latest', log)
        status = json.loads((self.root / 'logs/updater.status.json').read_text())
        self.assertEqual(status['signature_failures'], 0)

    def test_signature_enforcement_failure_blocks_update(self):
        policy = self.write_policy(['example/app:latest enforce --key /keys/cosign.pub'])
        cosign, _ = self.fake_cosign()
        result = self.run_updater(SIGNATURE_POLICY_FILE=str(policy), COSIGN_BIN=str(cosign), COSIGN_RC='1')
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.calls(('compose', 'up')))
        log = (self.root / 'logs/run.log').read_text()
        self.assertIn('Signature verification failed', log)
        self.assertNotIn('Recreating containers', log)
        status = json.loads((self.root / 'logs/updater.status.json').read_text())
        self.assertEqual(status['signature_failures'], 1)
        self.assertEqual(status['failures'], 1)
        metrics = (self.root / 'logs/updater.metrics.prom').read_text()
        self.assertRegex(metrics, r'container_updater_signature_verification_failures\{host="[^"]+"\} 1')

    def test_signature_warn_mode_continues_after_failure(self):
        policy = self.write_policy(['example/* warn --key /keys/cosign.pub'])
        cosign, _ = self.fake_cosign()
        result = self.run_updater(SIGNATURE_POLICY_FILE=str(policy), COSIGN_BIN=str(cosign), COSIGN_RC='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls(('compose', 'up'))), 1)
        log = (self.root / 'logs/run.log').read_text()
        self.assertIn('[WARNING] Signature verification failed for example/app:latest', log)
        status = json.loads((self.root / 'logs/updater.status.json').read_text())
        self.assertEqual(status['signature_failures'], 1)
        self.assertTrue(status['success'])

    def test_signature_require_rejects_unmatched_image(self):
        policy = self.write_policy(['other/* warn --key /keys/cosign.pub'])
        cosign, _ = self.fake_cosign()
        result = self.run_updater(SIGNATURE_POLICY_FILE=str(policy), COSIGN_BIN=str(cosign),
                                  SIGNATURE_REQUIRE='true')
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.calls(('compose', 'up')))
        log = (self.root / 'logs/run.log').read_text()
        self.assertIn('No signature policy rule matches this image', log)

    def test_signature_unmatched_image_allowed_without_require(self):
        policy = self.write_policy(['other/* warn --key /keys/cosign.pub'])
        cosign, calls = self.fake_cosign()
        result = self.run_updater(SIGNATURE_POLICY_FILE=str(policy), COSIGN_BIN=str(cosign))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls(('compose', 'up'))), 1)
        self.assertFalse(calls.exists())
        self.assertIn('no rule for example/app:latest; allowed', (self.root / 'logs/run.log').read_text())

    def test_signature_policy_validation_fails_before_docker(self):
        cases = [
            (['example/app:latest enforce'], 'line 1 must be'),
            (['example/app:latest bogus --key /keys/cosign.pub'], "invalid mode 'bogus'"),
        ]
        for lines, expected in cases:
            with self.subTest(lines=lines):
                policy = self.write_policy(lines)
                result = self.run_updater(SIGNATURE_POLICY_FILE=str(policy),
                                          COSIGN_BIN=str(self.fake_cosign()[0]))
                self.assertEqual(result.returncode, 1)
                self.assertIn(expected, result.stderr)
                self.assertFalse(self.calls())

    def test_signature_missing_policy_file_is_fatal(self):
        result = self.run_updater(SIGNATURE_POLICY_FILE=str(self.root / 'missing-policy'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('SIGNATURE_POLICY_FILE', result.stderr)
        self.assertFalse(self.calls())

    def test_signature_require_without_policy_is_fatal(self):
        result = self.run_updater(SIGNATURE_REQUIRE='true')
        self.assertEqual(result.returncode, 1)
        self.assertIn('SIGNATURE_REQUIRE=true requires SIGNATURE_POLICY_FILE', result.stderr)
        self.assertFalse(self.calls())

    def test_signature_enforce_without_cosign_is_fatal(self):
        policy = self.write_policy(['example/app:latest enforce --key /keys/cosign.pub'])
        result = self.run_updater(SIGNATURE_POLICY_FILE=str(policy),
                                  COSIGN_BIN=str(self.root / 'no-cosign'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('COSIGN_BIN', result.stderr)
        self.assertFalse(self.calls())

    def test_signature_not_checked_when_pull_fails(self):
        policy = self.write_policy(['example/app:latest enforce --key /keys/cosign.pub'])
        cosign, calls = self.fake_cosign()
        result = self.run_updater(MODE='pull_fail', PULL_RETRIES='1',
                                  SIGNATURE_POLICY_FILE=str(policy), COSIGN_BIN=str(cosign))
        self.assertEqual(result.returncode, 1)
        self.assertFalse(calls.exists())

    def test_no_signature_disables_require_and_bad_cosign(self):
        policy = self.write_policy(['example/app:latest enforce --key /keys/cosign.pub'])
        result = self.run_updater(args=['--no-signature'], SIGNATURE_POLICY_FILE=str(policy),
                                  SIGNATURE_REQUIRE='true', COSIGN_BIN='/no/such/cosign')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls(('compose', 'up'))), 1)

    def test_signature_digest_resolution_normalizes_reference(self):
        for image_ref, glob in [
            ('docker.io/library/alpine:3.20', 'docker.io/library/*'),
            ('docker.io/ns/app:1', 'docker.io/ns/*'),
            ('ghcr.io/ns/app@sha256:' + 'a' * 64, 'ghcr.io/ns/*'),
            ('localhost:5000/ns/app:1', 'localhost:5000/ns/*'),
        ]:
            with self.subTest(image_ref=image_ref):
                before_ups = len(self.calls(('compose', 'up')))
                policy = self.write_policy([f'{glob} enforce --key /keys/cosign.pub'])
                cosign, calls = self.fake_cosign()
                result = self.run_updater(SIGNATURE_POLICY_FILE=str(policy),
                                          COSIGN_BIN=str(cosign), IMAGE_REF=image_ref)
                self.assertEqual(result.returncode, 0, result.stderr)
                invoked = calls.read_text()
                self.assertIn('verify --key /keys/cosign.pub ', invoked)
                self.assertEqual(len(self.calls(('compose', 'up'))), before_ups + 1)

    def test_signature_uses_compose_config_images(self):
        policy = self.write_policy(['app:2 enforce --key /keys/cosign.pub'])
        cosign, calls = self.fake_cosign()
        result = self.run_updater(SIGNATURE_POLICY_FILE=str(policy),
                                  COSIGN_BIN=str(cosign), IMAGE_REF='app:2')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.calls(('compose', 'config')))
        self.assertIn('app@sha256:', calls.read_text())

    def test_signature_config_failure_is_fail_closed(self):
        policy = self.write_policy(['example/app:latest enforce --key /keys/cosign.pub'])
        cosign, calls = self.fake_cosign()
        result = self.run_updater(MODE='config_images_fail', SIGNATURE_POLICY_FILE=str(policy),
                                  COSIGN_BIN=str(cosign))
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.calls(('compose', 'up')))
        self.assertFalse(calls.exists())
        self.assertIn('could not read the Compose configuration', (self.root / 'logs/run.log').read_text())

    def test_relative_cosign_path_works_after_pushd(self):
        policy = self.write_policy(['example/app:latest enforce --key /keys/cosign.pub'])
        bindir = self.root / 'bin'
        bindir.mkdir()
        cosign = bindir / 'cosign'
        calls = self.root / 'cosign-calls'
        cosign.write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" >> "{calls}"\nexit 0\n')
        cosign.chmod(0o755)
        result = self.run_updater(SIGNATURE_POLICY_FILE=str(policy), COSIGN_BIN='bin/cosign')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('verify --key /keys/cosign.pub', calls.read_text())

    def test_signature_policy_without_rules_is_fatal(self):
        policy = self.write_policy(['# only a comment', ''])
        result = self.run_updater(SIGNATURE_POLICY_FILE=str(policy),
                                  COSIGN_BIN=str(self.fake_cosign()[0]))
        self.assertEqual(result.returncode, 1)
        self.assertIn('has no rules', result.stderr)
        self.assertFalse(self.calls())

    def test_signature_ignores_inactive_dependency_images(self):
        policy = self.write_policy(['example/* warn --key /keys/cosign.pub'])
        cosign, calls = self.fake_cosign()
        result = self.run_updater(SIGNATURE_POLICY_FILE=str(policy), COSIGN_BIN=str(cosign),
                                  SIGNATURE_REQUIRE='true')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls(('compose', 'up'))), 1)
        invoked = calls.read_text()
        self.assertIn('example/app@sha256:', invoked)
        self.assertNotIn('postgres', invoked)

    def test_signature_build_only_service_enforce_fails(self):
        policy = self.write_policy(['example/* warn --key /keys/cosign.pub'])
        cosign, _ = self.fake_cosign()
        result = self.run_updater(MODE='build_only', SIGNATURE_POLICY_FILE=str(policy),
                                  COSIGN_BIN=str(cosign), SIGNATURE_REQUIRE='true')
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.calls(('compose', 'up')))
        log = (self.root / 'logs/run.log').read_text()
        self.assertIn('built locally and cannot be verified', log)
        status = json.loads((self.root / 'logs/updater.status.json').read_text())
        self.assertEqual(status['signature_failures'], 1)

    def test_signature_build_only_service_warn_skips(self):
        policy = self.write_policy(['example/* warn --key /keys/cosign.pub'])
        cosign, _ = self.fake_cosign()
        result = self.run_updater(MODE='build_only', SIGNATURE_POLICY_FILE=str(policy),
                                  COSIGN_BIN=str(cosign))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls(('compose', 'up'))), 1)
        self.assertIn('Signature verification skipped for locally built service built',
                      (self.root / 'logs/run.log').read_text())


if __name__ == '__main__':
    unittest.main()

