"""Print operational metrics for the running agent.

Reads the SQLite state DB and prints:
  - Total messages processed (last 14 days)
  - Daily breakdown by status (drafted / shadow_drafted / not_inquiry / error)
  - Counts by intent + audience
  - Last 20 events from the metrics log
"""
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from state import ProcessedStore  # noqa: E402


def main() -> None:
    store = ProcessedStore()
    con = store.con

    print("=" * 70)
    print("Daily processed counts (last 14 days)")
    print("=" * 70)
    daily = store.daily_counts()
    if not daily:
        print("(no data yet)")
    else:
        all_statuses = sorted({s for v in daily.values() for s in v})
        header = f"  {'date':<12}  " + "  ".join(f"{s:<22}" for s in all_statuses) + "  total"
        print(header)
        for d, byst in sorted(daily.items(), reverse=True):
            row = f"  {d:<12}  " + "  ".join(f"{byst.get(s,0):<22}" for s in all_statuses)
            row += f"  {sum(byst.values())}"
            print(row)

    print()
    print("=" * 70)
    print("Intent x Audience matrix (all-time)")
    print("=" * 70)
    cur = con.execute(
        "SELECT COALESCE(intent, '?'), COALESCE(audience, '?'), COUNT(*) "
        "FROM processed GROUP BY intent, audience ORDER BY 3 DESC"
    )
    rows = cur.fetchall()
    if not rows:
        print("(no data)")
    else:
        print(f"  {'intent':<24}  {'audience':<10}  count")
        for intent, aud, n in rows:
            print(f"  {intent:<24}  {aud:<10}  {n}")

    print()
    print("=" * 70)
    print("Quote sequence")
    print("=" * 70)
    cur = con.execute("SELECT value FROM counters WHERE name='quote_seq'")
    row = cur.fetchone()
    print(f"  Next quote will be #{(row[0] if row else 0) + 1}")

    print()
    print("=" * 70)
    print("Last 20 events")
    print("=" * 70)
    cur = con.execute(
        "SELECT ts, event, COALESCE(detail, '') FROM metrics ORDER BY ts DESC LIMIT 20"
    )
    for ts, event, detail in cur.fetchall():
        print(f"  {ts}  {event:<30}  {detail[:80]}")


if __name__ == "__main__":
    main()
