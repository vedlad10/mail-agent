"""Generate a Bharati Fire Engineers quotation PDF.

Designed to look like the real quotations the company sends — header with
company info + GST, customer block, itemized table, subtotal/GST/total, T&C,
signature. Pure reportlab so no external binaries needed.

Returns PDF bytes — caller writes them to disk OR attaches to a Gmail draft.
"""
from __future__ import annotations

import io
import textwrap
from dataclasses import dataclass, field
from datetime import datetime
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)


COMPANY_NAME = "BHARATI FIRE ENGINEERS"
COMPANY_TAGLINE = "An ISO 9001:2015 Certified Organisation"
COMPANY_OFFICE = (
    "Corporate Office: 206-B, Flying Colors, L.B.S. Cross Road, P.D.U. Marg, "
    "Above Croma, Next to Checknaka Bus Depot, Mulund (W), Mumbai 400 080, India."
)
COMPANY_FACTORY = (
    "Factory: Plot No A 427, MIDC Mahape, TTC Industrial Estate, "
    "Near Mahape Bus Depot, Navi Mumbai 400 709, Maharashtra."
)
COMPANY_CONTACT = "TeleFax: +91 22 25681269 / 25684298"
COMPANY_EMAIL = "info@bharatifire.com  |  sales@bharatifire.com  |  www.bharatifire.com"
COMPANY_GST = "GSTIN: 27AAAFB6446P1Z2"


@dataclass
class LineItem:
    description: str
    capacity: str | None = None
    standard: str | None = None  # e.g., "IS 15683:2006"
    qty: int | None = None
    unit_price_inr: float | None = None
    notes: str | None = None

    @property
    def line_total(self) -> float | None:
        if self.qty is not None and self.unit_price_inr is not None:
            return self.qty * self.unit_price_inr
        return None


@dataclass
class QuotationDoc:
    quote_ref: str
    customer_name: str
    customer_company: str = ""
    customer_address: str = ""
    customer_gstin: str = ""
    subject: str = "Quotation for Fire Safety Equipment"
    items: list[LineItem] = field(default_factory=list)
    audience: str = "customer"  # affects price tier wording
    intro: str = ""
    additional_notes: str = ""
    validity_days: int = 30
    gst_pct: float = 18.0
    packing_pct: float = 2.0
    packing_threshold_inr: float = 100_000

    @property
    def subtotal(self) -> float:
        return sum(it.line_total or 0 for it in self.items)


# ---------- styles ----------

def _styles() -> dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    return {
        "company": ParagraphStyle(
            "company", parent=base["Normal"],
            fontName="Helvetica-Bold", fontSize=15, alignment=1, spaceAfter=2,
        ),
        "tag": ParagraphStyle(
            "tag", parent=base["Normal"],
            fontName="Helvetica-Oblique", fontSize=9, alignment=1, spaceAfter=2,
        ),
        "addr": ParagraphStyle(
            "addr", parent=base["Normal"],
            fontName="Helvetica", fontSize=8, alignment=1, leading=10, spaceAfter=2,
        ),
        "title": ParagraphStyle(
            "title", parent=base["Normal"],
            fontName="Helvetica-Bold", fontSize=12, alignment=1,
            spaceBefore=8, spaceAfter=8,
            backColor=colors.HexColor("#1F3A5F"),
            textColor=colors.white,
        ),
        "h": ParagraphStyle(
            "h", parent=base["Normal"], fontName="Helvetica-Bold", fontSize=10,
        ),
        "p": ParagraphStyle(
            "p", parent=base["Normal"], fontName="Helvetica", fontSize=9, leading=12,
        ),
        "sm": ParagraphStyle(
            "sm", parent=base["Normal"], fontName="Helvetica", fontSize=8, leading=10,
        ),
    }


# ---------- helpers ----------

def _fmt_inr(v: float | None) -> str:
    if v is None:
        return "—"
    if v == int(v):
        v = int(v)
    return f"Rs. {v:,}"


# ---------- main render ----------

