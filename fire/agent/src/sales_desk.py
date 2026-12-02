"""The sales desk: one pass over the inbox that chases business, not just mail.

The reply agent answers what arrives. The desk looks for money left on the
table: quotes nobody chased, enquiries nobody answered, tenders about to close,
customers due for a refill, payments that do not match. It runs on a timer
(deploy/bharati-fire-agent-sales.timer) or from the control panel, creates
Gmail drafts only, and tells the people who act on it by WhatsApp.

    run(gmail, store, desk)     the daily pass against live Gmail
    seed(desk, threads_path)    learn from the exported mailbox once
    summary(desk, store)        what the control panel and digest show
"""
from __future__ import annotations

import json
import logging
import statistics
from datetime import datetime
from pathlib import Path

import approvals
import customer_card
import followups
import house_style
import payments
import renewals
import tenders
from desk_common import IST, is_customer_address, is_ours, iso, new_part, now_utc, parse_iso
from desk_store import DeskStore

log = logging.getLogger("agent.sales_desk")


def _step(report: dict, name: str, fn, *args, **kwargs):
    """Run one check; a failure is reported, and the other checks still run."""
    try:
        report[name] = fn(*args, **kwargs)
    except Exception as exc:                    # pragma: no cover - logged for the operator
        log.exception("sales desk step %s failed", name)
        report.setdefault("errors", []).append(f"{name}: {exc}")
        report[name] = None
    return report[name]


def run(gmail, store, desk: DeskStore, *, dry_run: bool = False, now: datetime | None = None,
        notify=approvals.notify) -> dict:
    now = now or now_utc()
    style = house_style.load_style()
    report: dict = {"started_at": iso(now), "dry_run": dry_run}
    _step(report, "sent_quotes_tracked", followups.track_sent_quotes, gmail, desk)
    _step(report, "quotes", followups.refresh_quotes, gmail, desk, now=now, dry_run=dry_run,
          style=style)
    _step(report, "enquiries_found", followups.discover_inquiries, gmail, desk)
    _step(report, "unanswered", followups.check_unanswered, gmail, desk, now=now, dry_run=dry_run)
    _step(report, "tenders", tenders.scan_tenders, gmail, desk)
    reminders = _step(report, "tender_reminders", tenders.due_reminders, desk, now=now) or []
    _step(report, "payments", payments.scan_payments, gmail, desk)
    _step(report, "service_events", renewals.scan_service_mail, gmail, desk)
    _step(report, "renewal_drafts", renewals.draft_offers, gmail, desk, today=now.date(),
          dry_run=dry_run, style=style)
    _step(report, "edits_learned", house_style.collect_edits, gmail, store, desk)
    if not dry_run:
        _step(report, "avoid", house_style.refresh_avoid_list, desk)
        for tender in reminders:
            desk.mark_reminded(tender["event_key"], tender["stage"])
            if tender.get("message_id"):
                try:
                    gmail.modify_labels(tender["message_id"], add=[tenders.LABEL_TENDER])
                except Exception as exc:
                    report.setdefault("errors", []).append(f"tender label: {exc}")
        text = alert_text(report, now=now)
        recipients = approvals.phones("MAIL_ALERT_PHONES")
        report["alert"] = text
        report["alerted"] = notify(text, recipients) if text and recipients else 0
        desk.set_state("last_run", iso(now))
        desk.set_state("last_report", json.dumps(report, ensure_ascii=False, default=str))
    return report


def alert_text(report: dict, *, now: datetime | None = None) -> str | None:
    """One WhatsApp message with only what is new since the last pass."""
    now = now or now_utc()
    lines = []
    quotes = report.get("quotes") or {}
    if quotes.get("followups"):
        lines.append(f"• {len(quotes['followups'])} quote follow-up drafts ready in Gmail")
    if quotes.get("won"):
        lines.append(f"• {quotes['won']} quote(s) turned into orders")
    if quotes.get("cold"):
        lines.append(f"• {quotes['cold']} quote(s) gone cold after all follow-ups: worth a call")
    waiting = (report.get("unanswered") or {}).get("new_alerts") or []
    if waiting:
        names = ", ".join(f"{w.get('sender_name') or w['sender']} ({w['hours_waiting']:.0f} h)"
                          for w in waiting[:4])
        lines.append(f"• {len(waiting)} enquiry(ies) not answered: {names}")
    for tender in report.get("tender_reminders") or []:
        lines.append("• " + tenders.reminder_text(tender).replace("\n", " · "))
    renewal_drafts = report.get("renewal_drafts") or []
    if renewal_drafts:
        lines.append(f"• {len(renewal_drafts)} refill/maintenance renewal offers drafted")
    paid = report.get("payments") or {}
    if paid.get("short") or paid.get("unmatched"):
        lines.append(f"• Payments to check: {paid.get('short', 0)} short, "
                     f"{paid.get('unmatched', 0)} unmatched")
    if not lines:
        return None
    return f"BFA sales desk, {now.astimezone(IST):%d %b %I:%M %p}\n" + "\n".join(lines)


