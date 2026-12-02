"""Approve replies from WhatsApp instead of a laptop.

When the watcher queues reply options, the reviewer gets one WhatsApp message:
who wrote, what they want, and the recommended reply, with a four-character
code. Replying "OK K7QM" on WhatsApp creates that Gmail draft, exactly as
clicking it in the control panel would. The agent still never sends mail: a
person opens the draft in Gmail, on a phone or a laptop, and sends it.

Inbound replies arrive at the BFA Brain WhatsApp number (ops dashboard), which
forwards an approval command to this agent's /api/approvals endpoint with a
shared token. Messages the business starts need a Meta-approved template, so
set WHATSAPP_NOTIFY_TEMPLATE; without one, plain text is sent, which WhatsApp
only delivers within 24 hours of the reviewer's last message to the number.
"""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request

from desk_store import DeskStore

log = logging.getLogger("agent.approvals")

# "send" is accepted because people will type it; it still only makes a draft.
COMMAND = re.compile(r"^\s*(ok|okay|approve|yes|send|skip|no)\s+([A-Za-z0-9]{4})\s*$", re.I)
_PREFERRED_LABEL = "balanced"


def phones(env_name: str) -> list[str]:
    return [re.sub(r"\D", "", p) for p in os.environ.get(env_name, "").split(",")
            if re.sub(r"\D", "", p)]


def whatsapp_ready() -> bool:
    return bool(os.environ.get("WHATSAPP_TOKEN") and os.environ.get("WHATSAPP_PHONE_NUMBER_ID"))


def best_option_index(options: list[dict]) -> int:
    """The option the panel would recommend: 'Balanced', else the first."""
    for index, option in enumerate(options):
        if (option.get("label") or "").strip().lower() == _PREFERRED_LABEL:
            return index
    return 0


def parse_command(text: str) -> tuple[str, str] | None:
    """('draft'|'skip', CODE) from 'OK K7QM', 'send k7qm', 'skip K7QM'."""
    match = COMMAND.match(text or "")
    if not match:
        return None
    decision = "skip" if match.group(1).lower() in ("skip", "no") else "draft"
    return decision, match.group(2).upper()


def batch_text(*, sender: str, sender_name: str | None, subject: str, option: dict,
               code: str, quote_ref: str | None, card_line: str | None = None) -> str:
    who = f"{sender_name} <{sender}>" if sender_name else sender
    preview = re.sub(r"\n{3,}", "\n\n", (option.get("body") or "").strip())
    if len(preview) > 700:
        preview = preview[:700].rsplit(" ", 1)[0] + " …"
    lines = [f"New enquiry from {who}", f"Subject: {subject}"]
    if card_line:
        lines.append(card_line)
    if quote_ref:
        lines.append(f"PDF quotation {quote_ref} attached to the reply.")
    lines += ["", f"Recommended reply ({option.get('label') or 'Option 1'}):", preview, "",
              f"Reply OK {code} to put this reply in Gmail drafts.",
              f"Reply SKIP {code} to choose in the control panel instead."]
    return "\n".join(lines)


def send_whatsapp(to: str, text: str) -> dict:
    """Send through the WhatsApp Cloud API: an approved template when configured."""
    token = os.environ.get("WHATSAPP_TOKEN")
    phone_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID")
    if not (token and phone_id):
        raise RuntimeError("WHATSAPP_TOKEN and WHATSAPP_PHONE_NUMBER_ID are not set")
    template = os.environ.get("WHATSAPP_NOTIFY_TEMPLATE")
    if template:
        # Template parameters may not contain line breaks or long runs of spaces.
        flat = re.sub(r"\s*\n\s*", " · ", text.strip())
        flat = re.sub(r" {4,}", "   ", flat)[:1000]
        message = {"type": "template", "template": {
            "name": template,
            "language": {"code": os.environ.get("WHATSAPP_TEMPLATE_LANG", "en")},
            "components": [{"type": "body", "parameters": [{"type": "text", "text": flat}]}],
        }}
    else:
        message = {"type": "text", "text": {"preview_url": False, "body": text[:4000]}}
    payload = json.dumps({"messaging_product": "whatsapp", "to": to, **message}).encode()
    version = os.environ.get("WHATSAPP_GRAPH_VERSION", "v24.0")
    request = urllib.request.Request(
        f"https://graph.facebook.com/{version}/{phone_id}/messages", data=payload,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"WhatsApp API {exc.code}: {exc.read()[:300]!r}") from exc


def notify(text: str, recipients: list[str], *, sender=send_whatsapp) -> int:
    """Send one text to each recipient; failures are logged, never raised."""
    sent = 0
    for phone in recipients:
        try:
            sender(phone, text)
            sent += 1
        except Exception as exc:
            log.warning("whatsapp notify to ...%s failed: %s", phone[-4:], exc)
    return sent


def notify_new_batch(desk: DeskStore, *, message_id: str, sender: str, sender_name: str | None,
                     subject: str, options: list[dict], quote_ref: str | None,
                     card_line: str | None = None, send=send_whatsapp) -> str | None:
    """Tell the reviewers a reply is waiting. Returns the approval code, if any was sent."""
    recipients = phones("MAIL_APPROVER_PHONES")
    if not recipients or not options or (send is send_whatsapp and not whatsapp_ready()):
        return None
    index = best_option_index(options)
    code = desk.new_approval(message_id=message_id, option_index=index, phones=recipients)
    text = batch_text(sender=sender, sender_name=sender_name, subject=subject,
                      option=options[index], code=code, quote_ref=quote_ref, card_line=card_line)
    return code if notify(text, recipients, sender=send) else None


def decide(desk: DeskStore, code: str, decision: str, *, select) -> dict:
    """Apply a WhatsApp decision. `select(message_id, option_index)` makes the draft."""
    approval = desk.approval(code)
    if approval is None:
        return {"ok": False, "reply": f"No pending reply has the code {code}."}
    if approval["decision"]:
        return {"ok": True, "reply": f"{code} was already handled ({approval['decision']})."}
    if decision == "skip":
        desk.decide_approval(code, "skip")
        return {"ok": True, "reply": f"Skipped. {code} stays in the control panel for you to choose."}
    result = select(approval["message_id"], int(approval["option_index"]))
    desk.decide_approval(code, "draft")
    return {"ok": True, "result": result,
            "reply": f"Draft ready in Gmail for {code}. Open it there to check and send."}
