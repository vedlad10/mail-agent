"""Ingest Bharati's authoritative SKU + price list (when they provide one).

Accepts an Excel or CSV file with one row per SKU. Expected columns (case-
insensitive, flexible names supported):

    sku                  required  unique product code; falls back to a
                                   composed key if missing
    name                 required  human-readable product name
    category             required  e.g. "ABC Stored Pressure"
    capacity                       e.g. "4 Kg"
    is_standard                    e.g. "IS 15683:2006"
    customer_price_inr   one of    customer / end-user price
    dealer_price_inr     these     dealer price
    fire_rating                    e.g. "2A 21B"
    temperature_range
    certifications                 comma-separated, e.g. "ISI Marked, CE Approved"
    notes
    hsn                            e.g. "8424"
    gst_pct                        18 / 28

Aliases accepted for headers (case-insensitive):
    customer_price | customer | cust price | end user price
    dealer_price   | dealer   | trade price
    name           | description | product
    capacity       | size

Outputs:
  data/catalog.json (replaces existing)
  data/catalog_<timestamp>.bak.json (timestamped backup of the prior catalog)

Usage:
  .venv/bin/python scripts/ingest_canonical_sku.py path/to/master_pricelist.xlsx
  .venv/bin/python scripts/ingest_canonical_sku.py path/to/master_pricelist.csv

This is the path Bharati uses to publish the authoritative price sheet and
have the agent use it INSTEAD of our PDF-extracted version. Recommended.
"""
from __future__ import annotations

import csv
import json
import os
import sys
from datetime import datetime
from pathlib import Path

DATA = Path(os.environ.get("DATA_DIR", "/Users/arnav/Downloads/fire/agent/data"))
CATALOG = DATA / "catalog.json"


HEADER_ALIASES = {
    "sku": ["sku", "code", "product code", "item code", "model"],
    "name": ["name", "description", "product", "item", "product name"],
    "category": ["category", "type", "family"],
    "capacity": ["capacity", "size", "rating"],
    "is_standard": ["is_standard", "standard", "is", "spec"],
    "customer_price_inr": [
        "customer_price_inr", "customer_price", "customer", "cust price",
        "end user price", "end-user price", "mrp customer", "list price",
    ],
    "dealer_price_inr": [
        "dealer_price_inr", "dealer_price", "dealer", "trade price", "wholesale",
        "reseller price",
    ],
    "fire_rating": ["fire_rating", "fire rating", "rating", "fire"],
    "temperature_range": ["temperature_range", "temp range", "temperature"],
    "certifications": ["certifications", "certs", "certifications_explicit", "approvals"],
    "notes": ["notes", "remarks", "comments"],
    "hsn": ["hsn", "hsn code", "hsn_code"],
    "gst_pct": ["gst_pct", "gst%", "gst pct", "gst percent", "tax %"],
}


def _norm(s: str) -> str:
    return (s or "").strip().lower()


def _resolve_headers(headers: list[str]) -> dict[str, int]:
    """Return {canonical_field: column_index}."""
    norm = [_norm(h) for h in headers]
    out: dict[str, int] = {}
    for canon, aliases in HEADER_ALIASES.items():
        for alias in aliases:
            if alias in norm:
                out[canon] = norm.index(alias)
                break
    return out


def _to_float(v) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace("Rs.", "").replace("Rs", "").replace("INR", "").replace("₹", "")
    s = s.replace(",", "").strip()
    if not s or s.lower() in ("na", "n/a", "-", "tbc", "to confirm"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _row_to_product(row: list, idx_map: dict[str, int]) -> dict | None:
    def get(field):
        i = idx_map.get(field)
        if i is None or i >= len(row):
            return None
        v = row[i]
        return v.strip() if isinstance(v, str) else v

    name = get("name")
    if not name:
        return None
    sku = get("sku") or f"BFA-{(name or '').upper()[:24].replace(' ', '-')}"
    certs = get("certifications") or ""
    cert_list = [c.strip() for c in str(certs).split(",") if c.strip()] if certs else []
    out = {
        "canonical_id": sku,
        "name": str(name),
        "category": get("category") or "",
        "capacity": get("capacity"),
        "is_standard": get("is_standard"),
        "customer_price_inr": _to_float(get("customer_price_inr")),
        "dealer_price_inr": _to_float(get("dealer_price_inr")),
        "fire_rating": get("fire_rating"),
        "temperature_range": get("temperature_range"),
        "certifications_explicit": cert_list,
        "notes": get("notes"),
        "hsn": get("hsn"),
        "gst_pct": _to_float(get("gst_pct")) or 18.0,
        "source_files": ["canonical_master_pricelist"],
    }
    out = {k: v for k, v in out.items() if v not in (None, "", [])}
    return out


def parse_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        headers = next(reader)
        idx = _resolve_headers(headers)
        if "name" not in idx:
            raise SystemExit(f"CSV must have a 'name' / 'description' column. Got: {headers}")
        out = []
        for row in reader:
            p = _row_to_product(row, idx)
            if p:
                out.append(p)
        return out


def parse_xlsx(path: Path) -> list[dict]:
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True)
    products: list[dict] = []
    for sheet in wb.sheetnames:
        ws = wb[sheet]
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            continue
        # Find header row by looking for a row with at least 3 known field names.
        header_row_idx = None
        for i, row in enumerate(rows[:10]):
            tokens = {_norm(str(c)) for c in row if c is not None}
            hits = sum(any(a in tokens for a in aliases) for aliases in HEADER_ALIASES.values())
            if hits >= 3:
                header_row_idx = i
                break
        if header_row_idx is None:
            continue
        headers = [str(c) if c is not None else "" for c in rows[header_row_idx]]
        idx = _resolve_headers(headers)
        if "name" not in idx:
            continue
        for r in rows[header_row_idx + 1:]:
            p = _row_to_product(list(r), idx)
            if p:
                products.append(p)
    return products


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    src = Path(sys.argv[1])
    if not src.exists():
        raise SystemExit(f"File not found: {src}")
    suffix = src.suffix.lower()
    if suffix in (".xlsx", ".xls"):
        products = parse_xlsx(src)
    elif suffix == ".csv":
        products = parse_csv(src)
    else:
        raise SystemExit(f"Unsupported file type: {suffix}; expect .csv / .xlsx")

    if not products:
        raise SystemExit("Parsed 0 products — check the file format / column headers.")

    if CATALOG.exists():
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        bak = DATA / f"catalog_{ts}.bak.json"
        bak.write_text(CATALOG.read_text())
        print(f"Backup of existing catalog → {bak}", file=sys.stderr)

    CATALOG.write_text(json.dumps({"products": products}, indent=2, ensure_ascii=False))
    print(f"Wrote {CATALOG} with {len(products)} canonical products from {src.name}",
          file=sys.stderr)
    cust_count = sum(1 for p in products if p.get("customer_price_inr") is not None)
    deal_count = sum(1 for p in products if p.get("dealer_price_inr") is not None)
    both = sum(1 for p in products if p.get("customer_price_inr") and p.get("dealer_price_inr"))
    print(f"  with customer price: {cust_count}", file=sys.stderr)
    print(f"  with dealer price:   {deal_count}", file=sys.stderr)
    print(f"  with both prices:    {both}", file=sys.stderr)


if __name__ == "__main__":
    main()
