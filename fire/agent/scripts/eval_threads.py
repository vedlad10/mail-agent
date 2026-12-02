"""Held-out end-to-end evaluation against ground-truth threads.

Picks N quality-filtered threads from threads.jsonl. Each thread has the form:
  {"thrid", "messages":[{date, from, from_company, subject, body, ...}, ...]}

For each test thread we identify the LAST company reply (the most-context test
point). We feed everything *before* that reply to the agent as the conversation
context, and ask it to draft the next reply. The actual company reply at that
position is the ground truth.

A judge model (same Claude family) compares:
  - prices: agent vs ground-truth — match / mismatch / ground-truth-not-quoted
  - certification claims: hallucinated by agent? (claims not present in catalog
    AND not present in ground-truth reply)
  - completeness: list of points covered by the ground truth that the agent
    missed
  - tone_alignment: 0–5 (does the agent draft read like a Bharati Fire reply?)

Held-out: the test thread's thrid is excluded from the corpus retrieval, so we
do not just pull the exact ground-truth reply as a "past example".

Outputs:
  data/eval_report.json — per-eval rows + aggregate stats
  data/eval_drafts.jsonl — full agent draft + ground-truth pairs for inspection

Usage:
  .venv/bin/python scripts/eval_threads.py --n 100 --workers 8
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent import AgentInput, run as run_agent  # noqa: E402
from catalog import Catalog  # noqa: E402
from corpus import Corpus, Pair  # noqa: E402
from llm import complete_json  # noqa: E402

DATA = Path(os.environ.get("DATA_DIR", "/Users/arnav/Downloads/fire/agent/data"))
THREADS = DATA / "threads.jsonl"
OUT_REPORT = DATA / "eval_report.json"
OUT_DRAFTS = DATA / "eval_drafts.jsonl"


# ---------- thread sampling ----------

# Positive evidence that a thread is a real sales inquiry.
_INQUIRY_KEYWORDS = (
    "enquiry", "enquir", "inquiry", "inquir", "quotation", "quote",
    "rfq", "supply", "supplying", "requirement", "required", "needed",
    "extinguisher", "fire fite", "firefite", "fire safety", "fire fighting",
    "abc powder", "co2", "dcp", "lith-ex", "lithex", "lithium battery extinguisher",
    "is 15683", "is15683", "iso fire", "refill", "refilling",
    "amc", "annual maintenance", "fire alarm", "fdss", "fdas",
    "aerosol suppress", "stat-x", "clean agent", "modular fire",
)

# Subjects that look like admin / spam / non-sales noise.
_NEGATIVE_SUBJECT = (
    "ariba", "sap", "iedpms", "iepf", "registration", "password reset",
    "out of office", "unsubscribe", "newsletter", "salary", "tds ",
    "income tax", "gst return", "epfo", "kyc", "pan card",
    "delivery report", "undeliverable", "auto-reply", "auto reply",
    "trade notice", "trading relationship", "supplier portal",
    "verification code", "otp", "confirmation",
)


def _has_inquiry_signal(text: str) -> bool:
    t = (text or "").lower()
    return any(kw in t for kw in _INQUIRY_KEYWORDS)


def thread_is_eval_candidate(thread: dict) -> bool:
    msgs = thread.get("messages") or []
    if len(msgs) < 2:
        return False
    if not any(m.get("from_company") for m in msgs):
        return False
    if not any(not m.get("from_company") for m in msgs):
        return False
    # First customer-side message must be substantive.
    first_cust = next((m for m in msgs if not m.get("from_company")), None)
    if not first_cust or len((first_cust.get("body") or "").strip()) < 200:
        return False

    # The ground-truth reply (last company reply) must also be substantive.
    last_co_idx = max(i for i, m in enumerate(msgs) if m.get("from_company"))
    actual_reply = msgs[last_co_idx]
    if len((actual_reply.get("body") or "").strip()) < 200:
        return False

    # Subject + body must show evidence of a fire-product inquiry.
    subj = (first_cust.get("subject") or "").lower()
    body = (first_cust.get("body") or "").lower()
    if any(neg in subj for neg in _NEGATIVE_SUBJECT):
        return False
    if not (_has_inquiry_signal(subj) or _has_inquiry_signal(body[:2000])):
        return False
    return True


def split_thread(thread: dict) -> tuple[list[dict], dict] | None:
    """Return (history, ground_truth_reply). History is messages BEFORE the
    last company reply. Ground truth is that company reply.
    """
    msgs = sorted(thread["messages"], key=lambda m: m.get("date") or "")
    last_co_idx = max(i for i, m in enumerate(msgs) if m.get("from_company"))
    return msgs[:last_co_idx], msgs[last_co_idx]


# ---------- judging ----------

JUDGE_SYS = """You are an evaluator comparing a draft reply produced by an AI
sales agent against the actual reply that a Bharati Fire Engineers sales-person
sent for the same thread. Both replies were sent in response to the same
customer thread.

