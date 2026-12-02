"""Inject 10 representative test inquiries into the configured Gmail account.

Each scenario exercises a different agent path. Three carry real PDF attachments
(generated on the fly with reportlab) to exercise the new vision path.

After running, watch label BFA/Shadow-Review in Gmail — within ~2-3 min the
EC2 watcher will produce a draft (with attached quotation PDF where applicable)
on every one of these threads.
"""
from __future__ import annotations

import base64
import io
import os
import sys
import time
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gmail_client import GmailClient  # noqa: E402

# A tiny PDF generator for synthetic customer attachments.
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle


def _make_boq_pdf(title: str, items: list[tuple[str, str, str]]) -> bytes:
    """Render a synthetic 'customer BoQ' PDF as if an attachment from a buyer."""
    buf = io.BytesIO()
    pdf = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18*mm, rightMargin=18*mm,
                            topMargin=18*mm, bottomMargin=18*mm, title=title)
    s = getSampleStyleSheet()
    flow = [
        Paragraph(f"<b>{title}</b>", ParagraphStyle("h", parent=s["Title"], fontSize=14, alignment=1)),
        Spacer(1, 6*mm),
        Paragraph("Bill of Quantities — please quote against the items below.",
                  ParagraphStyle("p", parent=s["Normal"], fontSize=10)),
        Spacer(1, 4*mm),
    ]
    rows = [["Item", "Description", "Qty"]] + list(items)
    t = Table(rows, colWidths=[20*mm, 110*mm, 30*mm])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#205374")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.3, colors.grey),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F4F6FA")]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (0, -1), "CENTER"),
        ("ALIGN", (2, 0), (2, -1), "RIGHT"),
    ]))
    flow.append(t)
    flow.append(Spacer(1, 8*mm))
    flow.append(Paragraph(
        "Please share quotation with prices, GST, freight, and lead time.",
        ParagraphStyle("p2", parent=s["Normal"], fontSize=9)))
    pdf.build(flow)
    return buf.getvalue()


def _make_po_pdf(po_no: str, vendor: str, total_inr: int) -> bytes:
    buf = io.BytesIO()
    pdf = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18*mm, rightMargin=18*mm,
                            topMargin=18*mm, bottomMargin=18*mm, title=f"PO {po_no}")
    s = getSampleStyleSheet()
    flow = [
        Paragraph(f"<b>PURCHASE ORDER {po_no}</b>",
                  ParagraphStyle("h", parent=s["Title"], fontSize=14, alignment=1)),
        Spacer(1, 6*mm),
        Paragraph(f"<b>To:</b> {vendor}", ParagraphStyle("p", parent=s["Normal"], fontSize=10)),
        Paragraph("<b>From:</b> Maharashtra Logistics Pvt Ltd", ParagraphStyle("p", parent=s["Normal"], fontSize=10)),
        Spacer(1, 4*mm),
        Paragraph(
            f"This Purchase Order confirms the supply of fire safety equipment "
            f"for our Bhiwandi warehouse facility for a total of Rs. {total_inr:,}/- "
            f"(inclusive of all taxes). Please share Proforma Invoice with bank "
            f"details for advance payment.",
            ParagraphStyle("p", parent=s["Normal"], fontSize=10, leading=14)),
    ]
    pdf.build(flow)
    return buf.getvalue()


def send(g: GmailClient, *, subject: str, body: str, attachments: list[tuple[str, bytes, str]] | None = None) -> str:
    """Send a self-message with optional attachments. Returns Gmail message id."""
    addr = g.get_profile_email()
    return g.send_message(
        from_addr=addr,
        to=addr,
        subject=subject,
        body_text=body,
        attachments=attachments,
        mark_unread=True,
    )


