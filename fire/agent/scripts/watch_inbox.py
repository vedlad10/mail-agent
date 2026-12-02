"""Watch the configured Gmail inbox; for each new unread message, run the agent
and prepare four reply choices for a human to select in the control panel.

Single-loop polling for v1. Stays simple, easy to debug, easy to lift into a
Lambda invoked on EventBridge (every minute) once we move to AWS.

Labels used:
  BFA/Reply-Options       applied while four replies await human selection
  BFA/Inquiry-Pending     applied after the selected reply is saved as a draft
  BFA/Skipped-NotInquiry  applied when the classifier says it's not a sales inquiry
  BFA/Error               applied when the agent fails on a message
"""
from __future__ import annotations

import argparse
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent import AgentInput, run as run_agent  # noqa: E402
from attachment_text import extract_attachment_text  # noqa: E402
from catalog import Catalog  # noqa: E402
from corpus import Corpus  # noqa: E402
from gmail_client import (  # noqa: E402
    GmailClient, GmailMessage, is_auth_error, is_network_error, is_tls_trust_error,
    net_reason,
)
from state import ProcessedStore  # noqa: E402
import approvals  # noqa: E402
import customer_card  # noqa: E402
from desk_common import iso, msg_time  # noqa: E402
from desk_store import DeskStore  # noqa: E402

LABEL_PENDING = "BFA/Inquiry-Pending"
LABEL_OPTIONS = "BFA/Reply-Options"
LABEL_SKIP = "BFA/Skipped-NotInquiry"
LABEL_ERROR = "BFA/Error"
LABEL_SHADOW = "BFA/Shadow-Review"
LABEL_INTERNAL = "BFA/Internal-Forward"
LABEL_REVIEW = "BFA/Needs-Review"
LABEL_RETRY = "BFA/Retry"
LABEL_ADMIN = "BFA/Admin-Action"
LABEL_ADMIN_ACCOUNTS = "BFA/Admin-Accounts"
LABEL_ADMIN_TENDER = "BFA/Admin-Tender"
LABEL_ADMIN_HR = "BFA/Admin-HR"
LABEL_ADMIN_PURCHASE = "BFA/Admin-Purchase"
LABEL_ADMIN_COMPLIANCE = "BFA/Admin-Compliance"
LABEL_ADMIN_BANK_IDPMS = "BFA/Admin-Bank-IDPMS"
LABEL_ADMIN_VENDOR_DATA = "BFA/Admin-Vendor-Data"
LABEL_ADMIN_IT = "BFA/Admin-IT"

COMPANY_SENDERS = {
    "bharatifireeng@gmail.com",
    "info@bharatifire.com",
    "sales@bharatifire.com",
    "arnav@metronis.space",
}


def _is_company_sender(sender: str) -> bool:
    s = (sender or "").lower()
    return s in COMPANY_SENDERS or s.endswith("@bharatifire.com")


def _thread_history_for(gmail: GmailClient, msg: GmailMessage) -> list[dict] | None:
    try:
        messages = gmail.fetch_thread(msg.thread_id, max_messages=18)
    except Exception as exc:
        print(f"  thread history fetch failed: {exc}")
        return None
    history = []
    for m in messages:
        if m.id == msg.id or "DRAFT" in (m.label_ids or []):
            continue
        if msg.internal_date_ms and m.internal_date_ms > msg.internal_date_ms:
            continue
        body = (m.body or "").strip()
        if not body and not m.attachments:
            continue
        attachment_note = ""
        if m.attachments:
            names = ", ".join(a.filename for a in m.attachments[:8])
            attachment_note = f"\n[Attachments in prior message: {names}]"
        history.append({
            "date": m.date,
            "from": m.sender,
            "from_company": _is_company_sender(m.sender),
            "subject": m.subject,
            "body": body + attachment_note,
        })
    return history[-10:] or None


