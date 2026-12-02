"""Pull every drafted thread from Gmail, judge each via Claude, and produce a
comprehensive quality report.

For each injected thread (data/demo_200_log.jsonl):
  - fetch the thread; identify the agent's draft on it
  - extract the inquiry body, the agent draft, the ground-truth Bharati reply
    (from inquiry_reply.jsonl by thrid)
  - call Claude as a judge: scores + verdict + flagged issues

Parallelized via ThreadPoolExecutor for fetches AND judges.
Resilient: per-row try/except so one bad thread doesn't sink the run.
Resumable: writes line-by-line to data/demo_judge.jsonl; pass --resume to skip
finished thrids.

Output:
  data/demo_judge.jsonl  — one JSON line per thread
  console summary
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gmail_client import GmailClient  # noqa: E402
from llm import complete_json  # noqa: E402

DATA = Path(os.environ.get("DATA_DIR", "/Users/arnav/Downloads/fire/agent/data"))
LOG = DATA / "demo_200_log.jsonl"
GT = DATA / "inquiry_reply.jsonl"
OUT = DATA / "demo_judge.jsonl"


JUDGE_SYS = """You are auditing a sales-agent draft against the customer's
original inquiry and (when available) the actual reply Bharati Fire Engineers
sent in the past.

Verified company facts (NOT hallucinations even if echoed in the draft):
  - "ISO 9001:2015 certified", "Brand: FIRE FITE", GST 27AAAFB6446P1Z2
  - "TeleFax: +91 22 25681269 / 25684298"
  - "info@bharatifire.com / sales@bharatifire.com / www.bharatifire.com"
  - Standard terms: GST 18% extra (28% for some defence/marine), freight extra,
    packing 2% extra under Rs.1L, validity 30 days
  - Auto-generated quote references of the form BFE/QTN/FE/<n>-<YYYY>-AGT
    are valid identifiers. The 4-digit year suffix encodes the Indian fiscal
    year as YYYY: '2627' = FY 2026-27, '2728' = FY 2027-28, '2526' = FY 2025-26.
    DO NOT flag the year suffix as 'malformed', 'invalid', or 'fabricated'.
    These are correct, production-format references.
  - BFA-Q-XXXXXXXX is the legacy short form (also valid).

Score the draft. Return ONLY this JSON:

{
  "verdict": "good" | "acceptable" | "wrong",
  "intent_recognition_correct": true | false,
  "actionable_for_sales": true | false,
  "hallucinations": [
    {"category": "project_name|customer_name|quantity|price|certification|attachment_claim|date|product|other",
     "claim": "<exact text from draft>",
     "severity": "low|medium|high"}
  ],
  "missed_from_ground_truth": ["<short bullet of what GT did that draft did not>"],
  "comment": "<1-2 sentences explaining the verdict>"
}

Rubric:
- "good": no hallucinations, intent right, action appropriate, would send as-is
  (or one-line edit).
- "acceptable": minor issues (over-asking, slightly verbose, low-severity hallucination)
  but the human reviewer would still send after a small edit.
