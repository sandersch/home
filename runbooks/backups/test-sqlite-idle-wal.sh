#!/usr/bin/env bash
# Exercise the deployed appstate SQLite export against WAL databases on a
# read-only mount, inside the pinned backup image. Needs docker or podman.
set -Eeuo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
runtime="$(command -v docker || command -v podman)" \
  || { echo "docker or podman is required" >&2; exit 1; }
tmpdir="$(mktemp -d)"
trap 'rm -rf "$tmpdir"' EXIT

monitoring="$repo_root/infrastructure/monitoring"
image="$(yq -r '.spec.jobTemplate.spec.template.spec.containers[] | select(.name == "restic") | .image' \
  "$monitoring/restic-nas-cronjob.yaml")"
[[ "$image" == *@sha256:* ]] || { echo "cannot read the pinned backup image" >&2; exit 1; }

# Keep everything up to the final call sequence, so the deployed functions run
# without contacting Home Assistant, RomM, k3s or a Restic repository.
yq -r '.data["backup.sh"]' "$monitoring/restic-nas-config.yaml" \
  | awk '$0 == "dump_sqlite" { found = 1; exit } { print } END { exit !found }' \
  >"$tmpdir/backup-functions.sh"

cat >"$tmpdir/cases.sh" <<'CASES'
#!/usr/bin/env bash
# /fixture and /data/opt are the same directory: apps write through the
# first, the backup reads through the second, which is mounted read-only.
set -Eeuo pipefail
fail() { echo "FAIL: $*" >&2; exit 1; }

