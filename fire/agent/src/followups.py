"""Quote follow-up autopilot and unanswered-enquiry alerts.

Two failures show up in fourteen years of company mail. Most quotations got no
written answer and nobody chased them; and about one enquiry in four waited
more than a day for a first reply. Both are cheap to catch from the thread
itself:

* A tracked quote whose thread has no customer message after we sent it gets a
  polite follow-up *draft* on day 3 and day 7 (configurable). A later customer
  message closes the chase, and words such as "purchase order" mark it won.
* An enquiry with no reply from any company address after a few hours is
  listed and alerted once.

Nothing here sends mail. Follow-ups are Gmail drafts on the customer's thread,
for a person to read and send.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta

from desk_common import (
    greeting_name, iso, is_customer_address, is_ours, msg_time, new_part, now_utc, parse_iso,
)
from desk_store import DeskStore

LABEL_FOLLOWUP = "BFA/Follow-Up"

WON = re.compile(
    r"\b(purchase order|work order|p\.?\s?o\.?\s*(?:no|number|#|copy|attached)"
    r"|order (?:is )?(?:confirmed|placed|released)|please (?:supply|dispatch|proceed)"
    r"|we are pleased to (?:place|confirm|award))", re.I)
LOST = re.compile(
    r"\b(not required|no longer required|not interested|order (?:has been )?(?:placed|finali[sz]ed)"
    r" (?:with|elsewhere)|regret to inform|requirement (?:is )?(?:cancel+ed|dropped|on hold))", re.I)

ENQUIRY_WORDS = re.compile(
    r"\b(enquir\w*|inquir\w*|quotation|quote|rfq|price|rates?|requirement|required|need)\b", re.I)
# An enquiry to a fire-safety company names fire-safety things; an exhibition
# invitation or an IPTV advert that says "best price" does not.
FIRE_WORDS = re.compile(
    r"fire|extingu|extng|\bco2\b|\babc\b|\bdcp\b|foam|refill|hydro\s?test|hydrant|hose reel"
    r"|sprinkler|suppression|aerosol|lith-?ex|\bamc\b|smoke|alarm|fm\s?200|clean agent", re.I)
PROMOTION = re.compile(
    r"unsubscribe|newsletter|webinar|exhibition|\bexpo\b|trade (?:show|fair)|free (?:trial|sample)"
    r"|we are (?:a |an )?(?:leading |professional )?(?:manufacturer|supplier|factory|exporter)"
    r"|digital marketing|seo services|website (?:design|development)|iptv|guest post", re.I)


def followup_days() -> tuple[int, ...]:
    raw = os.environ.get("MAIL_FOLLOWUP_DAYS", "3,7")
    days = tuple(sorted({int(v) for v in raw.split(",") if v.strip().isdigit() and int(v) > 0}))
    return days or (3, 7)


def cold_after_days() -> int:
    return int(os.environ.get("MAIL_COLD_AFTER_DAYS", "21"))


def alert_hours() -> float:
    return float(os.environ.get("MAIL_UNANSWERED_HOURS", "4"))


def _signoff(style: dict | None) -> str:
    return (style or {}).get("signoff") or "Thanks & Regards,\nBharati Fire Engineers"


def followup_text(quote: dict, number: int, style: dict | None = None) -> str:
    """Plain, short, and specific to the quote; no stock AI phrasing."""
    name = greeting_name(quote.get("customer_name"))
    sent = parse_iso(quote.get("quoted_at"))
    when = f" dated {sent:%d %b %Y}" if sent else ""
    items = (quote.get("items_summary") or "").strip()
    what = f" for {items}" if items else ""
    ref = quote.get("quote_ref") or ""
    ref_text = f" {ref}" if ref and not ref.startswith("SENT-") else ""
    if number == 1:
        middle = (
            f"We are following up on our quotation{ref_text}{when}{what}.\n\n"
            "Please let us know if you need any clarification, a change in quantity, or "
            "technical details. We can also arrange a call or a visit at your convenience."
        )
    else:
        middle = (
            f"A short reminder about our quotation{ref_text}{when}{what}.\n\n"
            "If the requirement has changed or has been placed elsewhere, a one-line reply "
            "would help us update our records. We will be glad to revise the offer if needed."
        )
    return f"Dear {name},\n\n{middle}\n\n{_signoff(style)}"


def _latest_customer_message(thread: list) -> object | None:
    for message in reversed(thread):
        if not is_ours(message.sender):
            return message
    return None


def refresh_quotes(gmail, desk: DeskStore, *, now: datetime | None = None,
                   dry_run: bool = False, style: dict | None = None) -> dict:
    """Check every open quote's thread; draft follow-ups that are due."""
    now = now or now_utc()
    days = followup_days()
    out = {"checked": 0, "sent_seen": 0, "replied": 0, "won": 0, "lost": 0, "cold": 0,
           "followups": []}
    for quote in desk.quotes(statuses=("open",)):
        out["checked"] += 1
        thread = gmail.fetch_thread(quote["thread_id"], max_messages=50)
        quoted_at = parse_iso(quote["quoted_at"]) or now
        if not quote["sent_confirmed"]:
            # The reviewer picks a draft; it counts as quoted only once it was
            # actually sent from a company mailbox.
            sent = [m for m in thread if is_ours(m.sender)
                    and msg_time(m) >= quoted_at - timedelta(minutes=10)]
            if not sent:
                continue
            quoted_at = msg_time(sent[0])
            desk.update_quote(quote["quote_ref"], sent_confirmed=1, quoted_at=iso(quoted_at))
            quote = {**quote, "sent_confirmed": 1, "quoted_at": iso(quoted_at)}
            out["sent_seen"] += 1

        replies = [m for m in thread if not is_ours(m.sender) and msg_time(m) > quoted_at]
        if replies:
            latest = replies[-1]
            text = f"{latest.subject}\n{new_part(latest.body)}"
            status = "won" if WON.search(text) else "lost" if LOST.search(text) else "replied"
            desk.update_quote(quote["quote_ref"], status=status,
                              customer_replied_at=iso(msg_time(replies[0])),
                              outcome_note=(new_part(latest.body)[:200] or latest.subject))
            out[status] += 1
            continue

        age_days = (now - quoted_at).total_seconds() / 86400
        done = quote["followups"]
        if done < len(days) and age_days >= days[done]:
            # Never stack a second follow-up on one nobody has sent yet.
            if done and quote["last_followup_at"]:
                last = parse_iso(quote["last_followup_at"]) or now
                if not any(is_ours(m.sender) and msg_time(m) >= last for m in thread):
                    continue
            original = _latest_customer_message(thread)
            body = followup_text(quote, done + 1, style)
            draft_id = None
            if not dry_run:
                if original is not None:
                    draft_id = gmail.create_draft_reply(original, body)
                    try:
                        gmail.modify_labels(original.id, add=[LABEL_FOLLOWUP])
                    except Exception:
                        pass                    # the draft matters; the label is a nicety
                elif quote.get("customer_email"):
                    subject = quote.get("subject") or "Our quotation"
                    if not subject.lower().startswith("re:"):
                        subject = "Re: " + subject
                    draft_id = gmail.create_draft(to=quote["customer_email"], subject=subject,
                                                  body_text=body)
                desk.update_quote(quote["quote_ref"], followups=done + 1,
                                  last_followup_at=iso(now), last_followup_draft=draft_id)
            out["followups"].append({"quote_ref": quote["quote_ref"], "number": done + 1,
                                     "customer": quote.get("customer_email"),
                                     "draft_id": draft_id})
        elif done >= len(days) and age_days >= cold_after_days():
            desk.update_quote(quote["quote_ref"], status="cold",
                              outcome_note="No reply after all follow-ups: worth a phone call")
            out["cold"] += 1
    return out


