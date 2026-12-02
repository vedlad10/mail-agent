"""Use Claude to turn an inquiry + matched catalog rows into structured line items
that can be rendered as a PDF quotation.

The drafter is for natural-language email; this is for *strict* extraction. We
ask the model to ONLY use catalog rows verbatim — no fabricated SKUs or prices —
and to return JSON that maps cleanly to quotation_pdf.LineItem.
"""
from __future__ import annotations

import textwrap

from llm import complete_json
from quotation_pdf import LineItem


_EXTRACT_SYS = textwrap.dedent("""
    You extract structured line items for a Bharati Fire Engineers quotation. The
    user's prompt gives you the customer's inquiry text plus the catalog rows that
    have already been matched. Return JSON exactly:

      {
        "items": [
          {
            "description": "string — exactly the catalog row name (or close paraphrase)",
            "capacity": "string|null",
            "standard": "string|null — IS 15683:2006 etc.",
            "qty": int|null,
            "unit_price_inr": number|null,
            "notes": "string|null — short qualifier (e.g. 'MAP 90% powder variant')"
          }
        ],
        "customer": {
          "name": "string — extracted from sender signature; null if unclear",
          "company": "string|null",
          "address": "string|null",
          "gstin": "string|null"
        },
        "subject": "string — short subject for the quote (e.g. 'Fire extinguishers for warehouse')"
      }

    HARD RULES:
      - One item per requested SKU. If the customer asked for both a Regular and
        a MAP-90% variant, output two items.
      - Quantities ONLY if explicit in the customer text. If the customer didn't
        say a number, set qty=null. NEVER guess. Common mistakes to avoid:
          * Reading a quantity from an attachment you can't see — set qty=null.
          * Reading a project order size like "around 25 extinguishers" as the
            quantity for a single item — set qty=null per item unless the
            customer assigned the count to a specific item.
          * RFP system emails (Ariba 'Event RFP', SAP, JSW e-proc, Reliance
            ANSMTP, Tata Buyer, GeM): quantities are inside the auction attachment
            — ALWAYS set qty=null for ALL items.
          * Vague phrasing 'a few', 'several', 'multiple' → qty=null.
      - unit_price_inr MUST come verbatim from a catalog row in the prompt. If no
        catalog row matches a requested item, you have a CHOICE based on coverage:
          * If MOST of the requested items have catalog matches: include the
            unmatched ones as items with unit_price_inr=null and notes="not on
            current price sheet — to confirm". The rendered PDF will still
            include them as "TBC" rows so the customer sees nothing was dropped.
          * If FEWER than half of the requested items match the catalog,
            return an empty items list (the agent will then fall back to an
            inline reply asking the customer to confirm specs).
      - The 'description' MUST closely paraphrase a catalog row's name + capacity
        FOR PRICED ROWS. For unmatched (price=null) rows, use the customer's own
        phrasing exactly as written (e.g., "ABC Stored Pressure 6 Kg" if that's
        what the customer asked for).
      - The 'capacity' field MUST exactly match the matched catalog row. Don't
        re-write the customer's capacity onto a different catalog row.
      - For a customer audience, never use a catalog row that lacks cust=<number>.
        For a dealer audience, prefer dealer=<number>, fall back to null with a
        note rather than substituting customer price.
      - Catalog rows may include explicit structured variant fields:
        cust_variant[<label>]=Rs.<number> or dealer_variant[<label>]=Rs.<number>.
        Use these variant prices ONLY when the inquiry explicitly asks for the
        same variant/grade/warranty label (for example MAP 90%) or asks for a
        full price list. For a base item request, use only cust= / dealer=.
      - Catalog notes are NOT a price source. Never extract an INR value from
        notes=... text.
      - Do NOT include items the customer didn't ask for.
      - DO NOT invent project names, codes, or contact persons in the customer
        block. If the email is unsigned, set name=null.
      - If the inquiry says the real requirement is in an attached BoQ, tender,
        drawing, Excel, datasheet, specification, schedule, or portal document
        and the visible email text does not contain complete line items, return
        {"items": []}. Do not mine loose catalog matches into a quotation.
      - If the customer is asking only for a catalogue, product recommendation,
        suitability check, or technical guidance with no exact SKU/capacity/qty,
        return {"items": []}.
      - For marine / IRS / SOLAS / approval-certificate cases, fire hoses,
        electrical panel suppression, fire suppression / CO2 flooding systems,
        aerosol / clean-agent / Novec / FM-200 systems, modular ceiling-mounted
        auto-actuation extinguishers, FDAS/FAS/fire alarm systems,
        hydrant/sprinkler systems, MSETCL/statutory specs, SITC,
        design-install-commissioning, room/container protection, or requests
        involving datasheets/certificates/MII/HSN/warranty packs, return
        {"items": []} unless the customer's visible text has exact line items
        and the catalog rows explicitly match the required specification.
	""").strip()


def extract_line_items(
    *,
    inquiry_text: str,
    customer_email: str,
    catalog_block: str,
    audience: str,
) -> dict:
    prompt = textwrap.dedent(f"""
        Audience: {audience}
        Customer email: {customer_email}

        --- Inquiry text ---
        {inquiry_text}

        --- Catalog rows already matched (use these verbatim for prices) ---
        {catalog_block}
    """).strip()
    return complete_json(prompt, system=_EXTRACT_SYS, max_tokens=4096)


def to_line_items(extracted: dict) -> list[LineItem]:
    items: list[LineItem] = []
    for raw in extracted.get("items") or []:
        items.append(LineItem(
            description=raw.get("description") or "",
            capacity=raw.get("capacity"),
            standard=raw.get("standard"),
            qty=raw.get("qty"),
            unit_price_inr=raw.get("unit_price_inr"),
            notes=raw.get("notes"),
        ))
    return items
