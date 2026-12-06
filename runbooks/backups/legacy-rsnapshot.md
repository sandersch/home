# Legacy rsnapshot archive

Status: the archive was accepted on 2026-09-20 and its private control directory was
reconstructed and re-accepted on 2026-09-27 after an accidental deletion during the
2026-09-20 disk-image cleanup (the repository remained intact); see the
[original evidence](evidence/legacy-rsnapshot-20260920.json) and
[reconstruction evidence](evidence/legacy-rsnapshot-reconstruction-20260927.json).
After both offline SSD copies (drive A on 2026-10-02/03, drive B on 2026-10-10) passed
independent break-glass recovery and `/mnt/backups/.legacy-rsnapshot-control` was
verified intact, the original `/mnt/backups/snapshots` tree was retired under attended
review on **2026-11-27**, reclaiming `127,204,077,568 B` (`148.20 GB` used / `878.87 GB`
free, `15%` on `/mnt/backups`); see the
[source-deletion evidence](evidence/legacy-rsnapshot-source-deletion-20261127.json).
Run the helper from a reviewed checkout (`runbooks/backups/legacy-rsnapshot.py`); the
installed copy used for the original archive was retired on 2026-09-27. The helper now
requires Restic 0.20.0; the binary at `/usr/local/lib/legacy-rsnapshot/restic` was
reinstalled as checksum-verified 0.20.0 on 2026-11-28 (SHA256 `c109579d…`, identical to
the offline-SSD and workstation binaries). Reinstall it with the same installer after any
future Restic version change, before the next helper run. The operator confirmed that
the source was retired, including remote writers, and approved an attended low-I/O window. A live scan found 513 historical Unix
sockets; the operator explicitly accepted Restic's inherent omission of those entries,
and their paths and metadata remain in the private inventory under
`/mnt/backups/.legacy-rsnapshot-control`. No regular files or other supported types were
omitted.

This static archive contains `/mnt/backups/snapshots` in the dedicated encrypted
`/mnt/backups/legacy-rsnapshot` repository. Keep it indefinitely: no scheduled backups,
forget, prune, unattended credential, CronJob, or freshness metric. It is an explicit
exception to automated repository-check enrollment. An attended annual full-data check
and representative restore replace automated checking. [Offline SSD tooling](offline-ssd.md) copied the accepted exact snapshot during
each drive's enrollment (drive A on 2026-10-02, drive B on 2026-10-10) and validated metadata, symlinks, hashes, xattrs and sampled
hardlinks against accepted evidence without changing this archive's acceptance record.
Preserve `/mnt/backups/.legacy-rsnapshot-control` (saved inventory, candidate, and acceptance
records) indefinitely — `reconstruct` can no longer be used now that the original source tree
has been retired, and annual `verify` relies on those records. B2 is outside this
implementation.

## Prepare and measure

Use a reviewed checkout on `minis`, Python 3.11+, and root. Keep the attended session
open through the operation; inventories of the 40 historical directories can take tens
of minutes. An existing persistent terminal session is useful for the archive/restore. Existing production backup
schedules continue. Choose a window outside RAID checks, backup/prune jobs and other heavy
maintenance. Run under `ionice -c 3 nice -n 19`; Restic also limits Go concurrency to two.
The helper never modifies the source, production repositories, or schedules.

```bash
sudo ionice -c 3 nice -n 19 python3 runbooks/backups/legacy-rsnapshot.py preflight
sudo python3 runbooks/backups/workstation-install-restic.py --directory /usr/local/lib/legacy-rsnapshot
sudo /usr/local/lib/legacy-rsnapshot/restic version
```

The existing installer downloads Restic **0.20.0**, verifies the release archive against
upstream SHA256SUMS over HTTPS, and installs it at a dedicated path. Record the checksum
output. Never substitute an unverified binary. The helper requires that exact version.

