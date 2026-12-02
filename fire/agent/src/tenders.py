"""Tender radar: closing dates from Ariba, Reliance and other tender mail.

Buyers' portals send thousands of these ("Event RFP - 1600631812-3100877495-
Revenue Supply-VIJAYANAGAR-... End Date Reminder"). Each one is a bid with a
deadline, and the deadline is easy to lose in a busy inbox. The radar keeps one
row per tender event, reads the closing time where the mail states it, and
raises a reminder three days and one day before it closes.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone

from desk_common import iso, msg_time, now_utc, parse_iso, plain_text
from desk_store import DeskStore

LABEL_TENDER = "BFA/Tender-Closing-Soon"

TENDER_QUERY = (
    "newer_than:60d (from:ariba.com OR from:ril.com OR "
    "subject:(tender OR rfq OR rfp OR \"e-auction\" OR \"bid submission\" OR \"event rfp\"))"
)

_MONTHS = ("january february march april may june july august september october "
           "november december").split()
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_TIME = r"(\d{1,2}[:.]\d{2})\s*([ap]\.?m\.?)?"
_ZONES = {
    "india standard time": 5.5, "ist": 5.5, "pacific standard time": -8,
    "pacific daylight time": -7, "pst": -8, "pdt": -7, "gmt": 0, "utc": 0,
    "central european time": 1, "eastern standard time": -5,
}
_ZONE = r"(india standard time|pacific (?:standard|daylight) time|central european time" \
        r"|eastern standard time|\bist\b|\bpst\b|\bpdt\b|\bgmt\b|\butc\b)"

# "ends on Monday, February 2, 2026 at 3:15 PM, India Standard Time"
_ENDS = re.compile(r"\bends? on (?:\w+day,?\s+)?(" + _MONTH + r")\s+(\d{1,2}),?\s+(\d{4})"
                   r"(?:\s+at\s+" + _TIME + r")?(?:,?\s*" + _ZONE + r")?", re.I)
_BEGINS = re.compile(r"\b(?:is set to begin|starts|begins?) on (?:\w+day,?\s+)?(" + _MONTH
                     + r")\s+(\d{1,2}),?\s+(\d{4})(?:\s+at\s+" + _TIME + r")?", re.I)
# "Bid due date: 15/12/2026 17:00", "Closing Date - 15-Dec-2026", "Last date of submission 15.12.2026"
_DUE = re.compile(
    r"(?:due|closing|close|end|last|submission)\s+(?:date|time)(?:\s+(?:and|&)\s+time)?"
    r"(?:\s+(?:of|for)\s+(?:bid\s+)?submission)?\s*(?:is|:|-|–)?\s*"
    r"(\d{1,2})[\s./-]+(\d{1,2}|" + _MONTH + r")[\s./,-]+(\d{2,4})(?:\s*(?:at\s*)?" + _TIME + r")?",
    re.I)

# Portal abbreviations included: "FRE HYDRNT VLV", "EXTNGSHR,FIRE,CYL".
_OUR_PRODUCTS = re.compile(
    r"fire|\bfre\b|extingu|extng|hydrnt|hydrant|\bco2\b|\bdcp\b|\babc\b|foam|refill|hydro\s?-?test"
    r"|sprinkler|suppress|aerosol|fm\s?-?200|clean agent|smoke|hose reel|lith-?ex", re.I)
# Portals also send account and housekeeping mail; none of it is a bid.
_NOT_A_TENDER = re.compile(
    r"password|\botp\b|verification|training|webinar|registration link|newsletter"
    r"|tender alerts?|refund of emd|account (?:locked|update|activation)|supplierfirst", re.I)
_CLOSED = re.compile(
    r"no longer accepting responses|event (?:has )?(?:closed|ended)|has been (?:closed|cancell?ed|awarded)"
    r"|cancell?ation of (?:the )?(?:rfq|tender|event)", re.I)
_TENDER_WORDS = re.compile(r"\b(tender|rfq|rfp|rfi|e-?auction|auction|event|bid)\b", re.I)
_ARIBA_EVENT = re.compile(r"\b(\d{10}-\d{10})\b")
_RFQ_NO = re.compile(r"\b(?:rfq|tender|enquiry|bid)\s*(?:no\.?|number|#)?\s*[:\-]?\s*(\d{6,14})\b", re.I)
_INVITED = re.compile(r"^(.{3,80}?) has invited you to participate", re.I)
_QTY = re.compile(r"([A-Z][A-Z0-9 ,./()_-]{6,80}?)\s+(\d{1,6})\s+(EA|NOS?|SET|PCS|KG|LTR|NO\.?)\b")


def _month_number(token: str) -> int | None:
    token = token.lower().rstrip(".")
    for index, name in enumerate(_MONTHS, start=1):
        if name.startswith(token[:3]):
            return index
    return int(token) if token.isdigit() and 1 <= int(token) <= 12 else None


def _moment(year: str, month: str, day: str, clock: str | None, meridiem: str | None,
            zone: str | None) -> datetime | None:
    month_no = _month_number(month)
    if not month_no:
        return None
    year_no = int(year) + (2000 if len(year) == 2 else 0)
    hour, minute = 23, 59                     # a date with no time closes at day end
    if clock:
        hour, minute = (int(part) for part in re.split(r"[:.]", clock))
        meridiem = (meridiem or "").lower().replace(".", "")
        if meridiem == "pm" and hour < 12:
            hour += 12
        elif meridiem == "am" and hour == 12:
            hour = 0
    offset = _ZONES.get((zone or "ist").lower(), 5.5)
    try:
        local = datetime(year_no, month_no, int(day), hour, minute,
                         tzinfo=timezone(timedelta(hours=offset)))
    except ValueError:
        return None
    return local.astimezone(timezone.utc)


def _clean_title(subject: str) -> str:
    title = re.sub(r"\s+", " ", subject or "").strip()
    title = re.sub(r"(?i)^(re|fw|fwd):\s*", "", title)
    title = re.sub(r"(?i)^.*?has invited you to participate in an\s+event:\s*", "", title)
    title = re.sub(r"(?i)^event\s+(rfp|rfq|rfi)\s*-\s*", "", title)
    title = re.sub(r"(?i)\s*end date reminder\s*$", "", title)
    return title.strip(" -.")[:160]


def parse_tender(subject: str, sender: str, body: str,
                 received: datetime | None = None) -> dict | None:
    """One tender event from one mail, or None when the mail is not a tender."""
    subject = re.sub(r"\s+", " ", subject or "")
    text = plain_text(body)
    sender_l = (sender or "").lower()
    is_ariba = "ariba" in sender_l
    is_ril = sender_l.endswith("ril.com")
    generic = re.search(r"\b(tender|rfq|rfp|e-?auction|bid submission)\b", subject, re.I)
    if not (is_ariba or is_ril or generic) or _NOT_A_TENDER.search(subject):
        return None

    event = _ARIBA_EVENT.search(subject) or _ARIBA_EVENT.search(text[:3000])
    rfq = _RFQ_NO.search(subject) or _RFQ_NO.search(text[:3000])
    if (is_ariba or is_ril) and not (event or rfq or _TENDER_WORDS.search(subject)):
        return None                     # portal mail about something other than a bid
    if event:
        key = f"ariba:{event.group(1)}"
    elif rfq:
        key = f"{'ril' if is_ril else 'rfq'}:{rfq.group(1)}"
    else:
        key = "subject:" + re.sub(r"[^a-z0-9]+", "-", _clean_title(subject).lower())[:80]

    buyer = None
    invited = _INVITED.search(subject)
    if invited:
        buyer = re.sub(r"\s+", " ", invited.group(1)).strip()
    elif is_ril:
        buyer = "Reliance Industries"
    elif is_ariba:
        match = re.search(r"\+([a-z]+)\.", sender_l)       # s4system-prod+jsw.doc...@ariba
        buyer = match.group(1).upper() if match else "Ariba buyer"

    closes = None
    ends = _ENDS.search(text)
    if ends:
        closes = _moment(ends.group(3), ends.group(1), ends.group(2), ends.group(4),
                         ends.group(5), ends.group(6))
    else:
        due = _DUE.search(text) or _DUE.search(subject)
        if due:
            closes = _moment(due.group(3), due.group(2), due.group(1), due.group(4),
                             due.group(5), None)
    if received is not None and _CLOSED.search(f"{subject}\n{text[:3000]}"):
        closes = received               # the portal says it is over; drop it from the radar
    opens = None
    begins = _BEGINS.search(text)
    if begins:
        opens = _moment(begins.group(3), begins.group(1), begins.group(2), begins.group(4),
                        begins.group(5), None)

    items = "; ".join(list(dict.fromkeys(
        f"{name.strip(' ,-')} × {qty} {unit.upper()}"
        for name, qty, unit in _QTY.findall(text[:6000])))[:5])
    return {
        "event_key": key,
        "source": "ariba" if is_ariba else "ril" if is_ril else "email",
        "buyer": buyer,
        "title": _clean_title(subject),
        "items": items or None,
        "opens_at": iso(opens) if opens else None,
        "closes_at": iso(closes) if closes else None,
        "closing_soon": bool(re.search(r"end date reminder|closing soon|last day", subject, re.I)),
    }


def is_our_product(tender: dict) -> bool:
    """Fire-safety items; buyers' portals also invite us to shoes and vests."""
    return bool(_OUR_PRODUCTS.search(f"{tender.get('title') or ''} {tender.get('items') or ''}"))