def track_sent_quotes(gmail, desk: DeskStore, *, newer_than_days: int = 30,
                      limit: int = 100) -> int:
    """Also track quotations staff sent by hand, so the chase covers every quote."""
    query = (f"in:sent newer_than:{newer_than_days}d "
             "(quotation OR \"our offer\" OR \"please find attached\" OR quote)")
    added = 0
    for message_id in gmail.list_unread(query=query, max_results=limit):
        msg = gmail.fetch(message_id)
        if desk.quote_for_thread(msg.thread_id):
            continue
        text = f"{msg.subject}\n{new_part(msg.body)}".lower()
        has_pdf = any((a.filename or "").lower().endswith((".pdf", ".xlsx", ".xls"))
                      for a in (msg.attachments or []))
        if "quotation" not in text and "our offer" not in text and not has_pdf:
            continue
        customer = next((a for a in (msg.to or []) if is_customer_address(a)), None)
        if not customer:
            continue
        added += desk.track_quote(
            quote_ref=f"SENT-{msg.thread_id}", thread_id=msg.thread_id, message_id=msg.id,
            customer_email=customer, customer_name=None, subject=msg.subject,
            items_summary=None, total_inr=None, quoted_at=iso(msg_time(msg)),
            sent_confirmed=True, source="sent-mail")
    return added


