"""Customer history card: everything we know about a sender, in one place.

A reviewer answering "please quote 20 nos ABC 6 kg" should know this is a
customer since 2014 with eleven orders, that we quoted them last month, and
that their last payment came in short. The card combines the mail-history
index (built once from data/threads.jsonl), live quote tracking, service
visits and payments. It is shown beside each reply in the control panel and
summarised into the drafting prompt, so repeat customers get consistent prices.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from desk_common import customer_key, domain_of, is_customer_address, is_ours, readable_subject
from desk_store import DeskStore

_ENQUIRY = re.compile(r"enquir|inquir|quotation|\bquote\b|\brfq\b|price|\brate\b", re.I)
_ORDER = re.compile(r"purchase order|work order|\bp\.?\s?o\.?\s*(?:no|number|#)|order confirm", re.I)
_QUOTE_SENT = re.compile(r"quotation|our offer|please find (?:the )?(?:attached )?(?:our )?"
                         r"(?:quote|offer)", re.I)


def build_history_index(desk: DeskStore, threads_path: Path) -> int:
    """One summary per customer (company domain, or a personal address)."""
    stats: dict[str, dict] = defaultdict(lambda: {
        "first_contact": None, "last_contact": None, "threads": 0, "enquiries": 0,
        "quotes_sent": 0, "quotes_answered": 0, "orders": 0, "names": Counter(),
        "recent_subjects": []})
    with open(threads_path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                messages = json.loads(line)["messages"]
            except (ValueError, KeyError):
                continue
            messages.sort(key=lambda m: m.get("date") or "")
            customers = [m for m in messages if is_customer_address(m.get("from"))]
            if not customers:
                continue
            key = customer_key(customers[0]["from"])
            row = stats[key]
            day = (messages[0].get("date") or "")[:10]
            if day:
                row["first_contact"] = min(filter(None, [row["first_contact"], day]))
                row["last_contact"] = max(filter(None, [row["last_contact"], day]))
            row["threads"] += 1
            subject = readable_subject(messages[0].get("subject"))
            text = " ".join(f"{m.get('subject') or ''} {(m.get('body') or '')[:1500]}"
                            for m in customers)
            if _ENQUIRY.search(subject):
                row["enquiries"] += 1
            if _ORDER.search(text):
                row["orders"] += 1
            for index, message in enumerate(messages):
                if is_ours(message.get("from")) and _QUOTE_SENT.search(
                        f"{message.get('subject') or ''} {(message.get('body') or '')[:3000]}"):
                    row["quotes_sent"] += 1
                    row["quotes_answered"] += any(
                        not is_ours(m.get("from")) for m in messages[index + 1:])
                    break
            for message in customers:
                row["names"][message["from"].lower()] += 1
            short_subject = re.sub(r"\s+", " ", subject)[:90]
            row["recent_subjects"] = sorted([f"{day} {short_subject}"] + row["recent_subjects"],
                                            reverse=True)[:5]
    for key, row in stats.items():
        row["contacts"] = [email for email, _ in row.pop("names").most_common(3)]
        desk.set_history(key, row)
    desk.commit()
    return len(stats)


def card(email: str, *, desk: DeskStore, store=None) -> dict:
    """Everything known about the sender of `email`."""
    key = customer_key(email)
    history = desk.history(key) or {}
    quotes = [q for q in desk.quotes() if customer_key(q.get("customer_email")) == key]
    outcomes = Counter(q["status"] for q in quotes)
    customer = store.lookup_customer(email) if store is not None else None
    recent_quotes = store.recent_quotes_for(email, limit=3) if store is not None else []
    service = desk.service_events_for(key)[:3]
    company_words = {w for w in re.findall(r"[a-z]{4,}", domain_of(email).split(".")[0])}
    payments = [p for p in desk.payments()
                if company_words and company_words & set(re.findall(r"[a-z]{4,}",
                                                                    (p.get("payer") or "").lower()))]
    return {
        "customer_key": key,
        "name": (customer or {}).get("name"),
        "company": (customer or {}).get("company"),
        "since": history.get("first_contact"),
        "last_contact": history.get("last_contact"),
        "threads": history.get("threads", 0),
        "enquiries": history.get("enquiries", 0),
        "orders": history.get("orders", 0),
        "quotes_sent": history.get("quotes_sent", 0) + len(quotes),
        "quotes_answered": history.get("quotes_answered", 0),
        "open_quotes": outcomes.get("open", 0),
        "won_quotes": outcomes.get("won", 0),
        "recent_quotes": [
            {"ref": q.get("quote_ref"), "items": q.get("items_summary"), "total_inr": q.get("total_inr"),
             "drafted_at": q.get("drafted_at")} for q in recent_quotes],
        "recent_subjects": history.get("recent_subjects", [])[:3],
        "service": [{"kind": s["kind"], "on": s["happened_on"]} for s in service],
        "payments": [{"amount_inr": p.get("amount_inr"), "status": p.get("status"),
                      "received_at": (p.get("received_at") or "")[:10]} for p in payments[:3]],
    }


def card_line(info: dict) -> str:
    """One line for WhatsApp and the reviewer: who this is to us."""
    if not info.get("threads") and not info.get("quotes_sent"):
        return "New contact: no earlier mail with this customer."
    parts = []
    if info.get("since"):
        parts.append(f"customer since {info['since'][:4]}")
    if info.get("enquiries"):
        parts.append(f"{info['enquiries']} enquiries")
    if info.get("orders"):
        parts.append(f"{info['orders']} orders")
    if info.get("quotes_sent"):
        parts.append(f"{info['quotes_sent']} quotes")
    if info.get("service"):
        last = info["service"][0]
        parts.append(f"last {last['kind']} {last['on']}")
    return "Known customer: " + ", ".join(parts) + "."


def card_prompt(info: dict) -> str:
    """Card text for the drafting prompt."""
    lines = [card_line(info)]
    for quote in info.get("recent_quotes") or []:
        price = f", total Rs. {quote['total_inr']:,.0f}" if quote.get("total_inr") else ""
        lines.append(f"Earlier quote {quote.get('ref')}: {quote.get('items') or 'items not recorded'}"
                     f"{price} ({(quote.get('drafted_at') or '')[:10]})")
    if info.get("recent_subjects"):
        lines.append("Recent threads: " + " | ".join(info["recent_subjects"]))
    lines.append("For a repeat item, keep prices consistent with earlier quotes unless the "
                 "catalog price has changed.")
    return "\n".join(lines)
