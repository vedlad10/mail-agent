"""Summarize a mailbox replay/judge run.

The judge output is intentionally row-level for auditability. This script turns
it into the high-signal operational view we need after every 200-thread replay:
verdict counts, PDF risk, hallucination clusters, no-draft rate, and examples.
"""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.open():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows


def _read_review(path: Path | None) -> dict[str, dict[str, Any]]:
    if not path or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except Exception:
        return {}
    rows = data.get("results") or []
    return {r.get("thrid"): r for r in rows if r.get("thrid")}


def _bucket_text(text: str) -> str:
    t = (text or "").lower()
    buckets = [
        ("attachment_or_boq", ("attachment", "attached", "pfa", "boq", "drawing", "annexure")),
        ("price", ("price", "rate", "rs.", "inr", "₹")),
        ("certification", ("isi", "ce", "irs", "solas", "marine", "approval", "certificat")),
        ("quantity", ("qty", "quantity", "nos", "pieces")),
        ("product_or_scope", ("wrong product", "model", "variant", "system", "scope")),
        ("thread_context", ("previous", "already", "thread", "chase", "follow")),
        ("admin_or_accounts", ("payment", "invoice", "gst", "debit", "deduction", "vendor")),
    ]
    for name, terms in buckets:
        if any(term in t for term in terms):
            return name
    return "other"


def _row_verdict(row: dict[str, Any]) -> str:
    judge = row.get("judge") or {}
    if row.get("fetch_error"):
        return "fetch_error"
    if judge.get("judge_error"):
        return "judge_error"
    return judge.get("verdict") or "unknown"


def summarize(judge_rows: list[dict[str, Any]], review_by_thrid: dict[str, dict[str, Any]]) -> dict[str, Any]:
    verdicts = Counter(_row_verdict(r) for r in judge_rows)
    pdf_by_verdict: Counter[str] = Counter()
    no_draft_rows = []
    wrong_rows = []
    hallucination_categories: Counter[str] = Counter()
    hallucination_severity: Counter[str] = Counter()
    missed_buckets: Counter[str] = Counter()
    wrong_examples: list[dict[str, Any]] = []
    by_review_intent: Counter[str] = Counter()

    for row in judge_rows:
        verdict = _row_verdict(row)
        if row.get("has_pdf"):
            pdf_by_verdict[verdict] += 1
        review = review_by_thrid.get(row.get("thrid")) or {}
        if review.get("intent_heuristic"):
            by_review_intent[review["intent_heuristic"]] += 1
        judge = row.get("judge") or {}
        if verdict == "no_draft":
            no_draft_rows.append(row)
        if verdict == "wrong":
            wrong_rows.append(row)
            if len(wrong_examples) < 12:
                wrong_examples.append({
                    "thrid": row.get("thrid"),
                    "subject": row.get("subject"),
                    "has_pdf": bool(row.get("has_pdf")),
                    "comment": judge.get("comment"),
                    "hallucinations": judge.get("hallucinations") or [],
                    "missed_from_ground_truth": judge.get("missed_from_ground_truth") or [],
                })
        for h in judge.get("hallucinations") or []:
            cat = h.get("category") or _bucket_text(h.get("claim", ""))
            hallucination_categories[cat] += 1
            hallucination_severity[h.get("severity") or "unknown"] += 1
        for missed in judge.get("missed_from_ground_truth") or []:
            missed_buckets[_bucket_text(missed)] += 1

    total = len(judge_rows)
    return {
        "total": total,
        "verdicts": dict(verdicts),
        "drafted": total - verdicts.get("no_draft", 0) - verdicts.get("fetch_error", 0),
        "no_draft": verdicts.get("no_draft", 0),
        "wrong": verdicts.get("wrong", 0),
        "good_or_acceptable": verdicts.get("good", 0) + verdicts.get("acceptable", 0),
        "pdf_by_verdict": dict(pdf_by_verdict),
        "wrong_with_pdf": pdf_by_verdict.get("wrong", 0),
        "hallucination_categories": dict(hallucination_categories.most_common()),
        "hallucination_severity": dict(hallucination_severity.most_common()),
        "missed_buckets": dict(missed_buckets.most_common()),
        "review_intent_heuristics": dict(by_review_intent.most_common()),
        "wrong_examples": wrong_examples,
    }


def write_markdown(summary: dict[str, Any], out: Path) -> None:
    lines = [
        "# Mailbox Replay Summary",
        "",
        "## Headline",
        "",
        f"- Total judged: {summary['total']}",
        f"- Verdicts: {summary['verdicts']}",
        f"- Good/acceptable: {summary['good_or_acceptable']}",
        f"- Wrong: {summary['wrong']}",
        f"- No draft: {summary['no_draft']}",
        f"- Wrong with PDF: {summary['wrong_with_pdf']}",
        "",
        "## Hallucination Clusters",
        "",
    ]
    for key, val in summary["hallucination_categories"].items():
        lines.append(f"- {key}: {val}")
    lines.extend(["", "## Missed Ground-Truth Clusters", ""])
    for key, val in summary["missed_buckets"].items():
        lines.append(f"- {key}: {val}")
    lines.extend(["", "## Review Intent Heuristics", ""])
    for key, val in summary["review_intent_heuristics"].items():
        lines.append(f"- {key}: {val}")
    lines.extend(["", "## Wrong Examples", ""])
    for ex in summary["wrong_examples"]:
        lines.append(f"- `{ex.get('thrid')}` | PDF={ex.get('has_pdf')} | {ex.get('subject')}")
        if ex.get("comment"):
            comment = re.sub(r"\s+", " ", str(ex["comment"])).strip()
            lines.append(f"  {comment}")
    out.write_text("\n".join(lines) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--judge", required=True, help="demo_judge.jsonl path")
    ap.add_argument("--review", help="demo_200_review.json path")
    ap.add_argument("--out-json", required=True, help="summary JSON path")
    ap.add_argument("--out-md", required=True, help="summary Markdown path")
    args = ap.parse_args()

    judge_path = Path(args.judge)
    review_path = Path(args.review) if args.review else None
    out_json = Path(args.out_json)
    out_md = Path(args.out_md)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_md.parent.mkdir(parents=True, exist_ok=True)

    summary = summarize(_read_jsonl(judge_path), _read_review(review_path))
    out_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False))
    write_markdown(summary, out_md)

    print(json.dumps({
        "total": summary["total"],
        "verdicts": summary["verdicts"],
        "wrong_with_pdf": summary["wrong_with_pdf"],
    }, indent=2))


if __name__ == "__main__":
    main()