# Runs the deployed export in its own shell. $1 is an optional hook script.
run_export() {
  rm -rf /work/*
  REQUIRED_SQLITE_DATABASES="$required" RESTIC_REPOSITORY=unused RESTIC_PASSWORD=unused \
    RESTIC_HOST=test RESTIC_TARGET_TAG=b2 BACKUP_CONTRACT_VERSION=3 \
    HOME_ASSISTANT_TOKEN=unused ROMM_DB_PASSWORD=unused \
    bash -c '. /test/backup-functions.sh; sleep() { echo "sleep $*" >>/tmp/sleeps; }; eval "$1"; dump_sqlite' \
    _ "${1:-}" >/tmp/log 2>&1
}
rows() { sqlite3 "/work/hot-dumps/sqlite/$1.sqlite-backup" 'SELECT group_concat(x) FROM t;'; }
reset() { rm -rf /fixture/* /tmp/sleeps; : >/tmp/sleeps; mkdir -p "$(dirname "/fixture/$required")"; }
create_wal() { sqlite3 "/fixture/$required" "PRAGMA journal_mode=wal; CREATE TABLE t(x); INSERT INTO t VALUES (1);" >/dev/null; }

# 1. The 2026-12-13 failure: the app has closed its WAL database, so there is no
# -wal/-shm and SQLite cannot create them. The name also needs URI and dot-command escaping.
required="app/Plex's \\\"100%25\\\" #1?/idle.db"
reset; create_wal
[ ! -e "/fixture/$required-wal" ] || fail "fixture is not idle"
! sqlite3 -readonly "/data/opt/$required" ".backup '/tmp/probe'" 2>/tmp/probe-error \
  || fail "fixture no longer reproduces the read-only WAL failure"
grep -q 'unable to open database file' /tmp/probe-error || fail "unexpected error: $(cat /tmp/probe-error)"
run_export || { cat /tmp/log >&2; fail "idle WAL database was not exported"; }
[ "$(rows "$required")" = 1 ] || fail "idle export has the wrong contents"
[ ! -s /tmp/sleeps ] || fail "idle export should not wait"
echo "PASS: idle WAL database is exported from a read-only mount"

# 2. An open database still goes through the normal online backup, including rows
# that exist only in its WAL.
required=app/live.db
reset; create_wal
coproc WRITER { exec sqlite3 "/fixture/$required" 2>&1; }
echo "INSERT INTO t VALUES (2); SELECT 'ready';" >&"${WRITER[1]}"
read -r -t 10 _ <&"${WRITER[0]}"
[ -s "/fixture/$required-wal" ] || fail "fixture has no live WAL"
run_export || { cat /tmp/log >&2; fail "live WAL database was not exported"; }
[ "$(rows "$required")" = 1,2 ] || fail "live export lost WAL rows"
! grep -q 'idle' /tmp/log || fail "live database used the idle fallback"
writer_pid=$WRITER_PID
echo .quit >&"${WRITER[1]}"
wait "$writer_pid"
echo "PASS: live WAL database uses the online backup"

# 3. The app opens, writes, checkpoints and closes during the idle copy. Discard
# that copy and retry.
required=app/changing.db
reset; create_wal
run_export '
  sqlite3() {
    local rc=0
    command sqlite3 "$@" || rc=$?
    if [[ "$*" == *immutable=1* && ! -e /tmp/changed ]]; then
      touch /tmp/changed
      command sqlite3 /fixture/app/changing.db "INSERT INTO t VALUES (2);"
    fi
    return "$rc"
  }' || { cat /tmp/log >&2; fail "changed database was not retried"; }
[ -e /tmp/changed ] || fail "race was not exercised"
[ "$(rows "$required")" = 1,2 ] || fail "copy taken during a write was accepted"
[ "$(wc -l </tmp/sleeps)" -eq 1 ] || fail "expected exactly one retry"
echo "PASS: a copy that raced a writer is discarded and retried"

# 4. A leftover WAL holds committed rows that the main file lacks. Ignoring it
# would export stale data, so the required export must fail after bounded retries.
required=app/leftover.db
reset
sqlite3 /tmp/source.db "PRAGMA journal_mode=wal; CREATE TABLE t(x); INSERT INTO t VALUES (1);" \
  ".shell cp /tmp/source.db /fixture/$required; cp /tmp/source.db-wal /fixture/$required-wal" >/dev/null
[ -s "/fixture/$required-wal" ] || fail "fixture has no leftover WAL"
! run_export || fail "database with an unreadable WAL was accepted"
grep -q 'ERROR: required SQLite hot backup is missing or empty' /tmp/log \
  || { cat /tmp/log >&2; fail "unexpected failure"; }
[ "$(wc -l </tmp/sleeps)" -eq 5 ] || fail "expected five bounded retries"
echo "PASS: a leftover WAL fails closed"

# 5. A database that changes during every idle copy fails, and the log says why
# even though SQLite itself reported no error.
required=app/always-changing.db
reset; create_wal
! run_export '
  sqlite3() {
    local rc=0
    command sqlite3 "$@" || rc=$?
    if [[ "$*" == *immutable=1* ]]; then
      command sqlite3 /fixture/app/always-changing.db "INSERT INTO t VALUES (2);"
    fi
    return "$rc"
  }' || fail "database that kept changing was accepted"
grep -q 'ERROR: required SQLite hot backup is missing or empty' /tmp/log \
  || { cat /tmp/log >&2; fail "unexpected failure"; }
grep -q 'always-changing.db: database changed during idle export' /tmp/log \
  || { cat /tmp/log >&2; fail "log does not explain the rejected copies"; }
[ "$(wc -l </tmp/sleeps)" -eq 5 ] || fail "expected five bounded retries"
echo "PASS: a database that keeps changing fails with the reason logged"
CASES

mkdir "$tmpdir/opt"
# Match the CronJob's privileges: root with only DAC_OVERRIDE.
"$runtime" run --rm --network=none --user=0 --cap-drop=ALL --cap-add=DAC_OVERRIDE \
  --tmpfs /work --tmpfs /tmp \
  -v "$tmpdir:/test:ro" -v "$tmpdir/opt:/fixture" -v "$tmpdir/opt:/data/opt:ro" \
  --entrypoint=bash "$image" -c 'bash /test/cases.sh; rc=$?; rm -rf /fixture/*; exit "$rc"'