Preflight validates the same device, ext4 UUID and root-owned `0444` sentinel as the existing
backup runbooks, plus the mount root, canonical paths, and absence of nested mounts. It
refuses missing/empty source trees. It scans local process command lines, cron directories,
and systemd definitions for rsnapshot references. References, including inactive packaged
units, cause a stop for review; do not automatically remove them. Also inspect remote writers,
user timers/custom wrappers and maintenance schedules: the local scan cannot prove their
absence. The archive command requires an attended retirement confirmation.

Disk-backed SQLite inventories keep memory bounded for large historical trees.
Detailed inventories and execution records stay under the root-owned `0700`
`/mnt/backups/.legacy-rsnapshot-control`. Inventories include relative paths, file types,
numeric ownership, modes, nanosecond mtime/ctime, inode/link information, device numbers,
symlink targets and xattrs. Regular-file logical size deduplicates by device/inode; allocated space includes all
entry types. The free-space gate
requires **120% of unique-inode logical bytes plus 10% of current filesystem capacity**.
Do not substitute the historical 119 GiB figure. A failed capacity gate requires a revised
plan, not an override. The archive itself may compress substantially, but that is not assumed.

## Create and verify

Create a unique password in the external password manager and save its independent copy
before continuing. In an interactive terminal on `minis`:

```bash
sudo ionice -c 3 nice -n 19 python3 runbooks/backups/legacy-rsnapshot.py archive
# Substitute the full 64-character ID printed by archive:
sudo ionice -c 3 nice -n 19 python3 runbooks/backups/legacy-rsnapshot.py verify --snapshot FULL_SNAPSHOT_ID
```

Enter the credential only at the silent prompts, never in chat, command arguments or shell
history. The helper writes it to a `0600` temporary file on verified `/run` tmpfs and removes
it on normal exit and handled interruption. SIGTERM, SIGKILL or power loss cannot run cleanup; after an
abrupt kill, deliberately remove only the abandoned `/run/legacy-rsnapshot-password-*`
file associated with that run. A reboot clears tmpfs. No persistent Restic cache is used.

