"""Audit no-draft outcomes from a mailbox replay.

The main judge marks rows without drafts as verdict="no_draft". This script
separates correct skips from missed action, using the historical Bharati reply
as ground truth when available.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm import complete_json  # noqa: E402


SYSTEM = """You are auditing no-draft outcomes from a sales mailbox agent.

Decide whether producing no draft was correct.

Return ONLY JSON:
{
  "verdict": "skip_ok" | "missed_action",
  "category": "noise|admin|sales_quote|service_refill|amc|status_chase|po_pi|rfp|wrong_product|other",
  "reason": "<one sentence>",
  "expected_action": "<what the agent should have drafted, or empty if skip_ok>"
}

Use "skip_ok" when the message is noise, payment/bank statement with no action,
marketing, logistics notification, OTP/newsletter, or a product clearly outside
Bharati Fire's scope.

Use "missed_action" when the historical reply shows Bharati took a customer,
sales, admin, quotation, service, PO/PI, status-chase, or tender action that the
agent should at least have drafted for human review."""


def _read_jsonl(path: Path) -> list[dict]:
    rows = []
    for line in path.open():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows


def _load_gt(path: Path) -> dict[str, dict]:
    out = {}
    for row in _read_jsonl(path):
        if row.get("thrid"):
            out[row["thrid"]] = row
    return out


def _done(path: Path) -> set[str]:
    if not path.exists():
        return set()
    return {r.get("thrid") for r in _read_jsonl(path) if r.get("thrid")}


def audit_one(row: dict, gt_map: dict[str, dict]) -> dict:
    gt = gt_map.get(row.get("thrid"), {})
    gt_reply = ((gt.get("reply") or {}).get("body") or "").strip()
    prompt = (
        f"Subject: {row.get('subject','')}\n"
        f"Inquiry from: {row.get('inquiry_from','')}\n\n"
        f"--- ORIGINAL INQUIRY ---\n{(row.get('inquiry_body') or '')[:3500]}\n\n"
        f"--- BHARATI'S HISTORICAL REPLY ---\n{gt_reply[:2500] if gt_reply else '(none found)'}\n"
    )
    verdict = complete_json(prompt, system=SYSTEM, max_tokens=800)
    return {
        "thrid": row.get("thrid"),
        "subject": row.get("subject"),
        "inquiry_from": row.get("inquiry_from"),
        "audit": verdict,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--judge", required=True, help="demo_judge.jsonl path")
    ap.add_argument("--gt", required=True, help="inquiry_reply.jsonl path")
    ap.add_argument("--out", required=True, help="no-draft audit JSONL path")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--resume", action="store_true")
    args = ap.parse_args()

    judge_path = Path(args.judge)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists() and not args.resume:
        raise SystemExit(f"Refusing to append to existing output {out_path}. Use --resume or a fresh --out.")

    rows = [
        r for r in _read_jsonl(judge_path)
        if (r.get("judge") or {}).get("verdict") == "no_draft"
    ]
    done = _done(out_path) if args.resume else set()
    rows = [r for r in rows if r.get("thrid") not in done]
    gt_map = _load_gt(Path(args.gt))
    print(f"No-draft rows to audit: {len(rows)}", file=sys.stderr)

    counts: Counter[str] = Counter()
    t0 = time.monotonic()
    with out_path.open("a") as f:
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = {ex.submit(audit_one, r, gt_map): r for r in rows}
            for i, fut in enumerate(as_completed(futures), start=1):
                try:
                    res = fut.result()
                except Exception as exc:
                    r = futures[fut]
                    res = {"thrid": r.get("thrid"), "subject": r.get("subject"), "audit_error": str(exc)[:200]}
                verdict = ((res.get("audit") or {}).get("verdict")
                           or ("audit_error" if res.get("audit_error") else "unknown"))
                counts[verdict] += 1
                f.write(json.dumps(res, ensure_ascii=False) + "\n")
                f.flush()
                if i % 10 == 0 or i == 1:
                    rate = i / max(0.1, time.monotonic() - t0)
                    print(f"  [{i:>3}/{len(rows)}] {verdict:<14} rate={rate:.1f}/s", file=sys.stderr)

    print("=== NO-DRAFT AUDIT ===", file=sys.stderr)
    for key, val in counts.most_common():
        print(f"  {key:<14} {val}", file=sys.stderr)


if __name__ == "__main__":
    main()
