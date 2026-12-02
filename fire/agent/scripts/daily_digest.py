"""Create a daily shadow-mode operations digest draft.

The digest is intentionally a draft, not a sent email. It gives the reviewer a
single place to see new drafts, skips, errors, unread backlog, and timers.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gmail_client import GmailClient  # noqa: E402
from state import ProcessedStore  # noqa: E402


LABEL_QUERIES = {
    "unread_inbox_7d": "label:inbox is:unread newer_than:7d",
    "drafts_7d": "in:drafts newer_than:7d",
    "shadow_review_7d": "label:BFA/Shadow-Review newer_than:7d",
    "needs_review_7d": "label:BFA/Needs-Review newer_than:7d",
    "errors_30d": "label:BFA/Error newer_than:30d",
}


def _estimate(gmail: GmailClient, query: str) -> int:
    resp = gmail._execute(
        lambda: gmail.svc.users().messages().list(userId="me", q=query, maxResults=10),
        what=f"digest query {query}",
    )
    return int(resp.get("resultSizeEstimate") or 0)


def _sales_desk_lines(store: ProcessedStore) -> list[str]:
    """The sales desk in a few lines: money waiting, people waiting, deadlines."""
    try:
        import sales_desk
        from desk_store import DeskStore
        desk = DeskStore(store.path)
        try:
            s = sales_desk.summary(desk, store)
        finally:
            desk.close()
    except Exception as exc:
        return ["", f"Sales desk: unavailable ({exc})"]
    q = s["quotes"]
    pay = s["payments"]["counts"]
    lines = ["", "Sales desk:",
             f"- open quotes: {q['open']} (Rs. {q['open_value_inr']:,} where the value is known)",
             f"- won: {q['won']} (Rs. {q['won_value_inr']:,}); gone cold, worth a call: {q['cold']}",
             f"- follow-up drafts created so far: {q['followups_drafted']}",
             f"- enquiries with no reply yet: {len(s['unanswered'])}"]
    for row in s["unanswered"][:5]:
        lines.append(f"    {row['hours_waiting']:.0f} h  {row.get('sender_name') or row['sender']}: "
                     f"{(row.get('subject') or '')[:60]}")
    closing = [t for t in s["tenders"] if t["hours_left"] is not None and t["hours_left"] <= 72]
    lines.append(f"- tenders closing within 3 days: {len(closing)}")
    for tender in closing[:5]:
        lines.append(f"    {tender['hours_left']:.0f} h  {tender.get('buyer') or ''}: "
                     f"{(tender.get('title') or '')[:70]}")
    lines.append(f"- renewals due in 30 days: {sum(1 for r in s['renewals'] if not r['offered'])} "
                 f"(offers drafted so far: {s['renewal_offers']})")
    lines.append(f"- payments: {pay.get('matched', 0)} matched, {pay.get('short', 0)} short, "
                 f"{pay.get('unmatched', 0) + pay.get('unread', 0)} to check")
    return lines


def build_digest(gmail: GmailClient, store: ProcessedStore) -> tuple[str, str]:
    now = datetime.now(timezone.utc)
    account = gmail.get_profile_email()
    subject = f"BFA shadow digest - {now.date().isoformat()}"

    lines = [
        f"BFA shadow digest - {now.isoformat(timespec='seconds')}",
        f"Mailbox: {account}",
        "",
        "Gmail queues:",
    ]
    for name, query in LABEL_QUERIES.items():
        lines.append(f"- {name}: {_estimate(gmail, query)}")

    con = store.con
    lines.extend(["", "Processed last 7 days:"])
    rows = con.execute(
        "SELECT date(processed_at), status, COUNT(*) "
        "FROM processed "
        "WHERE date(processed_at) >= date('now', '-7 day') "
        "GROUP BY 1,2 ORDER BY 1 DESC,2"
    ).fetchall()
    if rows:
        for d, status, count in rows:
            lines.append(f"- {d}: {status}={count}")
    else:
        lines.append("- no processed rows")

    lines.extend(["", "Latest events:"])
    events = con.execute(
        "SELECT ts, event, COALESCE(detail, '') "
        "FROM metrics ORDER BY ts DESC LIMIT 12"
    ).fetchall()
    if events:
        for ts, event, detail in events:
            lines.append(f"- {ts} {event} {detail[:90]}")
    else:
        lines.append("- no metric events")

    counters = con.execute(
        "SELECT status, COUNT(*) FROM processed GROUP BY status ORDER BY 2 DESC"
    ).fetchall()
    lines.extend(["", "All-time state:"])
    for status, count in counters:
        lines.append(f"- {status}: {count}")
    quote_count = con.execute("SELECT COUNT(*) FROM quote_history").fetchone()[0]
    customer_count = con.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
    lines.append(f"- quotes recorded: {quote_count}")
    lines.append(f"- customers recorded: {customer_count}")
    lines.extend(_sales_desk_lines(store))

    lines.extend([
        "",
        "Notes:",
        "- This digest is a draft only; nothing was sent automatically.",
        "- Review BFA/Needs-Review before sending customer-facing replies.",
    ])
    return subject, "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--print", action="store_true", help="print digest instead of creating a draft")
    ap.add_argument("--draft-to", default=os.environ.get("BFA_DIGEST_TO") or os.environ.get("GMAIL_ACCOUNT"))
    args = ap.parse_args()

    gmail = GmailClient()
    store = ProcessedStore()
    subject, body = build_digest(gmail, store)
    if args.print:
        print(subject)
        print()
        print(body)
        return
    to = args.draft_to
    if not to:
        to = gmail.get_profile_email()
    draft_id = gmail.create_draft(to=to, subject=subject, body_text=body)
    print(f"created digest draft {draft_id} to {to}")


if __name__ == "__main__":
    main()