def _admin_labels(subject: str, body: str) -> list[str]:
    text = f"{subject}\n{body}".lower()
    labels = [LABEL_ADMIN]
    if any(w in text for w in (
        "balance confirmation", "outstanding", "invoice", "payment", "accounts",
        "ledger", "debit note", "credit note", "deduction memo", "tds", "gst retention",
    )):
        labels.append(LABEL_ADMIN_ACCOUNTS)
    if any(w in text for w in (
        "bill of entry", "idpms", "edpms", "orm", "bank guarantee", "bank realisation",
        "brc", "customs", "duty", "icegate",
    )):
        labels.extend([LABEL_ADMIN_ACCOUNTS, LABEL_ADMIN_BANK_IDPMS])
    if any(w in text for w in (
        "tender", "rfp", "rfx", "rfq event", "gem", "bid", "reverse auction",
    )):
        labels.append(LABEL_ADMIN_TENDER)
    if any(w in text for w in (
        "vendor data", "vendor registration", "supplier registration", "msme",
        "udyam", "supplier re-classification", "vendor form", "onboarding",
    )):
        labels.append(LABEL_ADMIN_VENDOR_DATA)
    if any(w in text for w in (
        "compliance", "declaration", "document shortfall", "certificate", "undertaking",
        "kyc", "pan", "iso certificate", "msme certificate", "msme",
    )):
        labels.append(LABEL_ADMIN_COMPLIANCE)
    if any(w in text for w in ("application for", "interview", "resume", "cv", "hr")):
        labels.append(LABEL_ADMIN_HR)
    if any(w in text for w in ("proposal", "supplier", "purchase", "vendor introduction", "supply of")):
        labels.append(LABEL_ADMIN_PURCHASE)
    if any(w in text for w in ("google workspace", "email account", "domain", "it support")):
        labels.append(LABEL_ADMIN_IT)
    return list(dict.fromkeys(labels))


def _is_retryable_agent_error(exc: Exception) -> bool:
    name = exc.__class__.__name__
    text = str(exc).lower()
    return (
        name in {
            "RateLimitError",
            "APIConnectionError",
            "APITimeoutError",
            "InternalServerError",
        }
        or "internal server error" in text
        or "rate limit" in text
        or "timeout" in text
        or "temporarily unavailable" in text
    )


