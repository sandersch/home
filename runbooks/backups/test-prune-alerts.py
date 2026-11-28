#!/usr/bin/env python3
"""Exercise deployed prune PromQL with promtool, plus enrollment metric persistence."""
import os
from pathlib import Path
import shlex
import subprocess
import tempfile

import yaml

root = Path(__file__).resolve().parents[2]
source = yaml.safe_load((root / 'infrastructure/monitoring/configs/alert-rules.yaml').read_text())
names = ['ResticBackupFailed', 'ResticPruneFailed', 'ResticVerifyFailed', 'ResticVaultPruneOverdue', 'ResticAppstateRetentionSkipped', 'ResticAppstateSizeStale']
rules = {r['alert']: r for g in source['spec']['groups'] for r in g['rules'] if r.get('alert') in names}
cron = '{namespace="monitoring",cronjob="restic-vault-prune"}'
nas = '{dataset="vault",destination="nas"}'
b2 = '{dataset="vault",destination="b2"}'
mounted = 'node_filesystem_size_bytes{device="/dev/mapper/vault",fstype="ext4",mountpoint="/mnt/vault"}'

def case(name, series, alert, labels=None, evaluations=('31m',), annotations=None):
    expected_annotations = rules[alert]['annotations'] if annotations is None else annotations
    if labels is not None:
        assert all('{{' not in value for value in expected_annotations.values()), (
            f'{name}: provide explicitly rendered expected annotations for {alert}')
    return {'name': name, 'interval': '1m',
            'input_series': [{'series': k, 'values': f'{v}x40'} for k, v in series.items()],
            'alert_rule_test': [{'eval_time': t, 'alertname': alert,
                                 'exp_alerts': [] if labels is None else [
                                     {'exp_labels': dict(labels, severity=rules[alert]['labels']['severity']),
                                      'exp_annotations': expected_annotations}]} for t in evaluations]}

failed = {
    'kube_job_created{namespace="monitoring",job_name="restic-vault-prune-1"}': 20,
    'kube_job_failed{namespace="monitoring",job_name="restic-vault-prune-1",condition="true"}': 1,
    'kube_job_owner{namespace="monitoring",job_name="restic-vault-prune-1",owner_kind="CronJob",owner_is_controller="true",owner_name="restic-vault-prune"}': 1,
    'kube_cronjob_created' + cron: 1,
}
prune_not_failed = {
    'kube_job_created{namespace="monitoring",job_name="restic-vault-prune-1"}': 20,
    'kube_job_failed{namespace="monitoring",job_name="restic-vault-prune-1",condition="false"}': 1,
    'kube_job_owner{namespace="monitoring",job_name="restic-vault-prune-1",owner_kind="CronJob",owner_is_controller="true",owner_name="restic-vault-prune"}': 1,
    'kube_cronjob_created' + cron: 1,
}
failed_labels = {'namespace': 'monitoring', 'owner_name': 'restic-vault-prune'}
tests = [case('first prune failure (including pod-less Job failure)', failed, 'ResticPruneFailed', failed_labels),
         case('prune condition=false does not fire', prune_not_failed, 'ResticPruneFailed'),
         case('prune failure waits 15 minutes', failed, 'ResticPruneFailed', evaluations=('14m',)),
         case('prune failure after prior success', dict(failed, **{'kube_cronjob_status_last_successful_time' + cron: 10}), 'ResticPruneFailed', failed_labels),
         case('later prune success clears failure', dict(failed, **{'kube_cronjob_status_last_successful_time' + cron: 30}), 'ResticPruneFailed')]
verify_cron = '{namespace="monitoring",cronjob="restic-verify"}'
verify_failed = {
    'kube_job_created{namespace="monitoring",job_name="restic-verify-1"}': 20,
    'kube_job_failed{namespace="monitoring",job_name="restic-verify-1",condition="true"}': 1,
    'kube_job_owner{namespace="monitoring",job_name="restic-verify-1",owner_kind="CronJob",owner_is_controller="true",owner_name="restic-verify"}': 1,
    'kube_cronjob_created' + verify_cron: 1,
}
verify_not_failed = {
    'kube_job_created{namespace="monitoring",job_name="restic-verify-1"}': 20,
    'kube_job_failed{namespace="monitoring",job_name="restic-verify-1",condition="false"}': 1,
    'kube_job_owner{namespace="monitoring",job_name="restic-verify-1",owner_kind="CronJob",owner_is_controller="true",owner_name="restic-verify"}': 1,
    'kube_cronjob_created' + verify_cron: 1,
}
verify_labels = {'namespace': 'monitoring', 'owner_name': 'restic-verify'}
tests += [case('first verify failure (including pod-less Job failure)', verify_failed, 'ResticVerifyFailed', verify_labels),
          case('verify condition=false does not fire', verify_not_failed, 'ResticVerifyFailed'),
          case('verify failure waits 15 minutes', verify_failed, 'ResticVerifyFailed', evaluations=('14m',)),
          case('verify failure after prior success', dict(verify_failed, **{'kube_cronjob_status_last_successful_time' + verify_cron: 10}), 'ResticVerifyFailed', verify_labels),
          case('later verify success clears failure', dict(verify_failed, **{'kube_cronjob_status_last_successful_time' + verify_cron: 30}), 'ResticVerifyFailed')]