SCENARIOS: list[dict] = [
    # 1. Standard customer quotation (clean catalog match)
    {
        "label": "1. Customer quotation — standard BoQ",
        "subject": "Enquiry — Fire extinguishers for new MIDC plant (clean)",
        "body": (
            "Dear Sir,\n\n"
            "We are setting up a new MIDC plant in Pune. Please quote for:\n"
            "  - 4 Kg ABC stored pressure : 30 nos\n"
            "  - 9 Kg ABC stored pressure : 6 nos\n"
            "  - 9 Ltr AFFF foam stored pressure : 8 nos\n"
            "  - 4.5 Kg CO2 : 4 nos\n\n"
            "Need ISI marked. GSTIN 27AABCT9999X1ZK.\n\n"
            "Regards,\nPravin Joshi\nProcurement, MIDC Industries"
        ),
    },
    # 2. Customer with attached BoQ PDF (vision path)
    {
        "label": "2. Customer with attached BoQ PDF (vision)",
        "subject": "Quotation Request — Tata Steel Kalinganagar (attached BoQ)",
        "body": (
            "Dear Sales Team,\n\n"
            "Please find attached the BoQ for our Kalinganagar plant expansion. "
            "Kindly quote against the items in the attachment.\n\n"
            "Need delivery to Jajpur, Odisha within 30 days. GSTIN 21AAACT2727Q1Z2.\n\n"
            "Regards,\nSubrata Mohanty\nProcurement, Tata Steel Long Products"
        ),
        "attachments": [(
            "Tata-Kalinganagar-BoQ.pdf",
            _make_boq_pdf("Tata Steel Kalinganagar — BoQ", [
                ("1", "ABC Stored Pressure Fire Extinguisher 4 Kg, IS 15683:2006", "45 Nos"),
                ("2", "ABC Stored Pressure Fire Extinguisher 9 Kg, IS 15683:2006", "12 Nos"),
                ("3", "CO2 Fire Extinguisher 4.5 Kg", "8 Nos"),
                ("4", "Lith-Ex AVD Fire Extinguisher 9 Litre", "6 Nos"),
            ]),
            "application/pdf"
        )],
    },
    # 3. Dealer pricing
    {
        "label": "3. Dealer pricing request (Rajasthan)",
        "subject": "Dealer pricing for ABC and CO2 — Rajasthan reseller",
        "body": (
            "Dear Sir,\n\n"
            "We are an authorized reseller in Jaipur. Please share dealer pricing for:\n"
            "  - ABC stored pressure: 1, 2, 4, 6, 9 Kg\n"
            "  - CO2: 2, 4.5 Kg\n"
            "  - Lith-Ex AVD: 1, 2, 6, 9 Litre\n\n"
            "We have an existing dealer code with you. Kindly include payment terms.\n\n"
            "Regards,\nSuresh Agarwal\nRajasthan Fire Solutions"
        ),
    },
    # 4. Status chase
    {
        "label": "4. Status chase — short follow-up",
        "subject": "RE: Fire extinguishers for Schlumberger Pune project",
        "body": (
            "Dear Sales,\n\n"
            "Awaiting your response on our offer Ref: BFE/QTN/FE/416-2324-GS dated "
            "13-10-2023. Please share status.\n\n"
            "Regards,\nHassan Saad"
        ),
    },
    # 5. PO received with attached PO PDF
    {
        "label": "5. PO received (with attached PO PDF)",
        "subject": "PO P040 — Fire extinguishers for Bhiwandi warehouse",
        "body": (
            "Dear Sir,\n\n"
            "Please find attached our purchase order P040 covering 12 nos of 4 Kg "
            "ABC, 4 nos of 9 Kg ABC, and 6 nos of 9 Ltr AFFF — total Rs. 1,12,400/-.\n\n"
            "Kindly share PI with bank details for advance payment.\n\n"
            "Regards,\nSandeep Kulkarni\nMaharashtra Logistics Pvt Ltd"
        ),
        "attachments": [(
            "PO-P040.pdf",
            _make_po_pdf("P040", "Bharati Fire Engineers", 112400),
            "application/pdf"
        )],
    },
    # 6. Refill enquiry
    {
        "label": "6. Refill enquiry",
        "subject": "Refilling enquiry — 50 extinguishers across our 3 sites",
        "body": (
            "Dear Sales Team,\n\n"
            "We have around 50 fire extinguishers across our 3 sites in Mumbai "
            "(Powai, Mahape, Andheri) due for annual refilling. Mix of:\n"
            "  - 4 Kg ABC : ~25 nos\n"
            "  - 9 Kg ABC : ~10 nos\n"
            "  - 4.5 Kg CO2 : ~8 nos\n"
            "  - 9 Ltr AFFF : ~7 nos\n\n"
            "Please share your refill rate sheet and visit schedule.\n\n"
            "Regards,\nMeena Iyer\nFacilities Manager, NeXTech Labs"
        ),
    },
    # 7. Wrong product
    {
        "label": "7. Wrong product (out of range)",
        "subject": "RFQ for Safety Relief Valves — Rajkot LPG Plant",
        "body": (
            "Dear Sir,\n\n"
            "We need 50 nos Safety Relief Valves rated 10 bar for our Rajkot LPG "
            "bottling plant. Specifications:\n"
            "  - Set pressure: 10 bar\n"
            "  - Body material: Stainless Steel 316\n"
            "  - Inlet: 1\" NPT\n\n"
            "Please share quote and delivery timeline.\n\n"
            "Regards,\nVinod Sharma\nIOCL Procurement"
        ),
    },
    # 8. RFP system invitation
    {
        "label": "8. RFP system invitation (Ariba-style)",
        "subject": "Event RFP - 1600831275-3100895433-Revenue Supply-DOLVI-EXTNGSHR,FIRE,2KG",
        "body": (
            "Dear Sir,\n\n"
            "JSW Steel Limited has invited you to participate in event RFP "
            "1600831275-3100895433. Please log in to SAP Ariba to view the bid "
            "details and submit your offer through the portal.\n\n"
            "Event closing date: 15-May-2026, 14:00 IST.\n"
            "Specifications and quantities are in the BoQ on the portal.\n\n"
            "Regards,\nJSW Procurement (Auto-generated by SAP Ariba)"
        ),
    },
    # 9. Lithium battery EV inquiry
    {
        "label": "9. Lithium-ion / EV battery facility",
        "subject": "Lithium battery fire extinguisher quote — EV battery assembly",
        "body": (
            "Hi,\n\n"
            "We manufacture EV battery packs at our Hosur facility. We need fire "
            "extinguishers rated for lithium-ion battery fires across our 4 "
            "assembly lines. Please share your Lith-Ex AVD range with capacities "
            "and pricing.\n\n"
            "Also need fire blankets compatible with battery pack containment.\n\n"
            "Thanks,\nAnita Krishnan\nCofounder, Voltax Energy"
        ),
    },
    # 10. AMC inquiry
    {
        "label": "10. AMC enquiry",
        "subject": "AMC for 100+ fire extinguishers — multi-site IT campus",
        "body": (
            "Dear Sir,\n\n"
            "We have approximately 110 fire extinguishers across our 5 IT campuses "
            "in Bangalore (Whitefield, Manyata, ORR, Marathalli, Electronic City) "
            "for which we need an Annual Maintenance Contract covering:\n"
            "  - Quarterly inspection\n"
            "  - Annual refilling / pressure testing\n"
            "  - Replacement of damaged units\n\n"
            "Please share your AMC tariff structure and a sample SLA. We are open "
            "to multi-year contract for a discount.\n\n"
            "Regards,\nKarthik Subramaniam\nSr. Manager, Facilities, Brigade Properties"
        ),
    },
]


def main() -> None:
    g = GmailClient()
    addr = g.get_profile_email()
    print(f"Injecting 10 demo scenarios into: {addr}\n")
    for i, s in enumerate(SCENARIOS, start=1):
        try:
            mid = send(g, subject=s["subject"], body=s["body"],
                       attachments=s.get("attachments"))
            atts = " + " + str(len(s["attachments"])) + " attachment(s)" if s.get("attachments") else ""
            print(f"[{i}/10] OK  msg_id={mid}{atts}")
            print(f"        {s['label']}")
            print(f"        subj: {s['subject'][:80]}")
            print()
            time.sleep(0.4)  # be gentle on Gmail API
        except Exception as exc:
            print(f"[{i}/10] FAILED: {exc}")
    print("All injected. The EC2 watcher polls every 60s — drafts will appear in")
    print("Gmail label 'BFA/Shadow-Review' within 2-3 minutes.")


if __name__ == "__main__":
    main()