def handle_message(
    gmail: GmailClient,
    msg: GmailMessage,
    *,
    catalog: Catalog,
    corpus: Corpus,
    store: ProcessedStore,
    dry_run: bool = False,
    shadow: bool = False,
) -> None:
    print(f"\n[{msg.id}] {msg.sender} | {msg.subject[:80]}")

    # Look up customer history (cross-thread memory) and fetch attachments.
    customer_history = store.lookup_customer(msg.sender) or {"email": msg.sender}
    customer_history["recent_quotes"] = store.recent_quotes_for(msg.sender, limit=3)
    # The sales desk adds the long view: years of mail, orders, service, payments.
    # It is an extra, so any failure here leaves the reply flow exactly as before.
    card_info = None
    try:
        desk = DeskStore(store.path)
        try:
            card_info = customer_card.card(msg.sender, desk=desk, store=store)
        finally:
            desk.close()
        customer_history["card"] = customer_card.card_prompt(card_info)
    except Exception as exc:
        print(f"  customer card unavailable: {exc}")
    thread_history = _thread_history_for(gmail, msg)

    attachments_for_agent: list[dict] = []
    attachment_texts_for_agent: list[dict] = []
    for att in (msg.attachments or []):
        # Skip the obvious noise.
        if att.size > 8 * 1024 * 1024:
            continue
        try:
            data = gmail.fetch_attachment_bytes(msg.id, att.attachment_id)
            extracted = extract_attachment_text(
                filename=att.filename,
                mime_type=att.mime_type,
                data=data,
            )
            if extracted:
                attachment_texts_for_agent.append({
                    "filename": att.filename,
                    "mime_type": att.mime_type,
                    "text": extracted,
                })
            if (att.mime_type or "").lower() not in (
                "application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp"
            ):
                continue
            attachments_for_agent.append({
                "filename": att.filename,
                "mime_type": att.mime_type,
                "size": att.size,
                "bytes": data,
            })
        except Exception as exc:
            print(f"  attachment fetch failed: {att.filename}: {exc}")

    inp = AgentInput(
        sender=msg.sender,
        sender_name=msg.sender_name,
        subject=msg.subject,
        body=msg.body,
        thread_history=thread_history,
        attachments=attachments_for_agent or None,
        attachment_texts=attachment_texts_for_agent or None,
        customer_history=customer_history,
    )
    try:
        out = run_agent(
            inp, catalog=catalog, corpus=corpus,
            thread_id=msg.thread_id, quote_seq_store=store, draft_count=4,
        )
    except Exception as exc:
        print(f"  agent failed: {exc}")
        traceback.print_exc()
        if not dry_run:
            if _is_retryable_agent_error(exc):
                gmail.modify_labels(msg.id, add=[LABEL_RETRY], remove=["UNREAD"])
                store.log_event("retry_deferred", msg.id)
            else:
                gmail.modify_labels(msg.id, add=[LABEL_ERROR], remove=["UNREAD", LABEL_RETRY])
                store.mark_processed(message_id=msg.id, thread_id=msg.thread_id, draft_id=None, status="error")
        return

    print(f"  classified: is_inquiry={out.classification.get('is_inquiry')} "
          f"audience={out.classification.get('audience')} intent={out.classification.get('intent')}")

    intent = out.classification.get("intent")
    audience = out.classification.get("audience")

    if not out.classification.get("is_inquiry") or out.draft is None:
        print("  → not an inquiry. Labelling and skipping.")
        if not dry_run:
            gmail.modify_labels(msg.id, add=[LABEL_SKIP], remove=["UNREAD", LABEL_RETRY])
            store.mark_processed(
                message_id=msg.id, thread_id=msg.thread_id, draft_id=None,
                status="not_inquiry", intent=intent, audience=audience,
            )
            store.log_event("classified_not_inquiry", msg.id)
        return

    print(f"  catalog hits: {len(out.catalog_hits)}, corpus hits: {len(out.corpus_hits)}"
          f"{' | PDF ' + (out.quotation_ref or '') if out.quotation_pdf else ''}")
    if dry_run:
        for i, option in enumerate(out.draft_options or [
            {"label": "Balanced", "body": out.draft}
        ], start=1):
            print(f"  ── OPTION {i}: {option.get('label', '')} ──")
            print(option.get("body") or "")
        if out.quotation_pdf:
            print(f"  ── ATTACHED PDF: {out.quotation_filename} ({len(out.quotation_pdf):,} bytes) ──")
        print("  ── END OPTIONS ──")
        return

    attachments = []
    if out.quotation_pdf and out.quotation_filename:
        attachments.append((out.quotation_filename, out.quotation_pdf, "application/pdf"))
    if out.collateral_attachments:
        attachments.extend(out.collateral_attachments)
    # Work out where the message should be routed after the reviewer selects a
    # reply.  Until then, only BFA/Reply-Options is applied and Gmail receives
    # no draft at all.
    extra_labels: list[str] = []
    if out.needs_human_review:
        extra_labels.append(LABEL_REVIEW)
    if intent == "admin_action":
        extra_labels.extend(_admin_labels(msg.subject, msg.body))

    if shadow:
        final_labels = [LABEL_SHADOW] + extra_labels
        final_status = "shadow_drafted"
    elif intent == "internal_forward":
        final_labels = [LABEL_INTERNAL] + extra_labels
        final_status = "internal_forward_drafted"
    elif out.needs_human_review:
        final_labels = list(dict.fromkeys([LABEL_REVIEW] + extra_labels))
        final_status = "needs_review"
    else:
        final_labels = list(dict.fromkeys([LABEL_PENDING] + extra_labels))
        final_status = "drafted"

    priced_hits = [p for p in (out.catalog_hits or [])
                   if (audience == "customer" and p.customer_price is not None)
                   or (audience == "dealer" and p.dealer_price is not None)]
    items_summary = "; ".join(p.name[:60] for p in priced_hits[:5])
    queued_status = "awaiting_selection_review" if out.needs_human_review else "awaiting_selection"
    options = out.draft_options or [{"label": "Balanced", "body": out.draft}]
    store.queue_draft_options(
        message_id=msg.id,
        thread_id=msg.thread_id,
        sender=msg.sender,
        sender_name=msg.sender_name,
        subject=msg.subject,
        options=options,
        attachments=attachments or None,
        status=queued_status,
        final_status=final_status,
        final_labels=final_labels,
        intent=intent,
        audience=audience,
        quote_ref=out.quotation_ref,
        quote_items_summary=items_summary,
    )
    visible_queue_labels = [LABEL_OPTIONS]
    if out.needs_human_review:
        visible_queue_labels.append(LABEL_REVIEW)
    if intent == "admin_action":
        visible_queue_labels.extend(_admin_labels(msg.subject, msg.body))
    gmail.modify_labels(
        msg.id,
        add=list(dict.fromkeys(visible_queue_labels)),
        remove=["UNREAD", LABEL_RETRY],
    )
    store.log_event(queued_status, f"{msg.id}|4 options|{out.quotation_ref or ''}")

    # Record the customer now; the quotation itself is added to history only
    # after the reviewer selects a reply and a Gmail draft actually exists.
    store.upsert_customer(email=msg.sender, name=msg.sender_name)
    try:
        desk = DeskStore(store.path)
    except Exception as exc:
        print(f"  sales desk unavailable: {exc}")
        desk = None
    if desk is not None:
        try:
            # Start the unanswered-enquiry clock, then offer the recommended
            # reply on WhatsApp so it can be approved away from the laptop.
            desk.watch_inquiry(
                message_id=msg.id, thread_id=msg.thread_id, sender=msg.sender,
                sender_name=msg.sender_name, subject=msg.subject,
                received_at=iso(msg_time(msg)))
            code = approvals.notify_new_batch(
                desk, message_id=msg.id, sender=msg.sender, sender_name=msg.sender_name,
                subject=msg.subject, options=options, quote_ref=out.quotation_ref,
                card_line=customer_card.card_line(card_info) if card_info else None)
            if code:
                store.log_event("whatsapp_approval_sent", f"{msg.id}|{code}")
        except Exception as exc:
            print(f"  sales desk hooks skipped: {exc}")
        finally:
            desk.close()
    print(f"  → {len(options)} reply options queued for thread {msg.thread_id}"
          f" [select in control panel; then status={final_status}]"
          f"{' (PDF ready)' if out.quotation_pdf else ''}"
          f"{' [+atts]' if attachments_for_agent else ''}")


