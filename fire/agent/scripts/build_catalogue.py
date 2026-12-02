"""Build the company product catalogue PDFs that get attached to drafts.

src/collateral.py already picks up anything sitting in data/collateral/<audience>/
and attaches it to the matching audience's reply -- but those folders were empty,
so no catalogue was ever going out. This generates them from data/catalog.json.

One PDF per pricing tier, written to the audience folder that may see it:

    data/collateral/customer/  <- customer_price_inr only
    data/collateral/dealer/    <- dealer_price_inr only

The tiers are built by separate passes over separate fields, so a dealer rate
cannot reach a customer even if the catalogue data is malformed.

Re-run after editing data/catalog.json:
    .venv/Scripts/python.exe scripts/build_catalogue.py
"""
from __future__ import annotations

import io
import json
import os
import sys
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from reportlab.lib import colors  # noqa: E402
from reportlab.lib.pagesizes import A4  # noqa: E402
from reportlab.lib.units import mm  # noqa: E402
from reportlab.platypus import (  # noqa: E402
    Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
)

from quotation_pdf import (  # noqa: E402
    COMPANY_CONTACT, COMPANY_EMAIL, COMPANY_FACTORY, COMPANY_GST,
    COMPANY_NAME, COMPANY_OFFICE, COMPANY_TAGLINE, _fmt_inr, _styles,
)

DATA = Path(os.environ.get("DATA_DIR", ROOT / "data"))
CATALOG = DATA / "catalog.json"

TIERS = {
    "customer": ("customer_price_inr", "Bharati_Fire_Product_Catalogue.pdf"),
    "dealer": ("dealer_price_inr", "Bharati_Fire_Product_Catalogue_Dealer.pdf"),
}

# regional_prices keys carry real variant pricing (MAP 90% powder, ISI-marked
# cartridges, alternate IS standards). Rendered as a notes column rather than
# dropped, since customers ask for these by name.
_VARIANT_LABELS = {
    "MAP_90_percent": "MAP 90%",
    "MAP_40_percent": "MAP 40%",
    "ISI_mark": "ISI marked",
    "ISI_mark_price": "ISI marked",
    "with_ISI_mark": "with ISI mark",
    "without_ISI_mark": "without ISI mark",
    "cartridge_type": "cartridge type",
    "stored_pressure": "stored pressure",
    "IS_2878": "IS 2878",
    "IS_16018": "IS 16018",
}

# Channel-specific price metadata duplicates the primary tier price and must
# never be shown as a product variant.  In particular, filtering by semantics
# (instead of a short allow-list) prevents newly imported fields such as
# ``jaipur_reseller_dealer_price`` or ``bfe_dealer_price`` from leaking into
# the public customer catalogue.
_CHANNEL_PRICE_MARKERS = ("dealer", "customer", "reseller")


def _is_channel_price_key(key: str) -> bool:
    normalized = str(key).strip().lower()
    return any(marker in normalized for marker in _CHANNEL_PRICE_MARKERS)


def load_items() -> list[dict]:
    raw = json.loads(CATALOG.read_text(encoding="utf-8"))
    items = raw if isinstance(raw, list) else (raw.get("products") or raw.get("items") or [])
    return [p for p in items if isinstance(p, dict)]


def dedupe(items: list[dict], price_field: str) -> list[dict]:
    """Collapse rows that repeat across source price lists.

    The same product appears under several source_file entries; identical
    name/capacity/price rows are the same product, not two offerings.
    """
    seen: dict[tuple, dict] = OrderedDict()
    for p in items:
        key = (
            str(p.get("name", "")).strip().lower(),
            str(p.get("capacity", "")).strip().lower(),
            p.get(price_field),
        )
        seen.setdefault(key, p)
    return list(seen.values())


def variant_note(p: dict, *, audience: str) -> str:
    rp = p.get("regional_prices") or {}
    if not isinstance(rp, dict):
        return ""
    parts = []
    for k, v in rp.items():
        if v is None:
            continue
        if _is_channel_price_key(k):
            continue
        parts.append(f"{_VARIANT_LABELS.get(k, k.replace('_', ' '))}: {_fmt_inr(v)}")
    return "; ".join(parts)


