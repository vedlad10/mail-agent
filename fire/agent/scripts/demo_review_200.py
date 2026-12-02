"""Grade the drafts the watcher created from the 200 demo injections.

Reads data/demo_200_log.jsonl (the injection log), looks up each thread, finds
the agent's draft on it, and pulls back a quick summary:
  - draft created? yes/no
  - PDF attached? yes/no
  - intent (parsed back from the SQLite state if available locally)
  - draft body length

Output:
  data/demo_200_review.json — full per-thread results
  console — counts + a few worst/best examples

Usage:
  .venv/bin/python scripts/demo_review_200.py
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gmail_client import GmailClient  # noqa: E402

DATA = Path(os.environ.get("DATA_DIR", "/Users/arnav/Downloads/fire/agent/data"))
LOG = DATA / "demo_200_log.jsonl"
OUT = DATA / "demo_200_review.json"


def get_body_text(payload: dict) -> str:
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        d = payload["body"]["data"]
        try:
            return base64.urlsafe_b64decode(d + "=" * (-len(d) % 4)).decode("utf-8", errors="replace")
        except Exception:
            return ""
    for sp in payload.get("parts", []):
        r = get_body_text(sp)
        if r:
            return r
    return ""


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--log", default=str(LOG), help="JSONL injection log path")
    ap.add_argument("--out", default=str(OUT), help="JSON review output path")
    args = ap.parse_args()
    log_path = Path(args.log)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if not log_path.exists():
        raise SystemExit(f"No injection log at {log_path} — run demo_inject_200.py first.")

    rows: list[dict] = []
    for line in log_path.open():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    if not rows:
        raise SystemExit("Injection log is empty.")

    print(f"Reviewing {len(rows)} injected threads…", file=sys.stderr)

    g = GmailClient()
    results: list[dict] = []
    counts = Counter()

    for i, r in enumerate(rows, 1):
        msg_id = r["injected_msg_id"]
        try:
            msg = g._execute(
                lambda: g.svc.users().messages().get(
                    userId="me", id=msg_id, format="metadata",
                ),
                what=f"fetch injected metadata {msg_id}",
            )
            thrid = msg["threadId"]
            thread = g._execute(
                lambda: g.svc.users().threads().get(userId="me", id=thrid),
                what=f"fetch injected thread {thrid}",
            )
        except Exception as exc:
            results.append({**r, "error": f"thread fetch failed: {exc}"})
            counts["fetch_error"] += 1
            continue

        msgs = thread.get("messages") or []
        draft_msg = next((m for m in msgs if "DRAFT" in m.get("labelIds", [])), None)
        if not draft_msg:
            results.append({**r, "draft": None, "status": "no_draft_yet"})
            counts["no_draft_yet"] += 1
            continue

        parts = draft_msg["payload"].get("parts", [])
        pdfs = [p for p in parts if p.get("mimeType") == "application/pdf"]
        body = get_body_text(draft_msg["payload"]).strip()

        # Heuristic intent classification from the body shape (cheap; no LLM call).
        body_l = body.lower()
        if pdfs:
            intent = "quotation_with_pdf"
        elif any(k in body_l for k in ("acknowledge receipt", "purchase order", "proforma invoice")):
            intent = "po_or_pi"
        elif "reference our quotation" in body_l or "awaiting your" in body_l and "valued order" in body_l:
            intent = "status_chase"
        elif "outside our standard" in body_l or "outside our product range" in body_l:
            intent = "wrong_product"
        elif "sap ariba" in body_l or "participate in event" in body_l:
            intent = "rfp_invitation"
        elif "refilling" in body_l or "refill" in body_l:
            intent = "refill"
        elif "amc" in body_l or "annual maintenance" in body_l:
            intent = "amc"
        elif "internal note" in body_l or "forwarding for action" in body_l:
            intent = "internal_forward"
        else:
            intent = "inline_quotation_or_clarify"

        counts[intent] += 1
        results.append({
            **r,
            "draft_msg_id": draft_msg["id"],
            "draft_body_len": len(body),
            "has_pdf": bool(pdfs),
            "pdf_filename": pdfs[0].get("filename", "") if pdfs else "",
            "intent_heuristic": intent,
        })

        if i % 20 == 0 or i == 1:
            print(f"  [{i:>3}/{len(rows)}] reviewed", file=sys.stderr)

    out_path.write_text(json.dumps({"results": results}, indent=2, ensure_ascii=False))

    print()
    print("=" * 60, file=sys.stderr)
    print("REVIEW SUMMARY", file=sys.stderr)
    print("=" * 60, file=sys.stderr)
    print(f"Total injected:   {len(rows)}", file=sys.stderr)
    drafted = sum(1 for x in results if x.get("draft_msg_id"))
    pdfs = sum(1 for x in results if x.get("has_pdf"))
    print(f"With drafts:      {drafted} ({100*drafted/len(rows):.0f}%)", file=sys.stderr)
    print(f"With attached PDF:{pdfs} ({100*pdfs/max(1,drafted):.0f}% of drafts)", file=sys.stderr)
    print()
    print("By heuristic intent:", file=sys.stderr)
    for k, n in counts.most_common():
        print(f"  {k:<32} {n:>4}", file=sys.stderr)
    print()
    print(f"Per-row details: {out_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
