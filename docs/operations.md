# Operations

Ongoing concerns: backups, monitoring/alerting, UPS, resource tuning, AI-session
practices, and deferred work. Built out in [Phase 5](./build-plan.md#phase-5--observability--expansion-).

## Backups

Workstation backups for ryze (`workstation-ryze-v3`) and m5c (`workstation-m5c-v4`)
are active, with client schedules enabled on 2026-09-12 and 2026-09-15 respectively.
Both hosts passed native NAS/B2 recovery, all eight maintenance CronJobs are enabled,
and operational acceptance (seven-day observation, natural weekly copy/prune, and
natural monthly checks) closed on 2026-11-27; see
[workstation enrollment and recovery](../runbooks/backups/workstations.md). Monthly
per-host checks and quarterly/annual restores are part of the operating calendar.
The maintenance jobs are
independent of the locked vault; document alerts defer while it is locked. All
workstation alerts stay quiet until a host's first seed snapshot is validated or held.

Several categories of data have different protection needs:

| What | Mechanism | Destination | Cadence |
|---|---|---|---|
| selected bootstrap/host/device/service secrets | manual | external password manager | on creation/rotation |
| GitOps repo (all manifests) | git | GitHub | every commit |
| App state (`/opt`, incl. SQLite DBs) | independent Restic CronJobs | direct backup LV + Backblaze B2 | nightly + weekly |
| k3s SQLite datastore | online SQLite backup inside the same Restic CronJobs | direct backup LV + Backblaze B2 | nightly + weekly |
| Vault (documents, credentials, imported photos) | encrypted vault Restic CronJob, contract v3, plus validated copy | direct backup LV + Backblaze B2 | every four hours + daily copy |
| Curated ryze/m5c homes | append-only Restic push plus validated copy | direct backup LV + per-host Backblaze B2 repositories | daily + weekly copy |
| Frigate recordings | — (not backed up) | direct bulk array | — |
| Media library | — (not backed up) | direct bulk array | — |

The vault photo catch-up snapshot `878998b8eb89be21176e6b85fdb89b0c6ed78c458e63604da901289a0a3972fe`
was restored into an isolated tree and SHA-256 compared against all 15,206 source photos
on 2026-09-06. The four-hour CronJob now uses 512 MiB temporary tmpfs and a 2 GiB memory
limit. Initial vault B2 enrollment, seed, attended on-host restore validation, an
independent card-only restore from `ryze`, appstate-key denial from the vault bucket, and
the enrolled repository verifier passed on 2026-09-07. Flux applied activation commit
`eb02a61`; the recurring B2 copy and prune CronJobs are live with `SUSPEND=false`, and
the first copy run completed successfully. Vault v3 promotion, baseline generation 2,
NAS/B2 recovery, 24-hour observation, and guarded manual retention passed. The first
scheduled NAS/B2 prune completed on 2026-09-20 at 04:30 UTC (September 19 at 23:30
America/Chicago), closing the vault rollout. See [backup status](./backups.md).

What is **already covered** and needs no backup job: cluster/GitOps config (it's in
git — rebuild = reinstall k3s + re-bootstrap Flux), and recordings/media (regenerable
or the bulk array is already the system of record). The job below exists for **app state on
the non-redundant local NVMe**.

### Restic CronJob (runs in-cluster)

Restic runs as Kubernetes **CronJobs** (chosen over host systemd timers to keep them in
git and visible to monitoring). The Phase 5 implementation mounts `/opt` read-only and
creates independent snapshots in two repositories. The nightly local job writes to
`/mnt/backups/opt` on the host (`/repo/nas/opt` in the pod) and keeps 14 daily, 8
weekly, and 12 monthly snapshots. The Sunday 04:30 America/Chicago job writes directly
to Backblaze's S3-compatible API and keeps 8 weekly and 12 monthly snapshots. Both run
the same application SQLite, k3s SQLite, Home Assistant, and RomM hot-backup workflow, but the B2 job and its
restore validation have no local backup-volume dependency.

Both targets exclude `/data/opt/.snapshots`. Those same-device btrfs snapshots are
local rollback aids, not independent backup inputs; nesting them in Restic duplicates
historical trees and database discovery work. The current `/opt` tree and all
application-aware hot dumps remain covered.

Validation status: initialization, manual backups, repository checks, and representative
restore drills passed for both repositories. The nightly local and first naturally
scheduled weekly B2 backups both completed successfully on 2026-07-19. Backup-contract
version 3 (see [SQLite hot backups](#sqlite-hot-backups-pre-hook)) passed live local and
B2 restore drills on 2026-11-22: local snapshot
`f7ce2c9a6e89ab5bf050335259717760a4ebe9b0ed67ca15ac5570ec9dbe356d` validated 4,197 k3s
`kine` rows (46s), and local-volume-independent B2 snapshot
`b02e22eaffc5e9692e05044cf68af18e1489a8691d46a6250577b9dd1dbedfc7` validated 4,634 (54s).
Both passed full k3s SQLite integrity/schema checks, all seven required application
SQLite exports, a readable Home Assistant archive, a 43-table RomM import/check, and an
explicit scan proving no server-token artifact was present (prior contract-v2 drills
passed on 2026-08-22).

```bash
restic -r /mnt/backups/opt backup \
  --exclude /data/opt/.snapshots /data/opt /work/hot-dumps
restic -r s3:https://s3.<region>.backblazeb2.com/<bucket>/opt backup \
  --exclude /data/opt/.snapshots /data/opt /work/hot-dumps
```

Required hardening on the CronJob so a failure is **loud**, not silently missing:
```yaml
spec:
  failedJobsHistoryLimit: 3
  successfulJobsHistoryLimit: 1
  jobTemplate:
    spec:
      backoffLimit: 0              # fail fast, no silent retries
      activeDeadlineSeconds: 3600  # local repository: kill a hung run after 1h; B2 uses 6h
```
The committed Alertmanager rules cover failed, overdue, and accidentally suspended
backup jobs once the observability slice is reconciled. Credentials
(`RESTIC_PASSWORD`, `HOME_ASSISTANT_TOKEN`, `ROMM_DB_PASSWORD`, and B2 S3 keys) are
SOPS-encrypted Secrets. **`restic init` runs once** per repo before the first backup via
`runbooks/phase5/03-init-restic-nas-repo.sh` and
`runbooks/phase5/07-init-restic-b2-repo.sh`.

The B2 bucket is private, has default server-side encryption enabled, has Object Lock
disabled so pruning works, and uses the lifecycle rule that keeps only the latest
object version. Its non-expiring application key is bucket-scoped Read and Write with
List All Bucket Names enabled for S3 compatibility. The cluster therefore holds delete
authority for automatic pruning; hardened offline deletion is deferred. Setup and
representative restore-drill commands are in
[`runbooks/phase5/README.md`](../runbooks/phase5/README.md). A real fresh-system
restore uses the guarded, executable
[`runbooks/disaster-recovery/`](../runbooks/disaster-recovery/) procedure; the restore
drills do not populate `/opt`.

### SQLite hot backups (pre-hook)

Several apps use SQLite; copying a live DB file can capture a mid-write (corrupt)
state. Before Restic snapshots, dump each DB safely with the online-backup API. The
stock `restic/restic` image lacks the helper tools, so the repo builds
`ghcr.io/sandersch/restic-backup` (currently `0.20.0-4`, the canonical
`containers/restic-backup/VERSION`) from `containers/restic-backup/` with
`sqlite`, `mariadb-client`, `curl`, and `jq`. The CronJob runs the dump commands before
backing up `/opt`.

| App | Treatment | Notes |
|---|---|---|
| Plex | `sqlite3 .backup` of both `library.db` + `library.blobs.db` | precious; days to rebuild; validate with schema reads because Plex can define a custom SQLite tokenizer |
| Home Assistant | `sqlite3 .backup` of `home-assistant_v2.db` plus REST API `backup.create_automatic` | require both a direct-restore DB and one new readable managed archive |
| Frigate | `sqlite3 .backup` of `frigate.db` | required; small and quick to validate |
| Radarr/Sonarr/Prowlarr | `sqlite3 .backup` of each primary application DB | Radarr and Sonarr are required; Prowlarr and log DBs are best-effort, with bounded retries for transient busy/open failures |
| Seerr | `sqlite3 .backup` of `db.sqlite3` | required |
| RomM | `mariadb-check` followed by `mariadb-dump --single-transaction` | require a nonempty logical dump containing application tables |
| SABnzbd | none | queue/history are throwaway |
| qBittorrent | none | queue/history are throwaway; credentials live in password manager |

HA's dump is triggered over its API from inside the cluster using a long-lived token
(SOPS secret), e.g. POST to
`http://home-assistant.home-assistant.svc.cluster.local:8123/api/services/backup/create_automatic`.
RomM's MariaDB sidecar is exposed only inside the cluster as
`romm-mariadb.media.svc.cluster.local:3306` for the backup job. The backup Secret's
`ROMM_DB_PASSWORD` must match the RomM Secret's `MARIADB_PASSWORD`; if a manual backup
fails with MariaDB error 1045, rerun
`runbooks/phase5/02-encrypt-restic-secret.sh` and reconcile `monitoring`.
Before Restic starts, the shared script enforces backup-contract version 3. Both Plex
databases plus the primary Frigate, Home Assistant, Radarr, Sonarr, and Seerr databases
must exist, must have been exported during the current Job, and must pass their
applicable SQLite validation. Prowlarr and optional discovered log/history/cache
databases are best-effort exports, but transient busy/open failures receive bounded
retries. A WAL-mode database that its app has closed cannot be opened normally through the
read-only `/data/opt` mount, because SQLite cannot create its `-shm` file there. The script
then reads it with `immutable=1`, only when no `-wal` or `-journal` file exists, and
discards the copy and retries if the database changed meanwhile. The new Home Assistant
archive must pass `tar -tf`; RomM must pass
`mariadb-check`, and its completed logical dump must contain tables. Missing, stale, or
invalid required output aborts the Job before `restic backup`, so it cannot create a
successful-looking but full-recovery-ineligible snapshot. Other discovered SQLite log,
history, or cache databases remain optional best-effort additions.

The same contract requires a transactionally consistent online backup of the live
`/var/lib/rancher/k3s/server/db/state.db`. Both CronJobs are pinned to `minis` and
mount only the `server/db` directory read-only; they never mount `server/token`.
The script uses SQLite's `.backup` API with a 60-second busy timeout, validates the
temporary file with `PRAGMA integrity_check`, requires the `kine` and
`sqlite_sequence` tables and at least one `kine` row, and only then renames it to
`/work/hot-dumps/k3s/state.db.sqlite-backup`. Any missing, stale, or invalid k3s
artifact stops the Job before Restic runs. The pods run as root solely to traverse
the host's mode-`0700` database directory; service-account token mounting is disabled,
the default capability set is dropped and only `DAC_OVERRIDE` is added back for the
mixed-ownership read-only sources and UID-65534-owned NAS repository, privilege
escalation and privileged mode are disabled, and the root filesystem remains read-only.

The snapshot carries the contract version, exact required SQLite inventory, and export
completion timestamp. Local and B2 representative restore validation restores every
required artifact, checks every required SQLite export, validates the Home Assistant
archive, imports the RomM dump into a temporary MariaDB instance, and runs
`mariadb-check`. Full disaster recovery rejects a snapshot whose contract version or
inventory differs from the current required set before copying anything into `/opt`.
They validate the k3s artifact independently as well. Full recovery retains that
artifact in its root-only staging tree but never copies it into `/opt` and never
replaces the active datastore automatically.

### Optional emergency k3s datastore recovery

GitOps clean rebuild remains the default recovery model. Use the current-contract k3s
artifact only as an attended, operator-only same-cluster recovery source, following
the [k3s datastore backup and restore model](https://docs.k3s.io/datastore/backup-restore).
The database and server token must come from the same cluster state; the authoritative
token remains in the external password manager and is never present in Restic.

1. Select a validated current-contract snapshot and restore only
   `/work/hot-dumps/k3s/state.db.sqlite-backup` into a root-owned mode-`0700` staging
   directory. Repeat `PRAGMA integrity_check`, require both `kine` and
   `sqlite_sequence`, and require at least one `kine` row.
2. Retrieve the matching `/var/lib/rancher/k3s/server/token` value from the external
   password manager without placing it in the repository, shell history, logs, or the
   Restic staging tree.
3. Stop k3s with `sudo systemctl stop k3s` and confirm it is inactive.
4. Move `/var/lib/rancher/k3s/server/db` to a timestamped, root-only rollback path on
   the same filesystem. Do not delete it.
5. Create a fresh root-owned mode-`0700` `server/db`, install the validated artifact
   as mode-`0600` `server/db/state.db`, and confirm no `state.db-wal` or
   `state.db-shm` file exists in the new directory.
6. Preserve the existing matching `server/token`, or restore the retrieved matching
   token as root-owned mode `0600` before startup. Never substitute a token from a
   different cluster state.
7. Start k3s, then run `runbooks/phase2/06-validate-bootstrap.sh`,
   `runbooks/phase3/00-preflight.sh`, `runbooks/phase3/03-validation-gate.sh`, and
   representative Phase 4 workload validators. Retain the rollback directory until
   the cluster, Flux, monitoring, and representative workloads have remained healthy.

This procedure is intentionally not called by the default disaster-recovery runner.

## Monitoring & alerting

Phase one is deliberately metrics-first:

- **kube-prometheus-stack** provides Prometheus, Grafana, Alertmanager, node-exporter,
  kube-state-metrics, the Prometheus Operator, and the upstream Kubernetes rules and
  dashboards. The chart is pinned, CRDs are upgraded through Flux, and k3s-only
  nonexistent control-plane scrape targets are disabled.
- **prometheus-blackbox-exporter** checks the authenticated/user-facing ingress path
  for Home Assistant, Frigate, Zigbee2MQTT, Plex, Seerr, and RomM, plus the internal
  MQTT broker and SLZB-MRW10U Zigbee and Z-Wave coordinator TCP paths. These probes exercise DNS,
  ingress, TLS, Services, applications, and the coordinator network socket instead of
  only observing that pods exist. Zigbee2MQTT and Z-Wave JS UI are in the critical
  tier, so the Zigbee2MQTT HTTPS path and both coordinator sockets are checked every
  30 seconds and alert after three minutes of continuous failure.
- A dedicated **MQTT exporter** subscribes only to Zigbee2MQTT's retained bridge state,
  one-minute health topic, and per-device availability topics. Prometheus alerts when
  the bridge reports offline, its own MQTT client reports disconnected, or health
  publication is missing or more than five minutes old. This distinguishes an
  available frontend from a broken Zigbee2MQTT-to-broker application path; the
  separate coordinator TCP probe covers SLZB name resolution, routing, appliance
  availability, and the radio socket. None of those signals sees a radio that accepts
  the connection but rejects every send, so a second rule alerts when at least half
  of the devices and groups Zigbee2MQTT tracks are unavailable
  ([2026-11-22 incident](#2026-11-22-zigbee-down-for-78-minutes-after-an-unattended-coordinator-firmware-update)).
- **nut-exporter** anonymously polls the host NUT server for the `cp1500` UPS. Its
  ServiceMonitor records charge, runtime, voltage, load, and status every 30 seconds;
  a repo-owned Grafana dashboard uses only telemetry exposed by this CyberPower model.
- **smartctl-exporter** runs as a privileged DaemonSet with the host's `/dev` and
  polls SMART data for the 17 disks behind the HBA and the NVMe every 15 minutes,
  without waking a disk in standby. Prometheus scrapes the cached result every 60
  seconds. It is pinned to v0.14.0: v0.15.0 returns HTTP 500 on every scrape once SAS
  disks are present (upstream PR #397), and Renovate skips that release.
- A Flux `PodMonitor` scrapes the controllers' runtime metrics, but Flux controllers
  no longer export per-object readiness. kube-state-metrics therefore exports
  `gotk_resource_info` for every Kustomization, HelmRelease, GitRepository,
  HelmRepository, and OCIRepository. The `homelab.flux` rules warn when an object has
  not been Ready for 30 minutes (`FluxResourceNotReady`), stays suspended for 8 hours
  (`FluxResourceSuspended`), or the export itself disappears
  (`FluxResourceMetricsMissing`). This was added after a stalled MetalLB upgrade
  blocked every downstream Kustomization unnoticed from 2026-11-14. Because the rules
  ship through `monitoring-configs`, which depends on the infrastructure chain, a
  stall only alerts if these rules were already deployed before it started; fixes to
  the rules themselves wait for the chain to recover. Local rules cover blackbox
  failures and certificate expiry, `/opt`, exact direct bulk-storage mounts,
  filesystem errors, stalled md checks, Gluetun restarts, and Restic failures,
  suspension, and overdue schedules; upstream rules cover degraded/failing RAID,
  Kubernetes crash loops, and resource failures.
- The upstream always-firing `Watchdog` alert checks in with **Dead Man's Snitch** via
  Alertmanager every five minutes. The URL is a SOPS Secret. This is the required
  off-node signal: if the node, Prometheus, Alertmanager, DNS, or outbound path fails,
  the hosted service notices the missing heartbeat.
- Hosted **Pushover** is the active actionable phone-notification destination. It
  routes only `severity=warning|critical`, explicitly excludes `Watchdog`, and reads
  its recipient/application keys from a SOPS-encrypted Secret. This adds no cluster
  workload or same-node notification dependency.

The initial metrics and alert pipeline passed live validation on 2026-07-20. All four
monitoring Flux Kustomizations and the kube-prometheus-stack HelmRelease were ready;
all 24 active scrape targets (including four Flux controllers) and all six blackbox
probes were healthy; 229 rules in 33 groups loaded without evaluation errors; Grafana's
HTTPS ingress reached its login page with valid TLS; and `Watchdog` was the only firing
alert. Alertmanager loaded the Dead Man's Snitch route, delivered its webhook without
failures, and the account-side Snitch became healthy. The Pushover component was then
activated and reconciled; synthetic warning and critical firing notifications and
their resolved notifications reached the iPhone. The nut-exporter workload, dashboard,
and critical on-battery rule were added to git on 2026-07-22 and passed live validation
on 2026-07-25. The controlled physical mains-loss drill confirmed the on-battery
transition, critical Pushover firing notification, return to online state, alert
resolution, and quiet recovery notification. The Zigbee2MQTT critical HTTPS and SLZB
coordinator TCP probes plus the MQTT-native bridge-health path passed live validation
on 2026-08-16. Prometheus had one healthy exporter target, reported retained online
state, an active MQTT connection, and health data newer than three minutes, saw both
blackbox paths succeed, and evaluated the bridge-health and shared endpoint rules
without errors or an active Zigbee2MQTT alert. On 2026-11-27,
`runbooks/phase5/15-validate-zigbee2mqtt-monitoring.sh` re-validated those paths
alongside the added Z-Wave coordinator TCP probe (`slzb-mrw10u.iot.matrix:6638`) and
per-device availability monitoring (8 of 8 tracked devices and groups online in both
the exporter and Prometheus, with `Zigbee2MQTTDevicesUnavailable` healthy and
inactive).

Grafana is exposed at `https://grafana.worm.run`; its `admin` password is generated
once and stored only in `infrastructure/monitoring/base/grafana-admin.sops.yaml`. Read
it locally when needed (the decrypted `data` value is base64-encoded):

```bash
sops --decrypt infrastructure/monitoring/base/grafana-admin.sops.yaml \
  | yq -r '.data["admin-password"]' | base64 --decode
```

**Optional phase two:** add **Loki with Grafana Alloy** only if cross-pod log search is
worth its storage and memory cost. Kubernetes logs remain the phase-one fallback;
hosted Pushover handles actionable phone push and the external dead-man independently
detects monitoring-path failure. If centralized logs are added, Promtail is not an
option: it reached
[end of life in March 2026](https://grafana.com/docs/loki/latest/send-data/promtail/),
and its functionality moved to Grafana Alloy.

### Alert coverage

| Alert | Trigger | State |
|---|---|---|
| Critical/standard endpoint down | blackbox HTTPS, MQTT TCP, or Zigbee/Z-Wave coordinator TCP probe fails beyond its tier window | deployed; Zigbee coordinator TCP live-validated 2026-08-16; Z-Wave coordinator TCP live-validated 2026-11-27 |
| Zigbee2MQTT bridge unhealthy | retained state is offline, MQTT is disconnected, or one-minute health data is missing/stale | deployed and live-validated 2026-08-16 |
| Zigbee devices unavailable | at least half of the devices and groups Zigbee2MQTT tracks are unavailable for 5 minutes, or availability metrics are missing while the exporter runs | deployed and live-validated 2026-11-27 (8 of 8 tracked devices and groups online, rule healthy and inactive); promtool-tested against the incident's pattern |
| Ingress certificate expiring | blackbox sees fewer than 14 days remaining | committed |
| NVMe usage > 80% | `/opt` filling | committed |
| Bulk-storage mount lost/error | an expected `hoardvg` ext4 mount disappears, maps incorrectly, or reports a device error | committed |
| RAID degraded/disk failure | md array is degraded or reports failed component disks | upstream kube-prometheus rule |
| RAID check stalled | active md3 consistency check makes no block progress for 45 minutes | committed |
| Gluetun pod restart | VPN container restarted in the last 15 minutes | committed |
| Pod crash loop | repeated restarts, any namespace | upstream kube-prometheus rule |
| Restic backup failed | CronJob job failure | committed |
| Restic backup overdue/suspended | no success within 30 hours (local) or 8 days (B2), or schedule suspended | committed |
| Actionable warning/critical alert | Alertmanager sends firing and resolved notifications to Pushover | deployed and live-validated 2026-07-20 |
| Monitoring pipeline absent | Dead Man's Snitch misses the Alertmanager Watchdog | deployed and live-validated; external check healthy 2026-07-20 |
| UPS on battery | `cp1500` reports `OB=1` for one minute | deployed and live-validated; mains-loss/Pushover drill passed 2026-07-25 |
| NFS server down | `nfsd` is loaded but has no running threads for five minutes | deployed and live-validated 2026-08-29; outage plus firing/resolved Pushover delivery passed |
| NFS pre-v4 request served | any NFSv2/v3 request is answered, meaning the NFSv4-only lockdown regressed | deployed and live-validated 2026-08-29, including explicit NFSv3 refusal |
| NFS collector failing | TCP 2049 answers but node-exporter cannot read `/proc/net/rpc/nfsd`, so the two rules above cannot evaluate | deployed and live-validated 2026-08-29 |
| NFS endpoint down | blackbox TCP probe of `10.137.20.5:2049` fails beyond the standard tier window | deployed and live-validated 2026-08-29 |
| Disk SMART health failed | any disk fails its SMART overall-health self-assessment for 10 minutes (critical) | deployed and live-validated 2026-10-17 |
| Disk sectors degrading | a SATA disk's raw reallocated, pending, or offline-uncorrectable count rose within 24 hours | deployed and live-validated 2026-10-17 |
| SAS disk defects increasing | a SAS disk's grown defect list or uncorrected read/write errors rose within 24 hours | deployed and live-validated 2026-10-17 |
| Disk pending sectors | any SATA disk has had pending sectors for one hour | deployed and live-validated 2026-10-17 |
| Disk temperature high | an HBA disk above 50 C, or the NVMe above 70 C, for 30 minutes | deployed and live-validated 2026-10-17 |
| NVMe critical warning / wear / media errors | critical-warning flags set (critical), more than 80% endurance used, or new media errors within 24 hours | deployed and live-validated 2026-10-17 |
| SMART device missing | fewer than 18 devices report SMART data while the exporter target is healthy, or the target is gone; a failing scrape is left to upstream `TargetDown` | deployed and live-validated 2026-10-17 |
| Flux resource not reconciling | a Kustomization, HelmRelease, GitRepository, HelmRepository, or OCIRepository has not been Ready for 30 minutes and is not suspended | deployed 2026-11-22 ([incident](#2026-11-14-flux-stalled-for-eight-days-without-alerting)); live-validated 2026-11-22. A real stall (#208's chart 93.9.0 was not yet in Flux's 12-hour Helm index cache) fired for `monitoring-controllers` and `monitoring-configs` at 21:48 UTC, exactly 30 minutes after they went not-ready, and the kube-prometheus-stack HelmRelease fired at 21:50. A staged drill (#215, a Kustomization with a missing path) fired at 21:55. Each joined one `pushover-warning` group. Pushover accepted every send without failure, and the notifications reached the phone. After the index refresh, the three real entries resolved between 21:58 and 22:00. One-to-two-minute `DependencyNotReady` blips during normal propagation did not fire. Two notification problems surfaced: the Pushover body did not distinguish resolved alerts from firing ones, and four long descriptions exceeded Pushover's 1,024-character limit, so messages were truncated |
| Flux resource left suspended | a Flux object stays suspended for 8 hours | deployed 2026-11-22 |
| Flux metrics missing | kube-state-metrics stops exporting `gotk_resource_info` for 30 minutes, so the two rules above cannot evaluate | deployed 2026-11-22 |

### External dead-man and actionable notification routing

The Prometheus Watchdog Snitch is active with a 10-minute Basic interval and was
confirmed healthy on 2026-07-20. For a rebuild or check-in URL rotation, create or
update the Snitch in the existing account and run:

```bash
./runbooks/phase5/10-setup-deadmanssnitch.sh
```

The helper prompts without echo, validates the `https://nosnch.in/...` URL, creates a
SOPS-encrypted Secret, and activates the matching `AlertmanagerConfig`. Reconcile
`monitoring-configs`, confirm `Watchdog` is firing in Alertmanager, and confirm the
Snitch turns healthy again. Do not put the unique check-in URL in Helm values or
plaintext git history.

Pushover handles the separate actionable path without weakening this heartbeat. It is
active and passed a synthetic warning/critical firing and resolution drill on
2026-07-20. For a rebuild or credential rotation, use the existing Pushover application
named `Homelab Alertmanager`, update the password manager, then run:

```bash
./runbooks/phase5/11-setup-pushover.sh
```

The helper accepts `PUSHOVER_USER_KEY` and `PUSHOVER_API_TOKEN` or prompts without
echo, preserves omitted existing values during rotation, uses temporary plaintext
files only, and activates the component after its SOPS Secret and full render validate.
Commit the result and reconcile only `monitoring-configs`. Warning firing alerts use
normal priority `0`; critical firing alerts use high priority `1`, which bypasses quiet
hours without emergency acknowledgement retries; resolved alerts use quiet priority
`-1`. All messages show state, severity, alert name, summary, description, available
namespace/instance context, and a Grafana link. `Watchdog` is explicitly excluded.

After initial activation, each credential rotation, and periodic monitoring drills,
run `runbooks/phase5/12-test-pushover.sh`. Confirm the warning, critical, and quiet
recovery notifications; confirm the critical alert does not request acknowledgement;
confirm no `Watchdog` notification appears; and confirm Dead Man's Snitch remains
healthy. Keep the Snitch and Pushover tests together: Pushover delivers symptoms while
the independent heartbeat detects loss of the entire local monitoring path.

## UPS / NUT

NUT runs as a **host systemd service** (configured in
[Phase 0.5](./build-plan.md#phase-0--os-baseline-)), before k3s, so a clean shutdown
fires even if the cluster is degraded. The repo-managed **nut-exporter** pod polls it
for Prometheus and the `UPS / NUT — CP1500` Grafana dashboard. If the `OB` flag remains
set for one minute, `UPSOnBattery` fires at critical severity through the existing
Pushover route; recovery is sent quietly when mains returns. Existing kube-prometheus
`TargetDown` coverage reports exporter or NUT connectivity loss separately.

The full UPS monitoring path passed live validation on 2026-07-25. The automated
checks confirmed exporter telemetry, a healthy Prometheus target and rule, and Grafana
dashboard provisioning. During the operator-gated drill, disconnecting the UPS mains
input changed Prometheus to `OB=1`, fired `UPSOnBattery` and its critical Pushover
notification, and left the protected load running. Restoring mains returned the UPS
to online state, resolved the alert, and delivered the quiet recovery notification.

### UPS telemetry fan-out (one upsd, many read-only clients)

Both monitoring consumers poll the **same host `upsd`** directly — never one through
the other (routing UPS state via HA or Prometheus would couple the power-loss alert to
that intermediary's health, exactly what the alert exists to catch):

- **Home Assistant** — native NUT integration (UI-managed, lives on the HA PVC per
  repo convention) pointing at `10.137.20.5:3493`, UPS `cp1500`.
- **Prometheus** — the nut-exporter pod polling the same server/UPS.

Host-side plumbing (canonical copies in `host/minis/etc/`):

- `nut/upsd.conf` adds `LISTEN 10.137.20.5 3493` alongside loopback so pods can
  reach it. Reads are anonymous — NUT auth is only needed for commands and the
  `upsmon` role — which is acceptable because…
- `nftables.conf` (`ups_access` table) pins TCP 3493 to loopback + the k3s pod CIDR
  (`10.42.0.0/16`) and drops everything else, keeping the LAN and camera segment out.
- `systemd/system/nut-server.service.d/10-wait-online.conf` orders `nut-server` after
  `network-online.target` so the non-loopback bind can't race address assignment at
  boot (a lost race would leave telemetry silently blind while loopback/upsmon still
  worked).

This host plumbing was applied and re-verified on 2026-07-21: `nut-server` and
`nftables` were active, both listener addresses were present, and
`upsc cp1500@10.137.20.5` returned live telemetry. After future host changes, repeat
`ss -ltn | grep 3493` and `upsc cp1500@10.137.20.5`; host-local traffic arrives via
`lo`, which the nftables table accepts.

After committing and pushing the monitoring manifests, reconcile and run the
automated validation with an admin kubeconfig context:

```bash
flux reconcile kustomization monitoring-configs --with-source
./runbooks/phase5/13-validate-nut-exporter.sh
```

The helper validates the exporter endpoint, current online status, Prometheus target
and rule health, and Grafana dashboard provisioning without changing UPS state. For
the final end-to-end acceptance test, have an operator present and run
`NUT_POWER_DRILL=1 ./runbooks/phase5/13-validate-nut-exporter.sh`. The helper requires
confirmation before and after manually disconnecting **only the UPS mains input**, and
checks the transition to `OB=1`, the firing critical alert, return to online state,
and resolution. Confirm the critical firing and quiet recovery notifications on the
iPhone and that Dead Man's Snitch remains healthy.

### SMART telemetry validation

After the disk rules reconcile, run the non-disruptive validation with an admin
kubeconfig context:

```bash
flux reconcile kustomization monitoring-configs --with-source
./runbooks/phase5/16-validate-smartctl-exporter.sh
```

It checks that all 18 expected serials report healthy SMART data and that the SATA
disks expose ATA attributes through the HBA. It also confirms the single Prometheus
target is healthy and every `homelab.disks` rule is healthy and inactive.
`SMART_ALERT_DRILL=1` adds an attended Pushover delivery drill through a temporary
PrometheusRule. Both the automated validation and the drill passed on 2026-10-17. The rules are change-based because several disks are a decade old;
the per-disk baseline is in
[the storage migration worklog](./direct-attached-storage-migration-worklog.md#smart-telemetry-baseline-2026-10-17).
Adding or removing a disk requires updating the expected count in
`SmartctlDeviceMissing`, the validator, and the baseline.

## Direct-attached bulk storage

The canonical mdadm identity, filesystem automounts, and md check schedule live under
`host/minis/etc/`. The RAID6 array must assemble as `/dev/md3` with 13 active members,
two spares, and no degraded members. The four workload mountpoints must resolve to the
exact `hoardvg` mapper and ext4 UUID recorded in `host/minis/etc/fstab`; a directory on
the root filesystem is not a valid fallback.

The first-Sunday check starts at 10:00 local time. Ubuntu's stock mdcheck service runs
for up to six hours; an unfinished check records continuation state under
`/var/lib/mdcheck/` and retries daily at 10:00. Service drop-ins set the per-array
`sync_speed_max` to `50000` KiB/s while either service runs, then restore `system` so
a rebuild or recovery is not left throttled. Inspect the live posture with:

```bash
cat /proc/mdstat
cat /sys/block/md3/md/{array_state,sync_action,degraded}
cat /sys/block/md3/md/sync_speed_max
systemctl list-timers mdcheck_start.timer mdcheck_continue.timer
systemctl show mdcheck_start.service mdcheck_continue.service -p DropInPaths
```

At idle, `sync_speed_max` displays the current system value followed by `(system)`;
during a scheduled check it must display `50000`. The first direct-array check on
2026-08-10/11 completed with `mismatch_cnt=0` but saturated the active members and
blocked Frigate filesystem tasks for 122–245 seconds. The cap was installed on
2026-08-13; the attended 2026-09-07 check confirmed that the cap held at `50000` KiB/s
for the check window. Frigate workload-impact tuning remains a separate follow-up.

The upstream `NodeRAIDDegraded` and `NodeRAIDDiskFailure` rules cover array/device
failure. Repo-owned `BulkStorageMountSetIncomplete` and
`BulkStorageFilesystemDeviceError` rules cover the exact direct mount layer;
`RaidCheckStalled` warns when an active check has made no synced-block progress for
45 minutes. `RaidCheckNotCompleted` warns from the 12th through the 15th (UTC) when no
check has reached 95% of the member size in the preceding 12 days, which covers both a
check that never started and one that never finished; the window and lookback are
bounded by Prometheus's 15-day retention, so the alert clears by itself on the 16th.
A normal capped check needs four six-hour windows and finishes by the 10th.

The chart's `NodeDiskIOSaturation` rule is disabled and replaced by a repo-owned copy,
because a capped check holds every active member far above the queue threshold for the
whole window. The copy is identical except that `sd*` devices are ignored while `md3`
is in `check`; `md3` itself, the LVM volumes, and NVMe still alert during a check, so
workload queueing on the array remains visible. Chart upgrades no longer update this
rule; compare it with upstream when the chart's node-exporter rules change. Treat HBA
resets, I/O errors, a nonzero degraded count, or an unexpected resync/recovery as
immediate investigation conditions.

## NFS exports

`minis` exports exactly two bulk filesystems, **NFSv4 only**, read/write, to VLAN 20
servers and VLAN 30 trusted clients. `/mnt/frigate` stays local to the colocated Frigate
workload and `/mnt/backups` stays unexported. The colocated media apps keep using
`hostPath` and do not mount NFS, so the export is additive: nothing in the cluster
depends on it.

The attended deployment gate passed on 2026-08-29: server/listener/export invariants,
VLAN 30 read/write and squash behavior, explicit NFSv3 refusal, VLAN 105/IoT/Guest/
Tailnet isolation, camera/hostPath/device/throughput regressions, the blackbox probe,
all three Prometheus rules, and the nfsd collector were healthy. A controlled
`NFSServerDown` outage drill also passed with firing and resolved Pushover delivery.

Canonical config lives under `host/minis/etc/` (`exports`, `nfs.conf.d/10-homelab.conf`,
`systemd/system/nfs-server.service.d/10-wait-mounts.conf`, and the `nfs_access` table in
`nftables.conf`) and is applied by [`runbooks/nfs-exports/`](../runbooks/nfs-exports/).

| Export | Device / UUID | Squash | Consumers |
|---|---|---|---|
| `/mnt/media` | `hoardvg-medialv` / `0a94d86c-…` | `root_squash` | Linux workstations (VLAN 30), other VLAN 20 servers |
| `/mnt/games` | `hoardvg-games` / `b43f1bcc-…` | `all_squash,anonuid=1000,anongid=1000` | the emulation box (RetroPie/Batocera), workstations |

### Access control

Four controls apply, in order of how a request meets them:

1. **UDM.** Rule 110 already allows VLAN 30 → VLAN 20 on all ports and VLAN 20 → VLAN 20
   is intra-subnet and unrouted, so the export needs **no new UDM rule**. Rules 900/910
   already deny Guest and IoT. This also means the export *depends* on Rule 110 — if that
   rule is ever narrowed to specific services, TCP `2049` must be carried into the
   replacement.
2. **Listener addresses.** `nfs.conf.d/10-homelab.conf` sets
   `host = 10.137.20.5,127.0.0.1` (comma-separated — `nfsd(8)` parses a
   space-separated value as a single hostname and fails to start). This prevents nfsd
   from opening sockets on `cam0` (`192.168.105.1` and the `192.168.1.2` alias), a
   wildcard address, or another future local address. It does **not** constrain the
   ingress interface: a packet arriving through another interface but addressed to
   `10.137.20.5` can still reach the LAN socket.
3. **`nfs_access` nftables table.** Enforces the on-host packet policy. It accepts TCP
   `2049` from loopback, the k3s pod CIDR
   (`10.42.0.0/16`, for the blackbox probe only), `10.137.20.0/24`, and
   `10.137.30.0/24`; rate-limit-logs and drops everything else, with an explicit `cam0`
   drop for clarity.
4. **`/etc/exports`.** Independently authorizes only VLAN 20 and VLAN 30 client
   addresses to mount `/mnt/media` and `/mnt/games`. The pod CIDR can complete the
   blackbox TCP handshake but is not authorized to mount either export.

The bind setting is useful listener scoping, not a source firewall. `nfs_access` is the
host-side source/interface filter, and the export client selectors are the final NFS
authorization. The current in-cluster Tailnet Connector advertises only
`10.137.20.10/32` and `10.137.20.1/32`, not the node's `10.137.20.5`; revisit this policy
before advertising `.5`, especially if a future subnet router source-NATs clients into
an authorized VLAN address. **Reload nftables, never restart it** — stock Ubuntu's
`nftables.service` ships `ExecStop=/usr/sbin/nft flush ruleset`, which would flush the
chains k3s/flannel/kube-proxy own.

### Why the squash policy is split

Every local consumer of both trees runs as uid 1000 (Plex and the *arr stack with
`PUID=1000`, RomM with `runAsUser: 1000`), and the mount roots are `1000:100` `0775` and
`1000:1000` `0755` respectively.

`/mnt/media` keeps **`root_squash` only**, so a workstation user at uid 1000 writes files
the pods can rewrite and per-user identity survives on the shared library. Remote root is
mapped to the anonymous `65534:65534`, which against a `1000:100` `0775` mount root is
"other" — so a client's root cannot create anything there at all. That denial is the
observable proof root squashing is on, and the validator gates on it.

The cost is real and accepted: under `sec=sys` this trusts each client's uid mapping, and
any client user who is neither uid 1000 nor a member of gid 100 is likewise "other" and
cannot write at the mount root. One who *is* in gid 100 can write, but the resulting files
carry their own uid, and the media apps (uid 1000) cannot rewrite them. In practice this
means every workstation mounting `/mnt/media` read/write must use uid 1000.

`/mnt/games` uses **`all_squash` to `1000:1000`** because client uid coordination is not
achievable there — Batocera runs its whole userland as root and RetroPie images vary.
Squashing everything to the RomM owner makes ownership drift structurally impossible, at
the price of no per-user accountability on that volume.

### NFSv4-only

`vers2`, `vers3`, and `udp` are off and `vers4.0` is disabled (4.1/4.2 carry callbacks on
the existing session, so there is no inbound-to-client requirement). The whole service is
therefore one port, TCP `2049`. `rpcbind`, `rpc-statd`, `rpc-statd-notify`, and
`rpc-gssd` are masked by Phase 0.3 the moment `nfs-kernel-server` is installed — its
postinst otherwise starts rpcbind on `0.0.0.0:111`, and every table in `nftables.conf` is
`policy accept`, so nothing else would close that port. `runbooks/nfs-exports/` re-verifies
the same list. **`rpc.mountd` is deliberately not masked** — nfsd still uses it as
the export-authentication upcall handler under v4. If a future release makes `nfs-server`
genuinely require `rpcbind`, unmask `rpcbind.socket`, record why here, and re-run the
validators.

### The alerts are silent on a host that does not serve NFS

`NFSServerDown` reads `node_nfsd_server_threads == 0` with no `absent()` arm, and
`NFSDCollectorFailing` is gated on `probe_success{probe_scope="nfs"} == 1`. Both are
deliberate. On a host that has never run `runbooks/nfs-exports/`, the `nfsd` module is not
loaded, `node_nfsd_server_threads` does not exist, and node-exporter's `nfsd` collector
reports a hard failure rather than no-data — measured on this cluster before deployment:
`node_scrape_collector_success{collector="nfsd"}` was `0`. Ungated, both rules therefore
page on every rebuild, for the hours between Phase 3 reconciling `monitoring-configs` and
an operator running this workflow.

The gates cost nothing real. `systemctl stop nfs-server` runs `rpc.nfsd 0` and leaves the
module loaded, so a genuine outage keeps the series present at `0` and still fires; the
never-started case is covered by the blackbox probe. And an absent series can no longer
disarm `NFSServerDown` silently, because that is exactly the state `NFSDCollectorFailing`
watches for once the probe says the port is answering.

`NFSServerDown` therefore depends on the module surviving a stop. The
`NFS_ALERT_DRILL=1` path in `runbooks/nfs-exports/04-validate-monitoring.sh` proves it end
to end; if that drill ever stops seeing the alert fire, restore the `absent()` arm and
accept the rebuild noise. The probe-driven `StandardEndpointDown` cannot be gated this way
— see [the runbook](../runbooks/nfs-exports/README.md#when-to-run-it) for the ordering
that avoids it.

### The `mountpoint` guard is weaker than it looks

Both exports carry the `mountpoint` option so `exportfs` refuses to export a bare
directory on the root filesystem after a failed array assembly. But `fstab` uses
`x-systemd.automount`, so an autofs mount is present on both paths even before the real
ext4 filesystem mounts, and the guard passes. Real coverage for an unmounted volume is
the `BulkStorageMountSetIncomplete` alert, plus the fact that any nfsd access triggers
the automount. The `nfs-server.service` drop-in orders the daemon `After=` both
`.automount` units — deliberately not `RequiresMountsFor=`, which would force both
filesystems up at boot and defeat the automount.

### Client mount options

Server names come from the `*.nfs.service.matrix` wildcard A record (`10.137.20.5`,
[network.md](./network.md#static-dns-records-udm)), repointed from the retired
`morpheus`. Any label under it resolves; the examples use one name per export so an
`fstab` line says which tree it mounts. The bare `nfs.service.matrix` is deliberately
not used — a DNS wildcard does not match its own owner name (RFC 4592), so it would
only work if a separate A record for it also existed.

Linux workstation (VLAN 30) or another VLAN 20 server, in `/etc/fstab`:

```
media.nfs.service.matrix:/mnt/media  /mnt/media  nfs4  rw,nfsvers=4.2,sec=sys,hard,proto=tcp,noatime,nodiratime,actimeo=60,_netdev,nofail,x-systemd.automount,x-systemd.idle-timeout=600,x-systemd.mount-timeout=30s  0 0
games.nfs.service.matrix:/mnt/games  /mnt/games  nfs4  rw,nfsvers=4.2,sec=sys,hard,proto=tcp,noatime,nodiratime,actimeo=60,_netdev,nofail,x-systemd.automount,x-systemd.idle-timeout=600,x-systemd.mount-timeout=30s  0 0
```

* **`hard`, never `soft`.** `soft` returns `EIO` to the application on timeout, which
  silently corrupts writes. Combined with `x-systemd.automount` the client never blocks at
  boot, so the usual reason to reach for `soft` does not apply.
* **`nfsvers=4.2` pinned.** A client that would otherwise fall back to v3 fails loudly
  against this server instead of hanging.
* **`noatime,nodiratime`.** atime updates are synchronous NFS writes; pure overhead here.
* **`actimeo=60`.** The media tree is near-append-only, so a 60-second attribute cache cuts
  GETATTR chatter substantially. Drop it on any client that must see another host's writes
  promptly.
* **`nofail` + `x-systemd.automount` + `idle-timeout=600`.** Boot never waits on `minis`;
  the mount appears on first access and unmounts after ten idle minutes. Omit the automount
  options on an always-on server that should hold the mount persistently.
* **`rsize`/`wsize` deliberately omitted.** The negotiated 1 MiB default is already optimal.
* **`nconnect` deliberately omitted.** Both `minis` NICs are 2.5GbE but the UDM and Catalyst
  ports negotiate 1 Gb, so a single TCP connection saturates the link and extra connections
  only add server state. Revisit only if that link is upgraded.

Emulation box, `/mnt/games` only. `all_squash` means client uid mapping is irrelevant — do
not pass `uid=`/`gid=`, and do not pass `nolock` (a v3-ism; NFSv4 has integrated locking).

* **RetroPie** — an `/etc/fstab` entry over the ROM directory:
  ```
  games.nfs.service.matrix:/mnt/games  /home/pi/RetroPie/roms  nfs4  rw,nfsvers=4.2,sec=sys,hard,proto=tcp,noatime,_netdev,nofail,x-systemd.automount,x-systemd.mount-timeout=30s  0 0
  ```
* **Batocera** — the image is read-only, so put the mount in `/userdata/system/custom.sh`
  rather than `fstab`, targeting `/userdata/roms`, with a retry loop because Batocera's boot
  races the network. Batocera's built-in network-share UI defaults to v3 and will fail
  against this server; use an explicit `mount -t nfs4 -o vers=4.2,…` call.
* Consider mounting the emulation box **`ro`** on the client side. The export is `rw`, but
  nothing on a RetroPie/Batocera box legitimately writes ROMs, and a client-side `ro`
  removes the largest accidental-deletion surface on the games volume.

### Day-to-day

```bash
sudo exportfs -v                     # effective exports and options
cat /proc/fs/nfsd/versions           # `-3 +4 -4.0 +4.1 +4.2` on minis (see below)
ss -tlnp | grep 2049                 # must be 10.137.20.5 and 127.0.0.1 only
sudo nft list table inet nfs_access  # allow list and drop counters
sudo exportfs -ra                    # re-read /etc/exports after editing it
```

`/proc/fs/nfsd/versions` reads approximately `-3 +4 -4.0 +4.1 +4.2` on `minis`, with
NFSv2 omitted entirely rather than shown as `-2`: Ubuntu 24.04's 6.8 kernel is built
without `CONFIG_NFSD_V2`, and a version the kernel does not implement is left out of the
file. `+4` is the v4 family switch and is listed alongside the minor versions.

The invariant is therefore about the `+` forms, in both directions — `+2`, `+3`, and
`+4.0` must be absent, and `+4`, `+4.1`, and `+4.2` present. A `-N` token and a missing
token are equally acceptable for a version we do not serve. `assert_nfs_versions_locked`
in `runbooks/nfs-exports/lib.sh` checks exactly that, comparing whitespace-separated
tokens for equality rather than using `grep -w`: `.` is not a word character, so
`grep -w -- '+4'` also matches inside `+4.1` and would pass a host with the whole v4
family switched off.

After changing `host/minis/etc/exports`, re-run `runbooks/nfs-exports/01-install-server-config.sh`
(it installs the file and runs `exportfs -ra`) rather than editing `/etc/exports` in place,
so the repo stays the source of truth. Restarting `nfs-server` is safe; restarting
`nftables` is not.

## Resource tuning

`runbooks/phase5/14-audit-resources.sh` is the repeatable audit path. It opens a
temporary Prometheus port-forward and emits TSV for currently Running/Pending
containers in `media`, `frigate`, `home-assistant`, and `mqtt`. Current requests and
limits come from kube-state-metrics joined to Running/Pending pod phases, preventing
retained Failed/Succeeded pods from inflating reservation totals. Historical columns
use 5-minute CPU rates, CFS throttled/total periods, memory working set, and cgroup
OOM counters over `RESOURCE_AUDIT_WINDOW` (default `14d`). Reports belong under
`/tmp` or another path outside git.

The pre-change 14-day baseline captured on 2026-08-13 showed zero OOM events. Media
reserved `3.6` CPU cores and `4032Mi`; the sustained memory working sets justified a
small reservation increase while the low CPU usage justified releasing scheduler
reservations. Key container observations were:

| Container | CPU 5m p95 / max | Throttling | Memory p95 / max |
|---|---:|---:|---:|
| Plex | 1.005579 / 3.838676 cores | 0.058% | 1174.969 / 3241.359Mi |
| Gluetun | 0.000265 / 0.000949 cores | 0% | 56.289 / 70.281Mi |
| SABnzbd | 0.000355 / 0.111655 cores | 0% | 227.441 / 409.008Mi |
| qBittorrent | 0.000396 / 0.001674 cores | 0% | 50.898 / 50.902Mi |
| Prowlarr | 0.001189 / 0.032714 cores | 0.006% | 224.921 / 228.980Mi |
| Radarr | 0.002070 / 0.102894 cores | 0.147% | 333.785 / 347.715Mi |
| Sonarr | 0.002191 / 0.072910 cores | 0.143% | 445.282 / 500.883Mi |
| Seerr | 0.001496 / 0.039060 cores | 10.263% | 419.543 / 641.602Mi |
| RomM | 0.001970 / 0.082399 cores | 0.024% | 280.102 / 280.539Mi |
| MariaDB | 0.002081 / 0.007546 cores | 0.029% | 165.793 / 168.188Mi |
| Valkey | 0.001783 / 0.006310 cores | 0.008% | 27.383 / 27.828Mi |

The resulting media allocation reserves `1.775` CPU cores and `4320Mi`. It was
deployed on 2026-08-13 and passed the seven-complete-day audit gate on 2026-08-22.
The closeout reproduced the exact reservation totals, recorded zero OOM events and no
resource-related restarts, kept every memory maximum below 85% of its limit, and kept
every container below 5% throttling without user-visible regression. Seerr was closest
to the throttling threshold at `4.264%`; that passes the gate, but should be watched in
later audits before considering any limit change.

For future tuning:

- In Grafana, compare actual CPU/memory per workload against its requests/limits.
- Raise CPU limits when a pod is throttled; raise requests when sustained usage needs a
  larger scheduler reservation and contention weight. Lower consistently
  over-provisioned requests to release scheduler reservation, while keeping memory
  limits safely above observed peaks.
- Re-check after adding Immich — its ML container is the one likely to shift the memory
  picture.
- Only if Frigate detection latency suffers under load: evaluate exclusive CPU
  placement. That requires changing Frigate to Guaranteed QoS with an equal integer
  CPU request/limit, enabling static CPU Manager, and adding host-level CPU-set/topology
  controls for the intended P-cores; static CPU Manager alone does not choose P-cores.
  Don't do this preemptively.

## AI-session practices

This repo is operated alongside an AI coding session. See the
[working agreements in AGENTS.md](../AGENTS.md#working-agreements-for-an-ai-session) for
the guardrails (read-only default, `flux suspend` before manifest surgery, btrfs
snapshot before risky changes, never commit plaintext secrets, no speculative
destructive commands). Operationally useful surfaces to expose to the session:

- **kubeconfig** at `~/.kube/config`. Keep `homelab-readonly` selected. After
  [debug enrollment](../runbooks/access/README.md), use
  `./runbooks/phase5/17-check-alerts.sh --include-pending --alertmanager`
  or the resource audit without switching contexts. Both explicitly select
  `homelab-debug`. The grant includes write-capable HTTP APIs. Use GETs only
  for investigations. Reserve `homelab-admin` for deliberate elevation.
  Follow the [renewal and removal procedure](../runbooks/access/README.md#renewal-and-removal)
  before certificate expiry or on suspected credential loss.
- **Tailnet application access** through the in-cluster Tailscale Operator Connector,
  which advertises only `10.137.20.10/32` for ingress and `10.137.20.1/32` for split
  DNS. The administrative kubeconfig targets the node API on the LAN; the Connector
  does not advertise the node address or require host-level `tailscaled`.
- **Prometheus HTTP API** (`/api/v1/query`) — far more useful than scraping logs for
  "correlate a Frigate detection spike with NVMe I/O wait" type questions.
- **Frigate API** (`/api/...`) and **Home Assistant API** (long-lived token) for
  app-level introspection.
- A `~/.homelab-env` sourced from `.bashrc` holding the handy tokens/URLs (these are
  *also* SOPS secrets in-cluster; the env file is just for the shell, never committed).

`flux reconcile kustomization apps --with-source` gives a tight edit→apply loop instead
of waiting for the default interval.

## Incidents

Record incidents here, newest first. Times are UTC.

### 2026-11-22: Zigbee down for 78 minutes after an unattended coordinator firmware update

**Summary.** The SLZB-MRW10U coordinator was on SLZB-OS `v3.4.5.dev0` with its update
channel set to `dev`. It hung, dropped both radio sockets, and came back with
different Zigbee radio firmware. Zigbee2MQTT reconnected and reported the bridge
online, but the radio rejected every send, so every mains-powered Zigbee device went
unavailable. No alert fired. The outage was found during a manual cluster health
check and fixed by restarting Zigbee2MQTT. The appliance was then moved to the
`release` channel and SLZB-OS was flashed back to `v3.3.1`.

**Impact.**

- Zigbee control failed from 21:31:47 to 22:49:55 (78 minutes). All six router devices
  and the `Office Lights` group were marked unavailable from 21:43 until 22:49:55, and
  no device reported state in that window. The battery-powered `Office Presence`
  sensor stayed marked online because Zigbee2MQTT waits much longer before declaring
  battery devices unavailable.
- Z-Wave lost its controller from 21:30:31 to 21:33:56 and again for 32 seconds during
  the attended SLZB-OS reflash at 22:56:40.
- The coordinator TCP probe failed one sample at 21:32, well under the three-minute
  `CriticalEndpointDown` window. `Zigbee2MQTTBridgeUnhealthy` stayed inactive
  throughout, because bridge state, the MQTT session, and health publication were all
  normal.

**Timeline.**

| Time | Event |
|---|---|
| 21:30:31 | The Z-Wave radio stops acknowledging frames while its TCP session stays open. Z-Wave JS UI soft-reset attempts time out every 30 seconds. |
| 21:31:47 | Zigbee2MQTT availability pings start timing out. |
| 21:32:57 | The SLZB resets the Zigbee TCP session (`ECONNRESET`). Zigbee2MQTT exits with code 2 and Kubernetes restarts it. |
| 21:33:00 | Zigbee2MQTT resumes the network. The coordinator reports Z-Stack revision `20260310`. |
| 21:33:56 | Z-Wave JS UI reopens the socket and a soft reset succeeds. |
| 21:43:17 to 21:43:45 | All router devices and the group go unavailable. Later sends fail with `AF dataRequest ... INVALID_PARAM`. |
| about 22:37 | Found during a manual cluster health check. The SLZB status page reports the Zigbee radio (CC2674P10) on `20261113`, not the `20260310` read at 21:33:00, with `sw_version v3.4.5.dev0` and `fw_channel dev`. |
| 22:49:55 | SLZB update channel set to `release` and Zigbee2MQTT restarted. It resumes on radio firmware `20261113` and all devices report again. |
| 22:56:33 | Flux's `apps` reconcile reverts the `kubectl rollout restart` annotation, restarting Zigbee2MQTT a second time. |
| 22:56:40 to 22:57:57 | SLZB-OS flashed back to `v3.3.1`. Z-Wave reconnects at 22:57:12; Zigbee2MQTT resumes at 22:57:57. |
| 23:32 | 35 minutes with no failed pings or unavailable devices, and no Z-Wave controller faults. Closed. |

**Root causes.**

1. **Unattended firmware change on the coordinator.** The appliance's own update log
   was not retrieved, so the mechanism is inferred: it was on the `dev` channel and
   on a dev build, both radios stopped together, and the Zigbee radio's firmware
   revision changed after Zigbee2MQTT connected at 21:33:00. Reflashing the radio
   under a live session would discard the endpoint registrations Zigbee2MQTT makes at
   startup, which matches every later send failing with `INVALID_PARAM` until
   Zigbee2MQTT restarted and registered them again.
2. **No alert on device availability.** The exporter subscribed only to bridge state
   and health. The bridge stayed online with a healthy MQTT session while the radio
   behind it refused to send, and the coordinator socket stayed reachable. Z-Wave had
   no probe at all.

**Fixes.**

- SLZB update channel moved to `release` and SLZB-OS reflashed to `v3.3.1`. The
  expected firmware and the attended-update policy are now recorded in
  [the Zigbee2MQTT README](../apps/zigbee2mqtt/README.md#coordinator-firmware).
- The MQTT exporter now also subscribes to `zigbee2mqtt/+/availability`.
  `Zigbee2MQTTDevicesUnavailable` fires when at least half of the tracked devices and
  groups stay unavailable for five minutes. `runbooks/phase5/test-zigbee2mqtt-alerts.py`
  replays this incident's pattern in promtool, with the bridge staying healthy.
- A critical blackbox TCP probe now covers the Z-Wave socket
  `slzb-mrw10u.iot.matrix:6638`.

**Lessons.**

- Bridge-level health is not radio health. A coordinator can accept connections and
  commands while delivering nothing, so the alert has to watch the devices.
- Network-attached coordinators are firmware-bearing infrastructure. Their updates
  need the same attended gate as k3s or chart upgrades, with Zigbee2MQTT and Z-Wave
  NVM backups taken first.
- Flux reverts `kubectl rollout restart` on its next `apps` reconcile, which restarts
  the workload a second time. Expect that, or restart by deleting the pod.

### 2026-11-14: Flux stalled for eight days without alerting

**Summary.** Renovate's MetalLB chart bump from 0.16.1 to 0.16.2 could not roll out
on this single node. helm-controller rolled it back and stopped retrying, which left
`infra-controllers` unhealthy. Every Kustomization that depends on it (`infra-configs`,
`apps`, and all four monitoring Kustomizations) stopped applying git changes for
7 days 18 hours. No alert fired, and the stall was noticed by hand on 2026-11-22.
Clearing it also deployed the queued updates all at once. One of them,
Alertmanager v0.35.0, dropped about a quarter of alert batches until it was held back.

**Impact.**

- Services stayed up. MetalLB's pods restarted about eight times during the four
  upgrade attempts and rollbacks (23:28 to 23:51 on 2026-11-14), but no blackbox
  probe failed, and MetalLB kept running 0.16.1.
- 19 merged Renovate PRs sat undeployed: 6 merged on 2026-11-15, 12 between 04:52 and
  05:02 on 2026-11-22, and #195 at 17:00 on 2026-11-22. Only `infra-controllers`'
  own HelmReleases (TopoLVM, Tailscale) applied, because Flux applies a
  Kustomization before its health check fails. Application images, kube-prometheus-stack,
  and the blackbox exporter waited.
- From 17:33 to 18:31 on 2026-11-22, Prometheus failed to deliver 9 of 33 alert
  batches to Alertmanager. Each dropped batch went out again on the next resend, so
  alerts were delayed rather than lost.

**Timeline.**

| Time | Event |
|---|---|
| 11-14 23:28 | Renovate PR #178 (MetalLB 0.16.2) merged. `infra-controllers` starts the upgrade, and its dependents report `DependencyNotReady`. |
| 11-14 23:29 to 23:50 | Four upgrade attempts. Each new `metallb-frr-k8s-statuscleaner` pod stays unschedulable until Helm's 5-minute wait times out, and helm-controller rolls back to 0.16.1. The final rollback completes at 23:50. |
| 11-15 06:50 and 11-22 04:52 to 05:02 | Two batches of Renovate PRs merged. None reach the cluster. |
| 11-22 04:53 | helm-controller restarts, which coincides with the Flux 2.x update in #187, and marks the MetalLB HelmRelease `Stalled / RetriesExceeded`. |
| 11-22 | Stall noticed by hand and diagnosed. |
| 11-22 17:19 | #210 merged. MetalLB 0.16.2 rolls out with the statuscleaner fix, and the chain recovers. The backlog deploys over the next minutes, including Mosquitto, Home Assistant, Z-Wave JS UI, and Frigate restarts at about 17:21 (probe blips of 30 to 45 seconds, inside their alert windows) and kube-prometheus-stack 93.6.1 at 17:26. |
| 11-22 17:33 | First `Error sending alerts ... EOF` from Prometheus to the new Alertmanager v0.35.0. |
| 11-22 18:04 to 18:09 | #211 merged. Flux object metrics and the `homelab.flux` rules are live and evaluating cleanly. |
| 11-22 18:28 to 18:31 | #213 merged. Alertmanager is back on v0.34.2 and Ready at 18:31. |
| 11-22 19:33 | One hour on v0.34.2 with 41 batches sent, 0 failed, and Dead Man's Snitch webhooks delivered. Closed. |

**Root causes.**

1. **MetalLB rollout deadlock.** The chart's frr-k8s statuscleaner Deployment uses
   `hostNetwork`, so its webhook port 19443 is also a host port. Its default rolling
   update (one replica: surge 1, unavailable 0) starts the replacement before removing
   the old pod. On a single node the replacement can never schedule, because the old
   pod holds the port. Chart 0.16.2 was the first release since installation to
   change the frr-k8s image (v0.0.25 to v0.0.27), so earlier upgrades never had to roll
   this Deployment. CI could not catch it, because the manifests render correctly.
2. **No alerting on Flux state.** The Flux `PodMonitor` scraped only controller runtime
   metrics. Current Flux controllers no longer export per-object readiness, no rule
   watched Flux, and Flux notification-controller alerts were not configured. The
   controllers stayed healthy and MetalLB's rollback succeeded, so nothing else had a
   symptom to catch.
3. **Alertmanager v0.35.0 regression** (exposed by the backlog, not a cause of the
   stall). Its new 90-second HTTP idle timeout matches Prometheus's resend interval
   for long-firing alerts such as `Watchdog` (30-second evaluation, 1-minute resend
   delay). Posts sent just as the connection closes fail with `EOF` and are not
   retried ([prometheus/alertmanager#5743](https://github.com/prometheus/alertmanager/issues/5743)).

**Fixes.**

- #210: a Flux post-renderer sets the statuscleaner Deployment to `maxSurge: 0`,
  `maxUnavailable: 1`, so it stops the old pod first. Future frr-k8s image bumps roll
  out normally.
- #211: kube-state-metrics exports `gotk_resource_info` for every Flux object.
  `FluxResourceNotReady` (30 minutes), `FluxResourceSuspended` (8 hours), and
  `FluxResourceMetricsMissing` route to Pushover, with promtool tests and a Phase 5
  invariant. See [Monitoring & alerting](#monitoring--alerting).
- #213: Alertmanager held at v0.34.2. Renovate skipped only v0.35.0 and proposed the
  fixed release.
- #225 moved the override to v0.35.1, whose 6-minute idle timeout
  ([prometheus/alertmanager#5744](https://github.com/prometheus/alertmanager/pull/5744))
  outlasts Prometheus's 5-minute client idle timeout. A follow-up then bumped
  kube-prometheus-stack to 93.10.1, which defaults to v0.35.1, and removed the
  override and its Renovate rule.

**Lessons.**

- A Helm chart bump can pass every CI check and still fail on the live cluster.
  Merging a Renovate PR deploys it, so after merging infrastructure chart bumps,
  watch them reconcile (`flux get kustomizations`, `flux get helmreleases -A`) rather
  than assuming success. `FluxResourceNotReady` is now the backstop.
- Everything that depends on `infra-controllers` stops when it does, including
  delivery of new alert rules. An alert for this kind of failure therefore has to be
  deployed before the failure starts. The `homelab.flux` rules are now in place, but
  changes to them still wait for that chain to recover.
- An eight-day backlog deployed at once makes regressions harder to attribute. The
  Alertmanager problem was isolated because only the Alertmanager version changed in
  that release (Prometheus stayed at v3.16.0), and because the notifier error counter
  had a clean seven-day history to compare against.

## Follow-ups

Deferred deliberately; revisit when the trigger condition is met.

The former VLAN 10 NTP follow-up was deployed and live-validated on 2026-08-27:
the bastion serves only `10.137.10.9:123/udp` to VLAN 10 and synchronizes
upstream through VLAN 30. `ntp.service.mgmt.matrix`, DHCP option 42, and the
Catalyst static client were enabled only after the attended local and client
health gates passed. The retired Morpheus name, advertisement, and firewall
exception remain absent.

| Item | When to do it |
|---|---|
| **Whole-estate/off-site backup plan** | **Partially complete.** Vault B2 enrollment, seed, on-host and card-only off-host restores, authorization separation, and repository verification passed on 2026-09-07. Flux applied activation commit `eb02a61`; copy/prune CronJobs are live with `SUSPEND=false`, and the first copy run completed successfully. Workstation clients are active. [Offline SSD tooling](../runbooks/backups/offline-ssd.md) and warning rules are implemented; drive A was enrolled on 2026-10-02 and passed independent recovery on 2026-10-03; drive B was enrolled and passed independent recovery on 2026-10-10; both drives were confirmed off-site and the alert rules were activated in git that day. Rotate A in Q2/Q4 and B in Q1/Q3, starting A in Q4 2026. Mail archival remains draft. Do not describe the RAID array itself as a backup. |
| **Move SLZB-MRW10U to IoT VLAN 60** | The dual-radio coordinator currently resides on Trusted/VLAN 30. Follow the ordered migration checklist in [network.md](./network.md#network-step-1-unifi-dream-machine-configuration): record its current IP/MAC, assign a stable VLAN 60 address, stage the narrow `minis` TCP `6638`/`7638` allow, preserve `slzb-mrw10u.iot.matrix`, and rerun the Z-Wave, Zigbee, and monitoring validators. mDNS reflection is neither enabled nor required for this fixed DNS/TCP path. |
| **Second node** | Only on a *measured* need: HA must survive main-node maintenance, or Frigate outgrows the Coral/CPU budget. Repo layout already supports it via `nodeSelector`/affinity. |
| **Tailscale Funnel for Plex** | Evaluate only if sharing with non-Tailnet users or casting to uncontrolled clients becomes a real need. Funnel is still beta and subject to Tailscale's non-configurable bandwidth limits, so validate sustained Plex throughput and target-client compatibility before choosing it over another narrowly scoped remote-access design. |
| **Immich** | When ready — coordinate the initial import in a quiet window, watch memory. Originals on the direct bulk array, thumbs/ML on `/opt/immich`. |

> **Camera switch isolation (Catalyst 3850)** was previously listed here as deferred
> work. It became a Phase 1 blocker and was satisfied before the deployed camera went
> live: protected ports and the host nftables path were verified during Phase 4. Repeat
> the camera-specific isolation checks whenever another camera is provisioned; see
> [build-plan.md → 1.1b](./build-plan.md#phase-1--networking-isolation-).

Accepted constraints (not gaps): no staging environment (changes go to the one
cluster—mitigated by btrfs snapshots + `flux suspend`); cert renewal depends on the
external DNS provider's API (90-day certs make a brief outage non-fatal). Git remains
the cluster rebuild source of truth. The scheduled k3s SQLite artifact is an optional
emergency same-cluster recovery source, not the default rebuild path; the
version-management workflow also adds a short-lived, access-controlled datastore
checkpoint before k3s upgrades. Application state is protected separately by Restic.
Selected secrets are also saved
in the external password manager as an independent recovery source; the `sops-age`
private key and values redacted from canonical host or device configuration remain
outside git. A rebuild therefore requires the git repository, Restic where state is
needed, and the relevant password-manager entries.
