"""Pass 2 over the mbox: extract Bharati Fire Engineers sales threads.

Streams the full mbox once, parses each message (headers + best text body),
groups by Gmail thread id (X-GM-THRID), and keeps only threads that touch any
of the company's email addresses.

Output (in DATA_DIR):
  - threads.jsonl       : one thread per line, with all messages and bodies
  - inquiry_reply.jsonl : one (inquiry, first_company_reply) pair per line —
                          the training corpus for the agent

Memory: text bodies only (attachments / non-text MIME parts skipped). Bodies
truncated to BODY_CAP chars to keep peak memory manageable.
"""
from __future__ import annotations

import email
import gzip
import json
import os
import re
import sys
import time
from collections import defaultdict
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from html import unescape
from pathlib import Path

MBOX = Path(os.environ.get("MBOX_PATH", "/Users/arnav/Downloads/fire/All mail Including Spam and Trash-002.mbox"))
DATA = Path(os.environ.get("DATA_DIR", "/Users/arnav/Downloads/fire/agent/data"))
DATA.mkdir(parents=True, exist_ok=True)
OUT_THREADS = DATA / "threads.jsonl"
OUT_PAIRS = DATA / "inquiry_reply.jsonl"
PROGRESS = DATA / "mbox_extract.progress.json"

COMPANY_NEEDLES = ("bharatifire.com", "bharatifireeng@gmail.com")
BODY_CAP = 20_000  # chars per message after cleanup
MAX_HEADER_BYTES = 64 * 1024
MAX_MESSAGE_BYTES = 4 * 1024 * 1024  # cap raw message bytes at 4 MiB to skip mega-attachments


def is_company_addr(a: str) -> bool:
    a = (a or "").lower()
    return any(n in a for n in COMPANY_NEEDLES)


def iter_messages(path: Path):
    """Yield raw message bytes for each mbox message.

    Mbox separator: lines starting with b"From " at column 0. We collect everything
    between separators.
    """
    size = path.stat().st_size
    last_report = time.monotonic()
    msgs_seen = 0

    with path.open("rb", buffering=1024 * 1024) as f:
        buf: list[bytes] = []
        bufsize = 0
        capped = False
        msg_offset = 0

        while True:
            offset = f.tell()
            line = f.readline()
            if not line:
                break

            if line.startswith(b"From "):
                if buf:
                    yield msg_offset, b"".join(buf)
                    msgs_seen += 1
                buf = []
                bufsize = 0
                capped = False
                msg_offset = offset
                continue

            if not capped:
                if bufsize + len(line) > MAX_MESSAGE_BYTES:
                    capped = True
                else:
                    buf.append(line)
                    bufsize += len(line)

            now = time.monotonic()
            if now - last_report > 5.0:
                pct = (offset / size) * 100 if size else 0
                PROGRESS.write_text(json.dumps({
                    "bytes_read": offset,
                    "size": size,
                    "pct": round(pct, 2),
                    "messages_seen": msgs_seen,
                    "ts": now,
                }))
                last_report = now

        if buf:
            yield msg_offset, b"".join(buf)


_HTML_TAG = re.compile(r"<[^>]+>")
_HTML_SCRIPT = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)
_QUOTE_HEAD = re.compile(
    r"^\s*(On .+wrote:|From: .+|Sent: .+|-+\s*Original Message\s*-+|>+ )",
    re.MULTILINE,
)
_LONG_WS = re.compile(r"\n{3,}")


def html_to_text(html: str) -> str:
    html = _HTML_SCRIPT.sub(" ", html)
    text = _HTML_TAG.sub(" ", html)
    text = unescape(text)
    return text


def best_text_body(msg: email.message.Message) -> str:
    """Return the most informative plain-text body. Prefers text/plain, falls back to text/html."""
    plain_parts: list[str] = []
    html_parts: list[str] = []
    for part in msg.walk():
        ctype = part.get_content_type()
        disp = (part.get("Content-Disposition") or "").lower()
        if "attachment" in disp:
            continue
        if ctype not in ("text/plain", "text/html"):
            continue
        try:
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
        except Exception:
            continue
        if ctype == "text/plain":
            plain_parts.append(text)
        else:
            html_parts.append(html_to_text(text))
    body = "\n".join(plain_parts) if plain_parts else "\n".join(html_parts)
    return body


