"""Back up the SQLite state DB to S3.

Uses SQLite's online backup API so the watcher can keep running while the copy
is made. Upload uses the AWS CLI available on EC2.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path


DATA_DIR = Path(os.environ.get("DATA_DIR", "/opt/bharati-fire-agent/data"))
DEFAULT_DB = DATA_DIR / "state.db"
DEFAULT_BUCKET = os.environ.get("BFA_BACKUP_BUCKET", "bharati-fire-agent-991850589981")
DEFAULT_REGION = os.environ.get("AWS_REGION", "ap-south-1")


def sqlite_backup(src: Path, dst: Path) -> None:
    src_con = sqlite3.connect(str(src))
    try:
        dst_con = sqlite3.connect(str(dst))
        try:
            src_con.backup(dst_con)
        finally:
            dst_con.close()
    finally:
        src_con.close()


def upload(path: Path, *, bucket: str, region: str, key: str) -> None:
    uri = f"s3://{bucket}/{key}"
    subprocess.run(
        ["aws", "s3", "cp", str(path), uri, "--region", region],
        check=True,
    )
    print(f"uploaded {uri}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--bucket", default=DEFAULT_BUCKET)
    ap.add_argument("--region", default=DEFAULT_REGION)
    args = ap.parse_args()

    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    with tempfile.TemporaryDirectory() as td:
        backup = Path(td) / f"state-{ts}.db"
        sqlite_backup(args.db, backup)
        upload(backup, bucket=args.bucket, region=args.region, key=f"state-backups/state-{ts}.db")
        upload(backup, bucket=args.bucket, region=args.region, key="state-backups/state-latest.db")


if __name__ == "__main__":
    main()
