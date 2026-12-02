# Reviewer corrections → agent rules

Source: 21 drafts printed and marked up by hand. Each correction is generalised
into a rule in `DRAFT_SYS` (`src/agent.py`) and, where it can be checked
mechanically, a guard in `src/validator.py`.

Rules live under the `── REVIEWER CORRECTIONS ──` heading and are numbered
R1–R10. They are declared to win over the general guidance above them, because
they came from a human reading real outgoing mail.

## Mapping

| # | Thread | What the reviewer wrote | Rule | Automated guard |
|---|--------|------------------------|------|-----------------|
| 1 | Gas Flooding System | tighten wording of the itemised-list request | R1 | — |
| 2 | Air Fire Ball | check inventory for an equivalent; forward image to sales | R10 | — |
| 3 | Fire extinguisher enquiry (Vishal) | rate list should go as a formal quotation via sales team, not inline | R3 | `price_sheet_disclosure` |
| 4 | Condensed Aerosol datasheet | customer asked for datasheets, draft announced a quotation | R8 | — |
| 5 | 45 Ltr mechanical foam | drop "not on our price sheet" + the clarification pile-up | R3, R2 | `price_sheet_disclosure`, `too_many_questions` |
| 6 | Yotta DC Noida | quotation goes out as an Excel from the sales agent; ask tier + SITC | R3 | — |
| 7 | Ever Safe pending items | prepare an Excel and route it internally for pricing | R3 | — |
| 8 | Metronis CO2/DCP 2 Kg | "too AI — need to humanise it" | R1 | `ai_register` |
| 9 | Ever Safe / OMEX switchover | "rates not in mail body, to be sent separately" | R3 | `price_sheet_disclosure` |
| 10 | PO P040 Bhiwandi | "can the AI read if details are already given or not, so that it looks human" | R2 | — |
| 11 | Schlumberger Pune | offer discussion / plan a visit | R4 | — |
| 12 | Rajasthan reseller | ask for company profile; raise distributorship | R5 | — |
| 13 | Tata Steel Kalinganagar | content fine — issue in formal quotation format | R3 | — |
| 14 | BARC tender vetting | ask for more details on the requirement instead of "we'll revert" | R9 | — |
| 15 | Refilling enquiry | "we have a list, but quote based on parameters" | R6 | `price_sheet_disclosure` |
| 16 | Lucid Colloids | offer a call at a suitable time | R4 | — |
| 17 | Asht Bhuja, Aurangabad | offer a call if further discussion needed | R4 | — |
| 18 | Fire Float India | offer a call if needed | R4 | — |
| 19 | MSRTC Risk Purchase Notice | "don't know what was in the attachment" | see conflict below | `attachment_denial` (existing) |
| 20 | SHM Shipcare RFQ D/011/2024 | "not to ask" — both clarification questions struck out | R2 | `too_many_questions` |
| 21 | Mahalakshmi Enterprises 6 Kg | options 3 and 4 struck out; "6 kg is generally, if not specified, ABC type" | R7, R2 | — |

## Unresolved conflict — correction 19

The reviewer's note on the MSRTC Risk Purchase Notice was *"don't know what was
in the attachment"*. Read literally, the fix is to tell the customer the
attachment did not arrive and ask them to resend it.

That directly contradicts an existing hard rule in `DRAFT_SYS`
(`YOU CANNOT SEE ATTACHMENTS`) and would be blocked at runtime by
`ATTACHMENT_DENIAL_PATTERNS` in the validator. The existing rule is correct:
the attachment almost certainly *did* arrive — the agent simply cannot read it,
and the human reviewer can. Telling a customer their file was missing when it
is sitting in the inbox is worse than the original error.

**Resolution taken: the existing rule stands, unchanged.** The real defect in
that draft was different — it claimed *"we have acknowledged receipt and will
review the document accordingly"*, implying the document had been read. The
existing rule already prescribes the correct wording ("Our team will review the
attachment and revert shortly"), so no rule change was needed; the draft simply
violated it.

If the intent was genuinely that this attachment never arrived, that is a
per-email judgement for the reviewer, not a rule change — and it needs a human
to confirm the inbox before it goes out.

## What is deliberately *not* automated

- **R4 (closing line), R5 (reseller profile), R7 (product defaults), R8
  (deliverable match), R9 (tender specifics), R10 (equivalents)** are prompt-only.
  Regex cannot tell a well-placed call offer from a clumsy one, and a false
  block on a good draft costs more than a missed nudge.
- **R2's "don't re-ask what was already given"** is prompt-only. The question
  *cap* is enforced; whether a specific question was answerable from an
  attachment is not something the validator can see.

## Severity choice

All three new guards are `medium`, not `high`. `has_high` gates the retry loop
and the send path — these are register and discipline issues, not factual
hallucinations, so they should surface to the reviewer without blocking a draft
that is otherwise accurate.
