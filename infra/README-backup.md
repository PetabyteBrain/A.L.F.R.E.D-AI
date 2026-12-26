# Alfred backups

Alfred runs in the K3s cluster and is backed up to the NAS only. (Until October 2026 the Pi 5 copied
everything to the Jetson; that copy, its key and its scripts were removed on 2026-12-26.)

**What:** the CronJob `apps/alfred-backup` runs every night at 03:30 UTC (manifest `alfred-backup.yaml` in the
`k8s-migration` repo):

1. takes an online, integrity-checked SQLite snapshot (`python -m orchestrator.backup snapshot`);
2. copies it to the NAS volume `alfred-backup-nfs` and compares the copy (the newest 14 are kept);
3. copies new or changed recordings and transcripts (`/data/storage`) to `storage/` on the same volume;
   audio is deleted there after 97 days, a week after Alfred's own limit (`RECORDING_RETENTION_DAYS`=90);
4. reports the result to Alfred: Systems shows the age of the last good run (red after 26 h).

Calls older than `RECORDINGS_TO_NAS_AFTER_DAYS` are moved by Alfred himself to `.alfred-recordings` in the
personal NAS share (`orchestrator/recording_archive.py`).

**Secrets** are not in this backup. They are Kubernetes Secrets, saved with the cluster's etcd snapshots.

**Monthly restore test:** the CronJob `apps/alfred-restore-drill` opens the newest snapshot on the 1st at
04:30 UTC, checks its integrity and that it has users. Systems shows it as "Restore test (monthly)".

## Run a backup now

```bash
kubectl -n apps create job alfred-backup-manual-$(date +%s) --from=cronjob/alfred-backup
```

## Restore

See "Backup & restore" in the homelab wiki, section Alfred.
