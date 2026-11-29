#!/usr/bin/env python3
"""Workstation safety fixtures; uses real disposable Restic repositories."""
import copy
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'host/workstations'), str(ROOT / 'infrastructure/monitoring/workstations')]
import workstation as client
import maintenance as server

restore_spec = importlib.util.spec_from_file_location('workstation_restore',
    ROOT / 'runbooks/backups/workstation-restore.py')
restore_helper = importlib.util.module_from_spec(restore_spec)
restore_spec.loader.exec_module(restore_helper)

RESTIC = os.environ.get('WORKSTATION_RESTIC', '/tmp/workstation-restic-tools/restic')
REPOSITORIES = ROOT / 'runbooks/backups/fixtures/workstation-repositories'
READ_ONLY = {'cat', 'dump', 'ls', 'snapshots'}


class ClientRestoreProgressTests(unittest.TestCase):
    def test_heartbeat_and_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            for module in (client, restore_helper):
                seen = module.threading.Event()
                class Log(io.StringIO):
                    def write(self, value):
                        result = super().write(value)
                        if '"event": "progress"' in value: seen.set()
                        return result
                log = Log()
                with self.subTest(module=module.__name__), patch.object(module, 'PROGRESS_SECONDS', .01), patch.object(module.sys, 'stderr', log):
                    context = (client.phase('test') if module is client else
                               restore_helper.progress('test', Path(temporary) / 'progress.log'))
                    with self.assertRaisesRegex(ValueError, 'private error'):
                        with context:
                            self.assertTrue(seen.wait(2))
                            raise ValueError('private error')
                rows = [json.loads(line) for line in log.getvalue().splitlines()]
                self.assertEqual(rows[0]['event'], 'start')
                self.assertEqual(rows[-1]['event'], 'failed')
                self.assertNotIn('private error', log.getvalue())

    def test_client_pipe_progress_receipt_and_exit_status(self):
        real_popen = subprocess.Popen
        payload = (json.dumps({'message_type': 'status', 'files_done': 17,
                              'bytes_done': 1234, 'current_files': ['private-name']}) + '\n').encode()
        payload += (json.dumps({'message_type': 'summary', 'total_files_processed': 17}) + '\n').encode()
        record_pair = payload
        payload *= 2000  # More than a pipe buffer, including split records.
        def command(argv, **kwargs):
            return real_popen([sys.executable, '-c',
                'import sys; assert sys.stdin.buffer.read() == b"receipt"; '
                'sys.stdout.buffer.write(' + repr(record_pair) + ' * 2000)'], **kwargs)
        log = io.StringIO()
        with patch.object(client.subprocess, 'Popen', command), patch.object(client.sys, 'stderr', log):
            output = client.restic('backup', '--json', input_bytes=b'receipt')
        self.assertEqual(output, payload)
        final = json.loads(log.getvalue().splitlines()[-1])
        self.assertEqual(final['bytes_done'], 1234)
        self.assertEqual(final['total_files_processed'], 17)
        self.assertEqual(final['stdout_bytes'], len(payload))
        self.assertNotIn('private-name', log.getvalue())
        def failed(argv, **kwargs):
            return real_popen([sys.executable, '-c', 'raise SystemExit(3)'], **kwargs)
        with patch.object(client.subprocess, 'Popen', failed), patch.object(client.sys, 'stderr', io.StringIO()):
            with self.assertRaises(subprocess.CalledProcessError) as error:
                client.restic('backup', '--json')
        self.assertEqual(error.exception.returncode, 3)

    def test_restore_capture_preserves_payload(self):
        counters = {}; payload = b'private-path\n' * 100000
        output = restore_helper.captured([sys.executable, '-c',
            'import sys; sys.stdout.buffer.write(b"private-path\\n" * 100000)'], os.environ.copy(), counters)
        self.assertEqual(output, payload)
        self.assertEqual(counters, {'stdout_bytes': len(payload), 'stdout_lines': 100000})


class MaintenanceProgressTests(unittest.TestCase):
    def test_heartbeat_and_failure_preserve_exception(self):
        heartbeat_seen = server.threading.Event()

        class Log(io.StringIO):
            def write(self, value):
                result = super().write(value)
                if '"event": "progress"' in value:
                    heartbeat_seen.set()
                return result

        log = Log()
        with patch.object(server.sys, 'stderr', log), patch.object(server, 'PROGRESS_SECONDS', .01):
            with self.assertRaisesRegex(ValueError, 'private failure'):
                with server.phase('maintenance-lock-wait', host='ryze'):
                    self.assertTrue(heartbeat_seen.wait(2))
                    raise ValueError('private failure')
        rows = [json.loads(line) for line in log.getvalue().splitlines()]
        self.assertEqual(rows[0]['event'], 'start')
        self.assertEqual(rows[-1]['event'], 'failed')
        self.assertTrue(all(row['elapsed_seconds'] >= 0 for row in rows))
        self.assertNotIn('private failure', log.getvalue())

    def test_command_drains_large_output_and_logs_only_counts(self):
        real_popen = subprocess.Popen

        def unprivileged_popen(command, **kwargs):
            # Exercise the real pipe reader without requiring uid switching.
            for key in ('user', 'group', 'extra_groups'):
                kwargs.pop(key)
            return real_popen(command, **kwargs)

        manager = object.__new__(server.Manager)
        manager.host = 'ryze'
        manager.credentials = {'nas': {'SECRET': 'never-log-this'}}
        payload = b'private-file-name\n' * 100000

        def fixture_command(command, **kwargs):
            return unprivileged_popen(
                [sys.executable, '-c', 'import sys; sys.stdout.buffer.write(b"private-file-name\\n" * 100000)'],
                **kwargs)

        log = io.StringIO()
        with patch.object(server.subprocess, 'Popen', fixture_command), patch.object(server.sys, 'stderr', log):
            result = manager.run('nas', 'ls', '--json', 'a' * 64, raw=True)
        self.assertEqual(result, payload)
        rows = [json.loads(line) for line in log.getvalue().splitlines()]
        self.assertEqual(rows[-1]['phase'], 'snapshot-listing')
        self.assertEqual(rows[-1]['event'], 'complete')
        self.assertEqual(rows[-1]['stdout_bytes'], len(payload))
        self.assertEqual(rows[-1]['stdout_lines'], 100000)
        self.assertEqual(rows[-1]['stderr_bytes'], 0)
        self.assertEqual(rows[-1]['stderr_lines'], 0)
        self.assertNotIn('private-file-name', log.getvalue())
        self.assertNotIn('never-log-this', log.getvalue())

        def failed_command(command, **kwargs):
            return unprivileged_popen([sys.executable, '-c', 'raise SystemExit(3)'], **kwargs)

        log = io.StringIO()
        with patch.object(server.subprocess, 'Popen', failed_command), patch.object(server.sys, 'stderr', log):
            with self.assertRaises(subprocess.CalledProcessError) as error:
                manager.run('nas', 'ls', '--json', 'a' * 64, raw=True)
        self.assertEqual(error.exception.returncode, 3)
        self.assertEqual(json.loads(log.getvalue().splitlines()[-1])['event'], 'failed')

    def test_command_counts_and_forwards_stderr(self):
        real_popen = subprocess.Popen

        def unprivileged_popen(command, **kwargs):
            for key in ('user', 'group', 'extra_groups'):
                kwargs.pop(key)
            return real_popen(command, **kwargs)

        manager = object.__new__(server.Manager)
        manager.host = 'ryze'
        manager.credentials = {'nas': {}}
        stderr = b'backend retry\nprogress\n'

        def fixture_command(command, **kwargs):
            return unprivileged_popen(
                [sys.executable, '-c', 'import sys; sys.stderr.buffer.write(' + repr(stderr) + ')'],
                **kwargs)

        log = io.StringIO()
        with patch.object(server.subprocess, 'Popen', fixture_command), patch.object(server.sys, 'stderr', log):
            result = manager.run('nas', 'check', raw=True)
        self.assertEqual(result, b'')
        rows = [json.loads(line) for line in log.getvalue().splitlines() if line.startswith('{')]
        self.assertEqual(rows[-1]['stderr_bytes'], len(stderr))
        self.assertEqual(rows[-1]['stderr_lines'], 2)
        self.assertIn(stderr.decode(), log.getvalue())

    def test_verbose_check_is_opt_in(self):
        real_popen = subprocess.Popen
        commands = []

        def fixture_command(command, **kwargs):
            commands.append(command)
            for key in ('user', 'group', 'extra_groups'):
                kwargs.pop(key)
            return real_popen([sys.executable, '-c', ''], **kwargs)

        manager = object.__new__(server.Manager)
        manager.host = 'ryze'
        manager.credentials = {'nas': {}}
        log = io.StringIO()
        with patch.dict(os.environ, {'WORKSTATION_RESTIC_VERBOSE': '1'}), \
             patch.object(server.subprocess, 'Popen', fixture_command), patch.object(server.sys, 'stderr', log):
            manager.run('nas', 'check', raw=True)
        self.assertEqual(commands[0][4], '--verbose')

    def test_cache_dir_is_opt_in_and_never_used_by_check(self):
        real_popen = subprocess.Popen
        commands = []

        def fixture_command(command, **kwargs):
            commands.append(command)
            for key in ('user', 'group', 'extra_groups'):
                kwargs.pop(key)
            return real_popen([sys.executable, '-c', ''], **kwargs)

        manager = object.__new__(server.Manager)
        manager.host = 'ryze'
        manager.credentials = {'b2': {}}
        log = io.StringIO()
        with patch.object(server.subprocess, 'Popen', fixture_command), patch.object(server.sys, 'stderr', log):
            with patch.dict(os.environ, {server.CACHE_ENV: '/cache'}):
                manager.run('b2', 'ls', '--json', 'a' * 64, raw=True)
                manager.run('b2', 'check', raw=True)
                manager.run('b2', 'ls', '--json', 'a' * 64, raw=True)
            with patch.dict(os.environ):
                os.environ.pop(server.CACHE_ENV, None)
                manager.run('b2', 'ls', '--json', 'a' * 64, raw=True)
        first, second = Path(commands[0][2]), Path(commands[2][2])
        self.assertEqual(commands[0][1], '--cache-dir')
        self.assertEqual((first.parent, second.parent), (Path('/cache'), Path('/cache')))
        # Every cached command gets its own directory under the guarded root.
        self.assertNotEqual(first, second)
        self.assertNotIn('--no-cache', commands[0])
        self.assertEqual(commands[1][1], '--no-cache')
        self.assertNotIn('--cache-dir', commands[1])
        self.assertEqual(commands[3][1], '--no-cache')

    def test_cache_guard_requires_an_empty_writable_directory(self):
        self.assertIsNone(server.cache_guard({}))
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            cache = base / 'cache'
            env = {server.CACHE_ENV: str(cache)}
            with self.assertRaisesRegex(ValueError, 'absent'):
                server.cache_guard(env)
            cache.write_text('')
            with self.assertRaisesRegex(ValueError, 'not a directory'):
                server.cache_guard(env)
            cache.unlink()
            (base / 'target').mkdir(mode=0o777)
            cache.symlink_to(base / 'target')
            with self.assertRaisesRegex(ValueError, 'not a directory'):
                server.cache_guard(env)
            cache.unlink()
            cache.mkdir()
            cache.chmod(0o700)
            with self.assertRaisesRegex(ValueError, 'not writable'):
                server.cache_guard(env)
            # Kubernetes creates the emptyDir as 2777 with the fsGroup owner.
            cache.chmod(0o2777)
            self.assertEqual(server.cache_guard(env), cache)
            (cache / 'stale').mkdir()
            with self.assertRaisesRegex(ValueError, 'not empty'):
                server.cache_guard(env)
            # Attended Jobs construct a Manager directly; it must not skip the guard.
            with patch.dict(os.environ, env), self.assertRaisesRegex(ValueError, 'not empty'):
                server.Manager('ryze', root=base / 'absent', contracts=base / 'absent')


