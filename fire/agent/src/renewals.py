"""Refill and maintenance renewals: ask before the customer has to.

Every supply, refill or AMC visit starts a clock. Extinguishers need regular
maintenance and periodic refilling, so a customer served a year ago is due
again whether or not they remember. Fourteen years of mail already record who
was served and when; this module keeps that as service history, works out who
is coming due, and prepares a short renewal offer as a Gmail draft.

Drafts only, and only a few per run, so a person reads every one.
"""
from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from desk_common import (
    customer_key, greeting_name, is_customer_address, msg_time, new_part, now_utc,
    readable_subject,
)
from desk_store import DeskStore

KINDS = ("refill", "amc", "supply")

_REFILL = re.compile(r"\b(refill(?:ing|s)?|re-?fill|recharg\w*|hydro\s?-?test\w*|refil)\b", re.I)
_AMC = re.compile(r"\b(amc|annual maintenance|maintenance contract|servicing of)\b", re.I)
# Only an order or an explicit "come and collect" is evidence that we served
# the customer. A request for a quotation is not: they may have bought elsewhere,
# and a renewal mail saying "we refilled your extinguishers" would be untrue.
# "Please supply" is left out on purpose: RFQs say "please supply your best rates".
_ORDER = re.compile(r"\b(purchase order|work order|p\.?\s?o\.?\s*(?:no|number|#|copy|attached)"
                    r"|order (?:is )?(?:confirmed|placed|released)|please dispatch|goods receipt"
                    r"|material received|grn)\b", re.I)
_COLLECT = re.compile(r"\b(?:send|depute)\b.{0,40}\b(?:person|technician|team|vehicle|boy)\b.{0,60}"
                      r"\b(?:collect|pick\s?up|refill|service)|\bcollect\b.{0,40}\bextinguishers?\b",
                      re.I | re.S)

SERVICE_QUERY = ("newer_than:30d -in:sent (refill OR refilling OR AMC OR \"purchase order\" "
                 "OR \"work order\" OR \"PO No\")")


def interval_months() -> dict[str, int]:
    out = {"refill": 12, "amc": 12, "supply": 12}
    for part in os.environ.get("MAIL_RENEWAL_MONTHS", "").split(","):
        if "=" in part:
            kind, months = (p.strip() for p in part.split("=", 1))
            if kind in out and months.isdigit():
                out[kind] = int(months)
    return out


def classify_service(subject: str, body: str) -> str | None:
    """'refill', 'amc' or 'supply' when the mail shows we served them; else None."""
    text = f"{subject}\n{body[:2000]}"
    ordered = _ORDER.search(text)
    if not (ordered or _COLLECT.search(text)):
        return None
    if _REFILL.search(text):
        return "refill"
    if _AMC.search(text):
        return "amc"
    return "supply" if ordered else None


def _add_months(day: date, months: int) -> date:
    month = day.month - 1 + months
    year = day.year + month // 12
    month = month % 12 + 1
    return date(year, month, min(day.day, 28))


def record_from_message(desk: DeskStore, msg) -> bool:
    """A customer's PO, refill request or AMC mail becomes service history."""
    if not is_customer_address(msg.sender):
        return False
    kind = classify_service(msg.subject, new_part(msg.body))
    if not kind:
        return False
    return desk.add_service_event(
        customer_key=customer_key(msg.sender), customer_email=msg.sender,
        customer_name=msg.sender_name, kind=kind,
        happened_on=msg_time(msg).date().isoformat(),
        detail=(msg.subject or "")[:160], thread_id=msg.thread_id)


def scan_service_mail(gmail, desk: DeskStore, *, limit: int = 100) -> int:
    added = 0
    for message_id in gmail.list_unread(query=SERVICE_QUERY, max_results=limit):
        added += record_from_message(desk, gmail.fetch(message_id))
    return added