def render_quotation_pdf(doc: QuotationDoc) -> bytes:
    buf = io.BytesIO()
    pdf = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=14 * mm, rightMargin=14 * mm,
        topMargin=14 * mm, bottomMargin=14 * mm,
        title=f"Quotation {doc.quote_ref}",
        author="Bharati Fire Engineers",
    )
    s = _styles()
    flow = []

    # Header
    flow.append(Paragraph(COMPANY_NAME, s["company"]))
    flow.append(Paragraph(COMPANY_TAGLINE, s["tag"]))
    flow.append(Paragraph(COMPANY_OFFICE, s["addr"]))
    flow.append(Paragraph(COMPANY_FACTORY, s["addr"]))
    flow.append(Paragraph(f"{COMPANY_CONTACT}  |  {COMPANY_GST}", s["addr"]))
    flow.append(Paragraph(COMPANY_EMAIL, s["addr"]))
    flow.append(Spacer(1, 4 * mm))

    # Title bar
    flow.append(Paragraph("QUOTATION", s["title"]))

    # Meta line — Ref, Date
    today = datetime.now().strftime("%d-%b-%Y")
    meta_data = [
        [
            Paragraph(f"<b>Quote Ref:</b> {doc.quote_ref}", s["p"]),
            Paragraph(f"<b>Date:</b> {today}", s["p"]),
        ]
    ]
    meta = Table(meta_data, colWidths=[100 * mm, 60 * mm])
    meta.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.3, colors.grey),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    flow.append(meta)
    flow.append(Spacer(1, 3 * mm))

    # To / Subject
    to_lines = [doc.customer_name]
    if doc.customer_company:
        to_lines.append(doc.customer_company)
    if doc.customer_address:
        to_lines.append(doc.customer_address)
    if doc.customer_gstin:
        to_lines.append(f"GSTIN: {doc.customer_gstin}")
    to_block = "<br/>".join(to_lines)
    flow.append(Paragraph(f"<b>To:</b><br/>{to_block}", s["p"]))
    flow.append(Spacer(1, 2 * mm))
    flow.append(Paragraph(f"<b>Subject:</b> {doc.subject}", s["p"]))
    flow.append(Spacer(1, 3 * mm))

    if doc.intro:
        flow.append(Paragraph(doc.intro, s["p"]))
        flow.append(Spacer(1, 3 * mm))
    else:
        flow.append(Paragraph(
            "Thank you for your enquiry. Please find our quotation below for the requested items.",
            s["p"],
        ))
        flow.append(Spacer(1, 3 * mm))

    # Items table
    price_label = "Customer Price" if doc.audience == "customer" else "Dealer Price"
    header = [
        "S.N.", "Description", "Capacity", "Std", "Qty", price_label, "Amount",
    ]
    rows: list[list[str]] = [header]
    for i, it in enumerate(doc.items, start=1):
        description = escape(it.description)
        if it.notes:
            description += f"<br/><font size='7'>Note: {escape(it.notes)}</font>"
        rows.append([
            str(i),
            Paragraph(description, s["sm"]),
            it.capacity or "—",
            it.standard or "—",
            str(it.qty) if it.qty is not None else "TBC",
            _fmt_inr(it.unit_price_inr),
            _fmt_inr(it.line_total) if it.line_total is not None else "—",
        ])

    table = Table(
        rows,
        colWidths=[10 * mm, 70 * mm, 18 * mm, 22 * mm, 12 * mm, 24 * mm, 26 * mm],
        repeatRows=1,
    )
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F3A5F")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 8),
        ("FONTSIZE", (0, 1), (-1, -1), 8),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (4, 1), (-1, -1), "RIGHT"),
        ("ALIGN", (0, 1), (0, -1), "CENTER"),
        ("ALIGN", (2, 1), (3, -1), "CENTER"),
        ("GRID", (0, 0), (-1, -1), 0.3, colors.grey),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F4F6FA")]),
    ]))
    flow.append(table)
    flow.append(Spacer(1, 4 * mm))

    # Totals block
    subtotal = doc.subtotal
    gst_amt = subtotal * doc.gst_pct / 100
    grand = subtotal + gst_amt
    totals_rows = [
        ["Subtotal", _fmt_inr(subtotal)],
        [f"GST @ {doc.gst_pct:g}%", _fmt_inr(gst_amt)],
        ["Total (excl. freight & packing)", _fmt_inr(grand)],
    ]
    totals = Table(totals_rows, colWidths=[110 * mm, 50 * mm], hAlign="RIGHT")
    totals.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("LINEABOVE", (0, -1), (-1, -1), 0.6, colors.black),
        ("LINEBELOW", (0, -1), (-1, -1), 0.6, colors.black),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))
    flow.append(totals)
    flow.append(Spacer(1, 4 * mm))

    # Terms
    terms_lines = [
        f"GST {doc.gst_pct:g}% extra (included in total above)",
        "Freight extra at actuals",
        f"Packing {doc.packing_pct:g}% extra on orders below {_fmt_inr(doc.packing_threshold_inr)}",
        f"Validity: {doc.validity_days} days from date of this quotation",
        "Payment: 50% advance with PO, balance against pro-forma before dispatch",
        "ISI marking and CE approval as applicable to model — see Description column",
    ]
    if doc.additional_notes:
        terms_lines.append(doc.additional_notes)
    flow.append(Paragraph("<b>Terms & Conditions</b>", s["h"]))
    for ln in terms_lines:
        flow.append(Paragraph(f"• {ln}", s["sm"]))
    flow.append(Spacer(1, 6 * mm))

    # Signature
    flow.append(Paragraph(
        "For BHARATI FIRE ENGINEERS<br/><br/><br/>"
        "Sales Team<br/>"
        f"{COMPANY_CONTACT}<br/>"
        "info@bharatifire.com  |  www.bharatifire.com",
        s["p"],
    ))

    pdf.build(flow)
    return buf.getvalue()


# ---------- convenience ----------

def quote_ref_for(thread_id: str, *, store=None) -> str:
    """Sequential quote reference matching Bharati's BFE/QTN/FE/<seq> scheme.

    Falls back to a thread-derived suffix if no sequence store is available
    (e.g., unit tests). Sequence number persists in SQLite via the store.
    """
    if store is not None:
        seq = store.next_quote_seq()
        # Indian fiscal year suffix YY24 / YY25 etc.
        from datetime import datetime
        now = datetime.now()
        # Indian FY runs Apr–Mar. Compute suffix like "2425" for Apr 2024 – Mar 2025.
        if now.month >= 4:
            yy = f"{now.year % 100:02d}{(now.year + 1) % 100:02d}"
        else:
            yy = f"{(now.year - 1) % 100:02d}{now.year % 100:02d}"
        return f"BFE/QTN/FE/{seq}-{yy}-AGT"
    # Fallback (tests / dev) — keep deterministic and visibly non-production.
    short = (thread_id or "").replace(":", "")[-8:]
    return f"BFA-Q-{short.upper()}"