# ---------------------------------------------------- unanswered enquiries

def looks_like_enquiry(subject: str, body: str, labels: list[str] | None = None) -> bool:
    """A customer asking us for something we sell; not a promotion that mentions price."""
    if any(re.search(r"promotion|social|spam|forums", label, re.I) for label in labels or []):
        return False
    text = f"{subject}\n{body[:2000]}"
    if PROMOTION.search(text):
        return False
    return bool(ENQUIRY_WORDS.search(text) and FIRE_WORDS.search(text))


def discover_inquiries(gmail, desk: DeskStore, *, newer_than_days: int = 3,
                       limit: int = 100) -> int:
    """Pick up enquiries from the inbox even when the watcher is not running."""
    query = (f"in:inbox newer_than:{newer_than_days}d "
             "(enquiry OR inquiry OR quotation OR quote OR rfq OR price OR rate OR requirement)")
    added = 0
    for message_id in gmail.list_unread(query=query, max_results=limit):
        if desk.is_watched(message_id):
            continue
        msg = gmail.fetch(message_id)
        if not is_customer_address(msg.sender) or not looks_like_enquiry(
                msg.subject, new_part(msg.body), msg.label_ids):
            continue
        added += desk.watch_inquiry(
            message_id=msg.id, thread_id=msg.thread_id, sender=msg.sender,
            sender_name=msg.sender_name, subject=msg.subject, received_at=iso(msg_time(msg)))
    return added


def check_unanswered(gmail, desk: DeskStore, *, now: datetime | None = None,
                     dry_run: bool = False) -> dict:
    """Close answered enquiries; list and alert the ones still waiting."""
    now = now or now_utc()
    limit_hours = alert_hours()
    waiting, new_alerts, answered = [], [], 0
    for row in desk.open_inquiries():
        received = parse_iso(row["received_at"]) or now
        thread = gmail.fetch_thread(row["thread_id"], max_messages=50)
        reply = next((m for m in thread if is_ours(m.sender) and msg_time(m) > received), None)
        if reply is not None:
            desk.update_inquiry(row["message_id"], answered_at=iso(msg_time(reply)))
            answered += 1
            continue
        hours = (now - received).total_seconds() / 3600
        if hours < limit_hours:
            continue
        item = {**row, "hours_waiting": round(hours, 1)}
        waiting.append(item)
        if not row["alerted_at"]:
            new_alerts.append(item)
            if not dry_run:
                desk.update_inquiry(row["message_id"], alerted_at=iso(now))
    return {"answered": answered, "waiting": waiting, "new_alerts": new_alerts}


def response_stats(desk: DeskStore, *, days: int = 30) -> dict:
    """First-reply times for enquiries answered in the last N days."""
    since = iso(now_utc() - timedelta(days=days))
    hours = sorted(
        ((parse_iso(r["answered_at"]) - parse_iso(r["received_at"])).total_seconds() / 3600)
        for r in desk.answered_inquiries(since)
        if parse_iso(r["answered_at"]) and parse_iso(r["received_at"])
    )
    if not hours:
        return {"answered": 0}
    return {
        "answered": len(hours),
        "median_hours": round(hours[len(hours) // 2], 1),
        "over_24h": sum(h > 24 for h in hours),
    }
