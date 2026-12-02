"""Shared helpers for the sales desk: who "we" are, time, and plain text.

The sales desk works on whole Gmail threads, so the one question every part of
it asks is "did this message come from us or from the customer?". That answer
lives here so follow-ups, unanswered alerts and edit learning cannot disagree.
"""
from __future__ import annotations

import html
import os
import re
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header

IST = timezone(timedelta(hours=5, minutes=30))

# Company mailboxes, including the staff Gmail addresses that carry the
# company name (geeta.bharatifire@gmail.com and similar).
_OUR_FIXED = {
    "bharatifireeng@gmail.com",
    "info@bharatifire.com",
    "sales@bharatifire.com",
}

# Automated senders that are never a customer to follow up or renew with.
_NOT_CUSTOMERS = re.compile(
    r"(no-?reply|do-?not-?reply|notification|alerts?\.|mailer-daemon|postmaster"
    r"|ariba\.com|ril\.com|hdfcbank|sbi\.co\.in|icicibank|axisbank|google\.com"
    r"|linkedin|indiamart|justdial|tradeindia|gov\.in|nic\.in|udyog|gst\.gov|epfindia)",
    re.IGNORECASE,
)


def now_utc() -> datetime:
    # A replay of past mail (and a panel showing it) sets the desk's clock to
    # the end of that mail; leave MAIL_DESK_NOW unset in normal running.
    override = parse_iso(os.environ.get("MAIL_DESK_NOW"))
    return override or datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace(" ", "T"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def msg_time(msg) -> datetime:
    """When Gmail received a message (internal date), as aware UTC."""
    millis = getattr(msg, "internal_date_ms", 0) or 0
    return datetime.fromtimestamp(millis / 1000, tz=timezone.utc)


def our_addresses() -> set[str]:
    extra = {a.strip().lower() for a in os.environ.get("MAIL_OUR_ADDRESSES", "").split(",")
             if a.strip()}
    account = os.environ.get("GMAIL_ACCOUNT", "").strip().lower()
    return _OUR_FIXED | extra | ({account} if account else set())


def is_ours(address: str | None) -> bool:
    value = (address or "").strip().lower()
    return bool(value) and ("bharatifire" in value or value in our_addresses())


def is_customer_address(address: str | None) -> bool:
    value = (address or "").strip().lower()
    return bool(value) and "@" in value and not is_ours(value) and not _NOT_CUSTOMERS.search(value)


def plain_text(body: str | None) -> str:
    """HTML or plain mail body as one line of readable text."""
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", body or "", flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>|</p>|</div>|</tr>", "\n", text, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"[ \t\r\f\v]+", " ", text).strip()


def new_part(body: str | None) -> str:
    """The part of a reply the sender wrote, without the quoted thread below it."""
    text = plain_text(body)
    cut = re.search(
        r"(?im)^\s*(on .{6,120} wrote:|-{2,}\s*original message|from:\s.+\bsent:\s)", text)
    lines = text[:cut.start()] if cut else text
    return "\n".join(line for line in lines.splitlines() if not line.lstrip().startswith(">")).strip()


def readable_subject(subject: str | None) -> str:
    """'=?utf-8?B?...?=' as the words it encodes; the exported mailbox keeps some raw."""
    value = subject or ""
    if "=?" in value:
        try:
            value = str(make_header(decode_header(value)))
        except Exception:
            pass
    return re.sub(r"\s+", " ", value).strip()


def greeting_name(sender_name: str | None) -> str:
    """'Dear Rajesh Kumar,' when we know the person; the house default otherwise."""
    name = re.sub(r"[\"'<>]|\(.*?\)", "", sender_name or "").strip()
    if not name or "@" in name or len(name) > 40 or not re.search(r"[A-Za-z]", name):
        return "Sir/Madam"
    return name


def domain_of(address: str | None) -> str:
    return (address or "").rsplit("@", 1)[-1].strip().lower()


FREE_MAIL = {"gmail.com", "yahoo.com", "yahoo.co.in", "rediffmail.com", "hotmail.com",
             "outlook.com", "live.com", "icloud.com"}


def customer_key(address: str | None) -> str:
    """A company is its domain; a Gmail or Yahoo user is their own address."""
    address = (address or "").strip().lower()
    domain = domain_of(address)
    return address if domain in FREE_MAIL else domain
