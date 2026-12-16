"""Encrypted off-laptop backup of ARC's database to Backblaze B2.

  1. Consistent snapshot of data/arc2.db with SQLite's online backup API (safe while an
     import is running; WAL included).
  2. gzip, then upload through the rclone crypt remote "arcbackup" (encrypted on this
     laptop with the backup passphrase; B2 only ever sees ciphertext).
  3. Retention: daily/ keeps 7 days, weekly/ (Sundays) keeps 5 weeks.

Also uploads data/identity_overrides.json and data/livestats_index.db each run.

Usage:
  py scripts/ops/backup_to_b2.py            # backup now
  py scripts/ops/backup_to_b2.py --list     # show what is stored

Restore (see docs/BACKUP.md):
  rclone copy arcbackup:daily/<file>.db.gz .   then gunzip and replace data/arc2.db

Setup (once): rclone remotes "arcb2" (type b2) and "arcbackup" (type crypt over
arcb2:arc-backup-1.0/arc) in %APPDATA%\\rclone\\rclone.conf.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
LOG = ROOT / "logs" / "backup.log"
REMOTE = "arcbackup:"
DAILY_KEEP = "7d"
WEEKLY_KEEP = "35d"
WINGET_RCLONE = Path.home() / "AppData/Local/Microsoft/WinGet/Packages"


def rclone_exe() -> str:
    found = shutil.which("rclone")
    if found:
        return found
    for path in WINGET_RCLONE.glob("Rclone.Rclone_*/rclone-*/rclone.exe"):
        return str(path)
    raise SystemExit("rclone not found (winget install Rclone.Rclone)")


def log(message: str) -> None:
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {message}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def rclone(*args: str) -> None:
    result = subprocess.run([rclone_exe(), *args], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"rclone {' '.join(args[:2])} failed: {result.stderr.strip()[-800:]}")


def snapshot(source: Path, target: Path) -> None:
    src = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True, timeout=600)
    dst = sqlite3.connect(target)
    try:
        # One step (pages=-1): a single read transaction gives a consistent WAL snapshot.
        # Copying in chunks restarts whenever another process writes, so during a long
        # import a chunked backup could restart for ever.
        src.backup(dst, pages=-1)
        dst.execute("PRAGMA journal_mode=DELETE")
        if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("snapshot failed quick_check")
    finally:
        dst.close()
        src.close()


def gzip_file(source: Path, target: Path) -> None:
    with source.open("rb") as raw, gzip.open(target, "wb", compresslevel=6) as packed:
        shutil.copyfileobj(raw, packed, length=16 * 1024 * 1024)


def backup() -> None:
    started = time.time()
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M")
    with tempfile.TemporaryDirectory(prefix="arc_backup_") as tmp:
        work = Path(tmp)
        db_copy = work / "arc2.db"
        snapshot(DATA / "arc2.db", db_copy)
        packed = work / f"arc2-{stamp}.db.gz"
        gzip_file(db_copy, packed)
        db_copy.unlink()
        size_mb = packed.stat().st_size / 1e6
        rclone("copyto", str(packed), f"{REMOTE}daily/{packed.name}")
        if dt.date.today().weekday() == 6:
            rclone("copyto", str(packed), f"{REMOTE}weekly/{packed.name}")
        for name in ("identity_overrides.json", "livestats_index.db"):
            if (DATA / name).exists():
                rclone("copyto", str(DATA / name), f"{REMOTE}latest/{name}")
    rclone("delete", f"{REMOTE}daily", "--min-age", DAILY_KEEP)
    rclone("delete", f"{REMOTE}weekly", "--min-age", WEEKLY_KEEP)
    log(f"backup ok: {packed.name} {size_mb:.0f} MB in {time.time() - started:.0f} s")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list", action="store_true", help="list stored backups")
    args = parser.parse_args()
    if args.list:
        subprocess.run([rclone_exe(), "lsl", REMOTE])
        return 0
    try:
        backup()
    except Exception as error:  # noqa: BLE001 - logged for the scheduled task
        log(f"backup FAILED: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
