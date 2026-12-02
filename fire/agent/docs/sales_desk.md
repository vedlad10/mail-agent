# Sales desk

The reply agent answers the mail that arrives. The sales desk looks for business
the inbox would otherwise lose. Fourteen years of company mail (data/threads.jsonl)
show where it leaks:

| From past mail | Count |
|---|---|
| Customer enquiry threads (fire-safety enquiries; promotions excluded) | 5,288 |
| ...with no email reply from a company address | 1,283 |
| First replies that took more than 24 hours | 956 of 4,005 (median 4.0 h) |
| Quotations sent | 1,660 |
| ...that the customer ever wrote back about | 534 (32%) |

These are keyword counts, so treat them as approximate. Some enquiries were
surely answered by phone.

## The eight parts

| # | Part | What it does | Module |
|---|---|---|---|
| 1 | Quote follow-ups | Tracks every quote (chosen in the panel or sent by hand). No customer reply after 3 and 7 days → a polite follow-up **draft** on the thread. A customer reply closes the chase; "purchase order" marks it won; silence after both follow-ups marks it cold, worth a call. | `followups.py` |
| 2 | Tender radar | Reads Ariba, Reliance and other tender mail; one row per event with buyer, items and closing time (time zones converted). Fire-safety tenders ("our products") get a reminder 3 days and 1 day before closing and the Gmail label `BFA/Tender-Closing-Soon`; others (safety shoes, vests) are listed without alerts unless `MAIL_TENDER_ALERT_ALL=1`. | `tenders.py` |
| 3 | Refill and maintenance renewals | Service history from orders and "please collect for refilling" mails (a request for a quote does not count). Customers due in the next 30 days get a short renewal offer **draft**, at most `MAIL_RENEWAL_MAX_DRAFTS` per run, never twice for the same due date. | `renewals.py` |
| 4 | Unanswered enquiries | Finds enquiries in the inbox (with or without the watcher running) and lists any with no company reply after `MAIL_UNANSWERED_HOURS` (4); each is alerted once. Measures first-reply time. | `followups.py` |
| 5 | Approve from WhatsApp | When reply options are queued, the reviewer gets the recommended reply on WhatsApp with a code. "OK K7QM" creates that Gmail draft, the same as clicking it in the panel. The agent still never sends mail. | `approvals.py` |
| 6 | House style | Learned from 2,400 replies staff actually sent (opening, sign-off, length, recurring phrases), plus sentences reviewers delete from drafts twice or more. Added to the drafting prompt. | `house_style.py` |
| 7 | Customer card | Years of history per customer (enquiries, orders, quotes, last service, payments), shown beside each reply option and given to the drafting prompt so repeat customers get consistent prices. | `customer_card.py` |
| 8 | Payment matcher | Reads bank payment advices, including attached PDFs: payer, net amount, UTR, invoice numbers. Matches them to quotes; flags short payments (often TDS) and unmatched ones. A matched quote is marked won. | `payments.py` |

`sales_desk.py` runs them in order, keeps going if one fails, and sends a single
WhatsApp summary of what is new to `MAIL_ALERT_PHONES`.

## Safety

- **Nothing is sent by email.** Follow-ups and renewal offers are Gmail drafts; a person
  reads and sends them. WhatsApp approval creates a draft, nothing more.
- A follow-up is never stacked on one that has not been sent.
- `--dry-run` and the panel's test button create no drafts, labels or WhatsApp messages.
  They do record what they read (quotes, enquiries, tenders) in `state.db`.
- The approvals endpoint is off until `MAIL_APPROVAL_TOKEN` is set on both sides.

## Running it

```bash
python scripts/sales_desk.py seed           # once, and after a new mailbox export (about 90 s)
python scripts/sales_desk.py run --dry-run  # see what it would do
python scripts/sales_desk.py run            # the real pass
python scripts/sales_desk.py report         # current summary as JSON
python scripts/sales_desk_checks.py         # offline checks, no Gmail or LLM
```

The control panel shows everything under **Sales desk** and has a **Run sales checks
now** button. The daily digest gets a sales section.

On EC2, the timer runs it at 09:30 and 16:30 IST:

```bash
sudo cp deploy/bharati-fire-agent-sales.service deploy/bharati-fire-agent-sales.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now bharati-fire-agent-sales.timer
```

## Settings (.env)

| Setting | Default | Meaning |
|---|---|---|
| `MAIL_FOLLOWUP_DAYS` | `3,7` | Days after sending a quote when follow-ups are drafted |
| `MAIL_COLD_AFTER_DAYS` | `21` | Days of silence after all follow-ups before a quote is "cold" |
| `MAIL_UNANSWERED_HOURS` | `4` | Hours before an enquiry without a reply is alerted |
| `MAIL_RENEWAL_MONTHS` | `refill=12,amc=12,supply=12` | Months from service to the next one |
| `MAIL_RENEWAL_MAX_DRAFTS` | `10` | Renewal offers drafted per run |
| `MAIL_OUR_ADDRESSES` | | Extra company mailboxes (any address containing "bharatifire" already counts) |
| `MAIL_ALERT_PHONES` | | WhatsApp numbers for the sales summary (boss, sales head) |
| `MAIL_APPROVER_PHONES` | | WhatsApp numbers that approve replies |
| `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID` | | Same WhatsApp Business number as BFA Brain |
| `WHATSAPP_NOTIFY_TEMPLATE`, `WHATSAPP_TEMPLATE_LANG` | | Meta-approved template with one body parameter. Without it, messages are plain text, which WhatsApp delivers only within 24 hours of the recipient's last message to the number. |
| `MAIL_APPROVAL_TOKEN` | | Shared secret with the ops dashboard (BFA Brain), which forwards "OK K7QM" replies |

On the ops dashboard, set the same `MAIL_APPROVAL_TOKEN` and `MAIL_AGENT_URL`
(default `http://127.0.0.1:8765`, i.e. both on one machine).

## Before it can run

The Gmail token in `secrets/token.json` was rejected on 2026-11-27 (`invalid_grant`), which
is also why the watcher has been idle since 2026-09-25. Run `python scripts/gmail_auth.py`
signed in as the inbox the agent should read, then restart the control panel.
