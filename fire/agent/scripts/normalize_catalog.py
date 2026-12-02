"""Normalize the raw price-list extract into a unified product catalog.

Reads data/price_lists_raw.json (output of parse_prices.py) and produces
data/catalog.json with one record per product variant:

    {
      "sku": "FF-ABC-1KG",            # if known; else null
      "name": "FIRE FITE Premium ABC Stored Pressure 1 Kg",
      "category": "ABC Stored Pressure",
      "is_standard": "IS 15683:2006",  # if applicable
      "capacity": "1 Kg",
      "customer_price_inr": 1850,
      "dealer_price_inr": 1450,
      "regional_prices": {"jaipur_reseller": 1700, ...},  # optional
      "source_file": "Fire Extinguisher Customers' Price list.pdf",
      "notes": "..."                   # any qualifying text
    }

We hand the raw extract to Claude — column layouts differ across the seven
files and an LLM is more reliable here than hand-coded heuristics. Each source
file is normalized in its own request to keep prompts small.

Some PDFs render every character three times ("BBBHHHAAARRRAAATTTIII" = "BHARATI").
We detect and collapse before passing to the model.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm import complete_json  # noqa: E402

RAW = Path(os.environ.get("DATA_DIR", "/Users/arnav/Downloads/fire/agent/data")) / "price_lists_raw.json"
OUT = RAW.with_name("catalog.json")


_TRIPLED = re.compile(r"(.)\1{2}")


def collapse_tripled(text: str) -> str:
    """If >50% of runs are length 3, collapse them. Otherwise leave alone."""
    if not text:
        return text
    triples = len(_TRIPLED.findall(text))
    if triples >= 20 and triples / max(1, len(text) / 3) > 0.5:
        return _TRIPLED.sub(r"\1", text)
    return text


def collapse_in_obj(obj):
    if isinstance(obj, str):
        return collapse_tripled(obj)
    if isinstance(obj, list):
        return [collapse_in_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {k: collapse_in_obj(v) for k, v in obj.items()}
    return obj


SYSTEM = """You are extracting structured product pricing for Bharati Fire Engineers
(brand: FIRE FITE / FireFite). You will receive the raw extracted contents of one
price list file. Return a JSON object of the form:

  {
    "products": [
      {
        "sku": string | null,
        "name": string,
        "category": string,
        "is_standard": string | null,
        "capacity": string | null,
        "customer_price_inr": number | null,
        "dealer_price_inr": number | null,
        "regional_prices": object | null,
        "notes": string | null
      },
      ...
    ],
    "applicable_from": string | null,
    "notes": string | null
  }

Rules:
- One product per row, even if the same item has dealer/customer/regional prices —
  put all prices on the same record (do not duplicate).
- If a price column header is missing, use surrounding text to infer whether it's
  dealer or customer pricing.
- Numbers must be plain integers/floats in INR (strip ₹, Rs., commas).
- Skip header rows, totals, footers, and contact info.
- If a row is ambiguous, include it with notes explaining the ambiguity."""


def normalize_file(fname: str, body: dict) -> dict:
    body = collapse_in_obj(body)
    if body.get("type") == "pdf":
        # Text and tables overlap. Tables are usually higher signal; keep both
        # but trim text on each page to the first 2k chars.
        body = {
            "type": "pdf",
            "pages": [
                {
                    "page": p["page"],
                    "tables": p.get("tables", []),
                    "text": (p.get("text") or "")[:2000],
                }
                for p in body["pages"]
            ],
        }
    payload = json.dumps({"file": fname, "raw": body}, indent=2, ensure_ascii=False)
    if len(payload) > 120_000:
        # Last resort: tables only.
        if body.get("type") == "pdf":
            slim = {"type": "pdf", "pages": [
                {"page": p["page"], "tables": p.get("tables", [])}
                for p in body["pages"]
            ]}
            payload = json.dumps({"file": fname, "raw": slim}, indent=2, ensure_ascii=False)
    prompt = f"Source file: {fname}\n\nRaw extract (JSON):\n{payload}"
    print(f"  → prompt size: {len(prompt):,} chars", file=sys.stderr)
    result = complete_json(prompt, system=SYSTEM, max_tokens=12000)
    if isinstance(result, dict):
        result["source_file"] = fname
    return result


def main() -> None:
    raw = json.loads(RAW.read_text())
    catalog: dict[str, list] = {"products": [], "by_source": {}}
    for fname, body in raw.items():
        if "error" in body:
            print(f"skip (error): {fname}: {body['error']}", file=sys.stderr)
            continue
        print(f"normalize: {fname}", file=sys.stderr)
        result = normalize_file(fname, body)
        catalog["by_source"][fname] = result
        for p in result.get("products", []):
            p["source_file"] = fname
            catalog["products"].append(p)
    OUT.write_text(json.dumps(catalog, indent=2, ensure_ascii=False))
    print(f"\nWrote {OUT} — {len(catalog['products'])} products total", file=sys.stderr)


if __name__ == "__main__":
    main()
