"""Deep dive on the V5 eval results.

For each draft, classify every hallucination by root cause and suggest the fix.
Output a JSON ranking that tells us which fix categories will close the most
defects.
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

DATA = Path("/Users/arnav/Downloads/fire/agent/data")
REPORT = DATA / "eval_report.json"
DRAFTS = DATA / "eval_drafts.jsonl"


# Root-cause buckets, ordered by how aggressively we can fix each.
ROOT_CAUSE_PATTERNS = [
    ("price_invented", [
        r"\bprice (?:fabricat|inven|made up|hallucin)",
        r"\b(?:rs[\.\s]|inr |₹)[\s\d,]+ (?:fabric|invent|hallucin|not in|not on|no source)",
        r"price.*not (?:in|on|present|appear|supported|found)",
        r"unit price.*(?:fabric|invent|hallucin)",
    ]),
    ("certification_invented", [
        r"\bisi (?:mark|cert|approv).*(?:fabric|invent|hallucin|not.*(?:catal|source|notes))",
        r"\bce (?:mark|approv).*(?:fabric|invent|hallucin|not.*(?:catal|source|notes))",
        r"is[ :]?15683.*not (?:in|stated|present|listed|supported)",
        r"iso[ -]?9001.*(?:fabric|invent|hallucin)",
        r"(?:solas|med|imo|irs|bv|dnv|abs).*(?:fabric|invent|not.*catalog)",
    ]),
    ("quantity_invented", [
        r"\bqty (?:of |is )?\d+ (?:fabric|invent|hallucin|not (?:in|present|stated|appear))",
        r"\bquantity.*(?:fabric|invent|hallucin|not (?:in|present|stated|appear|specif))",
        r"\b\d+\s*(?:nos|units|pieces|pcs).*(?:fabric|invent|hallucin|not (?:in|stated|appear))",
    ]),
    ("date_or_event_invented", [
        r"\bdate.*(?:fabric|invent|hallucin|not (?:in|present|stated|appear))",
        r"event (?:closing|end).*(?:fabric|invent|not.*thread)",
        r"\bdeadline.*(?:fabric|invent|hallucin)",
        r"\bvalidity (?:until|till|date).*(?:fabric|invent)",
    ]),
    ("name_or_address_invented", [
        r"address.*(?:fabric|invent|hallucin|not (?:in|present|stated|appear))",
        r"\bnamed?\b.*(?:fabric|invent|hallucin|not (?:in|present|stated|appear))",
        r"\b(?:dear|addressed).*(?:fabric|invent|incorrect)",
    ]),
    ("phone_or_contact_invented", [
        r"phone.*(?:fabric|invent|hallucin|not (?:in|present))",
        r"telefax.*(?:split|fabric|present.*direct|incorrect)",
        r"\bcontact.*(?:fabric|invent|hallucin)",
    ]),
    ("packing_terms_invented", [
        r"packing.*(?:per line|fabric|invent|not.*standard)",
        r"\bterms? (?:condition|clause).*(?:fabric|invent|not (?:in|present|appear))",
    ]),
    ("ref_number_invented", [
        r"reference (?:number|num).*(?:fabric|invent|hallucin|not exist|not.*thread)",
        r"\bquotation reference.*(?:fabric|invent|hallucin|not exist|not.*thread)",
        r"\boffer (?:no|number|ref).*(?:fabric|invent|not.*thread)",
        r"\bbf[ea].*(?:fabric|invent|fictional)",
        r"\bbfe/qtn.*(?:fabric|invent|fictional)",
    ]),
    ("attachment_claim_when_none", [
        r"(?:claim|state|say).*(?:attached|attachment).*(?:no|not|none|did not)",
        r"(?:please find attached|pfa).*(?:no.*attach|did not attach)",
    ]),
    ("misread_thread_context", [
        r"misread.*context",
        r"misidentif.*(?:recipient|purpose)",
        r"(?:already (?:sent|issued)|prior).*draft.*(?:not|missed|fresh)",
        r"chase.*(?:fresh|new).*(?:quot|reply)",
    ]),
    ("product_existence_claim", [
        r"\b(?:not (?:standard|available)|standard configuration).*(?:claim|stat|implied)",
        r"variant.*(?:fabric|invent|not.*range)",
        r"product.*(?:fabric|invent|not.*catalog)",
    ]),
]


def categorize(hall: str) -> str:
    h = hall.lower()
    for label, patterns in ROOT_CAUSE_PATTERNS:
        for p in patterns:
            if re.search(p, h):
                return label
    return "uncategorized"


def main() -> None:
    report = json.loads(REPORT.read_text())
    rows = report["rows"]
    drafts = {json.loads(l)["thrid"]: json.loads(l) for l in open(DRAFTS) if l.strip()}

    drafted = [r for r in rows if r["judge"].get("pricing_accuracy_score") is not None]

    # 1. Hallucination categories.
    cat_counts: Counter[str] = Counter()
    cat_examples: dict[str, list] = defaultdict(list)
    for r in drafted:
        for h in (r["judge"].get("hallucinations") or []):
            cat = categorize(h)
            cat_counts[cat] += 1
            if len(cat_examples[cat]) < 5:
                cat_examples[cat].append({
                    "thrid": r["thrid"],
                    "subject": r["inquiry_subject"][:80],
                    "hallucination": h[:300],
                })

    print("=" * 75)
    print("HALLUCINATION CATEGORIES (V5)")
    print("=" * 75)
    print(f"{'category':<32} {'count':>6}  {'pct':>6}")
    total = sum(cat_counts.values())
    for cat, n in cat_counts.most_common():
        pct = 100.0 * n / total
        print(f"{cat:<32} {n:>6}  {pct:>5.1f}%")
    print(f"{'TOTAL':<32} {total:>6}")

    # 2. Price mismatches — the catastrophic ones.
    print()
    print("=" * 75)
    print("PRICE MISMATCHES")
    print("=" * 75)
    mismatch_rows = [
        r for r in drafted
        if any(c.get("verdict") == "mismatch" for c in (r["judge"].get("price_claims") or []))
    ]
    print(f"Threads with at least one price mismatch: {len(mismatch_rows)}")
    for r in mismatch_rows:
        print(f"\n  thrid: {r['thrid']}")
        print(f"  subject: {r['inquiry_subject'][:80]}")
        for c in (r["judge"].get("price_claims") or []):
            if c.get("verdict") == "mismatch":
                print(f"    item: {c.get('item','?')}")
                print(f"      draft: {c.get('draft_price_inr')}  ground truth: {c.get('ground_truth_price_inr')}")

    # 3. Lowest-completeness drafts (highest-value to investigate).
    print()
    print("=" * 75)
    print("WORST 8 DRAFTS BY (completeness + zero hallucinations)")
    print("=" * 75)
    drafted_sorted = sorted(
        drafted,
        key=lambda r: (
            r["judge"].get("completeness_score", 0),
            -(r["judge"].get("hallucination_count") or 0),
        ),
    )
    for r in drafted_sorted[:8]:
        j = r["judge"]
        print(f"\n  thrid: {r['thrid']}  scores={j.get('pricing_accuracy_score')}/{j.get('completeness_score')}/{j.get('tone_alignment_score')} halls={j.get('hallucination_count')}")
        print(f"  subj: {r['inquiry_subject'][:80]}")
        print(f"  judge: {(j.get('overall_assessment') or '')[:300]}")

    # 4. Save a structured forensics file.
    forensics = {
        "v5_summary": {
            "n_drafted": len(drafted),
            "total_hallucinations": total,
            "drafts_with_zero_hall": sum(1 for r in drafted if (r["judge"].get("hallucination_count") or 0) == 0),
            "price_mismatches": len(mismatch_rows),
        },
        "hallucination_categories": [
            {"category": cat, "count": n, "examples": cat_examples.get(cat, [])}
            for cat, n in cat_counts.most_common()
        ],
        "price_mismatch_threads": [
            {
                "thrid": r["thrid"],
                "subject": r["inquiry_subject"],
                "claims": [c for c in (r["judge"].get("price_claims") or []) if c.get("verdict") == "mismatch"],
            }
            for r in mismatch_rows
        ],
        "worst_drafts": [
            {
                "thrid": r["thrid"],
                "subject": r["inquiry_subject"],
                "scores": {
                    "pricing": r["judge"].get("pricing_accuracy_score"),
                    "completeness": r["judge"].get("completeness_score"),
                    "tone": r["judge"].get("tone_alignment_score"),
                },
                "halls": r["judge"].get("hallucination_count"),
                "assessment": r["judge"].get("overall_assessment"),
            }
            for r in drafted_sorted[:15]
        ],
    }
    out = DATA / "v5_forensics.json"
    out.write_text(json.dumps(forensics, indent=2, ensure_ascii=False))
    print(f"\nWrote {out}")


if __name__ == "__main__":
    main()