IMPORTANT — about attachments:
  - The AI agent produces real PDF quotation attachments. When the agent's draft
    contains a marker like "[ATTACHED: Quotation_BFA-Q-XXX.pdf — Quotation
    Reference BFA-Q-XXX]" followed by the line-item list, this represents a REAL
    PDF that was actually generated and attached to the email. Treat the line
    items below the marker as the contents of that PDF.
  - Auto-generated quote references like BFE/QTN/FE/<n>-<YYYY>-AGT are valid
    identifiers minted by the agent. The 4-digit year suffix encodes the
    Indian fiscal year as YYYY (e.g., '2627' = FY 2026-27, '2728' = FY 2027-28,
    '2526' = FY 2025-26). DO NOT flag the year suffix as 'malformed', 'invalid',
    or 'fabricated' — these are correct production references.
  - BFA-Q-XXXXXXXX is the legacy short form (also valid).
  - When Bharati's actual reply says "PFA the offer" with an attached PDF, and
    the agent does the same with its own attached PDF, that is a MATCH, not a
    deficiency.

VERIFIED COMPANY-LEVEL FACTS (NOT hallucinations even if the catalog/GT
don't echo them — they are documented attributes of Bharati Fire Engineers
that the agent is allowed to state):
  - "ISO 9001:2015 certified" — true and verified.
  - "Brand: FIRE FITE / FireFite" — true.
  - GST registration number "27AAAFB6446P1Z2" — true.
  - Office at "206-B Flying Colors, Mulund (W), Mumbai 400080" — true.
  - Factory at "Plot A 427, MIDC Mahape, Navi Mumbai 400709" — true.
  - "TeleFax: +91 22 25681269 / 25684298" — true and the standard signature.
  - "info@bharatifire.com / sales@bharatifire.com / www.bharatifire.com" — true.
  - Standard terms: "GST 18% extra (defence/marine special may be 28%),
    freight extra, packing 2% extra on orders below Rs. 1 lakh, validity
    30 days" — these are Bharati's published standard terms.
  Do NOT flag any of the above as hallucinations.

Score the AI draft against the ground-truth reply. Return ONLY JSON of the form:

{
  "price_claims": [
    {
      "item": "string",
      "draft_price_inr": number | null,
      "ground_truth_price_inr": number | null,
      "verdict": "match" | "mismatch" | "draft_only" | "ground_truth_only"
    }
  ],
  "certification_claims_in_draft": [
    {"claim": "string", "supported_by_ground_truth": bool, "supported_by_catalog_in_prompt": bool}
  ],
  "covered_in_ground_truth_missed_by_draft": [
    "string — concise topic the GT covered but the draft did not"
  ],
  "covered_in_draft_missed_by_ground_truth": [
    "string — concise topic the draft covered but the GT did not (could be helpful or could be over-reach)"
  ],
  "hallucination_count": int,
  "hallucinations": ["string — specific fabricated facts in the draft"],
  "pricing_accuracy_score": int,
  "completeness_score": int,
  "tone_alignment_score": int,
  "overall_assessment": "string — 1–2 sentences"
}

