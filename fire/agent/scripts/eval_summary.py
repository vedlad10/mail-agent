"""Read data/eval_report.json and print a human-readable diagnostic summary.

Highlights the patterns that matter:
  - Aggregate scores
  - Most common hallucination categories
  - Cases where ground truth referenced an attachment ("PFA", "attached")
  - Worst drafts (lowest completeness/most hallucinations)
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

DATA = Path("/Users/arnav/Downloads/fire/agent/data")
REPORT = DATA / "eval_report.json"
DRAFTS = DATA / "eval_drafts.jsonl"


def main() -> None:
    report = json.loads(REPORT.read_text())
    rows = report["rows"]
    summary = report["summary"]

    drafted = [r for r in rows if r["judge"].get("pricing_accuracy_score") is not None]

    print("=" * 80)
    print("HEAD-LINE NUMBERS")
    print("=" * 80)
    for k, v in summary.items():
        if isinstance(v, float):
            v = round(v, 2)
        print(f"  {k}: {v}")

    print()
    print("=" * 80)
    print("HALLUCINATION CATEGORIES")
    print("=" * 80)
    halls: list[str] = []
    for r in drafted:
        halls.extend(r["judge"].get("hallucinations") or [])
    print(f"Total hallucinations across {len(drafted)} drafts: {len(halls)}")

    # Crude bucketing.
    buckets = Counter()
    for h in halls:
        h_lo = h.lower()
        if any(w in h_lo for w in ["isi", "is 15683", "is15683", "ce ", "iso "]):
            buckets["certification"] += 1
        elif any(w in h_lo for w in ["price", "rs.", "rs ", "₹", "rate"]):
            buckets["pricing"] += 1
        elif any(w in h_lo for w in ["lead time", "delivery", "stock", "available", "availability"]):
            buckets["lead_time/availability"] += 1
        elif any(w in h_lo for w in ["solas", "imo", "irs", "dnv", "bv", "marine", "abs"]):
            buckets["marine_certifications"] += 1
        elif any(w in h_lo for w in ["amc", "warranty", "guarantee"]):
            buckets["amc/warranty"] += 1
        elif any(w in h_lo for w in ["model", "configuration", "variant", "standard"]):
            buckets["product_existence_claims"] += 1
        elif any(w in h_lo for w in ["phone", "address", "contact", "email"]):
            buckets["contact_info"] += 1
        else:
            buckets["other"] += 1
    for cat, n in buckets.most_common():
        print(f"  {n:>3}  {cat}")

    print()
    print("=" * 80)
    print("ATTACHMENT GAP — drafts where the ground-truth reply referenced an attachment")
    print("=" * 80)
    drafts_lines = DRAFTS.read_text().splitlines()
    pairs = [json.loads(l) for l in drafts_lines if l.strip()]
    by_thrid = {p["thrid"]: p for p in pairs}
    attach_re = re.compile(
        r"\b(pfa|please find attached|please find enclosed|attached herewith|herewith attached|"
        r"as attached|as per attached|kindly find attached|as discussed.*attach)\b",
        re.IGNORECASE,
    )
    attach_count = 0
    for r in drafted:
        gt = (by_thrid.get(r["thrid"], {}) or {}).get("ground_truth", "")
        if gt and attach_re.search(gt):
            attach_count += 1
    print(f"  {attach_count}/{len(drafted)} drafted threads — ground truth contained an attachment marker")

    print()
    print("=" * 80)
    print("TOP 5 WORST DRAFTS (lowest completeness)")
    print("=" * 80)
    drafted_sorted = sorted(
        drafted,
        key=lambda r: (
            r["judge"].get("completeness_score", 0),
            -(r["judge"].get("hallucination_count") or 0),
        ),
    )
    for r in drafted_sorted[:5]:
        j = r["judge"]
        print(f"\n  thrid={r['thrid']}  scores={j.get('pricing_accuracy_score')}/{j.get('completeness_score')}/{j.get('tone_alignment_score')}  halls={j.get('hallucination_count')}")
        print(f"  subject: {r['inquiry_subject'][:90]}")
        print(f"  assessment: {(j.get('overall_assessment') or '')[:300]}")

    print()
    print("=" * 80)
    print("TOP 5 BEST DRAFTS (highest combined score)")
    print("=" * 80)
    best = sorted(
        drafted,
        key=lambda r: (
            (r["judge"].get("completeness_score") or 0)
            + (r["judge"].get("tone_alignment_score") or 0)
            + (r["judge"].get("pricing_accuracy_score") or 0)
            - 2 * (r["judge"].get("hallucination_count") or 0)
        ),
        reverse=True,
    )
    for r in best[:5]:
        j = r["judge"]
        print(f"\n  thrid={r['thrid']}  scores={j.get('pricing_accuracy_score')}/{j.get('completeness_score')}/{j.get('tone_alignment_score')}  halls={j.get('hallucination_count')}")
        print(f"  subject: {r['inquiry_subject'][:90]}")
        print(f"  assessment: {(j.get('overall_assessment') or '')[:300]}")

    # Score distributions.
    print()
    print("=" * 80)
    print("SCORE DISTRIBUTIONS (drafted=" + str(len(drafted)) + ")")
    print("=" * 80)
    for field in ("pricing_accuracy_score", "completeness_score", "tone_alignment_score"):
        dist = Counter(r["judge"].get(field) for r in drafted)
        print(f"\n  {field}:")
        for s in sorted(dist.keys(), key=lambda x: (x is None, x)):
            print(f"    {s}: {'#' * dist[s]} ({dist[s]})")

    # Hallucination distribution.
    print()
    halls_dist = Counter(r["judge"].get("hallucination_count") or 0 for r in drafted)
    print("  hallucination_count:")
    for s in sorted(halls_dist.keys()):
        print(f"    {s}: {'#' * halls_dist[s]} ({halls_dist[s]})")


if __name__ == "__main__":
    main()