def scan_tenders(gmail, desk: DeskStore, *, limit: int = 150) -> dict:
    new, seen = 0, 0
    for message_id in gmail.list_unread(query=TENDER_QUERY, max_results=limit):
        msg = gmail.fetch(message_id)
        tender = parse_tender(msg.subject, msg.sender, msg.body, received=msg_time(msg))
        if not tender:
            continue
        tender.update(thread_id=msg.thread_id, message_id=msg.id)
        seen += 1
        new += desk.upsert_tender(tender)
    return {"seen": seen, "new": new}


def due_reminders(desk: DeskStore, *, now: datetime | None = None) -> list[dict]:
    """Tenders that need a reminder now: 3 days out, 1 day out, or flagged closing soon."""
    now = now or now_utc()
    everything = os.environ.get("MAIL_TENDER_ALERT_ALL") == "1"
    due = []
    for tender in desk.tenders():
        if not everything and not is_our_product(tender):
            continue                    # listed in the panel, but no reminder
        closes = parse_iso(tender["closes_at"])
        reminded = tender["reminded"] or ""
        if closes:
            hours = (closes - now).total_seconds() / 3600
            if hours <= 0:
                continue
            stage = "1d" if hours <= 24 else "3d" if hours <= 72 else None
            if stage and f"{stage};" not in reminded and not (stage == "3d" and "1d;" in reminded):
                due.append({**tender, "stage": stage, "hours_left": round(hours, 1)})
        elif tender["closing_soon"] and "soon;" not in reminded:
            due.append({**tender, "stage": "soon", "hours_left": None})
    return due


def reminder_text(tender: dict) -> str:
    closes = parse_iso(tender.get("closes_at"))
    when = (closes.astimezone(timezone(timedelta(hours=5, minutes=30))).strftime("%d %b %Y, %I:%M %p IST")
            if closes else "soon (the portal sent an end-date reminder)")
    lines = [f"Tender closing {when}",
             f"{tender.get('buyer') or 'Buyer'}: {tender.get('title') or tender['event_key']}"]
    if tender.get("items"):
        lines.append(f"Items: {tender['items']}")
    return "\n".join(lines)


def open_tenders(desk: DeskStore, *, now: datetime | None = None) -> list[dict]:
    """Tenders that have not closed yet, soonest first, for the panel."""
    now = now or now_utc()
    out = []
    for tender in desk.tenders():
        closes = parse_iso(tender["closes_at"])
        if closes and closes <= now:
            continue
        out.append({**tender, "our_product": is_our_product(tender),
                    "hours_left": round((closes - now).total_seconds() / 3600, 1)
                    if closes else None})
    # Our products first; within each, the soonest deadline first.
    out.sort(key=lambda t: (not t["our_product"], t["hours_left"] is None, t["hours_left"] or 0))
    return out
