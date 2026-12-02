"""Sales desk: chase quotes, flag unanswered enquiries, watch tenders, renewals, payments.

    python scripts/sales_desk.py seed              # once: learn from data/threads.jsonl
    python scripts/sales_desk.py run --dry-run     # see what it would do; changes nothing
    python scripts/sales_desk.py run               # the daily pass (Gmail drafts only)
    python scripts/sales_desk.py report            # print the current summary

`run` never sends mail. It creates Gmail drafts (follow-ups, renewal offers),
applies labels, and sends one WhatsApp summary to MAIL_ALERT_PHONES if set.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:                                   # pragma: no cover
    pass

# Relative DATA_DIR in .env means the agent folder, wherever this is run from.
if not Path(os.environ.get("DATA_DIR", "data")).is_absolute():
    os.environ["DATA_DIR"] = str((ROOT / os.environ.get("DATA_DIR", "data")).resolve())

import sales_desk  # noqa: E402
from desk_store import DeskStore  # noqa: E402
from state import ProcessedStore  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="the daily pass against Gmail")
    run.add_argument("--dry-run", action="store_true",
                     help="read and report only: no drafts, labels or WhatsApp")
    seed = sub.add_parser("seed", help="learn from the exported mailbox")
    seed.add_argument("--threads", default=str(Path(os.environ["DATA_DIR"]) / "threads.jsonl"))
    sub.add_parser("report", help="print the current summary")
    args = ap.parse_args()

    store = ProcessedStore()
    desk = DeskStore.default()
    try:
        if args.command == "seed":
            result = sales_desk.seed(desk, Path(args.threads))
        elif args.command == "run":
            from gmail_client import GmailClient
            result = sales_desk.run(GmailClient(), store, desk, dry_run=args.dry_run)
        else:
            result = sales_desk.summary(desk, store)
        print(json.dumps(result, ensure_ascii=False, indent=1, default=str))
    finally:
        desk.close()
        store.close()


if __name__ == "__main__":
    main()
