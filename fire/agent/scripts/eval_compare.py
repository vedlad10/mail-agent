"""Print a side-by-side comparison of agent draft vs ground-truth human reply
for a sample of threads from the latest eval.

Picks 4 high scorers, 4 low scorers, and 4 in the middle so the user sees the
full quality spectrum.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

DATA = Path("/Users/arnav/Downloads/fire/agent/data")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", default=str(DATA / "eval_report.json"))
    ap.add_argument("--drafts", default=str(DATA / "eval_drafts.jsonl"))
    ap.add_argument("--n_each", type=int, default=4)
    args = ap.parse_args()

    report = json.loads(Path(args.report).read_text())
    drafts = {json.loads(line)["thrid"]: json.loads(line) for line in open(args.drafts) if line.strip()}

    drafted = [r for r in report["rows"] if r["judge"].get("pricing_accuracy_score") is not None]

    def total(r):
        j = r["judge"]
        return ((j.get("pricing_accuracy_score") or 0)
                + (j.get("completeness_score") or 0)
                + (j.get("tone_alignment_score") or 0)
                - 2 * (j.get("hallucination_count") or 0))

    drafted_sorted = sorted(drafted, key=total)
    n = args.n_each
    bottom = drafted_sorted[:n]
    top = drafted_sorted[-n:]
    middle_idx = len(drafted_sorted) // 2
    mid = drafted_sorted[middle_idx - n // 2 : middle_idx + (n - n // 2)]

    sections = [("WORST", bottom), ("MIDDLE", mid), ("BEST", top)]

    for label, rows in sections:
        print()
        print("█" * 80)
        print(f"  {label}  ({len(rows)} samples)")
        print("█" * 80)
        for r in rows:
            tid = r["thrid"]
            d = drafts.get(tid, {})
            j = r["judge"]
            print()
            print("─" * 80)
            print(f"  thrid:    {tid}")
            print(f"  subject:  {r['inquiry_subject'][:90]}")
            print(f"  scores:   pricing={j.get('pricing_accuracy_score')}/5  "
                  f"completeness={j.get('completeness_score')}/5  "
                  f"tone={j.get('tone_alignment_score')}/5  "
                  f"halls={j.get('hallucination_count')}")
            print(f"  judge:    {(j.get('overall_assessment') or '')[:250]}")
            print()
            print("  ── ACTUAL HUMAN REPLY (Bharati Fire) ──")
            for line in (d.get("ground_truth") or "")[:1000].splitlines():
                print(f"    {line}")
            print()
            print("  ── AGENT DRAFT ──")
            for line in (d.get("agent_draft") or "")[:1500].splitlines():
                print(f"    {line}")
            if j.get("hallucinations"):
                print()
                print("  ⚠ Hallucinations flagged:")
                for h in j["hallucinations"]:
                    print(f"     - {h[:240]}")


if __name__ == "__main__":
    main()