- "wrong": misread intent, fabricated material facts, or quoted wrong product —
  the draft would mislead the customer if sent."""


def _load_log(path: Path) -> list[dict]:
    out = []
    if not path.exists():
        return out
    for line in path.open():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    return out


def _load_ground_truth(path: Path) -> dict[str, dict]:
    out = {}
    if not path.exists():
        return out
    for line in path.open():
        line = line.strip()
        if not line:
            continue
        try:
            p = json.loads(line)
            out[p["thrid"]] = p
        except Exception:
            pass
    return out


def _load_done(out_path: Path) -> set[str]:
    done = set()
    if not out_path.exists():
        return done
    for line in out_path.open():
        try:
            done.add(json.loads(line)["thrid"])
        except Exception:
            pass
    return done


def _get_body(payload: dict) -> str:
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        d = payload["body"]["data"]
        try:
            return base64.urlsafe_b64decode(d + "=" * (-len(d) % 4)).decode("utf-8", errors="replace")
        except Exception:
            return ""
    for sp in payload.get("parts", []):
        r = _get_body(sp)
        if r:
            return r
    return ""


def fetch_thread_data(g: GmailClient, entry: dict) -> dict:
    """Fetch one thread + draft for an injected message with transient retries."""
    last_exc = None
    for attempt in range(5):
        try:
            msg = g._execute(
                lambda: g.svc.users().messages().get(
                    userId="me", id=entry["injected_msg_id"], format="metadata",
                ),
                what=f"fetch injected metadata {entry['injected_msg_id']}",
            )
            thrid = msg["threadId"]
            thread = g._execute(
                lambda: g.svc.users().threads().get(userId="me", id=thrid),
                what=f"fetch injected thread {thrid}",
            )
            msgs = thread.get("messages", []) or []
            inquiry_body = ""
            inquiry_msg = next((m for m in msgs if m["id"] == entry["injected_msg_id"]), None)
            if inquiry_msg:
                inquiry_body = _get_body(inquiry_msg["payload"]).strip()
            draft_msg = next((m for m in msgs if "DRAFT" in m.get("labelIds", [])), None)
            draft_body = ""
            has_pdf = False
            if draft_msg:
                draft_body = _get_body(draft_msg["payload"]).strip()
                parts = draft_msg["payload"].get("parts", [])
                has_pdf = any(p.get("mimeType") == "application/pdf" for p in parts)
            return {
                "thrid": entry["thrid"],
                "subject": entry.get("subject", ""),
                "inquiry_from": entry.get("from", ""),
                "inquiry_body": inquiry_body[:3500],
                "draft_body": draft_body[:3500] if draft_body else None,
                "has_pdf": has_pdf,
            }
        except Exception as exc:
            last_exc = exc
            time.sleep(1.5 * (attempt + 1))
    raise last_exc  # type: ignore[misc]


def judge_one(payload: dict, gt_reply: str) -> dict:
    if not payload.get("draft_body"):
        return {"verdict": "no_draft", "comment": "No draft was produced for this thread."}
    pdf_note = (
        f"\n\n[CONTEXT: The agent's draft has a real PDF attachment "
        f"({'YES' if payload.get('has_pdf') else 'NO'}). "
        f"If the body says 'please find attached' AND the PDF is present, "
        f"that is correct — do NOT flag as a hallucination.]"
    )
    prompt = (
        f"Subject: {payload['subject']}\n"
        f"Inquiry from: {payload['inquiry_from']}{pdf_note}\n\n"
        f"--- ORIGINAL INQUIRY ---\n{payload['inquiry_body']}\n\n"
        f"--- AGENT DRAFT ---\n{payload['draft_body']}"
        + (f"\n\n--- BHARATI'S ACTUAL REPLY (for reference) ---\n{gt_reply[:1500]}"
           if gt_reply else "")
    )
    return complete_json(prompt, system=JUDGE_SYS, max_tokens=1500)


def process_one(entry: dict, gt_map: dict[str, dict]) -> dict:
    try:
        # googleapiclient/httplib2 connections are not safe to share across
        # threads; create a client per worker task to avoid SSL/read corruption.
        g = GmailClient()
        payload = fetch_thread_data(g, entry)
    except Exception as exc:
        return {"thrid": entry["thrid"], "fetch_error": str(exc)}
    gt = gt_map.get(entry["thrid"], {})
    gt_reply = ((gt.get("reply") or {}).get("body") or "").strip() if gt else ""
    try:
        verdict = judge_one(payload, gt_reply)
    except Exception as exc:
        verdict = {"judge_error": str(exc)[:200]}
    return {
        **payload,
        "judge": verdict,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--resume", action="store_true",
                    help="skip thrids already in demo_judge.jsonl")
    ap.add_argument("--log", default=str(LOG), help="JSONL injection log path")
    ap.add_argument("--out", default=str(OUT), help="JSONL judge output path")
    ap.add_argument("--gt", default=str(GT), help="Ground-truth inquiry/reply JSONL path")
    args = ap.parse_args()
    log_path = Path(args.log)
    out_path = Path(args.out)
    gt_path = Path(args.gt)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    log = _load_log(log_path)
    if not log:
        raise SystemExit(f"No injection log at {log_path}; run demo_inject_200.py first.")
    gt = _load_ground_truth(gt_path)
    done = _load_done(out_path) if args.resume else set()

    todo = [e for e in log if e["thrid"] not in done]
    print(f"Total injected: {len(log)}; already judged: {len(done)}; to judge: {len(todo)}",
          file=sys.stderr)

    if out_path.exists() and not args.resume:
        raise SystemExit(f"Refusing to append to existing judge output {out_path}. Use --resume or a fresh --out path.")

    out_f = out_path.open("a")
    counts: Counter[str] = Counter()
    t0 = time.monotonic()
    completed = 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futures = {ex.submit(process_one, entry, gt): entry for entry in todo}
        for fut in as_completed(futures):
            res = fut.result()
            if "fetch_error" in res:
                counts["fetch_error"] += 1
                tag = "ERR"
            elif res.get("draft_body") is None:
                counts["no_draft"] += 1
                tag = "NO-DRAFT"
            elif "judge_error" in (res.get("judge") or {}):
                counts["judge_error"] += 1
                tag = "JUDGE-ERR"
            else:
                v = (res.get("judge") or {}).get("verdict") or "?"
                counts[v] += 1
                tag = v.upper()
            out_f.write(json.dumps(res, ensure_ascii=False) + "\n")
            out_f.flush()
            completed += 1
            if completed % 10 == 0 or completed == 1:
                rate = completed / max(0.1, time.monotonic() - t0)
                eta = (len(todo) - completed) / max(0.01, rate)
                print(f"  [{completed:>3}/{len(todo)}] {tag:<10}  rate={rate:.1f}/s  ETA={eta:.0f}s",
                      file=sys.stderr)

    out_f.close()
    print()
    print(f"=== JUDGED {completed} threads in {time.monotonic() - t0:.0f}s ===", file=sys.stderr)
    for k, n in counts.most_common():
        print(f"  {k:<14} {n}", file=sys.stderr)


if __name__ == "__main__":
    main()