def seed_from_threads(desk: DeskStore, threads_path: Path) -> int:
    """Service history from the exported mailbox (data/threads.jsonl)."""
    added = 0
    with open(threads_path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                messages = json.loads(line)["messages"]
            except (ValueError, KeyError):
                continue
            for message in messages:
                sender = (message.get("from") or "").strip().lower()
                if not is_customer_address(sender):
                    continue
                subject = readable_subject(message.get("subject"))
                kind = classify_service(subject, new_part(message.get("body")))
                if not kind:
                    continue
                try:
                    happened = datetime.fromisoformat(message["date"]).date()
                except (KeyError, ValueError):
                    continue
                added += desk.add_service_event(
                    customer_key=customer_key(sender), customer_email=sender,
                    customer_name=None, kind=kind, happened_on=happened.isoformat(),
                    detail=subject[:160],
                    thread_id=message.get("thrid"))
                break                       # one event per thread is enough
    return added


def due_customers(desk: DeskStore, *, today: date | None = None,
                  window_days: int = 30) -> list[dict]:
    """Customers whose next service falls in the window, newest event per customer."""
    today = today or now_utc().date()
    months = interval_months()
    latest: dict[str, dict] = {}
    for event in desk.latest_service_events():
        current = latest.get(event["customer_key"])
        if current is None or event["happened_on"] > current["happened_on"]:
            latest[event["customer_key"]] = event
    due = []
    for event in latest.values():
        due_on = _add_months(date.fromisoformat(event["happened_on"]), months[event["kind"]])
        # Overdue by up to a quarter still counts; older than that the customer
        # has almost certainly been served by someone else.
        if today - timedelta(days=90) <= due_on <= today + timedelta(days=window_days):
            due.append({**event, "due_on": due_on.isoformat(),
                        "offered": desk.renewal_offered(event["customer_key"], event["kind"],
                                                        due_on.isoformat())})
    due.sort(key=lambda row: row["due_on"])
    return due


def offer_text(event: dict, style: dict | None = None) -> tuple[str, str]:
    """Subject and body for a renewal offer."""
    served = datetime.fromisoformat(event["happened_on"]).strftime("%B %Y")
    name = greeting_name(event.get("customer_name"))
    # Worded to match exactly what the record proves: an order or a service
    # request from them, in that month.
    record = {
        "refill": f"your refilling order with us in {served}, so the next refill and "
                  "maintenance is now due",
        "amc": f"your maintenance order with us in {served}, so the next annual maintenance "
               "is now due",
        "supply": f"your order for fire extinguishers with us in {served}. They are now due "
                  "for their annual maintenance check",
    }[event["kind"]]
    signoff = (style or {}).get("signoff") or "Thanks & Regards,\nBharati Fire Engineers"
    subject = "Fire extinguisher refill and maintenance due"
    body = (
        f"Dear {name},\n\n"
        f"Our records show {record}.\n\n"
        "We can collect the extinguishers from your site or service them on site, and return "
        "them refilled with an updated maintenance record. Please reply with the number and "
        "types of extinguishers and a convenient date, and we will send our quotation.\n\n"
        f"{signoff}"
    )
    return subject, body


def draft_offers(gmail, desk: DeskStore, *, today: date | None = None, dry_run: bool = False,
                 style: dict | None = None) -> list[dict]:
    """Prepare renewal drafts for customers coming due, a few per run."""
    limit = int(os.environ.get("MAIL_RENEWAL_MAX_DRAFTS", "10"))
    made = []
    for event in due_customers(desk, today=today):
        if event["offered"] or not event.get("customer_email"):
            continue
        if len(made) >= limit:
            break
        subject, body = offer_text(event, style)
        draft_id = None
        if not dry_run:
            draft_id = gmail.create_draft(to=event["customer_email"], subject=subject,
                                          body_text=body)
            desk.record_renewal_offer(event["customer_key"], event["kind"], event["due_on"],
                                      draft_id)
        made.append({"customer": event["customer_email"], "kind": event["kind"],
                     "due_on": event["due_on"], "draft_id": draft_id})
    return made
