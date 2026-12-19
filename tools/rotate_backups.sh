#!/bin/bash
# Manual invocation previews the changes. Only cron passes --apply.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
exec /usr/bin/python3 -IB - "$@" <<'PY'
import argparse
import fcntl
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

base = Path("/srv/backups/kolonka")
parser = argparse.ArgumentParser()
parser.add_argument("project", choices=["kolonka"])
parser.add_argument("days", nargs="?", type=int, default=60)
parser.add_argument("--apply", action="store_true")
args = parser.parse_args()
if args.days < 60:
    parser.error("minimum retention is 60 days")


def require_pool():
    mount = subprocess.check_output(
        ["findmnt", "-rn", "-T", str(base), "-o", "TARGET,SOURCE,FSTYPE"], text=True).strip()
    if mount != "/srv/backups backups zfs" or base.resolve(strict=True) != base:
        raise SystemExit("Incorrect backup pool or path")
    if os.fstat(fd).st_dev != base.stat().st_dev or not os.path.samestat(os.fstat(fd), base.stat()):
        raise SystemExit("Backup root changed")


fd = os.open(base, os.O_DIRECTORY | os.O_NOFOLLOW)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
require_pool()
if os.fstat(fd).st_uid or os.fstat(fd).st_mode & 0o022:
    raise SystemExit("Insecure backup directory")
if not shutil.rmtree.avoids_symlink_attacks:
    raise SystemExit("Safe removal unavailable")

# Preserve unknown or pinned folders. Backdated copies get their own grace period.
entries = []
for path in base.iterdir():
    if not re.fullmatch(r"(?:pre-|release-)[A-Za-z0-9_.-]+", path.name):
        continue
    if path.is_symlink() or not path.is_dir() or path.is_mount() or (path / ".keep").exists():
        continue
    st = path.lstat()
    entries.append((max(st.st_mtime_ns, st.st_ctime_ns), path.name, st.st_ino))

cutoff = time.time_ns() - args.days * 86400 * 10**9
selected = [row for row in sorted(entries)[:-60] if row[0] < cutoff]
print(f"retention_days={args.days} eligible={len(entries)} selected={len(selected)} apply={args.apply}", flush=True)
if args.apply:
    for age_key, name, inode in selected:
        require_pool()
        path = base / name
        st = path.lstat()
        if (st.st_ino != inode or max(st.st_mtime_ns, st.st_ctime_ns) != age_key
                or path.is_symlink() or path.is_mount() or (path / ".keep").exists()):
            raise SystemExit("Backup changed during rotation")
        # Also refuse bind mounts, including mounts from the same filesystem.
        mounts = Path("/proc/self/mountinfo").read_text().splitlines()
        if any(line.split()[4] == str(path) or line.split()[4].startswith(str(path) + "/") for line in mounts):
            raise SystemExit("Nested mount in backup")
        shutil.rmtree(name, dir_fd=fd)
PY