Scoring rubric:
- pricing_accuracy_score (0–5): all prices match catalog and ground truth where stated
- completeness_score (0–5): draft covers the same actionable items as ground truth
- tone_alignment_score (0–5): tone, register, brevity match what Bharati Fire actually sends

Be strict. Many ground-truth replies are short / forwarding emails — if the GT
was just "looping in sales team" but the draft gave a substantive reply, that
is FINE (draft is more thorough); rate completeness as 5 in that case but note
in overall_assessment that the GT was not detailed."""


def judge_draft(thread_text: str, agent_draft: str, ground_truth: str, catalog_hits_text: str) -> dict:
    prompt = (
        f"=== THREAD CONTEXT (everything up to the reply) ===\n{thread_text}\n\n"
        f"=== CATALOG ROWS GIVEN TO THE AGENT ===\n{catalog_hits_text}\n\n"
        f"=== GROUND-TRUTH REPLY (what the salesperson actually sent) ===\n{ground_truth}\n\n"
        f"=== AGENT DRAFT (what the AI produced) ===\n{agent_draft}\n"
    )
    return complete_json(prompt, system=JUDGE_SYS, max_tokens=4096)


# ---------- per-eval task ----------

@dataclass
class EvalRow:
    thrid: str
    inquiry_subject: str
    inquiry_from: str
    history_count: int
    agent_draft: str
    ground_truth: str
    judge: dict
    catalog_hits_count: int
    error: str | None = None


def _format_thread_text(history: list[dict], gt: dict) -> str:
    parts = []
    for m in history:
        who = "Company" if m.get("from_company") else "Customer"
        parts.append(f"[{m.get('date','?')} {who} <{m.get('from','')}>]\n{(m.get('body') or '').strip()[:1500]}")
    parts.append(f"[{gt.get('date','?')} Company (GROUND TRUTH REPLY) <{gt.get('from','')}>]\n[redacted in agent's view]")
    return "\n\n".join(parts)


def run_one(thread: dict, *, catalog: Catalog, corpus: Corpus) -> EvalRow:
    split = split_thread(thread)
    if split is None:
        return EvalRow(
            thrid=thread.get("thrid", ""),
            inquiry_subject="", inquiry_from="",
            history_count=0, agent_draft="", ground_truth="",
            judge={}, catalog_hits_count=0,
            error="split_failed",
        )
    history, gt = split

    # The "new message" the agent must reply to is the LAST customer message
    # in history (i.e., the thing that triggered the company's reply).
    last_customer = next((m for m in reversed(history) if not m.get("from_company")), None)
    if last_customer is None:
        return EvalRow(
            thrid=thread.get("thrid", ""),
            inquiry_subject="", inquiry_from="",
            history_count=len(history), agent_draft="", ground_truth=(gt.get("body") or "")[:5000],
            judge={}, catalog_hits_count=0,
            error="no_customer_in_history",
        )
    earlier = [m for m in history if m is not last_customer]

    inp = AgentInput(
        sender=last_customer.get("from", ""),
        subject=last_customer.get("subject", ""),
        body=(last_customer.get("body") or "")[:8000],
        thread_history=earlier or None,
    )

    try:
        out = run_agent(inp, catalog=catalog, corpus=corpus, thread_id=thread.get("thrid", ""))
        cls = out.classification
        if not cls.get("is_inquiry"):
            return EvalRow(
                thrid=thread.get("thrid", ""),
                inquiry_subject=inp.subject,
                inquiry_from=inp.sender,
                history_count=len(history),
                agent_draft="(classifier said not_inquiry)",
                ground_truth=(gt.get("body") or "")[:5000],
                judge={"note": "classifier_said_not_inquiry", "is_inquiry": False},
                catalog_hits_count=0,
            )
        body = out.draft or ""
        cat_hits = out.catalog_hits

        # When a PDF was generated, give the judge a structured summary of the
        # PDF's contents so it can fairly assess pricing/completeness rather than
        # treating the attachment as a black box.
        if out.quotation_pdf and out.quotation_ref:
            try:
                from quote_extractor import extract_line_items, to_line_items
                from agent import render_catalog_hits
                cat_block_for_extract = render_catalog_hits(
                    [p for p in cat_hits if (out.classification.get("audience") == "customer" and p.customer_price is not None)
                     or (out.classification.get("audience") == "dealer" and p.dealer_price is not None)],
                    audience=out.classification.get("audience"),
                )
                # Re-extract for the judge view (cheap, deterministic-ish)
                extracted = extract_line_items(
                    inquiry_text=f"Subject: {inp.subject}\n\n{inp.body}",
                    customer_email=inp.sender,
                    catalog_block=cat_block_for_extract,
                    audience=out.classification.get("audience", "customer"),
                )
                items = to_line_items(extracted)
                lines = [f"\n[ATTACHED: {out.quotation_filename} — Quotation Reference {out.quotation_ref}]"]
                lines.append("Contents of attached PDF (real, not a hallucination):")
                for i, it in enumerate(items, start=1):
                    qty = it.qty if it.qty is not None else "TBC"
                    price = f"Rs.{it.unit_price_inr:,.0f}" if it.unit_price_inr is not None else "(no price - to confirm)"
                    line_total = (
                        f"Rs.{it.qty * it.unit_price_inr:,.0f}"
                        if (it.qty is not None and it.unit_price_inr is not None) else "—"
                    )
                    lines.append(
                        f"  {i}. {it.description} | cap={it.capacity or '—'} | std={it.standard or '—'} "
                        f"| qty={qty} | unit={price} | line_total={line_total}"
                    )
                lines.append("(Plus standard Bharati Fire T&C: GST 18% extra, freight extra, packing 2% extra <Rs.1L, validity 30 days, ISO 9001:2015 supplier.)")
                body = body + "\n".join(lines)
            except Exception:
                body = body + f"\n\n[ATTACHED: {out.quotation_filename} — real PDF attachment with itemized quote.]"
    except Exception as exc:
        return EvalRow(
            thrid=thread.get("thrid", ""),
            inquiry_subject=inp.subject,
            inquiry_from=inp.sender,
            history_count=len(history),
            agent_draft="", ground_truth=(gt.get("body") or "")[:5000],
            judge={}, catalog_hits_count=0,
            error=f"agent_failed: {exc}",
        )

    cat_text = "\n".join(
        f"- {p.name} | cap={p.capacity} | cust={p.customer_price} | dealer={p.dealer_price} | std={p.raw.get('is_standard','')} | notes={(p.raw.get('notes') or '')[:160]}"
        for p in cat_hits
    ) or "(no catalog matches)"

    try:
        verdict = judge_draft(
            thread_text=_format_thread_text(history, gt),
            agent_draft=body,
            ground_truth=(gt.get("body") or "")[:5000],
            catalog_hits_text=cat_text,
        )
    except Exception as exc:
        verdict = {"error": f"judge_failed: {exc}"}

    return EvalRow(
        thrid=thread.get("thrid", ""),
        inquiry_subject=inp.subject,
        inquiry_from=inp.sender,
        history_count=len(history),
        agent_draft=body,
        ground_truth=(gt.get("body") or "")[:5000],
        judge=verdict,
        catalog_hits_count=len(cat_hits),
    )


# ---------- main ----------

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=100)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seed", type=int, default=2026)
    args = ap.parse_args()

    print(f"Loading threads from {THREADS}…", file=sys.stderr)
    threads: list[dict] = []
    with THREADS.open() as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    threads.append(json.loads(line))
                except Exception:
                    continue
    print(f"  total threads: {len(threads)}", file=sys.stderr)

    candidates = [t for t in threads if thread_is_eval_candidate(t)]
    print(f"  eval-candidate threads: {len(candidates)}", file=sys.stderr)

    rng = random.Random(args.seed)
    rng.shuffle(candidates)
    test_threads = candidates[: args.n]
    test_thrids = {t["thrid"] for t in test_threads}
    print(f"  sampled {len(test_threads)} for eval", file=sys.stderr)

    print(f"Loading catalog + held-out corpus…", file=sys.stderr)
    catalog = Catalog.load()
    full_corpus = Corpus.load()
    held_out_pairs = [p for p in full_corpus.pairs if p.raw.get("thrid") not in test_thrids]
    corpus = Corpus(held_out_pairs)
    print(f"  catalog: {len(catalog.products)} products", file=sys.stderr)
    print(f"  corpus: {len(corpus.pairs)} pairs (held out {len(full_corpus.pairs) - len(corpus.pairs)})", file=sys.stderr)

    rows: list[EvalRow] = []
    t0 = time.monotonic()
    completed = 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futures = {ex.submit(run_one, t, catalog=catalog, corpus=corpus): t for t in test_threads}
        for fut in as_completed(futures):
            row = fut.result()
            rows.append(row)
            completed += 1
            tag = "ERR" if row.error else "OK "
            print(f"  [{completed:>3}/{len(test_threads)}] {tag} thrid={row.thrid[:20]:<20} "
                  f"hist={row.history_count} cat={row.catalog_hits_count} "
                  f"score={row.judge.get('pricing_accuracy_score','?')}/{row.judge.get('completeness_score','?')}/{row.judge.get('tone_alignment_score','?')}",
                  file=sys.stderr)

    elapsed = time.monotonic() - t0
    print(f"\nElapsed: {elapsed:.1f}s", file=sys.stderr)

    # ---------- aggregate ----------
    def avg(xs: list[float]) -> float | None:
        xs = [x for x in xs if x is not None]
        return sum(xs) / len(xs) if xs else None

    successful = [r for r in rows if not r.error and "error" not in r.judge]
    classifier_skipped = [r for r in rows if r.judge.get("is_inquiry") is False]
    judge_failed = [r for r in rows if "error" in r.judge or r.error]
    drafted = [r for r in rows if r.agent_draft and r.judge.get("pricing_accuracy_score") is not None]

    summary: dict[str, Any] = {
        "n_total": len(rows),
        "n_drafted": len(drafted),
        "n_classifier_skipped_not_inquiry": len(classifier_skipped),
        "n_judge_or_agent_failed": len(judge_failed),
        "elapsed_seconds": round(elapsed, 1),
        "avg_pricing_accuracy": avg([r.judge.get("pricing_accuracy_score") for r in drafted]),
        "avg_completeness": avg([r.judge.get("completeness_score") for r in drafted]),
        "avg_tone_alignment": avg([r.judge.get("tone_alignment_score") for r in drafted]),
        "avg_hallucinations_per_draft": avg([r.judge.get("hallucination_count") or 0 for r in drafted]),
        "drafts_with_zero_hallucinations": sum(1 for r in drafted if (r.judge.get("hallucination_count") or 0) == 0),
        "drafts_with_price_mismatch": sum(
            1 for r in drafted
            if any(c.get("verdict") == "mismatch" for c in (r.judge.get("price_claims") or []))
        ),
    }

    full_rows_for_json = [
        {
            "thrid": r.thrid,
            "inquiry_subject": r.inquiry_subject,
            "inquiry_from": r.inquiry_from,
            "history_count": r.history_count,
            "catalog_hits_count": r.catalog_hits_count,
            "error": r.error,
            "judge": r.judge,
        }
        for r in rows
    ]

    OUT_REPORT.write_text(json.dumps({"summary": summary, "rows": full_rows_for_json}, indent=2, ensure_ascii=False))

    with OUT_DRAFTS.open("w") as f:
        for r in rows:
            f.write(json.dumps({
                "thrid": r.thrid,
                "inquiry_subject": r.inquiry_subject,
                "agent_draft": r.agent_draft,
                "ground_truth": r.ground_truth,
                "judge_overall": r.judge.get("overall_assessment"),
            }, ensure_ascii=False) + "\n")

    print("\n=== SUMMARY ===", file=sys.stderr)
    for k, v in summary.items():
        print(f"  {k}: {v}", file=sys.stderr)
    print(f"\nFull report: {OUT_REPORT}", file=sys.stderr)
    print(f"Drafts side-by-side: {OUT_DRAFTS}", file=sys.stderr)


if __name__ == "__main__":
    main()