backup_cron = '{namespace="monitoring",cronjob="restic-vault-copy"}'
backup_job = {
    'kube_job_created{namespace="monitoring",job_name="restic-vault-copy-1"}': 20,
    'kube_job_failed{namespace="monitoring",job_name="restic-vault-copy-1",condition="true"}': 1,
    'kube_job_owner{namespace="monitoring",job_name="restic-vault-copy-1",owner_kind="CronJob",owner_is_controller="true",owner_name="restic-vault-copy"}': 1,
    'kube_cronjob_created' + backup_cron: 1,
}
backup_not_failed = {
    'kube_job_created{namespace="monitoring",job_name="restic-vault-copy-1"}': 20,
    'kube_job_failed{namespace="monitoring",job_name="restic-vault-copy-1",condition="false"}': 1,
    'kube_job_owner{namespace="monitoring",job_name="restic-vault-copy-1",owner_kind="CronJob",owner_is_controller="true",owner_name="restic-vault-copy"}': 1,
    'kube_cronjob_created' + backup_cron: 1,
}
backup_labels = {'namespace': 'monitoring', 'owner_name': 'restic-vault-copy'}
backup_annotations = {
    'description': 'restic-vault-copy has a failed run newer than its last successful run.',
    'summary': 'Restic backup job failed',
}
tests += [case('first backup failure (including pod-less Job failure)', backup_job, 'ResticBackupFailed', backup_labels, annotations=backup_annotations),
          case('backup condition=false does not fire', backup_not_failed, 'ResticBackupFailed'),
          case('backup failure after prior success', dict(backup_job, **{'kube_cronjob_status_last_successful_time' + backup_cron: 10}), 'ResticBackupFailed', backup_labels, annotations=backup_annotations),
          case('later backup success clears failure', dict(backup_job, **{'kube_cronjob_status_last_successful_time' + backup_cron: 30}), 'ResticBackupFailed')]
size_nas = 'homelab_restic_repository_size_timestamp_seconds{dataset="appstate",destination="nas"}'
size_b2 = 'homelab_restic_repository_size_timestamp_seconds{dataset="appstate",destination="b2"}'
size_ann_nas = {
    'description': 'appstate/nas repository size metric is missing or stale, so ceiling alerting cannot detect growth.',
    'summary': 'Appstate repository size metric is stale',
}
size_ann_b2 = {
    'description': 'appstate/b2 repository size metric is missing or stale, so ceiling alerting cannot detect growth.',
    'summary': 'Appstate repository size metric is stale',
}
tests += [
    case('fresh appstate size metrics stay quiet', {size_nas: -2 * 86400, size_b2: -9 * 86400}, 'ResticAppstateSizeStale'),
    case('stale appstate NAS size metric waits 30m', {size_nas: -4 * 86400, size_b2: -2 * 86400}, 'ResticAppstateSizeStale', evaluations=('29m',)),
    case('stale appstate NAS size metric fires after 30m', {size_nas: -4 * 86400, size_b2: -2 * 86400}, 'ResticAppstateSizeStale', {'dataset': 'appstate', 'destination': 'nas'}, annotations=size_ann_nas),
    case('missing appstate NAS size metric fires', {size_b2: -2 * 86400}, 'ResticAppstateSizeStale', {'dataset': 'appstate', 'destination': 'nas'}, annotations=size_ann_nas),
    case('stale appstate B2 size metric fires after 10d', {size_nas: -1 * 86400, size_b2: -11 * 86400}, 'ResticAppstateSizeStale', {'dataset': 'appstate', 'destination': 'b2'}, annotations=size_ann_b2),
    case('missing appstate B2 size metric fires', {size_nas: -1 * 86400}, 'ResticAppstateSizeStale', {'dataset': 'appstate', 'destination': 'b2'}, annotations=size_ann_b2),
]
base = {'kube_cronjob_spec_suspend' + cron: 0,
        'homelab_backup_repository_enrolled' + b2: 1,
        'homelab_backup_repository_enrollment_timestamp_seconds' + b2: 1,
        mounted: 1,
        # Continually refreshed schedule times must not reset enrollment age.
        'kube_cronjob_status_last_schedule_time' + cron: 950400}