def strip_quoted_and_signature(text: str) -> str:
    """Remove the most common quote prefixes / forwarded blocks. Conservative."""
    if not text:
        return text
    m = _QUOTE_HEAD.search(text)
    if m:
        text = text[: m.start()]
    text = _LONG_WS.sub("\n\n", text)
    return text.strip()


def addrs(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        return [a.lower() for _, a in getaddresses([value]) if a]
    except Exception:
        return []


def parse_date(value: str | None) -> str | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
        return dt.isoformat() if dt else None
    except Exception:
        return None


def extract_one(raw_bytes: bytes) -> dict | None:
    msg = BytesParser().parsebytes(raw_bytes)
    thrid = msg.get("X-GM-THRID")
    if not thrid:
        return None  # without thrid we can't do thread reconstruction

    from_addrs = addrs(msg.get("From"))
    to_addrs = addrs(msg.get("To"))
    cc_addrs = addrs(msg.get("Cc"))
    delivered_to = addrs(msg.get("Delivered-To"))
    all_addrs = set(from_addrs + to_addrs + cc_addrs + delivered_to)
    is_company_relevant = any(is_company_addr(a) for a in all_addrs)
    if not is_company_relevant:
        return None

    body = best_text_body(msg)
    body = strip_quoted_and_signature(body)
    if len(body) > BODY_CAP:
        body = body[:BODY_CAP] + "…[truncated]"

    return {
        "thrid": thrid,
        "msg_id": (msg.get("Message-ID") or "").strip(),
        "in_reply_to": (msg.get("In-Reply-To") or "").strip(),
        "date": parse_date(msg.get("Date")),
        "subject": (msg.get("Subject") or "").strip()[:500],
        "from": from_addrs[0] if from_addrs else "",
        "to": to_addrs,
        "cc": cc_addrs,
        "labels": [s.strip() for s in (msg.get("X-Gmail-Labels") or "").split(",") if s.strip()],
        "body": body,
        "from_company": any(is_company_addr(a) for a in from_addrs),
    }


def main() -> None:
    threads: dict[str, list[dict]] = defaultdict(list)
    kept = 0
    seen = 0

    t0 = time.monotonic()
    for offset, raw in iter_messages(MBOX):
        seen += 1
        try:
            rec = extract_one(raw)
        except Exception:
            continue
        if rec is None:
            continue
        threads[rec["thrid"]].append(rec)
        kept += 1
        if seen % 5000 == 0:
            print(f"  scanned {seen}, kept {kept}, threads {len(threads)}", file=sys.stderr)

    print(f"Scanned {seen} msgs, kept {kept} in {len(threads)} threads. Elapsed {time.monotonic()-t0:.1f}s", file=sys.stderr)
    print("Writing outputs…", file=sys.stderr)

    pairs_written = 0
    with OUT_THREADS.open("w") as ft, OUT_PAIRS.open("w") as fp:
        for thrid, msgs in threads.items():
            msgs.sort(key=lambda m: m["date"] or "")
            ft.write(json.dumps({"thrid": thrid, "messages": msgs}, ensure_ascii=False) + "\n")

            # Find first inbound (non-company → touches company) and first company reply after it.
            inquiry = next((m for m in msgs if not m["from_company"]), None)
            if inquiry is None:
                continue
            reply = next(
                (m for m in msgs if m["from_company"] and (m["date"] or "") >= (inquiry["date"] or "")),
                None,
            )
            if reply is None:
                continue
            fp.write(json.dumps({
                "thrid": thrid,
                "inquiry": {
                    "date": inquiry["date"],
                    "subject": inquiry["subject"],
                    "from": inquiry["from"],
                    "body": inquiry["body"],
                },
                "reply": {
                    "date": reply["date"],
                    "subject": reply["subject"],
                    "from": reply["from"],
                    "body": reply["body"],
                },
            }, ensure_ascii=False) + "\n")
            pairs_written += 1

    print(f"Wrote {OUT_THREADS} ({len(threads)} threads)", file=sys.stderr)
    print(f"Wrote {OUT_PAIRS} ({pairs_written} pairs)", file=sys.stderr)


if __name__ == "__main__":
    main()