def log(message: str) -> None:
    """Print with a UTC stamp, so the panel's activity log says *when*."""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {message}")


def poll_once(gmail: GmailClient, *, catalog: Catalog, corpus: Corpus, store: ProcessedStore, query: str, dry_run: bool, max_per_poll: int, shadow: bool = False) -> int:
    ids = gmail.list_unread(query=query, max_results=max_per_poll)
    if not ids:
        return 0
    log(f"poll: {len(ids)} candidate messages")
    handled = 0
    for mid in ids:
        if store.is_processed(mid):
            continue
        msg = gmail.fetch(mid)
        handle_message(
            gmail, msg,
            catalog=catalog, corpus=corpus, store=store,
            dry_run=dry_run, shadow=shadow,
        )
        handled += 1
    return handled


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="single poll then exit")
    ap.add_argument("--interval", type=int, default=60, help="seconds between polls")
    # Do not require is:unread. A reviewer may open a newly-arrived enquiry
    # before the next 60-second poll, which marks it read and used to make the
    # watcher miss it forever. ProcessedStore supplies the real idempotency
    # boundary, so recent inbox messages are safe to inspect regardless of
    # their read state.
    ap.add_argument("--query", default="label:inbox newer_than:7d",
                    help="Gmail search query for candidate messages")
    ap.add_argument("--max-per-poll", type=int, default=10)
    ap.add_argument("--dry-run", action="store_true", help="don't save drafts or modify labels")
    ap.add_argument("--shadow", action="store_true",
                    help="shadow mode — selected drafts use label BFA/Shadow-Review for "
                         "internal review only; the customer never sees them until sent")
    args = ap.parse_args()

    try:
        gmail = GmailClient()
    except Exception as exc:
        # Built outside the poll loop, so this used to kill the watcher with a
        # 25-line traceback that says nothing an operator can act on. The one
        # thing that fixes it is a human re-running the OAuth flow, so say that.
        if is_auth_error(exc):
            log(f"GMAIL AUTHORIZATION REJECTED - {net_reason(exc)}")
            log("  The saved token is no longer accepted by Google. Re-authorize with:")
            log("      .venv\\Scripts\\python.exe scripts\\gmail_auth.py")
            log("  Google expires refresh tokens after 7 days while the OAuth consent")
            log("  screen is in 'Testing'. Publishing the app stops this recurring.")
            sys.exit(2)
        raise

    catalog = Catalog.load()
    corpus = Corpus.load()
    store = ProcessedStore()

    if args.once:
        n = poll_once(gmail, catalog=catalog, corpus=corpus, store=store,
                      query=args.query, dry_run=args.dry_run,
                      max_per_poll=args.max_per_poll, shadow=args.shadow)
        print(f"handled {n} messages")
        return

    # A persistent fault used to cost one block of output per poll -- two full
    # tracebacks a minute originally, which buried every real entry in the
    # activity log the control panel shows the operator. Consecutive faults of
    # the same kind now collapse to one report plus an occasional heartbeat.
    fault: str | None = None
    fault_since = 0.0
    fault_polls = 0

    def note_fault(kind: str, *lines: str) -> None:
        nonlocal fault, fault_since, fault_polls
        if kind == fault:
            fault_polls += 1
            if fault_polls % 10 == 0:
                log(f"still failing after {fault_polls} polls "
                    f"({(time.time() - fault_since) / 60:.0f} min)")
            return
        fault, fault_since, fault_polls = kind, time.time(), 1
        for line in lines:
            log(line)

    def note_recovery() -> None:
        nonlocal fault, fault_polls
        if fault is None:
            return
        log(f"recovered after {fault_polls} failed poll(s), "
            f"{(time.time() - fault_since) / 60:.0f} min")
        fault, fault_polls = None, 0

    while True:
        try:
            poll_once(gmail, catalog=catalog, corpus=corpus, store=store,
                      query=args.query, dry_run=args.dry_run,
                      max_per_poll=args.max_per_poll, shadow=args.shadow)
            note_recovery()
        except Exception as exc:
            if is_auth_error(exc):
                # The token died while we were running (revoked, or the 7-day
                # Testing-mode expiry elapsed). Looping would just repeat this
                # every minute forever, so stop and let the panel show stopped.
                log(f"GMAIL AUTHORIZATION REJECTED - {net_reason(exc)}")
                log("  Re-authorize with: .venv\\Scripts\\python.exe scripts\\gmail_auth.py")
                sys.exit(2)
            elif is_tls_trust_error(exc):
                # Not transient, and not the network: the certificate could not
                # be verified. Retrying is futile, so say so plainly rather than
                # let it hide among the outage messages.
                note_fault(
                    "tls",
                    f"TLS TRUST FAILURE - {net_reason(exc)}",
                    "  Something on this machine is intercepting HTTPS (debugging proxy,"
                    " VPN, or antivirus TLS inspection). Retrying will not fix it.",
                )
            elif is_network_error(exc):
                # The client is deliberately not rebuilt: google-auth retries
                # the token refresh by itself on the next request once the
                # link is back.
                note_fault("net", f"offline: {net_reason(exc)}"
                                  f" - retrying every {args.interval}s")
            else:
                log("poll error:")
                traceback.print_exc()
                # Real defects stay loud every poll; just clear the collapse
                # state so they don't skew the outage accounting either way.
                fault, fault_polls = None, 0
                try:
                    gmail = GmailClient()
                    log("gmail client reinitialized after poll error")
                except Exception:
                    log("gmail client reinitialization failed:")
                    traceback.print_exc()
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