class FixtureManager(server.Manager):
    def __init__(self, fixture):
        self.host = 'ryze'
        self.contract = fixture.contract
        self.rules = ['.cache']
        self.contracts = {fixture.contract['contract']: (fixture.contract, self.rules, 'fixture')}
        self.state = {'accepted': {}, 'rejected': {}, 'holds': {}, 'copies': {}, 'pending': [],
                      'generation': 1, 'baseline': [], 'highwater': 0, 'prune_success': 0,
                      'copy_success': 0, 'check_success': {}, 'validation_success': 0}
        self.control = fixture.base / 'control'
        self.control.mkdir()
        self.file = self.control / 'state.json'
        self.commands = []
        self.credentials = {d: {'RESTIC_REPOSITORY': str(fixture.base / d),
                               'RESTIC_PASSWORD': 'disposable-test-password'} for d in ('nas', 'b2')}

    def run(self, destination, *args, raw=False, extra_env=None):
        self.commands.append((destination, args))
        env = {**os.environ, **self.credentials[destination], **(extra_env or {})}
        # Locking waits 200ms per command; fixtures never run commands concurrently.
        lock = ['--no-lock'] if args[0] in READ_ONLY else []
        result = subprocess.run([RESTIC, '--no-cache', *lock, *map(str, args)], env=env,
                                capture_output=True)
        if result.returncode:
            raise subprocess.CalledProcessError(result.returncode, args, stderr=result.stderr)
        return result.stdout if raw else json.loads(result.stdout or b'null')

    def restart(self):
        self.commands.append(('server', ('restart',)))


@unittest.skipUnless(Path(RESTIC).is_file(), 'set WORKSTATION_RESTIC to checksum-verified Restic 0.20.0')
class CacheRepositoryTests(unittest.TestCase):
    def test_production_command_populates_then_removes_its_own_cache(self):
        real_popen = subprocess.Popen
        real_rmtree = shutil.rmtree
        removed = []

        def fixture_restic(command, **kwargs):
            # The production launcher, but with the fixture binary and no uid switch.
            for key in ('user', 'group', 'extra_groups'):
                kwargs.pop(key)
            return real_popen([RESTIC, *command[1:]], **kwargs)

        def observed_rmtree(path):
            removed.append((Path(path), sorted(p.name for p in Path(path).rglob('*'))))
            real_rmtree(path)

        with tempfile.TemporaryDirectory(prefix='workstation-cache-') as directory:
            base = Path(directory)
            shutil.copytree(REPOSITORIES / 'b2', base / 'b2')
            cache = base / 'cache'
            cache.mkdir(mode=0o777)
            cache.chmod(0o777)
            manager = object.__new__(server.Manager)
            manager.host = 'ryze'
            manager.credentials = {'b2': {'RESTIC_REPOSITORY': str(base / 'b2'),
                                          'RESTIC_PASSWORD': 'disposable-test-password'}}
            env = {server.CACHE_ENV: str(cache)}
            self.assertEqual(server.cache_guard(env), cache)
            log = io.StringIO()
            with patch.dict(os.environ, env), patch.object(server.subprocess, 'Popen', fixture_restic), \
                    patch.object(server.shutil, 'rmtree', observed_rmtree), patch.object(server.sys, 'stderr', log):
                self.assertEqual(manager.run('b2', 'snapshots', '--json'), [])
                self.assertEqual(list(cache.iterdir()), [])
                self.assertEqual(manager.run('b2', 'snapshots', '--json'), [])
                manager.credentials['b2']['RESTIC_REPOSITORY'] = str(base / 'absent')
                with self.assertRaises(subprocess.CalledProcessError):
                    manager.run('b2', 'snapshots', '--json')
            # Each command populated a distinct directory, removed even on failure.
            self.assertEqual([path.parent for path, _ in removed[:2]], [cache, cache])
            self.assertNotEqual(removed[0][0], removed[1][0])
            self.assertIn('index', removed[0][1])
            self.assertEqual(list(cache.iterdir()), [])
            self.assertEqual(server.cache_guard(env), cache)
            sizes = [json.loads(line).get('cache_bytes') for line in log.getvalue().splitlines()
                     if line.startswith('{') and '"event": "complete"' in line]
            self.assertTrue(sizes[:2] and all(size > 0 for size in sizes[:2]))


