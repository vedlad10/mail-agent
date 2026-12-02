"""Pass 1 over the mbox: header-only streaming scan.

Produces a JSON summary so we can design the extraction filters in Pass 2:
  - total messages
  - date range
  - top From / To / Delivered-To addresses
  - top X-Gmail-Labels values
  - subject keyword histogram (lowercased tokens, common only)

Designed to run in <30 min on a 23 GB Gmail mbox by:
  - reading line-by-line with a 1 MiB buffer
  - parsing only header bytes (skip bodies)
  - using email.parser.BytesParser on header chunks only
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path

MBOX = Path(os.environ.get("MBOX_PATH", "/Users/arnav/Downloads/fire/All mail Including Spam and Trash-002.mbox"))
OUT = Path(os.environ.get("DATA_DIR", "/Users/arnav/Downloads/fire/agent/data")) / "mbox_stats.json"
PROGRESS = OUT.with_suffix(".progress.json")

OUT.parent.mkdir(parents=True, exist_ok=True)

# Buffer per message header — Gmail headers are long but rarely exceed 32 KiB.
MAX_HEADER_BYTES = 64 * 1024

WORD_RE = re.compile(r"[a-z0-9]{3,}")
STOP = set(
    """the and for with from your you our are this that have has but not all any can will would should could
       inc ltd pvt limited please thank thanks regards hi hello dear sir madam ref reg subject body
       fwd re fyi info""".split()
)


def iter_message_headers(path: Path):
    """Yield (file_offset, header_bytes) for each mbox message.

    Treats lines beginning with b"From " as message boundaries (Gmail mbox export
    format). Headers run until the first blank line; bodies are skipped.
    """
    size = path.stat().st_size
    with path.open("rb", buffering=1024 * 1024) as f:
        msg_start = None
        header_buf: list[bytes] = []
        in_headers = False
        last_report = time.monotonic()
        bytes_read = 0
        msgs_seen = 0

        while True:
            offset = f.tell()
            line = f.readline()
            if not line:
                break
            bytes_read = offset

            if line.startswith(b"From ") and (msg_start is None or in_headers is False):
                # New message boundary. Yield the previous (if any) and start fresh.
                if header_buf:
                    yield msg_start, b"".join(header_buf)
                    msgs_seen += 1
                msg_start = offset
                header_buf = []
                in_headers = True
                continue

            if in_headers:
                if line in (b"\n", b"\r\n"):
                    # End of headers for this message.
                    yield msg_start, b"".join(header_buf)
                    msgs_seen += 1
                    header_buf = []
                    in_headers = False
                else:
                    if sum(len(b) for b in header_buf) < MAX_HEADER_BYTES:
                        header_buf.append(line)
            # else: in body — skip until next "From " line.

            now = time.monotonic()
            if now - last_report > 5.0:
                pct = (bytes_read / size) * 100 if size else 0
                PROGRESS.write_text(json.dumps({
                    "bytes_read": bytes_read,
                    "size": size,
                    "pct": round(pct, 2),
                    "messages_seen": msgs_seen,
                    "ts": now,
                }))
                last_report = now

        if header_buf:
            yield msg_start, b"".join(header_buf)


def addresses(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        return [a.lower() for _, a in getaddresses([value]) if a]
    except Exception:
        return []


def main() -> None:
    parser = BytesParser()  # compat32 — lenient on malformed headers

    total = 0
    from_counter: Counter[str] = Counter()
    to_counter: Counter[str] = Counter()
    delivered_to_counter: Counter[str] = Counter()
    labels_counter: Counter[str] = Counter()
    subject_words: Counter[str] = Counter()
    domains_from: Counter[str] = Counter()
    bharati_thrids: set[str] = set()

    earliest = None
    latest = None

    sample_subjects: list[str] = []

    t0 = time.monotonic()
    for offset, header_bytes in iter_message_headers(MBOX):
        try:
            msg = parser.parsebytes(header_bytes, headersonly=True)
        except Exception:
            continue

        total += 1
        for addr in addresses(msg.get("From")):
            from_counter[addr] += 1
            if "@" in addr:
                domains_from[addr.split("@", 1)[1]] += 1
        for addr in addresses(msg.get("To")):
            to_counter[addr] += 1
        for addr in addresses(msg.get("Delivered-To")):
            delivered_to_counter[addr] += 1

        labels = msg.get("X-Gmail-Labels")
        if labels:
            for lbl in labels.split(","):
                lbl = lbl.strip()
                if lbl:
                    labels_counter[lbl] += 1

        thrid = msg.get("X-GM-THRID")
        # Tag threads that touch a bharatifire.com address either side.
        if thrid:
            all_addrs = (
                addresses(msg.get("From"))
                + addresses(msg.get("To"))
                + addresses(msg.get("Cc"))
                + addresses(msg.get("Delivered-To"))
            )
            if any("bharatifire" in a for a in all_addrs):
                bharati_thrids.add(thrid)

        subj = msg.get("Subject") or ""
        if total <= 50:
            sample_subjects.append(subj[:200])
        for w in WORD_RE.findall(subj.lower()):
            if w not in STOP:
                subject_words[w] += 1

        date_hdr = msg.get("Date")
        if date_hdr:
            try:
                dt = parsedate_to_datetime(date_hdr)
                if dt is not None:
                    if earliest is None or dt < earliest:
                        earliest = dt
                    if latest is None or dt > latest:
                        latest = dt
            except Exception:
                pass

    elapsed = time.monotonic() - t0

    summary = {
        "mbox_path": str(MBOX),
        "elapsed_seconds": round(elapsed, 1),
        "total_messages": total,
        "earliest": earliest.isoformat() if earliest else None,
        "latest": latest.isoformat() if latest else None,
        "bharati_thread_count": len(bharati_thrids),
        "top_from": from_counter.most_common(40),
        "top_to": to_counter.most_common(40),
        "top_delivered_to": delivered_to_counter.most_common(20),
        "top_labels": labels_counter.most_common(40),
        "top_from_domains": domains_from.most_common(40),
        "top_subject_words": subject_words.most_common(80),
        "first_50_subjects": sample_subjects,
    }
    OUT.write_text(json.dumps(summary, indent=2, default=str))
    print(f"Wrote {OUT}", file=sys.stderr)


if __name__ == "__main__":
    main()