def summary(desk: DeskStore, store=None, *, now: datetime | None = None) -> dict:
    """Everything the control panel and the digest show, without calling Gmail."""
    now = now or now_utc()
    quotes = desk.quotes()
    def total(rows):
        return round(sum(q["total_inr"] or 0 for q in rows))
    by_status = {s: [q for q in quotes if q["status"] == s]
                 for s in ("open", "replied", "won", "lost", "cold")}
    open_list = sorted(by_status["open"] + by_status["cold"],
                       key=lambda q: q["quoted_at"])[:40]
    for quote in open_list:
        sent = parse_iso(quote["quoted_at"])
        quote["days_since_quote"] = round((now - sent).total_seconds() / 86400, 1) if sent else None
    hours_limit = followups.alert_hours()
    waiting = []
    for row in desk.open_inquiries():
        received = parse_iso(row["received_at"])
        hours = (now - received).total_seconds() / 3600 if received else 0
        if hours >= hours_limit:
            waiting.append({**row, "hours_waiting": round(hours, 1)})
    pay_rows = desk.payments()
    pay_counts: dict[str, int] = {}
    for row in pay_rows:
        pay_counts[row["status"]] = pay_counts.get(row["status"], 0) + 1
    style = house_style.load_style()
    last_report = desk.get_state("last_report")
    history = desk.get_state("history_stats")
    return {
        "generated_at": iso(now),
        "last_run": desk.get_state("last_run"),
        "last_errors": (json.loads(last_report).get("errors") if last_report else None),
        "quotes": {
            "open": len(by_status["open"]), "open_value_inr": total(by_status["open"]),
            "replied": len(by_status["replied"]), "won": len(by_status["won"]),
            "won_value_inr": total(by_status["won"]), "lost": len(by_status["lost"]),
            "cold": len(by_status["cold"]),
            "followups_drafted": sum(q["followups"] for q in quotes),
            "list": open_list,
        },
        "unanswered": sorted(waiting, key=lambda r: -r["hours_waiting"])[:40],
        "response": followups.response_stats(desk),
        "tenders": tenders.open_tenders(desk, now=now)[:40],
        "renewals": renewals.due_customers(desk, today=now.date())[:40],
        "renewal_offers": len(desk.renewal_offers()),
        "payments": {"counts": pay_counts, "list": pay_rows[:40]},
        "style": {
            "replies_studied": style.get("replies_studied", 0),
            "median_words": style.get("median_words"),
            "greetings": style.get("greetings", []),
            "signoff": style.get("signoff"),
            **house_style.edit_summary(desk),
        },
        "history": json.loads(history) if history else None,
    }


def history_stats(threads_path: Path) -> dict:
    """The baseline from past mail: reply speed, unanswered enquiries, quotes chased."""
    enquiries = unanswered = quotes_sent = quotes_answered = 0
    reply_hours: list[float] = []
    with open(threads_path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                messages = json.loads(line)["messages"]
            except (ValueError, KeyError):
                continue
            timed = []
            for message in messages:
                moment = parse_iso(message.get("date"))
                if moment:
                    timed.append((moment, message))
            if not timed:
                continue
            timed.sort(key=lambda pair: pair[0])
            first_time, first = timed[0]
            if is_customer_address(first.get("from")) and followups.looks_like_enquiry(
                    first.get("subject") or "", new_part(first.get("body")), first.get("labels")):
                enquiries += 1
                reply = next((t for t, m in timed[1:] if is_ours(m.get("from"))), None)
                if reply:
                    reply_hours.append((reply - first_time).total_seconds() / 3600)
                else:
                    unanswered += 1
            for index, (_, message) in enumerate(timed):
                text = f"{message.get('subject') or ''} {(message.get('body') or '')[:3000]}"
                if is_ours(message.get("from")) and customer_card._QUOTE_SENT.search(text):
                    quotes_sent += 1
                    quotes_answered += any(not is_ours(m.get("from")) for _, m in timed[index + 1:])
                    break
    reply_hours.sort()
    return {
        "enquiry_threads": enquiries,
        "enquiries_without_email_reply": unanswered,
        "median_first_reply_hours": round(statistics.median(reply_hours), 1) if reply_hours else None,
        "first_replies_over_24h": sum(h > 24 for h in reply_hours),
        "first_replies": len(reply_hours),
        "quotes_sent": quotes_sent,
        "quotes_answered": quotes_answered,
    }


def seed(desk: DeskStore, threads_path: Path) -> dict:
    """Learn from the exported mailbox: customers, service history, house style, baseline.

    Service history is rebuilt from scratch so a re-seed applies the current
    evidence rules; the next daily pass adds back the last 30 days of live mail.
    Renewal offers already drafted are kept, so nobody is offered twice.
    """
    desk.clear_service_events()
    out = {"customers_indexed": customer_card.build_history_index(desk, threads_path),
           "service_events": renewals.seed_from_threads(desk, threads_path)}
    style = house_style.learn_from_threads(threads_path)
    if style:
        house_style.save_style(style)
    out["house_style_replies"] = style.get("replies_studied", 0)
    stats = history_stats(threads_path)
    desk.set_state("history_stats", json.dumps(stats))
    out["history"] = stats
    return out