def build(items: list[dict], *, audience: str, price_field: str) -> tuple[bytes, int]:
    priced = [p for p in dedupe(items, price_field) if p.get(price_field) is not None]
    priced.sort(key=lambda p: (str(p.get("category") or "~"), str(p.get("name") or "")))

    buf = io.BytesIO()
    label = "Dealer Price List" if audience == "dealer" else "Product Catalogue"
    pdf = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=12 * mm, rightMargin=12 * mm,
        topMargin=12 * mm, bottomMargin=14 * mm,
        title=f"{COMPANY_NAME} - {label}",
        author="Bharati Fire Engineers",
    )
    s = _styles()
    flow = []

    flow.append(Paragraph(COMPANY_NAME, s["company"]))
    flow.append(Paragraph(COMPANY_TAGLINE, s["tag"]))
    flow.append(Paragraph(COMPANY_OFFICE, s["addr"]))
    flow.append(Paragraph(COMPANY_FACTORY, s["addr"]))
    flow.append(Paragraph(f"{COMPANY_CONTACT}  |  {COMPANY_GST}", s["addr"]))
    flow.append(Paragraph(COMPANY_EMAIL, s["addr"]))
    flow.append(Spacer(1, 4 * mm))
    flow.append(Paragraph(label.upper(), s["title"]))

    price_col = "Dealer Price" if audience == "dealer" else "Price"
    flow.append(Paragraph(
        f"Effective {datetime.now().strftime('%d-%b-%Y')}. All rates in Indian Rupees, "
        f"ex-works, exclusive of GST. Prices are indicative and subject to change; "
        f"please confirm against a formal quotation before ordering.",
        s["sm"],
    ))
    flow.append(Spacer(1, 3 * mm))

    col_widths = [78 * mm, 20 * mm, 26 * mm, 22 * mm, 40 * mm]
    current_cat = None
    rows: list[list] = []

    def flush(cat: str, rows: list[list]) -> None:
        if not rows:
            return
        category = [[
            Paragraph(f"<b>{cat}</b>", s["h"]), "", "", "", "",
        ]]
        head = [[
            Paragraph("<b>Product</b>", s["sm"]), Paragraph("<b>Capacity</b>", s["sm"]),
            Paragraph("<b>Standard</b>", s["sm"]), Paragraph(f"<b>{price_col}</b>", s["sm"]),
            Paragraph("<b>Variants</b>", s["sm"]),
        ]]
        # Keep the category with its table by making it the first repeated row.
        # This avoids orphan headings at page bottoms while still allowing long
        # categories to split safely across pages.
        t = Table(category + head + rows, colWidths=col_widths, repeatRows=2)
        t.setStyle(TableStyle([
            ("SPAN", (0, 0), (-1, 0)),
            ("BACKGROUND", (0, 1), (-1, 1), colors.HexColor("#1F3A5F")),
            ("TEXTCOLOR", (0, 1), (-1, 1), colors.white),
            ("GRID", (0, 1), (-1, -1), 0.25, colors.HexColor("#B0B8C4")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ALIGN", (3, 2), (3, -1), "RIGHT"),
            ("ROWBACKGROUNDS", (0, 2), (-1, -1), [colors.white, colors.HexColor("#F4F6F9")]),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]))
        flow.append(t)
        flow.append(Spacer(1, 2 * mm))

    for p in priced:
        cat = str(p.get("category") or "Other")
        if cat != current_cat:
            flush(current_cat, rows)
            rows, current_cat = [], cat
        rows.append([
            Paragraph(str(p.get("name") or ""), s["sm"]),
            Paragraph(str(p.get("capacity") or "-"), s["sm"]),
            Paragraph(str(p.get("is_standard") or "-"), s["sm"]),
            Paragraph(_fmt_inr(p.get(price_field)), s["sm"]),
            Paragraph(variant_note(p, audience=audience) or "-", s["sm"]),
        ])
    flush(current_cat, rows)

    flow.append(Paragraph(
        "All extinguishers are supplied with initial charge and conform to the relevant "
        "Indian Standard shown. ISI marking is available on the models indicated. "
        "For site-specific selection guidance, please refer to our Fire Extinguisher "
        "Selection Guide or contact our sales team.",
        s["sm"],
    ))
    if audience == "dealer":
        flow.append(Spacer(1, 2 * mm))
        flow.append(Paragraph(
            "<b>CONFIDENTIAL - FOR AUTHORISED DEALERS ONLY.</b> Not for circulation to end customers.",
            s["h"],
        ))

    pdf.build(flow)
    return buf.getvalue(), len(priced)


def main() -> None:
    items = load_items()
    print(f"catalog: {len(items)} rows from {CATALOG}")
    for audience, (field, filename) in TIERS.items():
        out_dir = DATA / "collateral" / audience
        out_dir.mkdir(parents=True, exist_ok=True)
        data, n = build(items, audience=audience, price_field=field)
        (out_dir / filename).write_bytes(data)
        print(f"  {audience:<9} {n:>3} products -> {out_dir / filename} "
              f"({len(data) / 1024:.1f} KB)")


if __name__ == "__main__":
    main()
