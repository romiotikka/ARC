# Backup and restore

ARC's database is backed up every night to Backblaze B2, encrypted on this laptop
before upload (B2 only stores ciphertext).

## What runs

* Windows Task Scheduler task **"ARC nightly backup"**, daily 03:00; if the laptop was
  off, it runs as soon as possible afterwards.
* It runs `py scripts/ops/backup_to_b2.py`:
  1. consistent snapshot of `data/arc2.db` (safe during an import),
  2. gzip (about 3.8 GB -> 1.05 GB),
  3. upload through the rclone crypt remote `arcbackup:` (bucket `arc-backup-1.0`, folder `arc`),
  4. also uploads `data/identity_overrides.json` and `data/livestats_index.db` to `latest/`.
* Retention: `daily/` 7 days, `weekly/` (Sunday copies) 5 weeks.
* Log: `logs/backup.log` (one line per run, "backup ok" or "backup FAILED").

Backup now: `py scripts/ops/backup_to_b2.py`
List backups: `py scripts/ops/backup_to_b2.py --list`

## Secrets

* rclone config: `%APPDATA%\rclone\rclone.conf` (B2 keyID/applicationKey and the
  encryption passphrase, obscured, not strongly encrypted; keep the laptop account secure).
* The **encryption passphrase** must also be kept outside this laptop (password manager
  or paper). Without it the backups cannot be decrypted, by anyone.

## Restore

1. Pick a backup: `py scripts/ops/backup_to_b2.py --list`
2. Download it (decrypted automatically):
   `rclone copy arcbackup:daily/arc2-YYYYMMDD-HHMM.db.gz C:\restore`
3. Unpack: `py -c "import gzip,shutil;shutil.copyfileobj(gzip.open(r'C:\restore\arc2-YYYYMMDD-HHMM.db.gz'),open(r'C:\restore\arc2.db','wb'))"`
4. Stop any import, then replace `data/arc2.db` with `C:\restore\arc2.db`
   (delete `data/arc2.db-wal` and `data/arc2.db-shm` if present).

### On a new laptop

1. Install Python, Node.js and rclone (`winget install Rclone.Rclone`), clone the repo.
2. Recreate the two remotes (needs the B2 keyID, applicationKey and the passphrase):
   ```
   rclone config create arcb2 b2 account=<keyID> key=<applicationKey> hard_delete=true
   rclone config create arcbackup crypt remote=arcb2:arc-backup-1.0/arc password=<passphrase> --obscure filename_encryption=standard directory_name_encryption=true
   ```
3. Restore as above, plus `latest/identity_overrides.json` and `latest/livestats_index.db`
   into `data/`.

Tested restore: 2026-12-13 (download, decrypt, unpack, `PRAGMA quick_check` ok).
