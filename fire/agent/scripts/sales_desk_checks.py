"""Offline checks for the sales desk. No Gmail, no LLM, no WhatsApp.

A fake Gmail holds a handful of threads; every check runs against a throwaway
state.db. Run with:  python scripts/sales_desk_checks.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="sales-desk-"))
os.environ["DATA_DIR"] = str(TMP)
os.environ["MAIL_HOUSE_STYLE"] = str(TMP / "house_style.json")
os.environ["GMAIL_ACCOUNT"] = "info@bharatifire.com"
for key in ("MAIL_APPROVER_PHONES", "MAIL_ALERT_PHONES", "WHATSAPP_TOKEN",
            "WHATSAPP_PHONE_NUMBER_ID", "MAIL_APPROVAL_TOKEN", "MAIL_FOLLOWUP_DAYS"):
    os.environ.pop(key, None)
sys.path.insert(0, str(ROOT / "src"))

import approvals  # noqa: E402
import customer_card  # noqa: E402
import followups  # noqa: E402
import house_style  # noqa: E402
import payments  # noqa: E402
import renewals  # noqa: E402
import sales_desk  # noqa: E402
import tenders  # noqa: E402
from desk_common import customer_key, greeting_name, is_customer_address, is_ours, iso, new_part  # noqa: E402
from desk_store import DeskStore  # noqa: E402
from gmail_client import GmailAttachment, GmailMessage  # noqa: E402
from state import ProcessedStore  # noqa: E402

FAILURES: list[str] = []
NOW = datetime(2026, 11, 27, 6, 0, tzinfo=timezone.utc)


def check(name: str, condition: bool, detail: str = "") -> None:
    print(("PASS " if condition else "FAIL ") + name + (f"  ({detail})" if detail and not condition else ""))
    if not condition:
        FAILURES.append(name)


def fresh_desk(name: str) -> DeskStore:
    return DeskStore(TMP / f"{name}.db")


class FakeGmail:
    """Just enough of GmailClient: search by category, threads, drafts, labels."""

    def __init__(self):
        self.messages: dict[str, GmailMessage] = {}
        self.kinds: dict[str, set[str]] = {}
        self.drafts: list[dict] = []
        self.labels: list[tuple[str, list[str]]] = []
        self.attachment_text: dict[str, bytes] = {}

    def add(self, mid, thread, sender, subject, body, at, *, to=None, name="", kinds=(),
            attachments=None) -> GmailMessage:
        msg = GmailMessage(id=mid, thread_id=thread, history_id="1", sender=sender,
                           sender_name=name, to=to or [], cc=[], subject=subject, body=body,
                           references="", in_reply_to="", label_ids=[],
                           internal_date_ms=int(at.timestamp() * 1000),
                           attachments=attachments or [])
        self.messages[mid] = msg
        self.kinds[mid] = set(kinds)
        return msg

    def list_unread(self, *, query="", max_results=25):
        kind = ("tender" if query == tenders.TENDER_QUERY
                else "payment" if query == payments.PAYMENT_QUERY
                else "service" if query == renewals.SERVICE_QUERY
                else "sent" if query.startswith("in:sent") else "inbox")
        return [mid for mid, kinds in self.kinds.items() if kind in kinds][:max_results]

    def fetch(self, message_id):
        return self.messages[message_id]

    def fetch_thread(self, thread_id, *, max_messages=20):
        thread = [m for m in self.messages.values() if m.thread_id == thread_id]
        return sorted(thread, key=lambda m: m.internal_date_ms)[-max_messages:]

    def create_draft_reply(self, original, body_text, *, attachments=None):
        self.drafts.append({"to": original.sender, "thread": original.thread_id, "body": body_text})
        return f"draft-{len(self.drafts)}"

    def create_draft(self, *, to, subject, body_text):
        self.drafts.append({"to": to, "subject": subject, "body": body_text})
        return f"draft-{len(self.drafts)}"

    def modify_labels(self, message_id, *, add=None, remove=None):
        self.labels.append((message_id, add or []))

    def fetch_attachment_bytes(self, message_id, attachment_id):
        return self.attachment_text.get(attachment_id, b"")


# ------------------------------------------------------------------ checks

def check_identity_helpers():
    check("company mailboxes count as ours", is_ours("geeta.bharatifire@gmail.com")
          and is_ours("info@bharatifire.com") and not is_ours("buyer@tatasteel.com"))
    check("portals and banks are never customers",
          not is_customer_address("s4system-prod+jsw.doc1@ansmtp.ariba.com")
          and not is_customer_address("paymentadvices@hdfcbank.com")
          and is_customer_address("purchase@gajanansons.com"))
    check("a reply's own words exclude the quoted thread",
          new_part("Please send PO.\n\nOn Mon, 2 Nov 2026, Sales wrote:\n> old text") == "Please send PO.")
    check("greeting uses the person's name, or the house default",
          greeting_name("Rajesh Kumar") == "Rajesh Kumar" and greeting_name("") == "Sir/Madam")
    check("a company is its domain; a Gmail user is their address",
          customer_key("a@tatasteel.com") == "tatasteel.com"
          and customer_key("ravi@gmail.com") == "ravi@gmail.com")


def check_followups():
    desk, gmail = fresh_desk("followups"), FakeGmail()
    asked = NOW - timedelta(days=10)
    gmail.add("c1", "T1", "buyer@acme.in", "Enquiry ABC 6 kg", "Please quote 20 nos", asked,
              name="Rakesh Shah", kinds={"inbox"})
    desk.track_quote(quote_ref="BFA-Q-1", thread_id="T1", message_id="c1",
                     customer_email="buyer@acme.in", customer_name="Rakesh Shah",
                     subject="Enquiry ABC 6 kg", items_summary="ABC 6 kg x 20", total_inr=52000,
                     quoted_at=iso(NOW - timedelta(days=9)))
    out = followups.refresh_quotes(gmail, desk, now=NOW)
    check("no follow-up while the chosen draft has not been sent",
          not out["followups"] and not gmail.drafts)

    gmail.add("o1", "T1", "info@bharatifire.com", "Re: Enquiry ABC 6 kg", "Quotation attached",
              NOW - timedelta(days=8, hours=23))
    out = followups.refresh_quotes(gmail, desk, now=NOW, dry_run=True)
    check("a dry run reports the follow-up but drafts nothing",
          len(out["followups"]) == 1 and not gmail.drafts)
    out = followups.refresh_quotes(gmail, desk, now=NOW)
    quote = desk.quotes()[0]
    check("day-3 follow-up is drafted on the customer's thread",
          len(gmail.drafts) == 1 and gmail.drafts[0]["to"] == "buyer@acme.in"
          and gmail.drafts[0]["thread"] == "T1" and quote["followups"] == 1
          and quote["sent_confirmed"] == 1)
    check("the follow-up names the person and the quote, plainly",
          gmail.drafts[0]["body"].startswith("Dear Rakesh Shah,") and "BFA-Q-1" in gmail.drafts[0]["body"]
          and "hope this email finds you" not in gmail.drafts[0]["body"].lower())
    followups.refresh_quotes(gmail, desk, now=NOW + timedelta(days=1))
    check("a second follow-up is not stacked on an unsent first one", len(gmail.drafts) == 1)

    gmail.add("o2", "T1", "info@bharatifire.com", "Re: Enquiry ABC 6 kg", "Following up",
              NOW + timedelta(hours=2))
    followups.refresh_quotes(gmail, desk, now=NOW + timedelta(days=1))
    check("the day-7 follow-up comes once the first was sent",
          len(gmail.drafts) == 2 and desk.quotes()[0]["followups"] == 2)

    gmail.add("c2", "T1", "buyer@acme.in", "Re: Enquiry ABC 6 kg",
              "Please find attached our Purchase Order No. 4471 for 20 nos.", NOW + timedelta(days=2))
    out = followups.refresh_quotes(gmail, desk, now=NOW + timedelta(days=3))
    check("a purchase order from the customer marks the quote won",
          out["won"] == 1 and desk.quotes()[0]["status"] == "won")

    desk2, gmail2 = fresh_desk("cold"), FakeGmail()
    gmail2.add("c1", "T2", "a@b.in", "RFQ", "quote", NOW - timedelta(days=40), kinds={"inbox"})
    gmail2.add("o1", "T2", "info@bharatifire.com", "Re: RFQ", "quote", NOW - timedelta(days=30))
    desk2.track_quote(quote_ref="Q2", thread_id="T2", message_id="c1", customer_email="a@b.in",
                      customer_name=None, subject="RFQ", items_summary=None, total_inr=None,
                      quoted_at=iso(NOW - timedelta(days=30)), sent_confirmed=True)
    desk2.update_quote("Q2", followups=2, last_followup_at=iso(NOW - timedelta(days=22)))
    gmail2.add("o2", "T2", "info@bharatifire.com", "Re: RFQ", "reminder", NOW - timedelta(days=21))
    out = followups.refresh_quotes(gmail2, desk2, now=NOW)
    check("no reply after every follow-up marks the quote cold for a call",
          out["cold"] == 1 and desk2.quotes()[0]["status"] == "cold")

    gmail3, desk3 = FakeGmail(), fresh_desk("sentmail")
    gmail3.add("s1", "T9", "info@bharatifire.com", "Quotation for CO2 4.5 kg",
               "Please find attached our quotation.", NOW - timedelta(days=2),
               to=["purchase@gajanansons.com"], kinds={"sent"})
    check("quotations sent by hand are tracked too",
          followups.track_sent_quotes(gmail3, desk3) == 1
          and desk3.quotes()[0]["quote_ref"] == "SENT-T9")


def check_unanswered():
    desk, gmail = fresh_desk("enquiries"), FakeGmail()
    gmail.add("e1", "TE1", "purchase@steel.com", "Enquiry for CO2 extinguishers", "Please quote",
              NOW - timedelta(hours=6), name="Anil", kinds={"inbox"})
    gmail.add("e2", "TE2", "store@plant.com", "Price enquiry", "Rate for 9 L foam",
              NOW - timedelta(hours=8), kinds={"inbox"})
    gmail.add("r2", "TE2", "sales@bharatifire.com", "Re: Price enquiry", "Rate is ...",
              NOW - timedelta(hours=7))
    gmail.add("n1", "TN", "newsletter@promo.com", "Weekly offers", "sale sale", NOW, kinds={"inbox"})
    gmail.add("p1", "TP1", "sonam@sunexhibition.com", "Fire Safety Expo 2026: best price for stalls",
              "Book your stall at the lowest rate. Unsubscribe here.", NOW - timedelta(hours=9),
              kinds={"inbox"})
    gmail.add("p2", "TP2", "teddy@smartstreaming.com", "Best price IPTV", "Request a quote today",
              NOW - timedelta(hours=9), kinds={"inbox"})
    found = followups.discover_inquiries(gmail, desk)
    check("enquiries are found in the inbox without the watcher, promotions are not",
          found == 2 and not desk.is_watched("p1") and not desk.is_watched("p2"))
    check("a promotions-tab mail is not an enquiry even if it says 'quote'",
          not followups.looks_like_enquiry("Quote for CO2 extinguishers", "please quote",
                                           ["CATEGORY_PROMOTIONS"]))
    out = followups.check_unanswered(gmail, desk, now=NOW)
    check("an answered enquiry is closed with its reply time", out["answered"] == 1)
    check("an enquiry waiting more than 4 hours is alerted",
          [w["message_id"] for w in out["new_alerts"]] == ["e1"])
    again = followups.check_unanswered(gmail, desk, now=NOW + timedelta(hours=1))
    check("the same enquiry is alerted only once, but stays listed",
          not again["new_alerts"] and len(again["waiting"]) == 1)
    stats = followups.response_stats(desk)
    check("first-reply time is measured", stats.get("answered") == 1 and stats["median_hours"] == 1.0,
          json.dumps(stats))


ARIBA_INVITE = (
    "<p>Dear Mr Rajan</p><p>0840001401-3100877829-Revenue Supply-SALAV-EXTNGSHR,FIRE,CYL_225 KG_CO2</p>"
    "<p>The event starts on Friday, November 27, 2026 at 11:14 AM, India Standard Time and ends on "
    "Monday, November 30, 2026 at 3:00 PM, India Standard Time.</p>"
    "<p>EXTNGSHR,FIRE,CYL_225 KG_CO2 5 EA</p>"
)


def check_tenders():
    tender = tenders.parse_tender(
        "JSW Steel  Limited has invited you to participate in an event: RFP - "
        "0840001401-3100877829-Revenue Supply-SALAV-EXTNGSHR,FIRE,CYL_225 KG_CO2.",
        "s4system-prod+jsw.doc5576676033@ansmtp.ariba.com", ARIBA_INVITE)
    check("an Ariba invitation becomes one tender event",
          tender and tender["event_key"] == "ariba:0840001401-3100877829"
          and tender["buyer"] == "JSW Steel Limited", json.dumps(tender))
    check("the closing time is read and converted from IST",
          tender and tender["closes_at"] == "2026-11-30T09:30:00+00:00", tender and tender["closes_at"])
    check("line items with quantities are kept", tender and "× 5 EA" in (tender["items"] or ""))
    pst = tenders.parse_tender("Event RFP - 1600591223-3100828215-Revenue Supply-DOLVI", "x@ansmtp.ariba.com",
                               "The event starts on Friday, January 30, 2026 at 11:14 PM, Pacific Standard "
                               "Time and ends on Monday, February 2, 2026 at 11:14 PM, Pacific Standard Time.")
    check("other time zones are converted too", pst and pst["closes_at"] == "2026-02-03T07:14:00+00:00",
          pst and pst["closes_at"])
    ril = tenders.parse_tender("1000242531 - RFQ acknowledgement - Refilling/Hydrotest", "x@ril.com",
                               "vendor has acknowledged RFQ No. 1000242531 - 1 - Refilling. Bid due date: 05/12/2026 17:00")
    check("a Reliance RFQ is keyed by its number with a stated due date",
          ril and ril["event_key"] == "ril:1000242531" and ril["closes_at"] == "2026-12-05T11:30:00+00:00",
          json.dumps(ril))
    check("ordinary mail is not a tender",
          tenders.parse_tender("Lunch on Friday", "friend@example.com", "see you") is None)
    check("portal account and training mail is not a tender",
          tenders.parse_tender("Ariba Account Password Reset Information", "x@ansmtp.ariba.com", "") is None
          and tenders.parse_tender("SupplierFirst: OTP verification", "x@ril.com", "") is None
          and tenders.parse_tender("Important : Sustainability Training for Vendors : Webinars",
                                   "x@ril.com", "") is None)
    closed = tenders.parse_tender(
        "Event RFP - 0840001401-3100877829-Revenue Supply-SALAV is no longer accepting responses",
        "x@ansmtp.ariba.com", "", received=NOW - timedelta(hours=2))
    check("an event that stopped accepting responses closes", closed["closes_at"] == iso(NOW - timedelta(hours=2)))
    shoes = {"title": "Revenue Supply-RENEW - WIND-SFTY SHOES", "items": "REFLECTIVE VEST JCKT × 3 EA"}
    check("portal abbreviations for fire items count as our products; shoes and vests do not",
          tenders.is_our_product({"title": "Revenue Supply-VIJAYANAGAR-FRE HYDRNT VLV"})
          and not tenders.is_our_product(shoes))
    repeated = tenders.parse_tender("Event RFP - 1111111111-2222222222-Supply", "x@ansmtp.ariba.com",
                                    "REFLECTIVE VEST JCKT 3 EA REFLECTIVE VEST JCKT 3 EA")
    check("a repeated line item is listed once", repeated["items"] == "REFLECTIVE VEST JCKT × 3 EA",
          repeated["items"])

    desk, gmail = fresh_desk("tenders"), FakeGmail()
    gmail.add("t1", "TT", "s4system-prod+jsw.doc1@ansmtp.ariba.com",
              "JSW Steel  Limited has invited you to participate in an event: RFP - "
              "0840001401-3100877829-Revenue Supply-SALAV", ARIBA_INVITE, NOW - timedelta(days=1),
              kinds={"tender"})
    gmail.add("t2", "TT", "s4system-prod+jsw.doc2@ansmtp.ariba.com",
              "Event RFP - 0840001401-3100877829-Revenue Supply-SALAV End Date Reminder",
              "<p>window open till the end date</p>", NOW, kinds={"tender"})
    scan = tenders.scan_tenders(gmail, desk)
    check("the invitation and its reminder are one tender, not two",
          scan == {"seen": 2, "new": 1} and len(desk.tenders()) == 1, json.dumps(scan))
    check("no reminder while more than 3 days remain (75.5 h)", not tenders.due_reminders(desk, now=NOW))
    afternoon = NOW + timedelta(hours=6)            # the 16:30 IST run: 69.5 h left
    due = tenders.due_reminders(desk, now=afternoon)
    check("a tender closing within 3 days is due a reminder",
          len(due) == 1 and due[0]["stage"] == "3d", json.dumps(due, default=str))
    if not due:
        return
    desk.mark_reminded(due[0]["event_key"], "3d")
    check("the 3-day reminder is not repeated", not tenders.due_reminders(desk, now=afternoon))
    later = tenders.due_reminders(desk, now=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc))
    check("the 1-day reminder follows", len(later) == 1 and later[0]["stage"] == "1d")
    check("reminder text says when and what",
          "30 Nov 2026, 03:00 PM IST" in tenders.reminder_text(later[0]))


def check_renewals():
    desk, gmail = fresh_desk("renewals"), FakeGmail()
    served = NOW - timedelta(days=355)
    gmail.add("p1", "TP", "purchase@mazgaon.co.in", "Refilling of fire extinguishers at Mazgaon",
              "Please send your person to collect 25 extinguishers for refilling.", served,
              name="Nayan", kinds={"service"})
    check("a collection request for refilling is evidence of a refill",
          renewals.classify_service("Refilling", "Please send your person to collect them") == "refill")
    check("a request for a quotation alone is not evidence we served them",
          renewals.classify_service("RFQ - refilling of 40 extinguishers", "Please quote") is None)
    check("a purchase order is evidence of a supply",
          renewals.classify_service("Purchase Order No. 4471", "for 20 nos ABC 6 kg") == "supply")
    check("a refill request becomes service history",
          renewals.scan_service_mail(gmail, desk) == 1)
    due = renewals.due_customers(desk, today=NOW.date())
    check("a customer served about a year ago is due",
          len(due) == 1 and due[0]["kind"] == "refill", json.dumps(due))
    made = renewals.draft_offers(gmail, desk, today=NOW.date())
    check("one renewal offer is drafted to the customer",
          len(made) == 1 and gmail.drafts[-1]["to"] == "purchase@mazgaon.co.in"
          and "your refilling order with us in" in gmail.drafts[-1]["body"])
    renewals.draft_offers(gmail, desk, today=NOW.date())
    check("the same renewal is never offered twice", len(gmail.drafts) == 1)


def check_approvals():
    options = [{"label": "Concise", "body": "a"}, {"label": "Balanced", "body": "b"}]
    check("the recommended option is 'Balanced'", approvals.best_option_index(options) == 1)
    check("WhatsApp commands are understood",
          approvals.parse_command("ok k7qm") == ("draft", "K7QM")
          and approvals.parse_command("SEND K7QM") == ("draft", "K7QM")
          and approvals.parse_command("skip K7QM") == ("skip", "K7QM")
          and approvals.parse_command("ok please") is None)
    desk = fresh_desk("approvals")
    sent = []
    os.environ["MAIL_APPROVER_PHONES"] = "+91 98200 00001"
    code = approvals.notify_new_batch(desk, message_id="m1", sender="buyer@acme.in",
                                      sender_name="Rakesh", subject="Enquiry", options=options,
                                      quote_ref="BFA-Q-9", card_line="Known customer: since 2014.",
                                      send=lambda to, text: sent.append((to, text)))
    os.environ.pop("MAIL_APPROVER_PHONES")
    check("the reviewer gets one WhatsApp with the recommended reply and a code",
          code and len(sent) == 1 and sent[0][0] == "919820000001" and f"OK {code}" in sent[0][1]
          and "Known customer" in sent[0][1])
    made = []
    result = approvals.decide(desk, code, "draft",
                              select=lambda mid, idx: made.append((mid, idx)) or {"ok": True})
    check("OK makes exactly the recommended Gmail draft",
          made == [("m1", 1)] and result["ok"] and "Draft ready" in result["reply"])
    again = approvals.decide(desk, code, "draft", select=lambda mid, idx: made.append(1))
    check("a repeated OK does nothing twice", len(made) == 1 and "already" in again["reply"])
    check("an unknown code is refused politely",
          not approvals.decide(desk, "ZZZZ", "draft", select=lambda *a: None)["ok"])


THREADS = [
    {"thrid": "h1", "messages": [
        {"from": "purchase@tatasteel.com", "date": "2014-03-01T10:00:00+05:30",
         "subject": "Enquiry for ABC 6 kg", "body": "Please quote 10 nos"},
        {"from": "info@bharatifire.com", "date": "2014-03-01T12:00:00+05:30", "subject": "Re: Enquiry",
         "body": "Dear Sir,\nThank you for your enquiry. Please find attached our quotation for the "
                 "required fire extinguishers as per your requirement.\nThanks & Regards,\nSameer"}]},
    {"thrid": "h2", "messages": [
        {"from": "stores@tatasteel.com", "date": "2025-12-01T10:00:00+05:30",
         "subject": "Purchase Order for extinguishers", "body": "PO No. 991 attached"},
        {"from": "info@bharatifire.com", "date": "2025-12-02T10:00:00+05:30", "subject": "Re: PO",
         "body": "Dear Sir,\nThank you for your enquiry. Please find attached our quotation for the "
                 "revised quantity as per your requirement.\nThanks & Regards,\nGeeta"}]},
]


def check_history_and_style():
    threads = TMP / "threads.jsonl"
    threads.write_text("\n".join(json.dumps(t) for t in THREADS), encoding="utf-8")
    desk = fresh_desk("history")
    result = sales_desk.seed(desk, threads)
    info = customer_card.card("new.person@tatasteel.com", desk=desk)
    check("a new sender at a known company inherits the company's history",
          info["since"] == "2014-03-01" and info["orders"] == 1 and info["enquiries"] == 1,
          json.dumps(info, default=str))
    check("the card line reads like a person would say it",
          customer_card.card_line(info).startswith("Known customer: customer since 2014"))
    check("a stranger is introduced as new",
          customer_card.card_line(customer_card.card("x@unknown.in", desk=desk)).startswith("New contact"))
    style = house_style.load_style()
    check("house style learned the team's greeting and sign-off",
          style.get("greetings") == ["Dear Sir"] and style.get("signoff", "").startswith("Thanks & Regards,"),
          json.dumps(style)[:300])
    check("the past-mail baseline is computed", result["history"]["quotes_sent"] == 2)

    similarity, removed, added = house_style.compare(
        "Dear Sir,\nI hope this email finds you well and in good health. Our price is Rs. 2,450 per unit.",
        "Dear Sir,\nOur price is Rs. 2,450 per unit.")
    check("an edit comparison finds the sentence the reviewer cut",
          removed == ["I hope this email finds you well and in good health."] and not added)
    for mid in ("m1", "m2"):
        desk.record_edit(message_id=mid, thread_id="t", similarity=similarity, removed=removed, added=[])
    avoid = house_style.refresh_avoid_list(desk)
    check("a sentence cut twice goes on the avoid list", avoid == removed)
    block = house_style.style_block()
    check("the drafting prompt gets the learned style and the avoid list",
          "Dear Sir" in block and "finds you well" in block and "Thanks & Regards" in block)


def check_payments():
    advice = payments.parse_advice(
        "SBI CMP ePayment Advice from PINNACLE INDUSTRIES LIMITED - Bharati Fire Engineers",
        "Invoice No: BFE/245 Invoice Amount: Rs. 1,20,000.00 TDS 2,400.00 Net Amount: Rs. 1,17,600.00 "
        "UTR No: SBIN226330456789")
    check("payer, net amount and reference are read from an SBI advice",
          advice["payer"] == "PINNACLE INDUSTRIES LIMITED" and advice["amount_inr"] == 117600.0
          and advice["reference"] == "SBIN226330456789" and advice["invoice_refs"] == "BFE/245",
          json.dumps(advice))
    desk = fresh_desk("payments")
    desk.track_quote(quote_ref="BFA-Q-7", thread_id="T7", message_id="m7",
                     customer_email="accounts@pinnacleind.com", customer_name="Pinnacle Industries",
                     subject="Quote", items_summary="CO2 4.5 kg", total_inr=120000.0)
    status, ref, note = payments.match_payment(advice, desk)
    check("a payment 2% under the quote is flagged short (TDS?)",
          status == "short" and ref == "BFA-Q-7" and "TDS" in note, note)
    full = dict(advice, amount_inr=120000.0)
    check("an exact payment from the same customer matches", payments.match_payment(full, desk)[0] == "matched")

    gmail = FakeGmail()
    gmail.add("pa1", "TPA", "support.cmpcorp@alerts.sbi.co.in",
              "SBI CMP ePayment Advice from PINNACLE INDUSTRIES LIMITED - Bharati Fire Engineers",
              "The attached beneficiary payment advice is for the credit to your account.", NOW,
              kinds={"payment"},
              attachments=[GmailAttachment("advice.pdf", "application/pdf", 100, "att1")])
    counts = payments.scan_payments(gmail, desk, read_attachment=lambda msg, att:
                                    "Payment Amount: Rs. 1,20,000.00 UTR No: SBIN99887766")
    check("an advice whose amount sits in the PDF is read and matched",
          counts["matched"] == 1 and desk.quotes()[0]["status"] == "won", json.dumps(counts))
    check("each advice is read once", payments.scan_payments(gmail, desk)["read"] == 0)


def check_daily_pass():
    gmail = FakeGmail()
    gmail.add("e1", "TE1", "purchase@steel.com", "Enquiry for CO2", "Please quote",
              NOW - timedelta(hours=9), kinds={"inbox"})
    store = ProcessedStore(TMP / "pass.db")
    desk = DeskStore(TMP / "pass.db")
    notes = []
    report = sales_desk.run(gmail, store, desk, now=NOW, dry_run=True,
                            notify=lambda text, to: notes.append(text) or 1)
    check("a dry-run pass creates no drafts and sends nothing",
          not gmail.drafts and not notes and not report.get("errors"), json.dumps(report, default=str)[:400])
    os.environ["MAIL_ALERT_PHONES"] = "919820000002"
    report = sales_desk.run(gmail, store, desk, now=NOW,
                            notify=lambda text, to: notes.append(text) or 1)
    os.environ.pop("MAIL_ALERT_PHONES")
    check("the real pass alerts once, about what is new",
          len(notes) == 1 and "enquiry(ies) not answered" in notes[0] and not report.get("errors"),
          notes[0] if notes else json.dumps(report, default=str)[:400])
    summary = sales_desk.summary(desk, store, now=NOW)
    check("the summary lists the waiting enquiry for the panel",
          len(summary["unanswered"]) == 1 and summary["last_run"] == iso(NOW))
    store.close()
    desk.close()


def check_control_endpoints():
    try:
        from fastapi.testclient import TestClient
    except Exception as exc:                     # pragma: no cover
        print(f"SKIP control endpoints ({exc})")
        return
    import control
    client = TestClient(control.app)
    check("approvals are off until a token is configured",
          client.post("/api/approvals/ABCD", json={"decision": "draft"}).status_code == 503)
    os.environ["MAIL_APPROVAL_TOKEN"] = "secret-token"
    check("a wrong token is refused", client.post("/api/approvals/ABCD", json={},
                                                  headers={"X-Approval-Token": "nope"}).status_code == 401)
    reply = client.post("/api/approvals/ABCD", json={}, headers={"X-Approval-Token": "secret-token"}).json()
    check("an unknown code with the right token gets a clear answer", reply.get("ok") is False)
    os.environ.pop("MAIL_APPROVAL_TOKEN")
    summary = client.get("/api/sales/summary")
    check("the panel's sales summary loads", summary.status_code == 200 and "quotes" in summary.json())


if __name__ == "__main__":
    for fn in (check_identity_helpers, check_followups, check_unanswered, check_tenders,
               check_renewals, check_approvals, check_history_and_style, check_payments,
               check_daily_pass, check_control_endpoints):
        fn()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: " + "; ".join(FAILURES))
        sys.exit(1)
    print("all sales desk checks passed")
