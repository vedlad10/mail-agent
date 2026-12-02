"""Compare two eval runs (e.g., v1 vs v2) thread-by-thread.

Both reports must use the same seed so the same threads are sampled. Outputs:
  - aggregate score deltas
  - per-thread improvements / regressions
  - hallucination category shifts
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

DATA = Path("/Users/arnav/Downloads/fire/agent/data")


def avg(xs: list[float]) -> float | None:
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def load_rows(path: Path) -> dict[str, dict]:
    report = json.loads(path.read_text())
    return {r["thrid"]: r for r in report["rows"]}


def main() -> None:
    if len(sys.argv) >= 3:
        v1_path = Path(sys.argv[1])
        v2_path = Path(sys.argv[2])
    else:
        v1_path = DATA / "eval_report_v1.json"
        v2_path = DATA / "eval_report.json"

    v1 = load_rows(v1_path)
    v2 = load_rows(v2_path)
    common = sorted(set(v1) & set(v2))

    print(f"v1: {v1_path.name} ({len(v1)} rows)")
    print(f"v2: {v2_path.name} ({len(v2)} rows)")
    print(f"Common thrids: {len(common)}")
    print()

    def score(r, k):
        return r["judge"].get(k)

    fields = ["pricing_accuracy_score", "completeness_score", "tone_alignment_score"]
    drafted_v1 = [r for r in v1.values() if score(r, "pricing_accuracy_score") is not None]
    drafted_v2 = [r for r in v2.values() if score(r, "pricing_accuracy_score") is not None]

    print("=" * 80)
    print("AGGREGATE SCORE DELTAS (drafted-only)")
    print("=" * 80)
    print(f"  drafts v1={len(drafted_v1)}  v2={len(drafted_v2)}")
    for f in fields:
        a1 = avg([score(r, f) for r in drafted_v1])
        a2 = avg([score(r, f) for r in drafted_v2])
        delta = (a2 or 0) - (a1 or 0)
        print(f"  {f:<28}  v1={a1:.2f}  v2={a2:.2f}  Δ={delta:+.2f}")
    h1 = avg([(r["judge"].get("hallucination_count") or 0) for r in drafted_v1])
    h2 = avg([(r["judge"].get("hallucination_count") or 0) for r in drafted_v2])
    print(f"  hallucinations_per_draft     v1={h1:.2f}  v2={h2:.2f}  Δ={(h2-h1):+.2f}")
    z1 = sum(1 for r in drafted_v1 if (r["judge"].get("hallucination_count") or 0) == 0)
    z2 = sum(1 for r in drafted_v2 if (r["judge"].get("hallucination_count") or 0) == 0)
    print(f"  zero-hallucination drafts    v1={z1}  v2={z2}  Δ={z2-z1:+d}")

    # Per-thread diffs
    print()
    print("=" * 80)
    print("PER-THREAD COMPLETENESS CHANGES")
    print("=" * 80)
    deltas = []
    for tid in common:
        c1 = score(v1[tid], "completeness_score")
        c2 = score(v2[tid], "completeness_score")
        if c1 is None or c2 is None:
            continue
        deltas.append((c2 - c1, tid, c1, c2, v1[tid].get("inquiry_subject", "")[:80]))
    deltas.sort()
    improved = [d for d in deltas if d[0] > 0]
    regressed = [d for d in deltas if d[0] < 0]
    same = [d for d in deltas if d[0] == 0]
    print(f"  improved: {len(improved)}   regressed: {len(regressed)}   same: {len(same)}")

    print("\n  Top 8 improvements:")
    for d in deltas[-8:][::-1]:
        print(f"    +{d[0]} ({d[2]} → {d[3]})  {d[4]}")
    print("\n  Top 8 regressions (these are red flags):")
    for d in deltas[:8]:
        if d[0] >= 0:
            break
        print(f"    {d[0]} ({d[2]} → {d[3]})  {d[4]}")

    # Hallucination category shift
    print()
    print("=" * 80)
    print("HALLUCINATION CATEGORY SHIFT")
    print("=" * 80)

    def bucket(halls):
        b = Counter()
        for h in halls or []:
            l = h.lower()
            if any(w in l for w in ["isi", "is 15683", "is15683", "ce ", "iso "]):
                b["certification"] += 1
            elif any(w in l for w in ["price", "rs.", "rs ", "rate"]):
                b["pricing"] += 1
            elif any(w in l for w in ["lead time", "delivery", "stock", "available"]):
                b["lead_time/avail"] += 1
            elif any(w in l for w in ["solas", "imo", "irs", "dnv", "bv", "marine", "abs"]):
                b["marine_certs"] += 1
            elif any(w in l for w in ["amc", "warranty"]):
                b["amc/warranty"] += 1
            elif any(w in l for w in ["model", "configuration", "variant", "standard"]):
                b["product_existence"] += 1
            elif any(w in l for w in ["phone", "address", "contact", "email"]):
                b["contact_info"] += 1
            elif any(w in l for w in ["quantity", "qty", "nos", " no.", "200"]):
                b["quantity"] += 1
            else:
                b["other"] += 1
        return b

    b1 = sum((bucket(r["judge"].get("hallucinations")) for r in drafted_v1), Counter())
    b2 = sum((bucket(r["judge"].get("hallucinations")) for r in drafted_v2), Counter())
    keys = sorted(set(b1) | set(b2))
    print(f"  {'category':<20}  {'v1':>4}  {'v2':>4}  {'Δ':>5}")
    for k in keys:
        v1c = b1.get(k, 0)
        v2c = b2.get(k, 0)
        print(f"  {k:<20}  {v1c:>4}  {v2c:>4}  {(v2c-v1c):>+5}")
    print(f"  {'TOTAL':<20}  {sum(b1.values()):>4}  {sum(b2.values()):>4}  {(sum(b2.values())-sum(b1.values())):>+5}")


if __name__ == "__main__":
    main()