@unittest.skipUnless(Path(RESTIC).is_file(), 'set WORKSTATION_RESTIC to checksum-verified Restic 0.20.0')
class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='workstation-fixture-')
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.home = self.base / 'home'
        (self.home / 'Documents').mkdir(parents=True)
        (self.home / 'Dropbox').mkdir()
        (self.home / 'Documents/report').write_bytes(b'a' * 4096)
        (self.home / 'Documents/report').chmod(0o750)
        (self.home / 'Dropbox/ccs.kdbx').write_bytes(client.KDBX + b'\0' * 102400)
        (self.home / '.hidden').write_text('state')
        (self.home / 'link').symlink_to('Documents/report')
        self.contract = {'hostname': 'ryze', 'contract': 'workstation-ryze-v1',
                         'source_roots': [str(self.home)], 'manifest': str(self.home / client.MANIFEST),
                         'exclusion_sha256': 'fixture', 'floors': {'': {'files': 3, 'bytes': 100000},
                         'Documents/': {'files': 1, 'bytes': 1}}, 'kdbx_minimum_bytes': 102400}
        self.manager = FixtureManager(self)
        # Empty NAS/B2 pair with low-cost scrypt keys; see fixtures/make-workstation-repositories.py.
        for destination in ('nas', 'b2'):
            shutil.copytree(REPOSITORIES / destination, self.base / destination)

    def snapshot(self, when=None, omit=None, churn=None):
        records, _ = client.inventory(self.home, ['.cache'])
        client.atomic(self.home / client.MANIFEST, {'contract': self.contract['contract'],
            'exclusion_sha256': 'fixture', 'records': records, 'measured': client.totals(records)})
        if churn:
            churn()
        args = ['backup', '--json', '--host', 'ryze']
        if when:
            args += ['--time', when]
        if omit:
            args += ['--exclude', str(self.home / omit)]
        output = self.manager.run('nas', *args, self.home, raw=True)
        return next(json.loads(line)['snapshot_id'] for line in output.splitlines()
                    if json.loads(line).get('message_type') == 'summary')

    def test_file_provider_dropbox_is_validated_and_copied(self):
        target = self.home / 'Library/CloudStorage/Dropbox'
        target.parent.mkdir(parents=True)
        (self.home / 'Dropbox').rename(target)
        (self.home / 'Dropbox').symlink_to(target)
        self.contract['kdbx_path'] = 'Library/CloudStorage/Dropbox/ccs.kdbx'
        sid = self.snapshot()
        self.manager.copy()
        self.assertIn(sid, self.manager.state['copies'])
        self.contract['kdbx_path'] = 'Dropbox/ccs.kdbx'
        with self.assertRaisesRegex(ValueError, 'path differs'):
            records, _ = client.inventory(self.home, [])
            client.check_floors(records, self.contract)
        with self.assertRaisesRegex(ValueError, 'missing from scope'):
            client.inventory(self.home, ['Library/CloudStorage/Dropbox/ccs.kdbx'])

    def test_round_trip_copy_exact_ids(self):
        attribute = 'user.workstation-test' if sys.platform != 'darwin' else 'com.worm.workstation-test'
        os.setxattr(self.home / '.hidden', attribute, b'metadata fixture')
        sid = self.snapshot()
        self.manager.copy()
        self.assertIn(sid, self.manager.state['accepted'])
        target = self.manager.state['copies'][sid]
        self.assertIn(target, self.manager.listing('b2'))
        self.assertEqual(self.manager.state['holds'], {})
        output = self.manager.run('b2', 'dump', target, str(self.home / '.hidden'), raw=True)
        self.assertEqual(output, b'state')
        restored = self.base / 'restore-scratch'
        restored.mkdir(mode=0o700)
        credentials = self.base / 'recovery-credentials.json'
        credentials.write_text(json.dumps(self.manager.credentials['b2']))
        credentials.chmod(0o600)
        result = subprocess.run([sys.executable, str(ROOT / 'runbooks/backups/workstation-restore.py'),
            '--snapshot', target, '--destination', 'b2', '--credentials', str(credentials),
            '--scratch-parent', str(restored), '--restic', RESTIC,
            '--metadata-path', str(self.home / '.hidden'),
            '--symlink-path', str(self.home / 'link')], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        restored_home = next(restored.glob('workstation-restore-*/home'))
        report = json.loads((restored_home.parent / 'restore-evidence.json').read_text())
        durations = report['phase_durations_seconds']
        for phase_name in ('snapshot-discovery', 'restore-content-verification', 'snapshot-listing', 'listing-decode', 'metadata'):
            self.assertIn(phase_name, durations)
        self.assertGreaterEqual(report['elapsed_seconds'], sum(durations[name] for name in
            ('snapshot-discovery', 'restore-content-verification', 'snapshot-listing', 'listing-decode', 'metadata')))
        self.assertEqual((restored_home / '.hidden').read_text(), 'state')
        self.assertEqual(os.readlink(restored_home / 'link'), 'Documents/report')
        self.assertEqual((restored_home / 'Documents/report').stat().st_mode & 0o777, 0o750)
        self.assertEqual((restored_home / 'Documents/report').stat().st_mtime_ns,
                         (self.home / 'Documents/report').stat().st_mtime_ns)

    def test_omitted_file_is_held(self):
        sid = self.snapshot(omit='.hidden')
        self.manager.validate()
        self.assertNotIn(sid, self.manager.state['accepted'])
        self.assertIn('nas:' + sid, self.manager.state['holds'])

    def test_enrollment_metrics_begin_at_first_seed(self):
        metrics = self.base / 'metrics'
        metrics.mkdir()
        self.manager.root = self.base
        def emitted():
            with patch.object(server, 'Path', lambda p: metrics if p == '/metrics' else Path(p)):
                self.manager.metrics()
            rows = (metrics / 'restic-workstation-ryze.prom').read_text().splitlines()
            return {row.split('{')[0]: float(row.split()[-1]) for row in rows if 'destination' not in row}
        unseeded = emitted()
        self.assertEqual(unseeded['homelab_workstation_enrolled'], 0)
        self.assertEqual(unseeded['homelab_workstation_enrollment_timestamp_seconds'], 0)
        held = self.snapshot(omit='.hidden')
        self.manager.validate()
        self.assertIn('nas:' + held, self.manager.state['holds'])
        self.assertEqual(emitted()['homelab_workstation_enrolled'], 1)
        self.manager.reject(held, 'fixture omitted a required file', 'nas')
        sid = self.snapshot()
        self.manager.validate()
        seeded = emitted()
        self.assertEqual(seeded['homelab_workstation_enrolled'], 1)
        self.assertEqual(seeded['homelab_workstation_enrollment_timestamp_seconds'],
                         self.manager.state['accepted'][sid]['time'])

    def test_contract_drift_is_held(self):
        sid = self.snapshot()
        self.manager.contracts['workstation-ryze-v1'] = ({**self.contract, 'exclusion_sha256': 'changed'}, ['.cache'], 'fixture')
        self.manager.validate()
        self.assertNotIn(sid, self.manager.state['accepted'])

    def tolerate(self, maximum):
        self.contract['churn_tolerance'] = {'maximum_paths': maximum,
                                            'protected_paths': ['Documents', 'Dropbox/ccs.kdbx']}

    def receipt(self, sid, payload=None, when=None):
        row = self.manager.listing('nas')[sid]
        payload = payload or client.completion_receipt(sid, row['tree'], self.contract)
        args = ['backup', '--json', '--host', 'ryze', '--stdin',
                '--stdin-filename', f'{client.RECEIPT_ROOT}/{sid}.json']
        if when:
            args += ['--time', when]
        output = subprocess.check_output([RESTIC, '--no-cache', *args],
            input=json.dumps(payload).encode(), env={**os.environ, **self.manager.credentials['nas']})
        return next(json.loads(line)['snapshot_id'] for line in output.splitlines()
                    if json.loads(line).get('message_type') == 'summary')

    def test_strict_contract_holds_any_churn(self):
        sid = self.snapshot(churn=lambda: (self.home / '.hidden').write_text('changed state'))
        self.manager.validate()
        self.assertEqual(self.manager.state['holds']['nas:' + sid]['reason'],
                         'manifest does not match actual snapshot listing')

    def test_tolerant_contract_accepts_bounded_churn_with_actual_totals(self):
        self.tolerate(2)
        def churn():
            (self.home / '.hidden').write_text('changed state')
            (self.home / 'new-during-backup').write_text('x' * 10)
        sid = self.snapshot(churn=churn)
        self.receipt(sid)
        self.manager.validate()
        self.assertIn(sid, self.manager.state['accepted'])
        # Measurements come from the snapshot, not the stale manifest.
        records, _ = client.inventory(self.home, ['.cache'])
        self.assertEqual(self.manager.state['accepted'][sid]['measured'][''], client.totals(records))

    def test_tolerant_contract_bounds_count_and_protects_required_content(self):
        self.tolerate(1)
        for reason, churn in (
                ('manifest drift exceeds contract tolerance',
                 lambda: [(self.home / name).write_text('x') for name in ('one', 'two')]),
                ('required content changed during backup',
                 lambda: (self.home / 'Documents/new').write_text('x')),
                ('required content changed during backup',
                 lambda: (self.home / 'Dropbox/ccs.kdbx').write_bytes(client.KDBX + b'\0' * 102500))):
            with self.subTest(reason=reason):
                sid = self.snapshot(churn=churn)
                self.receipt(sid)
                self.manager.validate()
                self.assertEqual(self.manager.state['holds']['nas:' + sid]['reason'], reason)
                self.manager.reject(sid, 'fixture churn', 'nas')

    def test_manifest_totals_must_match_its_records(self):
        self.tolerate(5)
        def forge():
            manifest = client.read_json(self.home / client.MANIFEST)
            manifest['measured']['files'] += 1
            client.atomic(self.home / client.MANIFEST, manifest)
        sid = self.snapshot(churn=forge)
        self.receipt(sid)
        self.manager.validate()
        self.assertEqual(self.manager.state['holds']['nas:' + sid]['reason'], 'manifest totals are inconsistent')

    def client_backup(self, during_backup):
        excludes = self.base / 'excludes'
        excludes.write_text('.cache\n')
        credentials = self.base / 'client-credentials.json'
        credentials.write_text(json.dumps(self.manager.credentials['nas']))
        credentials.chmod(0o600)
        # The fixture manager validates against this same contract object.
        self.contract.update(enrollment_status='released', exclusion_sha256=client.digest(excludes.read_bytes()))
        contract = self.base / 'contract.json'
        contract.write_text(json.dumps(self.contract))
        config = {'host': 'ryze', 'contract': str(contract), 'excludes': str(excludes),
                  'credentials': str(credentials)}
        real = client.restic
        def restic(*args, env=None, input_bytes=None):
            if args and args[0] == '--retry-lock' and 'backup' in args and '--stdin' not in args:
                args = during_backup(list(args))
            return real(*args, env=env, input_bytes=input_bytes)
        state = self.base / 'client-state'
        state.mkdir()
        with patch.object(Path, 'home', return_value=self.home), patch.object(client, 'restic', restic), \
                patch.dict(os.environ, {'WORKSTATION_RESTIC': RESTIC}), patch.object(client, 'CLOCK_SLACK', 0):
            return client.backup(config, state)

    def test_client_accepts_explained_churn(self):
        self.tolerate(5)
        def during_backup(args):
            time.sleep(0.05)
            (self.home / '.hidden').write_text('changed during backup')
            (self.home / 'link').unlink()
            return args
        sid = self.client_backup(during_backup)
        self.manager.validate()
        self.assertIn(sid, self.manager.state['accepted'])

    def test_client_rejects_unexplained_omission(self):
        self.tolerate(5)
        (self.home / 'spare').write_text('keeps actual totals above the released floor')
        time.sleep(0.05)
        def during_backup(args):
            # Restic silently skips an unchanged file: the manifest has it, the snapshot does not.
            return args[:-1] + ['--exclude', str(self.home / '.hidden'), args[-1]]
        with self.assertRaisesRegex(ValueError, "1 paths not changed during backup, first '.hidden'"):
            self.client_backup(during_backup)
        sid, = self.manager.listing('nas')
        # This passes independent content checks; the missing completion is the
        # only reason the server must not accept/copy it or advance freshness.
        self.manager.content('nas', self.manager.listing('nas')[sid])
        self.assertEqual(self.manager.receipts, {})
        for operation in (self.manager.copy, self.manager.prune, self.manager.check):
            with self.assertRaisesRegex(ValueError, 'unresolved validation holds'):
                operation()
        self.assertEqual(self.manager.state['accepted'], {})
        self.assertEqual(self.manager.state['copies'], {})
        self.assertEqual(self.manager.state['highwater'], 0)
        self.assertEqual(self.manager.state['holds']['nas:' + sid]['reason'], 'client-validation-incomplete')

    def test_client_excludes_rule_match_created_after_inventory(self):
        self.tolerate(5)
        def during_backup(args):
            # No inventory omission names this path; only the rule keeps it out.
            (self.home / '.cache').mkdir()
            (self.home / '.cache/late').write_text('created during backup')
            return args
        sid = self.client_backup(during_backup)
        self.manager.validate()
        self.assertIn(sid, self.manager.state['accepted'])
        self.assertFalse(self.manager.state['holds'])

    def test_client_rejects_excluded_content_in_snapshot(self):
        self.tolerate(5)
        def during_backup(args):
            (self.home / '.cache').mkdir()
            (self.home / '.cache/late').write_text('created during backup')
            return args
        # Without the rules Restic archives the late path as ordinary churn.
        with patch.object(client, 'restic_excludes', lambda home, rules, omissions: omissions):
            with self.assertRaisesRegex(ValueError, "contains 2 excluded paths, first '.cache'"):
                self.client_backup(during_backup)
        self.manager.validate()
        self.assertEqual(self.manager.receipts, {})
        self.assertEqual(next(iter(self.manager.state['holds'].values()))['reason'],
                         'excluded content leaked into snapshot')

    def test_restic_excludes_match_contract_rules(self):
        rules = ['only-file:Dropbox/ccs.kdbx', 'only-file:Library/Cloud/Dropbox/ccs.kdbx',
                 '.cache', '*.iso', 'node_modules', '.cargo/registry', '.claude/projects/*/*.jsonl',
                 'Library/[0-9A-F][0-9A-F]-[!a-z]/tomb', 'Safe Browsing/data', 'pre$HOME',
                 'back\\slash', 'open[bracket', '!bang', 'deep/**/leaf', '[]x]y', '[^a]z']
        for name in ('.cache/a', 'Documents/disk.iso', 'Documents/disk.iso.txt', 'src/node_modules/m',
                     '.cargo/registry/x', '.cargo/bin/x', 'src/.cargo/registry/keep',
                     '.claude/projects/p/s.jsonl', '.claude/projects/p/memory/s.jsonl',
                     '.claude/projects/s.jsonl', 'Dropbox/other', 'Dropbox/sub/f', 'Dropbox/ccs.kdbx.bak',
                     'Library/Cloud/Dropbox/other', 'Library/Cloud/Dropbox/ccs.kdbx',
                     'Library/0F-9/tomb/a', 'Library/0F-q/tomb/a', 'Library/0f-9/tomb/a',
                     'Safe Browsing/data/a', 'x/Safe Browsing/data/a',
                     'pre$HOME/a', 'pre/a', 'back\\slash/a', 'backslash/a', 'open[bracket/a',
                     '!bang/a', 'bang/a', 'deep/one/leaf/a', 'deep/one/two/leaf/a', 'deep/leaf/a',
                     ']y/a', 'xy/a', 'ay/a', '^z/a', 'az/a', 'bz/a', 'sub/.cache/a', 'sub/plain'):
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('x')
        expected, _ = client.inventory(self.home, rules)
        skip = self.base / 'restic-excludes'
        skip.write_text('\n'.join(client.restic_excludes(self.home, rules, [])) + '\n')
        self.manager.run('nas', 'backup', '--json', '--host', 'ryze', '--exclude-file', skip, self.home, raw=True)
        sid, = self.manager.listing('nas')
        nodes = [json.loads(line) for line in self.manager.run('nas', 'ls', '--json', sid, raw=True).splitlines()]
        actual = client.snapshot_records(nodes, str(self.home), str(self.home / client.MANIFEST))
        self.assertEqual(set(actual), set(expected))
        for kept in ('Dropbox/ccs.kdbx', 'src/.cargo/registry/keep', 'Library/0f-9/tomb/a', 'deep/one/two/leaf/a'):
            self.assertIn(kept, actual)
        for dropped in ('Library/Cloud/Dropbox/ccs.kdbx.bak', 'Dropbox/other', 'Library/0F-9/tomb', 'deep/one/leaf'):
            self.assertNotIn(dropped, actual)

    def test_receipt_required_even_without_drift_and_late_completion_recovers(self):
        self.tolerate(5)
        sid = self.snapshot()
        self.manager.validate()
        self.assertEqual(self.manager.state['holds']['nas:' + sid]['reason'], 'client-validation-incomplete')
        receipt = self.receipt(sid)
        self.manager.copy()
        self.assertFalse(self.manager.state['holds'])
        self.assertEqual(set(self.manager.state['accepted']), {sid})
        self.assertEqual(self.manager.state['accepted'][sid]['client_completion']['receipt_ids'], [receipt])
        self.assertEqual(len(self.manager.listing('b2')), 1)

    def test_receipt_identity_cannot_be_replayed(self):
        self.tolerate(5)
        sid = self.snapshot()
        row = self.manager.listing('nas')[sid]
        for field, value in [('snapshot_id', 'a' * 64), ('tree', 'b' * 64),
                             ('contract', 'workstation-ryze-v999'), ('exclusion_sha256', 'wrong'),
                             ('client_validation', 'failed')]:
            with self.subTest(field=field):
                payload = client.completion_receipt(sid, row['tree'], self.contract)
                payload[field] = value
                receipt = self.receipt(sid, payload)
                self.manager.validate()
                self.assertNotIn(sid, self.manager.state['accepted'])
                self.assertEqual(self.manager.state['holds']['nas:' + sid]['reason'],
                                 'client completion receipt identity mismatch')
                self.manager.run('nas', 'forget', receipt, raw=True)

    def test_receipt_upload_failure_does_not_complete_backup(self):
        self.tolerate(5)
        with patch.object(client, 'publish_receipt', side_effect=subprocess.CalledProcessError(1, 'receipt')):
            with self.assertRaises(subprocess.CalledProcessError):
                self.client_backup(lambda args: args)
        self.manager.validate()
        self.assertFalse(self.manager.state['accepted'])
        self.assertEqual(next(iter(self.manager.state['holds'].values()))['reason'],
                         'client-validation-incomplete')

    def test_oversized_receipt_is_not_dumped_or_accepted(self):
        self.tolerate(5)
        sid = self.snapshot()
        receipt = self.receipt(sid, {'padding': 'x' * 4096})
        self.manager.commands.clear()
        self.manager.validate()
        self.assertFalse(self.manager.state['accepted'])
        self.assertEqual(self.manager.state['holds']['nas:' + sid]['reason'],
                         'invalid client completion receipt')
        self.assertFalse(any(args[:2] == ('dump', receipt) for _, args in self.manager.commands))

    def test_receipts_do_not_anchor_retention_and_cleanup_is_resumable(self):
        self.tolerate(5)
        sid = self.snapshot()
        before = self.manager.candidates('nas')
        receipt = self.receipt(sid, when='2099-01-01 12:00:00')
        self.assertEqual(self.manager.candidates('nas'), before)
        self.manager.copy()
        self.assertEqual(set(self.manager.state['accepted']), {sid})
        self.assertNotIn(receipt, self.manager.listing('nas'))
        original_run = self.manager.run
        def interrupt_cleanup(destination, *args, **kwargs):
            if args[0] == 'forget' and args[-1] == receipt:
                raise ValueError('interrupted receipt cleanup')
            return original_run(destination, *args, **kwargs)
        with patch.object(server, 'mount_guard'), patch.object(self.manager, 'candidates',
                side_effect=lambda destination: [sid] if destination == 'nas' else []), \
                patch.object(self.manager, 'run', side_effect=interrupt_cleanup):
            with self.assertRaisesRegex(ValueError, 'interrupted receipt cleanup'):
                self.manager.prune()
        self.assertNotIn(sid, self.manager.listing('nas'))
        self.assertTrue(self.manager.state['recount_required'])
        with patch.object(server, 'mount_guard'), patch.object(self.manager, 'candidates', return_value=[]):
            self.manager.prune()
        all_nas = self.manager.run('nas', 'snapshots', '--json')
        self.assertNotIn(receipt, {row['id'] for row in all_nas})
        self.assertTrue(self.manager.listing('b2'))
        self.assertFalse(self.manager.state['recount_required'])

    def test_unreleased_contract_name_is_held(self):
        self.contract['contract'] = 'workstation-ryze-v2'
        sid = self.snapshot()
        self.manager.validate()
        self.assertEqual(self.manager.state['holds']['nas:' + sid]['reason'], 'manifest contract drift')

    def add_version(self, number, rules=('.cache',)):
        contract = {**self.contract, 'contract': f'workstation-ryze-v{number}'}
        self.manager.contracts[contract['contract']] = (contract, list(rules), 'fixture')
        return contract

    def test_contract_upgrade_starts_baseline_and_downgrade_is_held(self):
        first = self.snapshot()
        self.manager.state['baseline'] = [{'': {'files': 100, 'bytes': 10000000},
                                          'Documents/': {'files': 10, 'bytes': 40000}}] * 7
        self.manager.validate()
        self.manager.reject(first, 'fixture shrink against synthetic baseline', 'nas')
        self.contract = self.add_version(2)
        upgraded = self.snapshot()
        self.manager.validate()
        # The same smaller scope is not a shrink under a newly released version.
        self.assertIn(upgraded, self.manager.state['accepted'])
        self.assertEqual(self.manager.state['accepted'][upgraded]['contract'], 'workstation-ryze-v2')
        self.assertEqual(self.manager.state['contract'], 'workstation-ryze-v2')
        self.assertEqual(self.manager.state['generation'], 2)
        self.assertEqual(len(self.manager.state['baseline']), 1)
        self.assertEqual(self.manager.state['resolutions'][upgraded]['action'], 'contract-transition')
        self.contract = self.manager.contracts['workstation-ryze-v1'][0]
        downgraded = self.snapshot()
        self.manager.validate()
        self.assertEqual(self.manager.state['holds']['nas:' + downgraded]['reason'], 'contract-downgrade')
        self.assertEqual(self.manager.state['contract'], 'workstation-ryze-v2')

    def test_each_version_applies_its_own_exclusions(self):
        (self.home / 'volatile').mkdir()
        (self.home / 'volatile/state').write_text('churn')
        v1 = self.snapshot()
        self.manager.validate()
        self.assertIn(v1, self.manager.state['accepted'])
        # v2 excludes the path v1 kept; a v2-labelled snapshot that still carries it leaks.
        self.contract = self.add_version(2, ('.cache', 'volatile'))
        leaked = self.snapshot()
        self.manager.validate()
        self.assertEqual(self.manager.state['holds']['nas:' + leaked]['reason'],
                         'excluded content leaked into snapshot')

    def test_future_clock_is_held(self):
        sid = self.snapshot('2099-01-01 12:00:00')
        self.manager.validate()
        self.assertEqual(self.manager.state['holds']['nas:' + sid]['reason'], 'snapshot-time-invalid')
        self.assertEqual(self.manager.state['highwater'], 0)

    def test_backdated_clock_is_held(self):
        sid = self.snapshot('2020-01-01 12:00:00')
        self.manager.state['highwater'] = time.time()
        self.manager.validate()
        self.assertEqual(self.manager.state['holds']['nas:' + sid]['reason'], 'snapshot-time-invalid')

    def test_shrink_acceptance_starts_new_generation(self):
        sid = self.snapshot()
        self.manager.state['baseline'] = [{'': {'files': 100, 'bytes': 10000000},
                                          'Documents/': {'files': 10, 'bytes': 40000}}] * 7
        self.manager.validate()
        self.assertEqual(self.manager.state['holds']['nas:' + sid]['reason'], 'shrink')
        self.manager.validate(accept_shrink=sid)
        self.assertIn(sid, self.manager.state['accepted'])
        self.assertEqual(self.manager.state['generation'], 2)
        self.assertEqual(len(self.manager.state['baseline']), 1)

    def test_copy_accepted_snapshot_without_inventory_rescan(self):
        sid = self.snapshot()
        self.manager.validate()
        self.manager.commands.clear()
        with patch.object(self.manager, 'content', side_effect=AssertionError('unexpected rescan')):
            self.manager.copy()
        target = self.manager.state['copies'][sid]
        self.assertTrue(self.manager.same_snapshot(self.manager.listing('nas')[sid],
                                                   self.manager.listing('b2')[target]))
        self.assertTrue(self.manager.state['copy_success'])
        self.assertFalse(any(args[0] in ('ls', 'dump') for _, args in self.manager.commands))

    def test_failed_transfer_stays_pending_until_identity_recovery(self):
        sid = self.snapshot()
        self.manager.validate()
        original_run = self.manager.run
        def interrupt_transfer(destination, *args, **kwargs):
            result = original_run(destination, *args, **kwargs)
            if args[0] == 'copy':
                raise subprocess.CalledProcessError(1, args)
            return result
        with patch.object(self.manager, 'run', side_effect=interrupt_transfer):
            with self.assertRaises(subprocess.CalledProcessError):
                self.manager.copy()
        self.assertEqual(self.manager.state['pending'], [sid])
        self.assertEqual(self.manager.state['copies'], {})
        self.assertEqual(self.manager.state['copy_success'], 0)
        with patch.object(self.manager, 'content', side_effect=AssertionError('unexpected rescan')):
            self.manager.copy()
        self.assertEqual(self.manager.state['pending'], [])
        self.assertIn(sid, self.manager.state['copies'])

    def test_interrupted_copy_recovers_from_identity_without_rescan(self):
        sid = self.snapshot()
        self.manager.validate()
        self.manager.state['pending'] = [sid]
        self.manager.run('b2', 'copy', '--from-repo', self.base / 'nas', sid, raw=True,
                         extra_env={'RESTIC_FROM_PASSWORD': 'disposable-test-password'})
        with patch.object(self.manager, 'content', side_effect=AssertionError('unexpected rescan')):
            self.manager.copy()
        self.assertEqual(self.manager.state['pending'], [])
        self.assertIn(sid, self.manager.state['copies'])

    def test_forged_original_is_not_authority(self):
        source = {'tree': 'a', 'hostname': 'ryze', 'paths': ['/home/c'], 'time': 'today', 'id': 'source'}
        forged = {**source, 'tree': 'different', 'original': 'source'}
        self.assertFalse(self.manager.same_snapshot(source, forged))

    def test_hold_rejection_is_resumable(self):
        sid = self.snapshot(omit='.hidden')
        self.manager.validate()
        self.manager.reject(sid, 'fixture omission', 'nas')
        self.manager.reject(sid, 'fixture retry', 'nas')
        self.assertNotIn(sid, self.manager.listing('nas'))
        self.assertFalse(self.manager.state['holds'])
        for destination, args in self.manager.commands:
            if args and args[0] == 'forget':
                self.assertEqual(args[-1], sid)

    def test_b2_rejection_cannot_reject_same_id_in_nas(self):
        sid = self.snapshot()
        self.manager.state['rejected']['b2:' + sid] = {'reason': 'destination-only fixture'}
        self.manager.validate()
        self.assertIn(sid, self.manager.state['accepted'])

    def test_missing_b2_blocks_nas_deletion(self):
        sid = self.snapshot()
        self.manager.validate()
        with patch.object(self.manager, 'candidates', return_value=[sid]):
            with self.assertRaisesRegex(ValueError, 'physically present'):
                self.manager.prune()
        self.assertIn(sid, self.manager.listing('nas'))

    def test_restart_failure_does_not_advance_prune_success(self):
        self.snapshot()
        self.manager.copy()
        with patch.object(self.manager, 'restart', side_effect=ValueError('restart fixture')):
            with self.assertRaisesRegex(ValueError, 'restart fixture'):
                self.manager.prune()
        self.assertEqual(self.manager.state['prune_success'], 0)
        self.assertTrue(self.manager.state['recount_required'])

    def test_permission_error_aborts_inventory(self):
        with patch('os.scandir', side_effect=PermissionError('fixture')):
            with self.assertRaises(PermissionError):
                client.inventory(self.home, [])


class RestoreSymlinkTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='restore-links-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.home = self.base / 'home'
        self.home.mkdir()
        self.source = Path('/source/home')
        self.rows = [{'paths': [str(self.source)], 'hostname': 'fixture'}]
        self.listing = []
        self.targets = {'relative': '../missing', 'absolute': '/missing/target', 'ordinary': 'other'}
        for name, target in self.targets.items():
            path = self.home / name
            path.symlink_to(target)
            info = path.lstat()
            self.listing.append({'path': str(self.source / name), 'type': 'symlink',
                                 'uid': info.st_uid, 'gid': info.st_gid})
        self.args = SimpleNamespace(source_root=None, hostname=None, snapshot='a' * 64,
            symlink_path=[], metadata_path=[], destination='nas', verify_only=True,
            content_reference=None)
        self.calls = []

    def restic(self, *values):
        self.calls.append(values)
        return json.dumps({'nodes': [{'name': name, 'linktarget': target}
                                    for name, target in self.targets.items()]})

    def verify(self):
        with patch('sys.stdout', new=io.StringIO()):
            return restore_helper.verify(self.args, self.rows, self.listing,
                self.home, self.restic, self.base / 'verification.log')

    def test_presence_only_does_not_fetch_trees(self):
        report = self.verify()
        self.assertEqual(self.calls, [])
        self.assertEqual(report['symlink_presence_count'], 3)
        self.assertEqual(report['symlink_target_samples'], [])
        self.assertEqual(report['symlink_target_scope'], 'selected_paths')

    def test_selected_relative_absolute_and_duplicate_share_tree(self):
        self.args.symlink_path = [str(self.source / n) for n in ('relative', 'absolute', 'relative')]
        report = self.verify()
        self.assertEqual(len(report['symlink_target_samples']), 2)
        self.assertEqual(self.calls, [('cat', 'tree', self.args.snapshot + ':' + str(self.source))])

    def test_wrong_selected_target_fails_but_unselected_is_presence_only(self):
        path = self.home / 'ordinary'
        path.unlink()
        path.symlink_to('wrong')
        self.verify()
        self.args.symlink_path = [str(self.source / 'ordinary')]
        with self.assertRaisesRegex(ValueError, 'symlink target mismatch'):
            self.verify()

    def test_replacing_unselected_symlink_with_file_fails(self):
        path = self.home / 'ordinary'
        path.unlink()
        path.write_text('wrong type')
        with self.assertRaisesRegex(ValueError, 'symlink type mismatch'):
            self.verify()

    def test_missing_unselected_symlink_fails(self):
        (self.home / 'ordinary').unlink()
        with self.assertRaises(FileNotFoundError):
            self.verify()

    def test_invalid_samples_fail_without_tree_reads(self):
        for selected in ('relative', '/source/home/../outside', '/source/home-other/link',
                         '/source/home//relative', '/source/home', '/source/home/absent'):
            with self.subTest(selected=selected):
                self.args.symlink_path = [selected]
                with self.assertRaises(ValueError):
                    self.verify()
        self.assertEqual(self.calls, [])


class ScopeTests(unittest.TestCase):
    def test_mac_excludes_mobile_documents_but_preserves_required_scope(self):
        mac = client.patterns(ROOT / 'host/m5c/etc/workstation-backup/excludes')
        root = 'Library/Mobile Documents'
        for path in (root, root + '/com~apple~notes/Documents',
                     root + '/com~apple~Keynote/presentation.key',
                     root + '/com~apple~mail/Data/signatures'):
            self.assertTrue(client.excluded(path, mac))
        for path in ('Documents/report', 'Library/CloudStorage/Dropbox/ccs.kdbx',
                     'Library/Safari/Bookmarks.plist',
                     'Library/Preferences/com.apple.Safari.plist',
                     'Library/Mobile Documents-other/data'):
            self.assertFalse(client.excluded(path, mac))

    def test_directory_eintr_retries_open_and_iteration(self):
        from contextlib import contextmanager
        @contextmanager
        def interrupted_listing():
            def entries():
                yield SimpleNamespace(name='partial')
                raise InterruptedError(4, 'interrupted')
            yield entries()
        @contextmanager
        def good_listing():
            yield [SimpleNamespace(name='complete')]
        with patch.object(client.os, 'scandir', side_effect=[
                InterruptedError(4, 'interrupted'), interrupted_listing(), good_listing()]) as scan, \
                patch.object(client.time, 'sleep') as sleep:
            with client.directory_entries('/fixture') as entries:
                self.assertEqual([entry.name for entry in entries], ['complete'])
            self.assertEqual(scan.call_count, 3)
            self.assertEqual(sleep.call_count, 2)

    def test_directory_retry_exhaustion_and_other_errors_fail_closed(self):
        for error, attempts in ((InterruptedError(4, 'interrupted'), 3),
                                (PermissionError(13, 'denied'), 1),
                                (OSError(11, 'deadlock'), 1)):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                excludes = home / 'excludes'
                excludes.write_text('')
                output = home / 'measurement.json'
                with patch.object(client.os, 'scandir', side_effect=error) as scan, \
                        patch.object(client.time, 'sleep'):
                    with self.assertRaises(OSError) as caught:
                        client.enroll(SimpleNamespace(home=home, excludes=excludes,
                                                      output=output, host='m5c'))
                self.assertEqual(scan.call_count, attempts)
                self.assertEqual(caught.exception.errno, error.errno)
                if attempts == 3:
                    self.assertEqual(caught.exception.filename, str(home))
                self.assertFalse(output.exists())

    def test_mac_excludes_only_approved_control_center_preferences(self):
        mac = client.patterns(ROOT / 'host/m5c/etc/workstation-backup/excludes')
        root = 'Library/Group Containers/group.com.apple.secure-control-center-preferences/Library/Preferences/'
        self.assertTrue(client.excluded(root + 'group.com.apple.secure-control-center-preferences.av.plist', mac))
        self.assertFalse(client.excluded(root + 'other.plist', mac))

    def test_mac_excludes_corespeech_compilation_cache_only(self):
        mac = client.patterns(ROOT / 'host/m5c/etc/workstation-backup/excludes')
        root = 'Library/Group Containers/group.com.apple.CoreSpeech/'
        self.assertTrue(client.excluded(root + 'Caches/onDeviceCompilationCaches', mac))
        self.assertTrue(client.excluded(root + 'Caches/onDeviceCompilationCaches/secondPassChecker/model.bnnsir', mac))
        self.assertFalse(client.excluded(root + 'Library/Preferences/settings.plist', mac))
        self.assertFalse(client.excluded('Library/Group Containers/other/data', mac))

    def test_mac_excludes_only_reviewed_google_updater_statistics(self):
        mac = client.patterns(ROOT / 'host/m5c/etc/workstation-backup/excludes')
        root = 'Library/Google/GoogleSoftwareUpdate/Stats/'
        self.assertTrue(client.excluded(root + 'Keystone.stats', mac))
        self.assertFalse(client.excluded(root + 'other', mac))
        self.assertFalse(client.excluded('Library/Application Support/Google/Chrome/Default/Bookmarks', mac))

    def test_mac_excludes_intermittently_unreadable_system_state(self):
        mac = client.patterns(ROOT / 'host/m5c/etc/workstation-backup/excludes')
        self.assertTrue(client.excluded('Library/Biome/streams/restricted/Safari.PageLoad/local/753075578992595', mac))
        self.assertTrue(client.excluded('Library/Biome/streams/public/App.InFocus/local/1', mac))
        self.assertTrue(client.excluded('Library/DuetExpertCenter/_ATXAppLaunchLocation', mac))
        self.assertTrue(client.excluded('Library/DuetExpertCenter/ModeCaches/apps_DND', mac))
        self.assertFalse(client.excluded('Library/Application Support/Biome/state', mac))
        self.assertFalse(client.excluded('Library/Duet/state', mac))
        containers = 'Library/Daemon Containers/'
        instance = containers + '6922DF6D-28B1-46F0-ABBD-CA00C7524299/'
        self.assertTrue(client.excluded(instance + 'Data/com.apple.milod/milo.db-wal', mac))
        self.assertFalse(client.excluded(instance + '.com.apple.containermanagerd.metadata.plist', mac))
        self.assertFalse(client.excluded(containers + '1416CC3E-B51F-41FB-8FA2-5BA8CB303FCD/Data/Library/x', mac))

    def test_mac_google_drive_is_delegated_to_ryze(self):
        mac = client.patterns(ROOT / 'host/m5c/etc/workstation-backup/excludes')
        linux = client.patterns(ROOT / 'host/ryze/etc/workstation-backup/excludes')
        root = 'Library/CloudStorage/GoogleDrive-sanderscharlie@gmail.com'
        for path in (root, root + '/.Encrypted', root + '/Documents/report'):
            self.assertTrue(client.excluded(path, mac))
            self.assertFalse(client.excluded(path, linux))
        self.assertFalse(client.excluded('Library/CloudStorage/GoogleDrive-other@example.com/file', mac))
        self.assertFalse(client.excluded('Documents/report', mac))

    def test_mac_dropbox_only_keeps_database(self):
        mac = client.patterns(ROOT / 'host/m5c/etc/workstation-backup/excludes')
        linux = client.patterns(ROOT / 'host/ryze/etc/workstation-backup/excludes')
        for root in ('Dropbox', 'Library/CloudStorage/Dropbox'):
            self.assertFalse(client.excluded(root, mac))
            self.assertFalse(client.excluded(root + '/ccs.kdbx', mac))
            self.assertTrue(client.excluded(root + '/other.txt', mac))
            self.assertTrue(client.excluded(root + '/Documents', mac))
            self.assertTrue(client.excluded(root + '/Documents/report', mac))
        self.assertFalse(client.excluded('Dropbox/other.txt', linux))
        self.assertFalse(client.excluded('Documents/report', mac))
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / 'Documents').mkdir()
            (home / 'Documents/report').write_text('keep')
            target = home / 'Library/CloudStorage/Dropbox'
            target.mkdir(parents=True)
            (home / 'Dropbox').symlink_to(target)
            (target / 'ccs.kdbx').write_bytes(client.KDBX + b'0' * 102400)
            os.mkfifo(target / 'excluded-runtime')
            records, omissions = client.inventory(home, mac)
            self.assertIn('Library/CloudStorage/Dropbox/ccs.kdbx', records)
            self.assertIn(str(target / 'excluded-runtime'), omissions)
            self.assertEqual(records['Dropbox']['type'], 'symlink')

    def test_read_error_names_file_and_does_not_write_measurement(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            home.mkdir()
            source = home / 'unreadable'
            source.touch()
            excludes = Path(directory) / 'excludes'
            excludes.write_text('')
            output = Path(directory) / 'measurement.json'
            failure = OSError(11, 'Resource deadlock avoided')
            real_open = Path.open

            def failing_open(path, *args, **kwargs):
                if path == source:
                    class Unreadable(io.BytesIO):
                        def read(self, *args):
                            raise failure
                    return Unreadable()
                return real_open(path, *args, **kwargs)

            with patch.object(Path, 'open', failing_open):
                with self.assertRaises(OSError) as caught:
                    client.enroll(SimpleNamespace(home=home, excludes=excludes,
                                                  output=output, host='m5c'))
            self.assertEqual(caught.exception.errno, 11)
            self.assertEqual(caught.exception.filename, str(source))
            self.assertIn('Resource deadlock avoided', str(caught.exception))
            self.assertIs(caught.exception.__cause__, failure)
            self.assertFalse(output.exists())

    def test_dropbox_alias_cannot_escape_or_use_symlink_ancestors(self):
        records = {'Dropbox': {'type': 'symlink'}, 'Library': {'type': 'dir'},
                   'Library/CloudStorage': {'type': 'dir'},
                   'Library/CloudStorage/Dropbox': {'type': 'dir'},
                   'Library/CloudStorage/Dropbox/ccs.kdbx': {'type': 'file', 'size': 102400}}
        self.assertEqual(client.database_path(records, '/Users/test'),
                         'Library/CloudStorage/Dropbox/ccs.kdbx')
        records['Library'] = {'type': 'symlink'}
        with self.assertRaisesRegex(ValueError, 'ancestors'):
            client.database_path(records, '/Users/test')

    def test_symlink_target_drift_is_not_global(self):
        expected = {'link': {'type': 'symlink', 'linktarget': 'before'}}
        actual = {'link': {'type': 'symlink'}}
        self.assertEqual(client.drift(expected, actual), [])
        self.assertEqual(client.drift(expected, {'link': {'type': 'file', 'size': 1}}), ['link'])

    def test_released_contracts_are_immutable_and_mirrored(self):
        base = os.environ.get('PR_BASE_SHA') or 'HEAD^'
        if subprocess.run(['git', 'rev-parse', '--verify', base], cwd=ROOT, capture_output=True).returncode == 0:
            changes = subprocess.check_output(['git', 'diff', '--name-only', '--diff-filter=DMRT', base, '--',
                ':(glob)host/*/etc/workstation-backup/workstation-*-v*.*',
                ':(glob)infrastructure/monitoring/workstations/contracts/workstation-*-v*.*',
                ':(glob)runbooks/disaster-recovery/contracts/workstation-*-v*.*'], cwd=ROOT)
            self.assertFalse(changes.strip(), 'released workstation contracts cannot be altered or removed')
        for host in ('ryze', 'm5c'):
            for contract in (ROOT / f'host/{host}/etc/workstation-backup').glob('workstation-*-v*.json'):
                self.assertEqual(contract.read_bytes(), (ROOT / 'infrastructure/monitoring/workstations/contracts' / contract.name).read_bytes())
                self.assertEqual(contract.read_bytes(), (ROOT / 'runbooks/disaster-recovery/contracts' / contract.name).read_bytes())

    def test_partial_backup_does_not_advance_success_and_documents_retry_independently(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config = home / 'config.json'
            config.write_text('{"host":"ryze"}')
            with patch.object(Path, 'home', return_value=home), \
                    patch.object(client, 'backup', side_effect=subprocess.CalledProcessError(3, 'restic')), \
                    patch.object(client.subprocess, 'run') as upload:
                with self.assertRaises(SystemExit):
                    client.daily(SimpleNamespace(config=config))
                upload.assert_called_once()
            state = home / '.local/state/workstation-backup'
            self.assertFalse((state / 'backup.json').exists())
            self.assertTrue((state / 'documents.json').exists())
            with patch.object(Path, 'home', return_value=home), \
                    patch.object(client, 'backup', return_value='a' * 64), \
                    patch.object(client.subprocess, 'run') as upload:
                client.daily(SimpleNamespace(config=config))
                upload.assert_not_called()
            self.assertEqual(client.read_json(state / 'backup.json')['snapshot_id'], 'a' * 64)

    def test_cluster_mirrors_match_canonical_sources(self):
        self.assertEqual((ROOT / 'host/workstations/workstation.py').read_bytes(),
                         (ROOT / 'infrastructure/monitoring/workstations/workstation.py').read_bytes())
        cluster = ROOT / 'infrastructure/monitoring/workstations/contracts'
        mapped = (ROOT / 'infrastructure/monitoring/workstations/kustomization.yaml').read_text()
        for host in ('ryze', 'm5c'):
            released = server.load_contracts(host, cluster)
            for name in released:
                for suffix in ('.json', '.excludes'):
                    self.assertIn(f'{name}{suffix}=contracts/{name}{suffix}', mapped)
                    self.assertEqual((ROOT / f'host/{host}/etc/workstation-backup' / (name + suffix)).read_bytes(),
                                     (cluster / (name + suffix)).read_bytes())
            self.assertEqual(released, server.load_contracts(host, ROOT / f'host/{host}/etc/workstation-backup'))
            self.assertEqual(released, server.load_contracts(host, ROOT / 'runbooks/disaster-recovery/contracts'))

    def test_contract_versions_are_pinned_contiguous_and_complete(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            def release(number, rules, name=None):
                name = name or f'workstation-ryze-v{number}'
                (directory / f'workstation-ryze-v{number}.excludes').write_text(rules)
                (directory / f'workstation-ryze-v{number}.json').write_text(json.dumps({
                    'contract': name, 'hostname': 'ryze', 'enrollment_status': 'released',
                    'source_roots': ['/home/test'], 'manifest': '/home/test/' + client.MANIFEST,
                    'exclusion_sha256': client.digest(rules.encode())}))
            release(1, '.cache\n')
            legacy = {'contract_sha256': server.load_contracts('ryze', directory)['workstation-ryze-v1'][2]}
            release(2, '.cache\nvolatile\n')
            contracts = server.load_contracts('ryze', directory)
            self.assertEqual(contracts['workstation-ryze-v2'][1], ['.cache', 'volatile'])
            server.pin_contracts(legacy, 'ryze', contracts)
            self.assertEqual(set(legacy['contracts']), {'workstation-ryze-v1', 'workstation-ryze-v2'})
            self.assertNotIn('contract_sha256', legacy)
            with self.assertRaisesRegex(ValueError, 'missing'):
                server.pin_contracts(copy.deepcopy(legacy), 'ryze',
                                     {k: v for k, v in contracts.items() if k.endswith('v1')})
            second = directory / 'workstation-ryze-v2.json'
            second.write_text(second.read_text() + ' ')
            with self.assertRaisesRegex(ValueError, 'differs from trusted'):
                server.pin_contracts(legacy, 'ryze', server.load_contracts('ryze', directory))
            (directory / 'workstation-ryze-v2.excludes').write_text('changed\n')
            with self.assertRaisesRegex(ValueError, 'exclusion identity'):
                server.load_contracts('ryze', directory)
            release(2, '.cache\n', name='workstation-ryze-v3')
            with self.assertRaisesRegex(ValueError, 'identity mismatch'):
                server.load_contracts('ryze', directory)
            for suffix in ('.json', '.excludes'):
                (directory / f'workstation-ryze-v2{suffix}').unlink()
            release(3, '.cache\n')
            with self.assertRaisesRegex(ValueError, 'contiguous'):
                server.load_contracts('ryze', directory)

    def test_release_requires_previous_version_and_writes_versioned_exclusions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative in ('runbooks/backups/workstation-release-contract.py', 'host/workstations/workstation.py'):
                (root / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(ROOT / relative, root / relative)
            directories = [root / 'host/ryze/etc/workstation-backup',
                           root / 'infrastructure/monitoring/workstations/contracts',
                           root / 'runbooks/disaster-recovery/contracts']
            for path in directories:
                path.mkdir(parents=True)
            (directories[0] / 'excludes').write_text('.cache\n')
            evidence = root / 'evidence.json'
            evidence.write_text(json.dumps({'host': 'ryze', 'inventory_reviewed': True,
                'capacity_reviewed': True, 'required_content_readable': True}))
            def measurement(number):
                path = root / f'v{number}.measured.json'
                measured = {'': {'files': 10, 'bytes': 1000}, 'Documents/': {'files': 2, 'bytes': 100}}
                path.write_text(json.dumps({'contract': f'workstation-ryze-v{number}', 'hostname': 'ryze',
                    'exclusion_sha256': client.digest(b'.cache\n'), 'measured': measured,
                    'kdbx_path': 'Dropbox/ccs.kdbx', 'churn_tolerance': client.churn_tolerance(10, 'Dropbox/ccs.kdbx'),
                    'floors': {'': {'files': 8, 'bytes': 800}, 'Documents/': {'files': 2, 'bytes': 80}},
                    'kdbx_minimum_bytes': 102400}))
                return path
            def release(number):
                return subprocess.run([sys.executable, str(root / 'runbooks/backups/workstation-release-contract.py'),
                    str(measurement(number)), '--evidence', str(evidence)], capture_output=True, text=True)
            result = release(2)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('workstation-ryze-v1 must be released', result.stderr)
            self.assertEqual(release(1).returncode, 0)
            self.assertEqual(release(1).returncode, 0, 'identical partial releases resume')
            self.assertEqual(release(2).returncode, 0)
            for path in directories:
                self.assertEqual((path / 'workstation-ryze-v2.excludes').read_bytes(), b'.cache\n')
                self.assertEqual(json.loads((path / 'workstation-ryze-v2.json').read_text())['enrollment_status'], 'released')

    def test_exclusions_preserve_application_state(self):
        mac = client.patterns(ROOT / 'host/m5c/etc/workstation-backup/excludes')
        tombstone = 'Library/Application Support/FileProvider/54FCDE27-7E3C-4C5D-8D61-FF6DD8DF79F8/wharf/tombstone/'
        self.assertTrue(client.excluded(tombstone + 'a', mac))
        second = tombstone.replace('54FCDE27-7E3C-4C5D-8D61-FF6DD8DF79F8', '91648096-DD36-4235-A042-266128DB70C5')
        self.assertTrue(client.excluded(second + 'a', mac))
        self.assertFalse(client.excluded(second + 'b', mac))
        self.assertFalse(client.excluded(second.replace('/wharf/', '/extra/wharf/') + 'a', mac))
        self.assertFalse(client.excluded(second.replace('91648096-DD36-4235-A042-266128DB70C5', 'user-data') + 'a', mac))
        self.assertFalse(client.excluded(tombstone + 'other', mac))
        self.assertFalse(client.excluded('Library/CloudStorage/Dropbox/ccs.kdbx', mac))
        nordvpn = 'Library/Application Support/com.nordvpn.macos/default.encrypted_v2.realm'
        self.assertTrue(client.excluded(nordvpn + '.management/access_control.new_commit.cv', mac))
        self.assertTrue(client.excluded(nordvpn + '.management/access_control.pick_writer.cv', mac))
        for name in ('control', 'versions', 'write'):
            self.assertFalse(client.excluded(nordvpn + '.management/access_control.' + name + '.mx', mac))
        self.assertFalse(client.excluded(nordvpn, mac))
        self.assertTrue(client.excluded(nordvpn + '.note', mac))
        self.assertFalse(client.excluded(nordvpn + '.lock', mac))
        self.assertFalse(client.excluded(nordvpn + '.management/other', mac))
        self.assertTrue(client.excluded('project/node_modules/package/file', mac))
        self.assertTrue(client.excluded('Library/Caches/cache', mac))
        self.assertTrue(client.excluded('.config/workstation-backup/credentials.json', mac))
        self.assertFalse(client.excluded('Library/Application Support/app/state', mac))
        self.assertFalse(client.excluded('Dropbox/ccs.kdbx', mac))
        self.assertFalse(client.excluded('Documents/report', mac))

    def test_ryze_excludes_volatile_state_but_keeps_memory_and_profiles(self):
        linux = client.patterns(ROOT / 'host/ryze/etc/workstation-backup/excludes')
        session = '6a20c8b6-6e95-472b-a31e-99aad6c6baf6'
        for path in ('.local/share/klipper/data/history', '.kube/cache/discovery/api.json',
                     '.dropbox/metrics/store.bin', '.config/google-chrome/Safe Browsing/UrlSoceng.store',
                     '.config/google-chrome/segmentation_platform/ukm.db',
                     '.config/discord/Cache/data_0', '.config/discord/GPUCache/data_1',
                     '.config/discord/Code Cache/js/index', '.config/discord/DawnWebGPUCache/data',
                     '.config/discord/logs/renderer.log',
                     f'.claude/projects/-home-charlie-src-home/{session}.jsonl',
                     f'.claude/projects/-home-charlie-src-home/{session}/tool-results/out.txt',
                     f'.claude/projects/-home-charlie-src-home/{session}/subagents/agent.jsonl',
                     '.claude/backups/.claude.json.backup.1', '.claude/file-history/x/y',
                     '.claude/plugins/marketplaces/official/README.md', '.claude/shell-snapshots/s.sh',
                     '.codex/sessions/2026/09/10/rollout.jsonl', '.codex/logs_2.sqlite',
                     '.codex/logs_2.sqlite-wal', '.codex/state_5.sqlite', '.codex/thread_history_1.sqlite',
                     '.codex/cache/remote_plugin_catalog/x', '.codex/plugins/cache/p', '.codex/models_cache.json'):
            self.assertTrue(client.excluded(path, linux), path)
        for path in ('.claude/projects/-home-charlie-src-home/memory/MEMORY.md', '.claude/settings.json',
                     '.claude/plans/plan.md', '.claude/plugins/installed_plugins.json', '.claude.json',
                     '.codex/memories_1.sqlite', '.codex/config.toml', '.codex/rules/default.rules',
                     '.codex/skills/x/SKILL.md', '.config/google-chrome/Default/Bookmarks',
                     '.config/discord/settings.json', '.config/discord/Local Storage/leveldb/000003.log',
                     'src/home/runbooks/backups/workstations.md', 'Documents/report', 'Dropbox/ccs.kdbx',
                     'GDrive/report'):
            self.assertFalse(client.excluded(path, linux), path)

    def test_plist_has_hourly_awake_schedule(self):
        path = ROOT / 'host/m5c/Library/LaunchAgents/run.worm.workstation-backup.plist'
        config = plistlib.loads(path.read_bytes())
        self.assertEqual(config['StartInterval'], 3600)
        self.assertTrue(config['RunAtLoad'])
        self.assertNotIn('StartCalendarInterval', config)

    def test_churn_tolerance_is_bounded_and_protects_required_content(self):
        self.assertEqual(client.churn_tolerance(525593, 'Dropbox/ccs.kdbx'),
                         {'maximum_paths': 1000, 'protected_paths': ['Documents', 'Dropbox/ccs.kdbx']})
        self.assertEqual(client.churn_tolerance(10000, 'x')['maximum_paths'], 50)
        self.assertEqual(client.drift({'a': {'type': 'dir'}, 'b': {'type': 'file', 'size': 1}},
                                      {'b': {'type': 'file', 'size': 2}, 'c': {'type': 'dir'}}), ['a', 'b', 'c'])
        client.check_drift([], {})
        with self.assertRaisesRegex(ValueError, 'does not match'):
            client.check_drift(['a'], {})
        contract = {'churn_tolerance': client.churn_tolerance(400, 'Dropbox/ccs.kdbx')}
        client.check_drift(['.config/app', 'Documents-other/x'], contract)
        with self.assertRaisesRegex(ValueError, 'exceeds'):
            client.check_drift(['a', 'b', 'c'], contract)
        for path in ('Documents', 'Documents/report', 'Dropbox/ccs.kdbx'):
            with self.assertRaisesRegex(ValueError, 'required content'):
                client.check_drift([path], contract)

    def test_unexplained_uses_live_ctime_and_surviving_ancestors(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(client, 'CLOCK_SLACK', 0):
            home = Path(directory)
            (home / 'dir').mkdir()
            (home / 'dir/file').write_text('x')
            paths = ['dir/file', 'dir/vanished', 'gone/deeper/file']
            self.assertEqual(client.unexplained(paths, home, time.time() - 60), [])
            self.assertEqual(client.unexplained(paths, home, time.time() + 60), paths)

    def test_manifest_detects_missing_file(self):
        records = client.snapshot_records([{'message_type': 'node', 'path': '/home/test/a',
                    'type': 'file', 'size': 3}], '/home/test', '/home/test/manifest')
        self.assertEqual(records, {'a': {'type': 'file', 'size': 3}})
        with self.assertRaises(ValueError):
            client.snapshot_records([{'message_type': 'node', 'path': '/home/test/../outside',
                'type': 'file', 'size': 3}], '/home/test', '/home/test/manifest')

    def test_mount_rejects_root_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            mountinfo = Path(directory) / 'mountinfo'
            mountinfo.write_text('1 2 3:4 / /repo/nas rw - ext4 /dev/mapper/vg0-root rw\n')
            with self.assertRaisesRegex(ValueError, 'identity'):
                server.mount_guard(mountinfo=str(mountinfo))

    def test_archive_rejects_paths_and_types(self):
        loader = importlib.machinery.SourceFileLoader('archive_validator',
            str(ROOT / 'host/minis/usr/local/libexec/validate-document-archive'))
        specification = importlib.util.spec_from_loader(loader.name, loader)
        validator = importlib.util.module_from_spec(specification)
        loader.exec_module(validator)
        for name, kind in [('../escape', tarfile.REGTYPE), ('/absolute', tarfile.REGTYPE),
                           ('link', tarfile.SYMTYPE), ('fifo', tarfile.FIFOTYPE)]:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'archive.tar'
                with tarfile.open(path, 'w') as archive:
                    entry = tarfile.TarInfo(name)
                    entry.type = kind
                    archive.addfile(entry)
                with self.assertRaises(ValueError):
                    validator.validate(path)

    def test_client_ls_retries_locks(self):
        source = (ROOT / 'infrastructure/monitoring/workstations/workstation.py').read_text()
        self.assertIn("restic('--retry-lock', '15m', 'ls', '--json', sid, env=env)", source)

    def test_metrics_preserves_timestamp_on_transient_listing_error_and_handles_http_exception(self):
        import http.client
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            metrics_dir = base / 'metrics'
            metrics_dir.mkdir()
            (base / 'workstations' / 'ryze').mkdir(parents=True)
            prom = metrics_dir / 'restic-workstation-ryze.prom'
            prom.write_text(
                'homelab_workstation_snapshot_timestamp_seconds{dataset="workstations",host="ryze",destination="nas"} 1700000100\n'
                'homelab_workstation_snapshot_timestamp_seconds{dataset="workstations",host="ryze",destination="b2"} 1700000200\n'
            )
            manager = object.__new__(server.Manager)
            manager.host = 'ryze'
            manager.root = base
            manager.credentials = {'nas': {}, 'b2': {}}
            manager.state = {
                'accepted': {'a' * 64: {'time': 1700000300}},
                'holds': {},
                'copies': {'a' * 64: 'b' * 64},
                'prune_success': 0,
                'copy_success': 0,
                'validation_success': 0,
                'check_success': {},
            }

            def failing_b2_listing(destination):
                if destination == 'b2':
                    raise subprocess.CalledProcessError(1, ['restic', 'snapshots'])
                return {'a' * 64: {'id': 'a' * 64}}

            manager.listing = failing_b2_listing
            with patch.object(server, 'Path', lambda p: metrics_dir if p == '/metrics' else Path(p)), \
                 patch.object(server, 's3_size', side_effect=http.client.RemoteDisconnected('closed')):
                manager.metrics()
            emitted = prom.read_text()
            self.assertIn('homelab_workstation_snapshot_timestamp_seconds{dataset="workstations",host="ryze",destination="nas"} 1700000300', emitted)
            self.assertIn('homelab_workstation_snapshot_timestamp_seconds{dataset="workstations",host="ryze",destination="b2"} 1700000200', emitted)
            self.assertIn('homelab_workstation_size_collection_success{dataset="workstations",host="ryze",destination="b2"} 0', emitted)

            # Integrity errors (ValueError) must not mask freshness with a stale cached timestamp.
            def malformed_b2_listing(destination):
                if destination == 'b2':
                    raise ValueError('snapshot listing contains a non-exact ID')
                return {'a' * 64: {'id': 'a' * 64}}

            manager.listing = malformed_b2_listing
            with patch.object(server, 'Path', lambda p: metrics_dir if p == '/metrics' else Path(p)), \
                 patch.object(server, 's3_size', return_value=0):
                manager.metrics()
            emitted = prom.read_text()
            self.assertIn('homelab_workstation_snapshot_timestamp_seconds{dataset="workstations",host="ryze",destination="b2"} 0', emitted)

            # A successful empty listing still reports 0 (genuine absence).
            prom.write_text(
                'homelab_workstation_snapshot_timestamp_seconds{dataset="workstations",host="ryze",destination="nas"} 1700000100\n'
                'homelab_workstation_snapshot_timestamp_seconds{dataset="workstations",host="ryze",destination="b2"} 1700000200\n'
            )
            manager.listing = lambda destination: {}
            with patch.object(server, 'Path', lambda p: metrics_dir if p == '/metrics' else Path(p)), \
                 patch.object(server, 's3_size', return_value=0):
                manager.metrics()
            emitted = prom.read_text()
            self.assertIn('homelab_workstation_snapshot_timestamp_seconds{dataset="workstations",host="ryze",destination="b2"} 0', emitted)

    def test_main_does_not_mask_action_error_when_metrics_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            control_root = Path(directory)
            fake_manager = type('M', (), {'metrics': lambda self: (_ for _ in ()).throw(RuntimeError('metrics boom'))})()
            with patch.object(server, 'mount_guard'), \
                 patch.object(server.os, 'geteuid', return_value=0), \
                 patch.object(server, 'Path', lambda p: control_root if p == '/repo/nas/.control' else Path(p)), \
                 patch.object(server, 'Manager', return_value=fake_manager), \
                 patch.object(server, 'perform_action', side_effect=ValueError('primary action boom')), \
                 patch.object(server.sys, 'argv', ['maintenance.py', 'validate', '--host', 'ryze']), \
                 patch.object(server.sys, 'stderr', io.StringIO()) as err:
                with self.assertRaisesRegex(ValueError, 'primary action boom'):
                    server.main()
                self.assertIn('metrics boom', err.getvalue())


if __name__ == '__main__':
    unittest.main()
