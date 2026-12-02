"""Inject 200 real customer inquiries (from the historical Bharati corpus)
into your Gmail so you can watch the agent's drafts pile up in BFA/Shadow-Review.

Sampling strategy:
  - source: data/inquiry_reply.jsonl (9,218 historical inquiry/reply pairs)
  - exclude the 100 thrids used in the synthetic eval (seed 2026) — fresh signal
  - quality filter: inquiry body length 200..6000 chars; subject not blank
  - shuffle and take the first N (default 200)

Each picked inquiry is self-sent (From=To=this account) so it lands in INBOX.
We add the UNREAD label after sending so the watcher picks it up. Body
preserves the original customer wording so the agent's classifier sees a
realistic message; subject keeps the original (so the BFA/Shadow-Review thread
in Gmail looks like a real production inbox).

Throttling:
  - 0.5s between Gmail sends → ~100s for 200 messages, well under Gmail's
    quota of 250 quota-units/sec.
  - The EC2 watcher polls every 60s and processes up to 10 messages per poll;
    expect ~30-45 min for all 200 to be drafted.

Usage:
  .venv/bin/python scripts/demo_inject_200.py             # default 200
  .venv/bin/python scripts/demo_inject_200.py --n 50      # sample 50 instead
  .venv/bin/python scripts/demo_inject_200.py --resume    # skip already-injected
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gmail_client import GmailClient  # noqa: E402

DATA = Path(os.environ.get("DATA_DIR", "/Users/arnav/Downloads/fire/agent/data"))
CORPUS = DATA / "inquiry_reply.jsonl"
INJECTION_LOG = DATA / "demo_200_log.jsonl"
THREADS = DATA / "threads.jsonl"


def load_eval_thrids(seed: int = 2026, n: int = 100) -> set[str]:
    """Re-derive the eval-set thrids using the same logic as eval_threads.py."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    try:
        from eval_threads import thread_is_eval_candidate  # noqa: E402
    except Exception:
        return set()
    threads = []
    with THREADS.open() as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    threads.append(json.loads(line))
                except Exception:
                    continue
    candidates = [t for t in threads if thread_is_eval_candidate(t)]
    rng = random.Random(seed)
    rng.shuffle(candidates)
    return {t["thrid"] for t in candidates[:n]}


def load_corpus() -> list[dict]:
    pairs = []
    with CORPUS.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                p = json.loads(line)
                pairs.append(p)
            except Exception:
                continue
    return pairs


def quality_ok(p: dict) -> bool:
    inq = p.get("inquiry") or {}
    body = (inq.get("body") or "").strip()
    if not (200 <= len(body) <= 6000):
        return False
    if not (inq.get("subject") or "").strip():
        return False
    # Skip pure forwarded RFP / Ariba auto-generated mails (lots of noise)
    body_l = body.lower()
    if "ariba" in body_l and "log in" in body_l and len(body) < 600:
        return False
    return True


def _sanitize_subject(s: str) -> str:
    """Strip CR/LF/tabs and collapse whitespace; max 200 chars."""
    if not s:
        return "(no subject)"
    # Drop control chars; collapse whitespace.
    cleaned = " ".join(s.replace("\r", " ").replace("\n", " ").split())
    return cleaned[:200] or "(no subject)"


def send_self(g: GmailClient, *, addr: str, subject: str, body: str) -> str:
    return g.send_message(
        from_addr=addr,
        to=addr,
        subject=_sanitize_subject(subject),
        body_text=body,
        mark_unread=True,
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--seed", type=int, default=4242)
    ap.add_argument("--throttle", type=float, default=0.5,
                    help="seconds between Gmail sends")
    ap.add_argument("--resume", action="store_true",
                    help="skip thrids already in injection log")
    ap.add_argument("--append", action="store_true",
                    help="append to an existing log instead of refusing")
    ap.add_argument("--log", default=str(INJECTION_LOG),
                    help="JSONL injection log path")
    args = ap.parse_args()
    log_path = Path(args.log)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.exists() and not args.resume and not args.append:
        raise SystemExit(
            f"Refusing to append to existing log {log_path}. "
            "Use --resume, --append, or a fresh --log path."
        )

    print(f"Loading corpus from {CORPUS}…", file=sys.stderr)
    pairs = load_corpus()
    eval_thrids = load_eval_thrids()
    print(f"  {len(pairs)} corpus pairs; eval-set has {len(eval_thrids)} thrids to exclude",
          file=sys.stderr)

    candidates = [
        p for p in pairs
        if quality_ok(p) and p.get("thrid") not in eval_thrids
    ]
    print(f"  {len(candidates)} candidates after quality + held-out filter",
          file=sys.stderr)

    rng = random.Random(args.seed)
    rng.shuffle(candidates)

    already = set()
    if args.resume and log_path.exists():
        for line in log_path.open():
            try:
                row = json.loads(line)
                already.add(row.get("thrid"))
            except Exception:
                pass
        print(f"  resume mode: skipping {len(already)} already-injected", file=sys.stderr)

    picks = []
    for p in candidates:
        if p["thrid"] in already:
            continue
        picks.append(p)
        if len(picks) >= args.n:
            break

    print(f"\nInjecting {len(picks)} inquiries…\n", file=sys.stderr)

    g = GmailClient()
    addr = g.get_profile_email()
    log_f = log_path.open("a")
    sent_count = 0
    failed = 0

    t0 = time.monotonic()
    for i, p in enumerate(picks, start=1):
        inq = p["inquiry"]
        subj = (inq.get("subject") or "").strip()[:200]
        body_full = (inq.get("body") or "").strip()
        # Truncate very long bodies (forwarded chains, etc.)
        body = body_full[:6000]
        try:
            mid = send_self(g, addr=addr, subject=subj, body=body)
            log_f.write(json.dumps({
                "thrid": p["thrid"],
                "injected_msg_id": mid,
                "subject": subj[:120],
                "from": inq.get("from", ""),
                "ts": time.time(),
            }) + "\n")
            log_f.flush()
            sent_count += 1
            if i % 20 == 0 or i == 1:
                rate = i / (time.monotonic() - t0)
                eta = (len(picks) - i) / rate if rate > 0 else 0
                print(f"  [{i:>3}/{len(picks)}] sent {sent_count}, failed {failed}; "
                      f"ETA ~{eta:.0f}s",
                      file=sys.stderr)
        except Exception as exc:
            failed += 1
            print(f"  [{i:>3}/{len(picks)}] FAILED: {exc}", file=sys.stderr)
        time.sleep(args.throttle)

    log_f.close()
    elapsed = time.monotonic() - t0
    print(f"\n=== Injection complete in {elapsed:.0f}s ===", file=sys.stderr)
    print(f"Sent: {sent_count}    Failed: {failed}", file=sys.stderr)
    print(f"Log:  {log_path}", file=sys.stderr)
    print(f"\nThe EC2 watcher polls every 60s and handles up to 10 messages per poll.", file=sys.stderr)
    print(f"Expected total processing time: ~30–45 min for all {sent_count} messages.", file=sys.stderr)
    print(f"\nWhile waiting:", file=sys.stderr)
    print(f"  • Gmail label 'BFA/Shadow-Review' fills up as drafts get created", file=sys.stderr)
    print(f"  • Run 'aws logs tail /bharati-fire/watcher --follow --region ap-south-1 --profile admin' for live progress", file=sys.stderr)
    print(f"  • Run 'scripts/demo_review_200.py' afterwards to grade them", file=sys.stderr)


if __name__ == "__main__":
    main()
