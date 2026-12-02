"""Payment matcher: bank payment advices to quotes and customers.

Customers' banks send hundreds of advices ("SBI CMP ePayment Advice from
PINNACLE INDUSTRIES LIMITED", "Payment Advice for BHARATI FIRE ENGINEERS-CRS
Number ..."). The amount and reference usually sit in an attached PDF. Each
advice is read once, matched to a tracked quote by reference or by customer
and amount, and anything that does not match, or arrives short (often TDS),
is listed for accounts to check. A matched quote is marked won.
"""
from __future__ import annotations

import re

from desk_common import iso, msg_time, plain_text
from desk_store import DeskStore

PAYMENT_QUERY = ("newer_than:45d (subject:(\"payment advice\" OR remittance OR \"epayment advice\" "
                 "OR \"payment details\") OR from:paymentadvices@hdfcbank.com)")

_PAYER = [
    re.compile(r"advice from\s+(.+?)\s+-\s+bharati", re.I),           # SBI CMP
    re.compile(r"(?:remitter|payer|paid by|ordering customer|by order of)\s*(?:name)?\s*[:\-]\s*"
               r"([A-Z][A-Za-z0-9&.,()' -]{3,70}?)(?:\s{2,}|\n|$|\s+(?:a/?c|account|amount))", re.I),
]
_AMOUNT = re.compile(
    r"(net\s+amount|amount\s+paid|paid\s+amount|payment\s+amount|transaction\s+amount"
    r"|total\s+amount|amount|amt)\s*(?:\((?:rs|inr|₹)\.?\))?\s*(?:in\s+(?:rs|inr)\.?)?\s*[:\-]?\s*"
    r"(?:rs\.?|inr|₹)?\s*([\d,]+(?:\.\d{1,2})?)", re.I)
# The money that actually arrived, as opposed to the invoice it settles.
_PAID_LABEL = re.compile(r"net|paid|payment|transaction", re.I)
_REFERENCE = re.compile(
    r"\b(?:utr|utr\s*no|utr\s*number|ref(?:erence)?\s*(?:no\.?|number)?|transaction\s*(?:id|ref)"
    r"|crs\s*number|cheque\s*no\.?)\s*[:\-.]?\s*([A-Z0-9]{8,22})\b", re.I)
_INVOICE = re.compile(r"\b(?:inv(?:oice)?|bill)\s*(?:no\.?|number|#)?\s*[:\-]?\s*"
                      r"([A-Z0-9][A-Z0-9/\-]{2,19})\b", re.I)
_QUOTE_REF = re.compile(r"\bBFA-Q-[A-Z0-9-]+\b", re.I)
_STOP = {"limited", "ltd", "private", "pvt", "india", "industries", "the", "and", "company"}


def parse_advice(subject: str, text: str) -> dict:
    """Payer, amount, reference and invoice numbers from an advice and its PDF text."""
    combined = f"{subject}\n{text}"
    payer = None
    for pattern in _PAYER:
        match = pattern.search(combined)
        if match:
            payer = re.sub(r"\s+", " ", match.group(1)).strip(" ,.-")
            break
    paid, other = [], []
    for match in _AMOUNT.finditer(text):
        try:
            value = float(match.group(2).replace(",", ""))
        except ValueError:
            continue
        if value >= 1:
            (paid if _PAID_LABEL.search(match.group(1)) else other).append(value)
    reference = _REFERENCE.search(combined)
    invoices = sorted({m.group(1).upper() for m in _INVOICE.finditer(text)
                       if re.search(r"\d", m.group(1))})
    return {
        "payer": payer,
        # A net or paid figure is what reached the bank; without one, the
        # largest plain amount is the payment and smaller ones are deductions.
        "amount_inr": paid[0] if paid else (max(other) if other else None),
        "reference": reference.group(1).upper() if reference else None,
        "invoice_refs": ", ".join(invoices[:6]) or None,
        "quote_refs": sorted({m.group(0).upper() for m in _QUOTE_REF.finditer(combined)}),
    }


def _name_words(value: str | None) -> set[str]:
    return {w for w in re.findall(r"[a-z]{3,}", (value or "").lower()) if w not in _STOP}


def match_payment(advice: dict, desk: DeskStore) -> tuple[str, str | None, str]:
    """(status, quote_ref, note) for one parsed advice."""
    quotes = desk.quotes()
    by_ref = {q["quote_ref"].upper(): q for q in quotes}
    for ref in advice.get("quote_refs") or []:
        if ref in by_ref:
            return "matched", by_ref[ref]["quote_ref"], "quote reference quoted in the advice"
    amount = advice.get("amount_inr")
    payer = _name_words(advice.get("payer"))
    if amount and payer:
        for quote in quotes:
            who = _name_words(quote.get("customer_name")) | _name_words(
                (quote.get("customer_email") or "").split("@")[-1].split(".")[0])
            total = quote.get("total_inr")
            if not total or not (payer & who):
                continue
            gap = (total - amount) / total
            if abs(gap) <= 0.01:
                return "matched", quote["quote_ref"], "customer and amount match the quote"
            if 0 < gap <= 0.12:
                return ("short", quote["quote_ref"],
                        f"Rs. {total - amount:,.0f} less than the quote ({gap:.1%}); check TDS or a "
                        "short payment")
    if amount is None:
        return "unread", None, "amount not found; open the advice"
    return "unmatched", None, "no tracked quote for this payer and amount"


def scan_payments(gmail, desk: DeskStore, *, read_attachment=None, limit: int = 100) -> dict:
    """Read new payment advices, including PDF attachments, and match them."""
    if read_attachment is None:
        from attachment_text import extract_attachment_text

        def read_attachment(msg, attachment):
            data = gmail.fetch_attachment_bytes(msg.id, attachment.attachment_id)
            return extract_attachment_text(filename=attachment.filename,
                                           mime_type=attachment.mime_type, data=data) or ""
    counts = {"read": 0, "matched": 0, "short": 0, "unmatched": 0, "unread": 0}
    for message_id in gmail.list_unread(query=PAYMENT_QUERY, max_results=limit):
        if desk.has_payment(message_id):
            continue
        msg = gmail.fetch(message_id)
        text = plain_text(msg.body)
        for attachment in msg.attachments or []:
            if (attachment.filename or "").lower().endswith((".pdf", ".txt", ".csv", ".xlsx", ".xls", ".htm", ".html")):
                try:
                    text += "\n" + read_attachment(msg, attachment)
                except Exception:
                    pass                      # an unreadable PDF still leaves the subject
        advice = parse_advice(msg.subject, text)
        status, quote_ref, note = match_payment(advice, desk)
        desk.record_payment({
            "message_id": msg.id, "thread_id": msg.thread_id, "received_at": iso(msg_time(msg)),
            "payer": advice["payer"], "amount_inr": advice["amount_inr"],
            "reference": advice["reference"], "invoice_refs": advice["invoice_refs"],
            "matched_quote_ref": quote_ref, "status": status, "note": note,
        })
        if status == "matched" and quote_ref:
            desk.update_quote(quote_ref, status="won", outcome_note=f"Paid: {note}")
        counts["read"] += 1
        counts[status] += 1
    return counts
