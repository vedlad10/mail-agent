"""Send a synthetic fire-safety inquiry to the configured Gmail account.

Used to end-to-end test the watcher: the email arrives in the inbox like any
other inbound message, the agent picks it up and saves a draft on the same
thread. The user reviews the draft in Gmail UI.

Sends via gmail.send to ourselves (From == To) — no external party involved.
"""
from __future__ import annotations

import base64
import sys
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gmail_client import GmailClient  # noqa: E402

INQUIRY_SUBJECT = "Enquiry — Fire extinguishers for new warehouse facility"
INQUIRY_BODY = """Dear Sir,

We are commissioning a new 8,000 sq ft warehouse near Bhiwandi (Thane) and
need to procure fire extinguishers as per our consultant's BoQ:

  - 4 Kg ABC stored pressure  : 12 nos
  - 9 Kg ABC stored pressure  : 4 nos
  - 4.5 Kg CO2                : 4 nos
  - 50 Kg DCP trolley mounted : 2 nos

Kindly share your best customer prices, ISI marking confirmation, and
typical delivery lead time. We will need a GST tax invoice; our GSTIN is
27AABCT1234X1ZK.

Also — do you offer AMC for refilling and pressure testing on annual basis?
That would be useful for us once installation is complete.

Looking forward to your quotation.

Regards,
Sandeep Kulkarni
Procurement Lead
Maharashtra Logistics Pvt Ltd
"""


def main() -> None:
    g = GmailClient()
    addr = g.get_profile_email()
    msg = EmailMessage()
    msg["From"] = addr
    msg["To"] = addr
    msg["Subject"] = INQUIRY_SUBJECT
    msg.set_content(INQUIRY_BODY)
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    sent = g._execute(
        lambda: g.svc.users().messages().send(userId="me", body={"raw": raw}),
        what="test inquiry send",
    )
    print(f"Injected inquiry: id={sent['id']} threadId={sent['threadId']}")
    print(f"Subject: {INQUIRY_SUBJECT}")
    print("Now run: .venv/bin/python scripts/watch_inbox.py --once")


if __name__ == "__main__":
    main()
