#!/usr/bin/env bash
set -Eeuo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
python3 - "$repo_root" <<'PY'
import hashlib
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import yaml

repo = Path(sys.argv[1])
data = yaml.safe_load((repo / 'infrastructure/monitoring/restic-vault-config.yaml').read_text())['data']
with tempfile.TemporaryDirectory() as temporary:
    root = Path(temporary)
    scripts = root / 'scripts'
    scripts.mkdir()
    work = root / 'work'
    work.mkdir()
    fixture = root / 'fixture'
    fixture.mkdir()
    bindir = root / 'bin'
    bindir.mkdir()
    contracts = repo / 'infrastructure/monitoring/contracts'
    script = data['validate-vault-snapshot.sh'].replace('contracts_dir=/contracts', f'contracts_dir={contracts}').replace('/contracts/', str(contracts) + '/').replace('/scripts/', str(scripts) + '/').replace('/work/validate-', str(work) + '/validate-')
    (scripts / 'validate.sh').write_text(script)
    (scripts / 'detect-vault-exclusions.jq').write_text(data['detect-vault-exclusions.jq'])
    mock = bindir / 'restic'
    # Keep the fixture executable in the production image, which has no Python.
    mock.write_text('''#!/bin/bash
set -euo pipefail
while [ "${1:-}" = --retry-lock ]; do shift 2; done
[ "${FAIL_COMMAND:-}" != "$1" ] || exit 1
case "$1" in
  snapshots) name=metadata ;;
  ls) name=listing ;;
  dump)
    case "$3" in
      /work/backup-manifest.json) name=manifest ;;
      /data/vault/.vault-sentinel) name=sentinel ;;
      /data/vault/credentials/strongbox/ccs.kdbx) name=kdbx ;;
      *) exit 1 ;;
    esac ;;
  *) exit 1 ;;
esac
cat "$FIXTURE/$name"
''')
    mock.chmod(0o755)
    env = dict(os.environ, PATH=str(bindir) + ':' + os.environ['PATH'], FIXTURE=str(fixture))
    # Opt in to testing the complete validator with the manifest's pinned image:
    # VAULT_TEST_RUNTIME=docker ./runbooks/backups/test-review-regressions.sh
    runtime = os.environ.get('VAULT_TEST_RUNTIME', '')
    assert runtime in ('', 'docker'), 'VAULT_TEST_RUNTIME must be empty or docker'
    image = yaml.safe_load((repo / 'infrastructure/monitoring/restic-vault-cronjob.yaml').read_text())['spec']['jobTemplate']['spec']['template']['spec']['containers'][0]['image']
    sid = 'a' * 64
    kdbx = bytes.fromhex('03d9a29a67fb4bb5') + bytes(102400-8)
    (fixture / 'kdbx').write_bytes(kdbx)
    (fixture / 'sentinel').write_text('vault-contract-version=2\nfilesystem-uuid=fixture\n')
    metadata = [{'id':sid,'hostname':'minis-vault','paths':['/data/vault','/work/backup-manifest.json']}]
    contract = json.loads((contracts / 'vault-v2.json').read_text())
    required_paths = [x['path'] for x in contract['required_content']]
    kpath, dpath = required_paths[:2]
    nodes = [{'message_type':'node','path':kpath,'type':'file','size':len(kdbx)},
             {'message_type':'node','path':dpath,'type':'dir'}]
    nodes += [{'message_type':'node','path':dpath+'/file'+str(i),'type':'file','size':524288} for i in range(400)]
    ppath = '/data/vault/photos'
    nodes += [{'message_type':'node','path':ppath,'type':'dir'}]
    nodes += [{'message_type':'node','path':ppath+'/photo'+str(i),'type':'file','size':(1675223 if i < 12164 else 1677936)} for i in range(12165)]
    measured = [{'path':kpath,'kind':'kdbx','files':1,'bytes':102400},
                {'path':dpath,'kind':'directory','files':400,'bytes':209715200},
                {'path':ppath,'kind':'directory','files':12165,'bytes':20379090508}]
    manifest = dict(contract='vault-v2',contract_sha256=hashlib.sha256((contracts/'vault-v2.json').read_bytes()).hexdigest(),exclusion_sha256=contract['exclusion_sha256'],filesystem_uuid='fixture',generated_at='2026-01-01T00:00:00Z',measurements=measured,total_files=12566,total_bytes=20588908108)
    def run_case(name, valid=False, listing=None, claimed=None, meta=None, failure=''):
        (fixture/'listing').write_text(''.join(json.dumps(n)+'\n' for n in (nodes if listing is None else listing)))
        (fixture/'manifest').write_text(json.dumps(manifest if claimed is None else claimed))
        (fixture/'metadata').write_text(json.dumps(metadata if meta is None else meta))
        command = ['bash', str(scripts/'validate.sh'), sid]
        if runtime:
            command = ['docker', 'run', '--rm', '--network', 'none', '--read-only',
                       '--mount', f'type=bind,src={root},dst={root}',
                       '--mount', f'type=bind,src={contracts},dst={contracts},readonly',
                       '--env', f'PATH={bindir}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                       '--env', f'FIXTURE={fixture}', '--env', f'FAIL_COMMAND={failure}',
                       '--entrypoint', '/bin/bash', image, str(scripts/'validate.sh'), sid]
        result=subprocess.run(command,env=dict(env,FAIL_COMMAND=failure),capture_output=True,text=True)
        assert (result.returncode == 0) == valid, (name,result.stderr)
        print('PASS:', name)
    run_case('healthy snapshot', valid=True)
    current = datetime.now(timezone.utc).replace(microsecond=0)
    for name, stamp, valid in [
        ('current UTC timestamp', current.strftime('%Y-%m-%dT%H:%M:%SZ'), True),
        ('timestamp within clock tolerance', (current + timedelta(seconds=240)).strftime('%Y-%m-%dT%H:%M:%SZ'), True),
        ('timestamp beyond clock tolerance', (current + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ'), False),
        ('malformed timestamp', 'not-a-date', False),
        ('impossible calendar date', '2026-02-30T00:00:00Z', False),
        ('missing timestamp', None, False),
    ]:
        run_case(name, valid=valid, claimed=dict(manifest, generated_at=stamp))
    run_case('file removed after source measurement', listing=nodes[:-1])
    truncated = json.loads(json.dumps(nodes)); truncated[-1]['size']=0
    run_case('file truncated after source measurement', listing=truncated)
    run_case('empty claimed inventory', claimed=dict(manifest,measurements=[],total_files=0,total_bytes=0))
    run_case('forged totals', claimed=dict(manifest,total_bytes=1))
    below_floor = json.loads(json.dumps(manifest))
    below_floor['measurements'][1]['files'] -= 1
    below_floor['measurements'][1]['bytes'] -= 524288
    below_floor['total_files'] -= 1
    below_floor['total_bytes'] -= 524288
    run_case('accurately measured snapshot below released floors', listing=nodes[:-1], claimed=below_floor)
    run_case('missing required directory', listing=[n for n in nodes if n['path'] != dpath])
    run_case('excluded credential', listing=nodes+[dict(message_type='node',path='/data/vault/.backup-credentials/nas-password',type='file',size=10)])
    run_case('unexpected snapshot source', meta=[dict(metadata[0],paths=['/data/vault'])])
    run_case('listing I/O failure', failure='ls')
    run_case('manifest I/O failure', failure='dump')
    (fixture/'kdbx').write_bytes(bytes(102400))
    run_case('invalid captured KDBX signature')

    # Execute the actual destructive branch against a disposable state machine.
    # Simulate loss immediately after forget removes the snapshot, before the
    # caller can advance its state. Rerun must finish without another deletion.
    resolver=data['resolve-validation-hold.sh']
    block=resolver[resolver.index('if [ "$HOLD_ACTION" = reject ]; then'):resolver.index('\nvalidate_candidate\n')]
    reject = root/'reject.sh'
    reject.write_text('''set -Eeuo pipefail
control="$FIXTURE/control"
state="$control/state.json"
hold="$control/hold.json"
HOLD_ACTION=reject
HOLD_SNAPSHOT=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
HOLD_OPERATOR=test
lineage="$HOLD_SNAPSHOT"
snapshot_present=false
[ ! -f "$control/present" ] || snapshot_present=true
die() { echo "$*" >&2; exit 1; }
log() { echo "$*"; }
update_state() { jq --arg stage "$1" '.stage=$stage' "$state" >"$state.tmp"; mv "$state.tmp" "$state"; }
update_hold_metric() { :; }
restic() {
  case "$1" in
    forget) echo forget >>"$control/actions"; rm "$control/present"; [ "${INTERRUPT:-0}" != 1 ] ;;
    snapshots) if [ -f "$control/present" ]; then printf '[{"id":"%s"}]' "$HOLD_SNAPSHOT"; else echo '[]'; fi ;;
    prune) echo prune >>"$control/actions" ;;
    *) return 1 ;;
  esac
}
''' + block)
    control=fixture/'control'; control.mkdir()
    (control/'state.json').write_text('{"stage":"started"}')
    (control/'hold.json').write_text('{}')
    (control/'present').touch()
    first=subprocess.run(['bash',str(reject)],env=dict(env,INTERRUPT='1'),capture_output=True,text=True)
    assert first.returncode != 0, first.stderr
    assert (control/'hold.json').exists()
    assert json.loads((control/'state.json').read_text())['stage']=='forgetting'
    second=subprocess.run(['bash',str(reject)],env=env,capture_output=True,text=True)
    assert second.returncode == 0, second.stderr
    assert not (control/'hold.json').exists()
    assert (control/'actions').read_text().splitlines()==['forget','prune']
    print('PASS: rejection resumes after interrupted forget')

    install=(repo/'runbooks/backups/01-install-backup-guard.sh').read_text()
    transition=install[install.index('sudo systemctl stop mnt-backups.automount'):install.index('\nstep "Remount')]
    mount_test=root/'mount.sh'
    mount_test.write_text('''set -Eeuo pipefail
BACKUPS_MOUNT=/fixture
mounted=1
hardened=0
die() { echo "$*" >&2; exit 1; }
mountpoint() { [ "$mounted" = 1 ]; }
sudo() {
  if [ "$1" = umount ]; then [ "$mounted" = 1 ]; mounted=0; return; fi
  case "$2 $3" in
    'stop mnt-backups.automount') mounted="$STOP_LEAVES_MOUNT" ;;
    'restart backups-mountpoint-guard.service') [ "$mounted" = 0 ]; hardened=1 ;;
  esac
}
''' + transition + '\n[ "$hardened" = 1 ]\n')
    for remains in ['0','1']:
        result=subprocess.run(['bash',str(mount_test)],env=dict(env,STOP_LEAVES_MOUNT=remains),capture_output=True,text=True)
        assert result.returncode == 0, result.stderr
    print('PASS: guard installation handles both automount stop outcomes')
    # Exercise the real metric writer with a hold that remains unresolved while locked.
    backup = data['backup-vault.sh']
    writer = backup[backup.index('write_metrics() {'):backup.index('\nmount_record=')]
    metric_control = root / 'metric-control'
    (metric_control / 'holds').mkdir(parents=True)
    (metric_control / 'holds' / 'held.json').write_text('{}')
    (metric_control / 'baseline.json').write_text('{}')
    metric = root / 'vault.prom'
    metric.write_text('homelab_restic_repository_size_bytes{dataset="vault",destination="nas"} 123456\n')
    result = subprocess.run(['bash', '-c', 'set -Eeuo pipefail\ncontrol="$1"\nmetrics="$2"\n' + writer + '\nwrite_metrics 1\n', 'test', str(metric_control), str(metric)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert 'homelab_restic_validation_hold{dataset="vault",destination="nas"} 1' in metric.read_text()
    assert 'homelab_restic_repository_size_bytes{dataset="vault",destination="nas"} 123456' in metric.read_text()
    print('PASS: locked runs preserve holds and repository size')

    # Staged host tables must preserve arbitrary unrelated live entries byte-for-byte.
    table = root / 'mount-table'
    original = '# live configuration\nUUID=actual-efi /boot/efi vfat defaults 0 2\n'
    table.write_text(original)
    entry = '/dev/mapper/vault /mnt/vault ext4 defaults,noauto,nofail 0 2'
    command = 'source "$1/runbooks/backups/lib.sh"; ensure_mount_table_entry "$2" 2 /mnt/vault "$3"'
    args = ['bash', '-c', command, 'test', str(repo), str(table), entry]
    result = subprocess.run(args, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    expected = table.read_bytes()
    assert table.read_text().startswith(original)
    assert table.read_text().count(entry) == 1
    assert subprocess.run(args, capture_output=True).returncode == 0
    assert table.read_bytes() == expected
    for contents in [original + '/dev/wrong /mnt/vault ext4 defaults 0 2\n', original + entry + '\n' + entry + '\n']:
        table.write_text(contents)
        assert subprocess.run(args, capture_output=True).returncode != 0
        assert table.read_text() == contents
    table.write_text('other UUID=keep /etc/other-key luks\n')
    crypt_entry = 'vault UUID=new none luks,noauto'
    args = ['bash', '-c', 'source "$1/runbooks/backups/lib.sh"; ensure_mount_table_entry "$2" 1 vault "$3"', 'test', str(repo), str(table), crypt_entry]
    assert subprocess.run(args, capture_output=True).returncode == 0
    assert table.read_text().startswith('other UUID=keep /etc/other-key luks\n')
    print('PASS: staged mount tables preserve unrelated entries and reject conflicts')

    # Rerunning vault host configuration must replace identities without dropping
    # the contract gate or other canonical settings.
    stage = 'source "$1/runbooks/backups/lib.sh"; stage_vault_config "$2" "$3" "$4" "$5"'
    canonical = root / 'vault.conf'
    staged = root / 'vault.conf.staged'
    settings = '# Change only with the attended v3 contract/sentinel activation gate.\nexport VAULT_CONTRACT_VERSION=3\n'
    canonical.write_text('VAULT_LUKS_UUID=old-luks\nexport VAULT_FS_UUID=old-fs\n' + settings)
    args = ['bash', '-c', stage, 'test', str(repo), str(canonical), str(staged), 'new-luks', 'new-fs']
    result = subprocess.run(args, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert staged.read_text() == 'VAULT_LUKS_UUID=new-luks\nVAULT_FS_UUID=new-fs\n' + settings
    canonical.write_bytes(staged.read_bytes())
    assert subprocess.run(args, capture_output=True).returncode == 0
    assert staged.read_bytes() == canonical.read_bytes()
    canonical.unlink()
    assert subprocess.run(args, capture_output=True).returncode == 0
    assert staged.read_text() == 'VAULT_LUKS_UUID=new-luks\nVAULT_FS_UUID=new-fs\n'
    live = repo / 'host/minis/etc/homelab/vault.conf'
    identity = dict(line.split('=', 1) for line in live.read_text().splitlines()[:2])
    args = ['bash', '-c', stage, 'test', str(repo), str(live), str(staged), identity['VAULT_LUKS_UUID'], identity['VAULT_FS_UUID']]
    assert subprocess.run(args, capture_output=True).returncode == 0
    assert staged.read_bytes() == live.read_bytes()
    print('PASS: vault host config reruns preserve the contract gate')

    # Vault hold acceptance must work for active vault-v3 shrink holds, prior-contract
    # transitions (including crash-safe retries), and reject inconsistent contract hashes.
    accept_block = resolver[resolver.index('\nvalidate_candidate\n'):]
    accept_block = accept_block.replace('/contracts/', str(contracts) + '/')
    accept_script = root / 'accept.sh'
    accept_script.write_text('''set -Eeuo pipefail
control="$FIXTURE/accept-control"
state="$control/state.json"
hold="$control/hold.json"
VAULT_CONTRACT_VERSION=3
HOLD_ACTION=accept
HOLD_SNAPSHOT=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
HOLD_OPERATOR=test
HOLD_REASON="reviewed shrink"
lineage="$HOLD_SNAPSHOT"
candidate_manifest='{"total_files":13000,"total_bytes":21000000000}'
die() { echo "$*" >&2; exit 1; }
log() { echo "$*"; }
validate_candidate() { :; }
update_state() { jq --arg stage "$1" '.stage=$stage' "$state" >"$state.tmp"; mv "$state.tmp" "$state"; }
update_hold_metric() { :; }
''' + accept_block)
    v2_hash = hashlib.sha256((contracts / 'vault-v2.json').read_bytes()).hexdigest()
    v3_hash = hashlib.sha256((contracts / 'vault-v3.json').read_bytes()).hexdigest()
    ac = fixture / 'accept-control'
    ac.mkdir()
    def run_accept(hold_reason, baseline_obj, hold_gen=2):
        (ac / 'baseline.json').write_text(json.dumps(baseline_obj))
        (ac / 'state.json').write_text('{"stage":"started"}')
        (ac / 'hold.json').write_text('{}')
        (ac / 'validated.jsonl').write_text('')
        return subprocess.run(
            ['bash', str(accept_script)],
            env=dict(env, hold_reason=hold_reason, hold_generation=str(hold_gen), contract_hash=v3_hash),
            capture_output=True, text=True,
        )
    # 1) Active vault-v3 shrink hold acceptance.
    res = run_accept('shrink', dict(generation=2, contract='vault-v3', contract_sha256=v3_hash, samples=[dict(snapshot_id='x', files=20000, bytes=30000000000)]))
    assert res.returncode == 0, res.stderr
    new_baseline = json.loads((ac / 'baseline.json').read_text())
    assert new_baseline['generation'] == 3 and new_baseline['contract'] == 'vault-v3' and new_baseline['contract_sha256'] == v3_hash
    # 2) vault-v2 -> vault-v3 transition acceptance.
    res = run_accept('transition', dict(generation=1, contract='vault-v2', contract_sha256=v2_hash, samples=[dict(snapshot_id='x', files=20000, bytes=30000000000)]), hold_gen=1)
    assert res.returncode == 0, res.stderr
    transitioned = json.loads((ac / 'baseline.json').read_text())
    assert transitioned['generation'] == 2 and transitioned['contract'] == 'vault-v3'
    # 3) Interrupted transition retry after baseline.json already advanced to generation 2 / vault-v3.
    res = run_accept('transition', transitioned, hold_gen=1)
    assert res.returncode == 0, res.stderr
    # 4) Reject shrink hold with mismatched contract hash.
    res = run_accept('shrink', dict(generation=2, contract='vault-v3', contract_sha256='0' * 64, samples=[dict(snapshot_id='x', files=20000, bytes=30000000000)]))
    assert res.returncode != 0
    # 5) Legacy baseline missing contract evidence fails with an explicit message (not silent set -e exit).
    res = run_accept('transition', dict(generation=1, samples=[dict(snapshot_id='x', files=20000, bytes=30000000000)]), hold_gen=1)
    assert res.returncode != 0 and 'baseline contract evidence is missing' in res.stderr, res.stderr
    print('PASS: vault-v3 shrink acceptance, transition acceptance, and retry succeed while hash drift fails closed')

    # Appstate backup uses --retry-lock and keeps offline-retention.lock across restic prune.
    nas_cfg = yaml.safe_load((repo / 'infrastructure/monitoring/restic-nas-config.yaml').read_text())['data']
    assert 'RESTIC_LOCK_RETRY' in nas_cfg
    backup_sh = nas_cfg['backup.sh']
    assert 'command restic --retry-lock' in backup_sh
    assert backup_sh.index('restic prune') < backup_sh.index('flock -u 9')
    vault_prune_sh = yaml.safe_load((repo / 'infrastructure/monitoring/restic-vault-prune-config.yaml').read_text())['data']['prune-vault.sh']
    assert vault_prune_sh.index('restic -r "$source_repo" prune') < vault_prune_sh.index('flock -u 9')
    photo_validate = (repo / 'runbooks/backups/12-validate-vault-photos.sh').read_text()
    assert 'select(.name == "vault")).readOnly = false' in photo_validate
    print('PASS: restic lock retry, offline flock ordering, and photo restore mount invariants hold')

PY