Initialization uses repository format 2 and normal chunker parameters. All Restic commands
use `--compression auto`. Repository permissions must remain `root:root 0700`. Backup has
no exclusions and captures only the absolute source path, host `minis`, and tag
`legacy-rsnapshot`; the snapshot timestamp is the actual archival date. Historical dates
remain in the original directory names. Restic itself skips Unix sockets as accepted above.
See [upstream metadata behavior](https://restic.readthedocs.io/en/stable/040_backup.html#backing-up-special-items-and-metadata)
and [repository compression](https://restic.readthedocs.io/en/stable/045_working_with_repos.html).

Every nonzero backup exit, including 3, fails. Before/after inventories must match exactly
(excluding atime, which reads can change). Only then is a candidate full snapshot ID recorded.
Verification checks that exact ID's host/tag/path, runs `check --read-data`, and compares the
entire supported path/type/size/owner/mode/mtime inventory. All symlink targets are checked through an additional long listing;
representative symlinks are also restored. Restic JSON listings (0.19.1 and 0.20.0) omit targets, so
unprintable symlink names/targets or names containing ` -> ` fail closed for an attended
alternative verification instead of accepting ambiguous text. Samples cover every top-level historical directory plus hidden
files, executables, hardlink pairs, and xattrs where present. Scratch has a private parent
on `/mnt/backups`, separate from source/repository. Hashes, ownership, permissions, mtime,
symlink targets, sampled xattrs/device numbers and sampled hardlink topology must match.
Directory samples can restore descendants; scratch capacity reserves for
selected paths and directory descendants, metadata overhead, and the filesystem reserve. Scratch is retained for inspection.

Inspect representative historical content from every top-level history directory manually
before typing the full snapshot ID at the acceptance prompt. A failed or unconfirmed check
never creates acceptance. Detailed file names, xattrs and sample hashes stay local. Commit
only a sanitized evidence report: date, repository/snapshot IDs, Restic version and installer
checksum, counts, unique-inode logical and allocated source bytes, allocated repository
bytes, durations, checks, socket omission count, and manual inspection outcome. The measured
space comparison must precede any deletion review. This helper has **no deletion operation**.

## Interruptions and recovery

A lock serializes helper runs. Reruns reuse only the repository ID recorded in enrollment;
an unexpected directory or mismatched identity fails. Interruption between repository
creation and enrollment requires attended identity reconstruction, not automatic adoption.
Never automatically unlock, remove a failed snapshot, or discard a failed candidate.
Failed backups can leave packs/snapshots; retries reuse uploaded data through deduplication.
If inventory and capacity checks completed but the retirement prompt was declined, retry
within two hours using `archive --resume-inventory /mnt/backups/.legacy-rsnapshot-control/<run>/inventory.sqlite`
(`archive` saves its preflight inventory there, beside `preflight.json`); this reuses only a root-owned, checked inventory from the private control tree, then performs a fresh before/after comparison around backup. `archive` backs up only into a repository with no snapshots: if backup completed but
candidate recording was interrupted, or `candidate.json` was later lost beside a surviving
`enrollment.json`, a retry refuses rather than adding a second snapshot; stop for attended
review. Once a candidate is recorded, `archive` refuses another backup; use `verify` with its
exact ID. Do not use `latest`.

Temporary inventories (`inventory-*.sqlite` in the control directory) are removed when the
operation exits, including after a failed gate; only the recorded candidate inventory and the
named run records (`inventory.sqlite`, `after.sqlite`) are kept. A hard kill can still leave one
behind; one not named by `candidate.json` may be removed under attended review.

If a completed attended verification has a root-path alias failure after its successful
`--read-data` check, path/metadata listings, symlink comparison, and restore, use the
version-controlled `finalize` operation with the exact prior run, root-owned restored
inventory, scratch path, and log. It validates the saved zero-exit command records, checks
sample hashes and current source state, then returns to the manual inspection gate. If only
the final manual prompt was interrupted, use `accept --snapshot FULL_SNAPSHOT_ID
--verification-report /mnt/backups/.legacy-rsnapshot-control/<finalize-run>/verification.json`;
it accepts only a root-owned pending report tied to the enrolled repository and exact
candidate ID. Never recreate candidate or accepted records by hand.

Preserve control state with the accepted evidence. A later decision to remove the original
tree must also preserve the accepted inventory and sample hashes.

`/mnt/backups` holds long-lived control directories (`.legacy-rsnapshot-control`, `.control`)
beside the repositories; dot-prefixed names are easy to miss in a plain `ls`. The legacy
control directory was lost once to a routine cleanup there. Before deleting anything under
`/mnt/backups`, list it with `ls -la`, name each target explicitly, and never glob or
recurse at the top level.

### Lost control records

If `/mnt/backups/.legacy-rsnapshot-control` loses any of `enrollment.json`, `candidate.json`,
`accepted.json` or the candidate inventory **while the original source tree still exists**,
use `reconstruct`. It never backs up, initializes, or adopts a repository. Before the
hours-long inventory it checks the `--snapshot` format, the evidence scope, that the source
exists, and that every surviving record is readable and names the evidence repository and
snapshot; an empty, truncated or mismatched survivor is a stop for attended review. If
`enrollment.json`, `candidate.json` and its inventory all survive, it refuses and `verify` is
the right operation. Otherwise it requires:

- the repository `config` ID to match the committed sanitized evidence;
- the repository to hold exactly one snapshot, the evidence snapshot ID, with the archive's
  source path, `minis` host and `legacy-rsnapshot` tag;
- a source inventory whose entry count, per-type counts, unique-inode logical bytes and
  allocated bytes equal the evidence's `source_inventory` (the evidence's `block_device`
  count is the inventory's `dev` type). A surviving candidate inventory is reused only if it
  is a canonical, root-owned 0600 file under the control directory (anything else is a stop
  for attended review); otherwise a fresh inventory is taken and recorded in place.

Only then does it write whichever of `candidate.json` and `enrollment.json` are missing,
candidate first, each marked `reconstructed` with the evidence file name, original
acceptance time and reconstruction time. A candidate whose inventory was lost is replaced and
its original content kept under `reconstructed.replaced_candidate`; a reconstructed
enrollment has no `enrolled_at`, since that time was never recorded independently. `archive`
refuses a reconstructed enrollment. It then runs the full `verify` flow: `check --read-data`,
full listing comparison, symlink comparison, sample restore with hashes against the live
source, a fresh-source recheck, and the attended manual-inspection prompt. The resulting
`accepted.json` carries the same `reconstructed` provenance; a surviving earlier
`accepted.json` is copied to the run directory first and referenced as `prior_accepted`. The
original evidence is not rewritten; commit a separate sanitized reconstruction evidence report.

First, confirm the repository holds exactly one snapshot with a quick read-only listing, since
that gate needs the password and runs only after the inventory:

```bash
sudo /usr/local/lib/legacy-rsnapshot/restic --repo /mnt/backups/legacy-rsnapshot --no-cache snapshots
sudo ionice -c 3 nice -n 19 python3 runbooks/backups/legacy-rsnapshot.py reconstruct \
  --snapshot FULL_SNAPSHOT_ID --evidence runbooks/backups/evidence/legacy-rsnapshot-20260920.json
```

An additional snapshot, a changed source, or a missing source is a stop for separate
attended review; do not forget snapshots or hand-write records to satisfy the gate.
If interrupted, rerun the same `reconstruct` command; once both records exist it refuses and
`verify --snapshot` resumes.

If the control records are lost **after the source tree has been removed**, `reconstruct`
cannot be used. Recover the repository using the password-manager credential, inspect
`snapshots --json`, and reconstruct the exact ID and evidence under attended review; do not
fabricate an accepted record.

## Annual check and offline copies

Once annually run the same `verify --snapshot FULL_SNAPSHOT_ID` with the password-manager
credential. After separately approved source deletion, it uses the accepted inventory and
sample hashes instead of requiring the old tree. The full repository read, archived metadata
comparison, representative restore and manual inspection remain mandatory. Check durations
are recorded per run. No claim is made to preserve atime/ctime, inode numbers, physical sparse
layout, or every hardlink relationship after restore; xattrs and hardlinks are sampled.

Each offline SSD carries a third, separate `legacy-rsnapshot` repository, created during
enrollment by the [attended offline SSD tooling](offline-ssd.md) (drive A on 2026-10-02,
drive B on 2026-10-10). Enrollment initializes format 2 with `--from-repo
/mnt/backups/legacy-rsnapshot --copy-chunker-params` and a distinct password per drive, then
copies only the accepted exact source ID. It records the destination ID and source lineage;
do not assume IDs remain identical. It also runs `check --read-data` and verifies legacy
metadata, symlinks, xattrs and sample hashes on each destination against the saved NAS
acceptance evidence. The annual offline checks and restores include this repository. The
static archive needs no quarterly recopy or freshness metric. Never prune it.

Tests: `PYTHONDONTWRITEBYTECODE=1 python3 runbooks/backups/test-legacy-rsnapshot.py` uses
real Restic 0.20.0 on disposable fixtures plus injected failures; no live storage is touched.
Install `cryptography==50.0.1` in the test Python environment first (CI uses a temporary
venv). Most fixtures reuse the workstation fixture helper to lower only the disposable
key's scrypt cost after a real `restic init`. Each test still gets a fresh repository,
and all backup, integrity-check, restore, locking, and failure-injection coverage remains.
`test_real_archive_verify_and_repeat` retains Restic's normal key parameters for its
entire archive/verify/repeat sequence. Production code and repository keys are unchanged.

A serial local before/after benchmark with Restic 0.19.1 reduced suite time from
177 seconds to 105 seconds (41%). Both runs passed 25 tests with the same one
root-only test skipped, and executed identical counts of all 207 Restic commands,
including 17 initializations, 14 integrity checks and 15 restores. This measures
the test suite only; CI dependency setup and hosted-runner timing are additional.
