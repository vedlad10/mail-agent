"""Parse all price lists in SOURCE_DIR into one structured catalog JSON.

Strategy: extract each source as raw rows (Excel sheets, PDF tables) and write
a single JSON document keyed by source filename. Later we'll feed this to Claude
to *normalize* into a unified schema — easier and more accurate than hand-coded
column-mapping for 7 different layouts.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import openpyxl
import pdfplumber

SOURCE = Path(os.environ.get("SOURCE_DIR", "/Users/arnav/Downloads/fire"))
OUT_DIR = Path(os.environ.get("DATA_DIR", "/Users/arnav/Downloads/fire/agent/data"))
OUT = OUT_DIR / "price_lists_raw.json"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def parse_xlsx(path: Path) -> dict:
    wb = openpyxl.load_workbook(path, data_only=True)
    sheets = {}
    for name in wb.sheetnames:
        ws = wb[name]
        rows = []
        for row in ws.iter_rows(values_only=True):
            if any(c not in (None, "") for c in row):
                rows.append([str(c) if c is not None else "" for c in row])
        sheets[name] = {
            "dimensions": [ws.max_row, ws.max_column],
            "rows": rows,
        }
    return {"type": "xlsx", "sheets": sheets}


def parse_pdf(path: Path) -> dict:
    pages = []
    with pdfplumber.open(path) as pdf:
        for i, page in enumerate(pdf.pages):
            tables = page.extract_tables() or []
            text = page.extract_text() or ""
            pages.append({
                "page": i + 1,
                "tables": tables,
                "text": text,
            })
    return {"type": "pdf", "pages": pages}


def main() -> None:
    out: dict[str, dict] = {}
    for entry in sorted(SOURCE.iterdir()):
        if entry.is_file():
            suffix = entry.suffix.lower()
            try:
                if suffix == ".xlsx":
                    print(f"xlsx: {entry.name}")
                    out[entry.name] = parse_xlsx(entry)
                elif suffix == ".pdf":
                    print(f"pdf:  {entry.name}")
                    out[entry.name] = parse_pdf(entry)
            except Exception as exc:
                out[entry.name] = {"error": str(exc)}
    OUT.write_text(json.dumps(out, indent=2, default=str))
    size_mb = OUT.stat().st_size / 1024 / 1024
    print(f"Wrote {OUT} ({size_mb:.1f} MB)")


if __name__ == "__main__":
    main()
