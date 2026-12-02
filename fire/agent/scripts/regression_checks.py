"""Fast regression checks for known dangerous agent failure modes.

These checks do not call the LLM. They validate deterministic guards that must
hold before deploy: unsafe PDF gating, attachment visibility, and admin routing.
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

import pdfplumber

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from agent import (  # noqa: E402
    AgentInput,
    _is_attachment_dependent,
    _safe_fallback_options,
    _should_generate_quotation,
)
import collateral  # noqa: E402
from build_catalogue import load_items, variant_note  # noqa: E402
from catalog import Product  # noqa: E402
from state import ProcessedStore  # noqa: E402
from validator import validate  # noqa: E402
from watch_inbox import (  # noqa: E402
    LABEL_ADMIN_ACCOUNTS,
    LABEL_ADMIN_BANK_IDPMS,
    LABEL_ADMIN_COMPLIANCE,
    LABEL_ADMIN_TENDER,
    LABEL_ADMIN_VENDOR_DATA,
    _admin_labels,
)


DATA = ROOT / "data"
LATEST_200 = DATA / "eval_runs" / "mailbox-200-20260504-arnav" / "demo_judge.jsonl"
FALLBACK_WRONG_CASES = [
    {
        "thrid": "marine-irs",
        "subject": "Enquiry - Fire extinguisher",
        "inquiry_body": "Need 33 nos 9 Ltr foam extinguishers for vessel with IRS approval certificate.",
    },
    {
        "thrid": "attached-boq",
        "subject": "tender for fire fighting system",
        "inquiry_body": "Please quote as per attached BOQ and tender specification.",
    },
    {
        "thrid": "aerosol-attachment",
        "subject": "RATE ENQUIRY - AEROSOL FIRE SUPPRESSION SYSTEM",
        "inquiry_body": "Please share rate for aerosol fire suppression system as per attached details.",
    },
    {
        "thrid": "panel-suppression",
        "subject": "Electrical Panel Suppression",
        "inquiry_body": "We require electrical panel suppression for our site. Please suggest and quote.",
    },
    {
        "thrid": "msetcl-spec",
        "subject": "RE: CSPL/17.02",
        "inquiry_body": "All materials as per MSETCL Specs Only. Foam 50 L, DCP 75 Kg, Foam 9 L.",
    },
    {
        "thrid": "co2-flooding",
        "subject": "Best rate urgent basis",
        "inquiry_body": "fire suppressions system model 475 qty 3\nCo2 flooding system 2 Kg qty 4",
    },
]


def _priced_product() -> Product:
    return Product({
        "name": "Fire Fite ABC 4 Kg",
        "capacity": "4 Kg",
        "customer_price_inr": 1200,
        "dealer_price_inr": 900,
    })


def check_plain_quote_allowed() -> None:
    cls = {"intent": "quotation", "audience": "customer", "missing_info": []}
    inp = AgentInput(
        subject="Quote ABC 4 Kg",
        body="Please quote 4 Kg ABC extinguisher - 10 nos",
    )
    assert _should_generate_quotation(cls, [_priced_product()], inp), "plain priced quote must still allow PDF"


def check_itemised_rfq_quotes_despite_missing_gstin() -> None:
    """The classifier lists GSTIN/billing address under missing_info for almost
    any formal quotation. That routine note used to trip the business-details
    gate and suppress the PDF on every itemised RFQ -- the old check passed only
    because it hard-coded missing_info=[], which production never produces.
    """
    cls = {
        "intent": "quotation", "audience": "customer",
        "missing_info": [
            "Delivery location / site address",
            "GSTIN and billing address for formal quotation",
        ],
    }
    inp = AgentInput(
        subject="Fire1",
        body="Please quote the best price for below items.\n"
             "1 Fire Extinguisher - CO2 - 6.5Kg  25 Nos\n"
             "2 Fire Extinguisher - ABC - 4KG    25 Nos",
    )
    assert _should_generate_quotation(cls, [_priced_product()], inp), \
        "an itemised RFQ must still quote when only GSTIN/billing address are outstanding"


def check_customer_supplied_gstin_does_not_block_quote() -> None:
    """A customer who supplies their own GSTIN is more ready to be quoted, not less."""
    cls = {"intent": "quotation", "audience": "customer", "missing_info": []}
    inp = AgentInput(
        subject="Quote ABC 4 Kg",
        body="Please quote 4 Kg ABC extinguisher - 10 nos\n"
             "Sterling Industries Pvt Ltd\nGSTIN: 27AABCS1234M1Z5",
    )
    assert _should_generate_quotation(cls, [_priced_product()], inp), \
        "a GSTIN in the customer's signature must not suppress the quotation"


def check_vendor_onboarding_still_blocks_quote() -> None:
    """The gate must still hold for genuine onboarding-before-pricing asks."""
    cls = {"intent": "quotation", "audience": "customer", "missing_info": []}
    for body in (
        "Before we can proceed please complete our vendor registration form.",
        "Kindly share KYC documents for supplier onboarding prior to quoting.",
    ):
        inp = AgentInput(subject="Vendor enrolment", body=body)
        assert not _should_generate_quotation(cls, [_priced_product()], inp), \
            f"vendor onboarding must still gate the quotation: {body!r}"


def check_attachment_text_unblocks_visible_boq() -> None:
    cls = {"intent": "quotation", "audience": "customer", "missing_info": []}
    hidden = AgentInput(subject="Tender", body="Please quote as per attached BOQ")
    assert _is_attachment_dependent(hidden, cls), "hidden attachment requirement should be gated"
    visible = AgentInput(
        subject="Tender",
        body="Please quote as per attached BOQ",
        attachment_texts=[{
            "filename": "boq.xlsx",
            "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "text": "Item\tQty\n4 Kg ABC extinguisher\t10 Nos",
        }],
    )
    assert not _is_attachment_dependent(visible, cls), "extracted BoQ text should count as visible context"


def check_known_wrong_pdfs_blocked() -> None:
    wrong = []
    if LATEST_200.exists():
        with LATEST_200.open(encoding="utf-8") as f:
            for line in f:
                row = json.loads(line)
                if row.get("judge", {}).get("verdict") == "wrong":
                    wrong.append(row)
    else:
        wrong = FALLBACK_WRONG_CASES
    assert wrong, "expected wrong examples in latest 200-run fixture"
    cls = {"intent": "quotation", "audience": "customer", "missing_info": []}
    still_allowed = []
    for row in wrong:
        inp = AgentInput(
            subject=row.get("subject") or "",
            body=row.get("inquiry_body") or "",
            sender=row.get("inquiry_from") or "",
        )
        if _should_generate_quotation(cls, [_priced_product()], inp):
            still_allowed.append((row.get("thrid"), row.get("subject")))
    assert not still_allowed, f"known wrong examples still allow PDF: {still_allowed[:5]}"


def check_admin_routing_labels() -> None:
    accounts = _admin_labels(
        "Bill of Entry Follow-up",
        "Please close IDPMS and revert with balance confirmation.",
    )
    tender = _admin_labels(
        "Request for Vendor Data",
        "Please submit vendor registration and MSME documents for tender.",
    )
    assert LABEL_ADMIN_ACCOUNTS in accounts, "bank/accounts admin label missing"
    assert LABEL_ADMIN_BANK_IDPMS in accounts, "bank/idpms admin label missing"
    assert LABEL_ADMIN_TENDER in tender, "tender/admin label missing"
    assert LABEL_ADMIN_VENDOR_DATA in tender, "vendor-data/admin label missing"
    assert LABEL_ADMIN_COMPLIANCE in tender, "compliance/admin label missing"


def check_reviewer_correction_guards() -> None:
    """Guards derived from the hand-marked draft corrections (DRAFT_SYS R1/R2/R3)."""
    cls = {"intent": "quotation", "audience": "customer"}
    bad = (
        "Dear Sir, Since the audience classification is unclear, kindly confirm "
        "whether you are an end-user or a dealer so we can apply the correct "
        "pricing tier. The 45 Ltr variant is not on our current customer price "
        "sheet. What is the make? Is this for marine use? What quantity do you "
        "need? Which delivery location?"
    )
    codes = {i.code for i in validate(
        bad, classification=cls, catalog_hits=[], thread_text="").issues}
    assert "ai_register" in codes, "machine-register phrasing not caught"
    assert "price_sheet_disclosure" in codes, "price-sheet disclosure not caught"
    assert "too_many_questions" in codes, "question cap not enforced"

    good = (
        "Dear Sir, Thank you for your enquiry. We are confirming the rate for the "
        "45 Ltr variant and will revert within 1 working day. Could you share your "
        "delivery location? Best regards, Sales Team"
    )
    clean = {i.code for i in validate(
        good, classification=cls, catalog_hits=[], thread_text="").issues}
    assert not clean & {"ai_register", "price_sheet_disclosure", "too_many_questions"}, \
        f"corrected draft wrongly flagged: {clean}"


def check_four_draft_option_state_flow() -> None:
    """Four bodies and their attachments survive until exactly one is selected."""
    base = (
        "Dear Sir,\n\nThank you for your enquiry. Please confirm the requirement.\n\n"
        "Best regards,\nSales Team\nBharati Fire Engineers"
    )
    options = _safe_fallback_options(base, 4)
    assert len(options) == 4, "the reviewer must always receive four choices"
    assert len({o["body"] for o in options}) == 4, "fallback choices must be distinct"

    with tempfile.TemporaryDirectory() as td:
        store = ProcessedStore(Path(td) / "state.db")
        store.queue_draft_options(
            message_id="message-1",
            thread_id="thread-1",
            sender="buyer@example.com",
            sender_name="Buyer",
            subject="Quotation request",
            options=options,
            attachments=[("Quotation.pdf", b"pdf-bytes", "application/pdf")],
            status="awaiting_selection",
            final_status="drafted",
            final_labels=["BFA/Inquiry-Pending"],
            intent="quotation",
            audience="customer",
            quote_ref="BFA/Q/TEST",
            quote_items_summary="ABC 4 Kg",
        )
        pending = store.pending_draft_options()
        assert len(pending) == 1 and len(pending[0]["options"]) == 4
        selected = store.draft_option_for_selection("message-1", 2)
        assert selected and selected["body"] == options[2]["body"]
        assert selected["attachments"][0] == (
            "Quotation.pdf", b"pdf-bytes", "application/pdf"
        )
        store.mark_draft_option_selected(
            message_id="message-1",
            option_index=2,
            draft_id="gmail-draft-1",
            final_status="drafted",
        )
        assert store.pending_draft_options() == []
        assert store.con.execute(
            "SELECT draft_id, status FROM processed WHERE message_id = 'message-1'"
        ).fetchone() == ("gmail-draft-1", "drafted")
        store.close()


def check_catalogue_routing_is_audience_safe() -> None:
    """Sales replies get one public/dealer catalogue; non-sales replies get none."""
    with tempfile.TemporaryDirectory() as td:
        collateral_root = Path(td) / "collateral"
        customer_dir = collateral_root / "customer"
        dealer_dir = collateral_root / "dealer"
        customer_dir.mkdir(parents=True)
        dealer_dir.mkdir(parents=True)
        customer_dir.joinpath("Customer_Catalogue.pdf").write_bytes(b"customer-only")
        dealer_dir.joinpath("Dealer_Catalogue.pdf").write_bytes(b"dealer-only")

        original_root = collateral.COLLATERAL_DIR
        collateral.COLLATERAL_DIR = collateral_root
        try:
            unknown_quote = collateral.select_for(
                audience="unknown", intent="quotation", guide_relevant=False,
            )
            dealer_quote = collateral.select_for(
                audience="dealer", intent="quotation", guide_relevant=False,
            )
            non_sales = collateral.select_for(
                audience="dealer", intent="admin_action", guide_relevant=False,
            )
            unknown_names = collateral.catalogue_names_for(
                audience="unknown", intent="quotation",
            )
            dealer_names = collateral.catalogue_names_for(
                audience="dealer", intent="quotation",
            )
            non_sales_names = collateral.catalogue_names_for(
                audience="dealer", intent="admin_action",
            )
        finally:
            collateral.COLLATERAL_DIR = original_root

    assert unknown_quote == [
        ("Customer_Catalogue.pdf", b"customer-only", "application/pdf")
    ], "unknown quotation must use only the public customer catalogue"
    assert dealer_quote == [
        ("Dealer_Catalogue.pdf", b"dealer-only", "application/pdf")
    ], "dealer quotation must use only the confidential dealer catalogue"
    assert non_sales == [], "non-sales replies must not receive a price catalogue"
    assert unknown_names == ["Customer_Catalogue.pdf"]
    assert dealer_names == ["Dealer_Catalogue.pdf"]
    assert non_sales_names == []


_CATALOGUE_TIER_LEAK_RE = re.compile(
    r"\bdealer[\s_-]*(?:price|rate)\b|"
    r"\breseller(?:[\s_-]+\w+){0,3}[\s_-]+(?:price|rate)\b",
    re.IGNORECASE,
)


def check_customer_catalogue_has_no_dealer_price_labels() -> None:
    """Guard both generation logic and the PDF that is actually attached."""
    source_leaks: list[str] = []
    for item in load_items():
        customer_note = variant_note(item, audience="customer")
        if _CATALOGUE_TIER_LEAK_RE.search(customer_note):
            source_leaks.append(f"{item.get('name', '?')}: {customer_note}")
    assert not source_leaks, (
        "customer catalogue generation exposes dealer/reseller price labels: "
        + " | ".join(source_leaks[:3])
    )

    customer_pdf = DATA / "collateral" / "customer" / "Bharati_Fire_Product_Catalogue.pdf"
    assert customer_pdf.exists(), "customer catalogue PDF is missing"
    with pdfplumber.open(customer_pdf) as pdf:
        pdf_text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    match = _CATALOGUE_TIER_LEAK_RE.search(pdf_text)
    assert not match, (
        "customer catalogue PDF exposes a dealer/reseller price label near: "
        + pdf_text[max(0, match.start() - 60):match.end() + 80].replace("\n", " ")
    )


def main() -> None:
    checks = [
        check_plain_quote_allowed,
        check_itemised_rfq_quotes_despite_missing_gstin,
        check_customer_supplied_gstin_does_not_block_quote,
        check_vendor_onboarding_still_blocks_quote,
        check_attachment_text_unblocks_visible_boq,
        check_known_wrong_pdfs_blocked,
        check_admin_routing_labels,
        check_reviewer_correction_guards,
        check_four_draft_option_state_flow,
        check_catalogue_routing_is_audience_safe,
        check_customer_catalogue_has_no_dealer_price_labels,
    ]
    for check in checks:
        check()
        print(f"PASS {check.__name__}")


if __name__ == "__main__":
    main()