# Shift the fixture's absolute clock by using a negative enrollment age; this
# works with older promtool releases without start_timestamp support.
base['homelab_backup_repository_enrollment_timestamp_seconds' + b2] = -950400
for success in (None, 0):
    series = dict(base)
    if success is not None:
        series['homelab_restic_prune_success_timestamp_seconds' + nas] = success
    tests.append(case(f'never succeeded, metric {success}', series, 'ResticVaultPruneOverdue', {'dataset': 'vault', 'destination': 'nas'}))
for name, changes in [
    ('initial grace period', {'homelab_backup_repository_enrollment_timestamp_seconds' + b2: 1}),
    ('suspended', {'kube_cronjob_spec_suspend' + cron: 1}),
    ('not enrolled', {'homelab_backup_repository_enrolled' + b2: 0}),
    ('recent success', {'homelab_restic_prune_success_timestamp_seconds' + nas: 10}),
]:
    tests.append(case(name, dict(base, **changes), 'ResticVaultPruneOverdue'))
locked = dict(base)
del locked[mounted]
tests.append(case('vault locked', locked, 'ResticVaultPruneOverdue'))
# For established success, use an evaluation more than ten days after a positive
# timestamp. Keep samples fresh between evaluations throughout the interval.
stale = case('established success overdue', dict(base, **{'homelab_restic_prune_success_timestamp_seconds' + nas: 1}), 'ResticVaultPruneOverdue', {'dataset': 'vault', 'destination': 'nas'}, ('265h',))
stale['interval'] = '1m'
for series in stale['input_series']:
    series['values'] = series['values'].replace('x40', 'x15900')
# Day-scale timelines evaluate every 15m (the shortest `for`) instead of every
# minute; promtool runtime scales with the number of evaluation steps.
long_tests = [stale]
retention = '{destination="nas"}'
retention_series = {
    'homelab_restic_appstate_retention_last_success_timestamp_seconds' + retention: 1,
    'homelab_restic_appstate_retention_skipped_timestamp_seconds' + retention: 2,
}
for name, labels, evaluations in [
    ('one nightly skip is within grace', None, ('54h',)),
    ('retention alert waits 15 minutes', None, ('54h15m',)),
    ('repeated skips retain last success age', {'destination': 'nas'}, ('54h30m',)),
]:
    retention_stale = case(name, retention_series, 'ResticAppstateRetentionSkipped', labels, evaluations)
    retention_stale['interval'] = '15m'
    for series in retention_stale['input_series']:
        series['values'] = series['values'].replace('x40', 'x221')
    long_tests.append(retention_stale)

with tempfile.TemporaryDirectory(prefix='prune-alerts-') as directory:
    work = Path(directory)
    work.chmod(0o755)  # Allow the unprivileged promtool container to read fixtures.
    rule_file = work / 'rules.yaml'
    rule_file.write_text(yaml.safe_dump({'groups': [{'name': 'prune', 'rules': list(rules.values())}]}))
    suites = []
    for name, interval, group in (('tests', '1m', tests), ('long-tests', '15m', long_tests)):
        suites.append(work / f'{name}.yaml')
        suites[-1].write_text(yaml.safe_dump({'rule_files': [str(rule_file)], 'evaluation_interval': interval, 'tests': group}))
    subprocess.run(shlex.split(os.environ.get('PROMTOOL', 'promtool')) + ['test', 'rules', *map(str, suites)], check=True)

    copy = yaml.safe_load((root / 'infrastructure/monitoring/restic-vault-copy-config.yaml').read_text())['data']['copy-vault.sh']
    writer = copy.split('write_metrics() {', 1)[1].split('\nledger_has()', 1)[0]
    script = 'set -Eeuo pipefail\nwrite_metrics() {' + writer
    script += '\nmetrics="$1/metrics.prom"\ndestination_control="$1/control"\n'
    script += 'date() { echo "$NOW"; }\nNOW=100\nwrite_metrics 0 50 1 0 100\n'
    script += 'NOW=200\nwrite_metrics 0 150 1 0 100\nNOW=300\nwrite_metrics 1\n'
    subprocess.run(['bash', '-c', script, 'metric-fixture', directory], check=True)
    metric = (work / 'metrics.prom').read_text()
    assert 'homelab_backup_repository_enrollment_timestamp_seconds' + b2 + ' 100\n' in metric
    print('PASS: enrollment timestamp survives later copies and locked skips')
