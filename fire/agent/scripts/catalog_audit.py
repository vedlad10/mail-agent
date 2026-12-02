"""Verify every catalog row against its source PDF using Claude vision.

The dedup'd catalog at data/catalog.json has 165 products extracted from 7
PDFs/Excels. Some prices are wrong (the known 9 Ltr AFFF case is one). This
script sends each source PDF to Claude alongside the rows that came from it,
and asks Claude to flag any discrepancies.

Output: data/catalog_audit.json
  {
    "audited_at": "<iso ts>",
    "files": {
        "<filename>": {
            "rows_audited": int,
            "verdicts": [
                {
                    "row_index": int,
                    "row_name": str,
                    "verdict": "match" | "mismatch" | "unverifiable",
                    "fields": {
                        "name":     {"in_catalog": ..., "in_source": ..., "match": bool},
                        "capacity": {"in_catalog": ..., "in_source": ..., "match": bool},
                        "customer_price_inr": {"in_catalog": ..., "in_source": ..., "match": bool},
                        "dealer_price_inr":   {"in_catalog": ..., "in_source": ..., "match": bool}
                    },
                    "suggested_correction": dict | null,
                    "confidence": "high" | "medium" | "low",
                    "note": str
                }
            ]
        }
    },
    "mismatches": [...all rows where verdict='mismatch']
  }

Cost estimate at default settings: ~$1-2 total (one Claude call per source file).
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm import client  # noqa: E402

DATA = Path(os.environ.get("DATA_DIR", "/Users/arnav/Downloads/fire/agent/data"))
SOURCE = Path(os.environ.get("SOURCE_DIR", "/Users/arnav/Downloads/fire"))
CATALOG = DATA / "catalog.json"
OUT = DATA / "catalog_audit.json"


SYSTEM = """You are a price-list verifier for Bharati Fire Engineers. You will
receive a price-list PDF (the source of truth) and a JSON list of catalog rows
that were extracted from it. For each row, verify whether the row's
name + capacity + customer_price_inr + dealer_price_inr exactly match what is
written in the PDF.

Important quirks:
  - Some rows in this dataset were extracted from PDFs where each character is
    rendered three times (e.g., 'BBBHHHAAARRRAAATTTIII' = 'BHARATI'). You
    should be able to read either form.
  - "Customer" and "Dealer" prices live in different files; a row from a
    customer-only file may legitimately have dealer_price_inr=null and vice
    versa.
  - Prices are in INR. Strip "Rs.", commas, decimals as needed.

Return JSON exactly of this shape:

{
  "verdicts": [
    {
      "row_index": <int matching the input row order>,
      "row_name": "<echo back the input name, truncated to 80 chars>",
      "verdict": "match" | "mismatch" | "unverifiable",
      "fields": {
        "name":               {"in_catalog": <str>, "in_source": <str|null>, "match": <bool>},
        "capacity":           {"in_catalog": <str|null>, "in_source": <str|null>, "match": <bool>},
        "customer_price_inr": {"in_catalog": <num|null>, "in_source": <num|null>, "match": <bool>},
        "dealer_price_inr":   {"in_catalog": <num|null>, "in_source": <num|null>, "match": <bool>}
      },
      "suggested_correction": <object with the corrected values, or null if no change needed>,
      "confidence": "high" | "medium" | "low",
      "note": "<1-2 sentence explanation of any discrepancy>"
    }
  ]
}

Rules:
  - "verdict": "match" if all fields agree;
    "mismatch" if any field is wrong (set match=false on that field);
    "unverifiable" if you cannot find this product in the PDF at all.
  - "confidence": "high" if you can clearly read the PDF row; "low" if heavily
    obscured / extracted as gibberish.
  - For "unverifiable" rows, set fields.*.in_source to null and provide a note
    such as "row not found in source PDF".

Return ONLY JSON. No prose, no markdown fences."""


def _load_pdf_b64(path: Path) -> str:
    return base64.standard_b64encode(path.read_bytes()).decode()


BATCH_SIZE = 25  # rows per Claude call to keep response well under token limits.


def _audit_batch(filename: str, pdf_b64: str, rows_with_idx: list[tuple[int, dict]]) -> list[dict]:
    """Audit one batch of rows against the PDF. Returns verdict list."""
    payload_rows = [
        {
            "row_index": local_idx,
            "name": (r.get("name") or "")[:200],
            "capacity": r.get("capacity"),
            "customer_price_inr": r.get("customer_price_inr"),
            "dealer_price_inr": r.get("dealer_price_inr"),
        }
        for local_idx, (_global, r) in enumerate(rows_with_idx)
    ]
    user_prompt = (
        f"Source PDF (the source of truth for prices/specs): {filename}\n\n"
        f"Catalog rows extracted from this PDF (verify each one):\n\n"
        + json.dumps(payload_rows, indent=2, ensure_ascii=False)
    )
    messages = [{
        "role": "user",
        "content": [
            {"type": "document",
             "source": {"type": "base64", "media_type": "application/pdf", "data": pdf_b64}},
            {"type": "text", "text": user_prompt},
        ],
    }]

    t0 = time.monotonic()
    full: list[str] = []
    with client().messages.stream(
        model=os.environ.get("CLAUDE_AUDIT_MODEL", "claude-sonnet-4-6"),
        max_tokens=8192,
        temperature=0,
        system=SYSTEM,
        messages=messages,
    ) as stream:
        for chunk in stream.text_stream:
            full.append(chunk)

    raw = "".join(full).strip()
    if raw and raw[0] not in "{[":
        i = raw.find("{")
        j = raw.rfind("}")
        if i != -1 and j != -1:
            raw = raw[i:j + 1]
    print(f"     batch {len(rows_with_idx)} rows → {len(raw):,} chars in {time.monotonic() - t0:.1f}s",
          file=sys.stderr, flush=True)

    try:
        result = json.loads(raw)
    except json.JSONDecodeError as exc:
        # Save raw for forensics, return empty so the run continues.
        dbg = OUT.with_suffix(f".bad_batch.{int(time.time())}.txt")
        dbg.write_text(raw)
        print(f"     ⚠ JSON parse failed: {exc}; saved raw to {dbg.name}",
              file=sys.stderr, flush=True)
        return []

    verdicts = result.get("verdicts") or []
    # Re-map local row_index back to GLOBAL catalog index.
    for v in verdicts:
        local = v.get("row_index")
        if isinstance(local, int) and 0 <= local < len(rows_with_idx):
            v["global_row_index"] = rows_with_idx[local][0]
    return verdicts


def audit_file(filename: str, pdf_path: Path, rows_with_idx: list[tuple[int, dict]]) -> dict:
    """Audit ALL rows for one source file in batches of BATCH_SIZE."""
    pdf_b64 = _load_pdf_b64(pdf_path)
    print(f"  → {filename} ({len(rows_with_idx)} rows; PDF {pdf_path.stat().st_size:,} bytes)…",
          file=sys.stderr, flush=True)
    all_verdicts: list[dict] = []
    for start in range(0, len(rows_with_idx), BATCH_SIZE):
        batch = rows_with_idx[start:start + BATCH_SIZE]
        all_verdicts.extend(_audit_batch(filename, pdf_b64, batch))
    return {"verdicts": all_verdicts}


def main() -> None:
    cat = json.loads(CATALOG.read_text())
    products = cat.get("products") or cat
    by_file: dict[str, list[tuple[int, dict]]] = defaultdict(list)
    for i, p in enumerate(products):
        # source_files is a list (post-dedup); audit against each source.
        sf_list = p.get("source_files") or ([p["source_file"]] if p.get("source_file") else [])
        for sf in sf_list:
            by_file[sf].append((i, p))

    # Only audit files that actually exist on disk (xlsx files would need a
    # different code path; we focus on PDFs which are the prime suspects for
    # extraction errors).
    pdf_files = [(sf, SOURCE / sf) for sf in by_file if (SOURCE / sf).exists() and sf.lower().endswith(".pdf")]
    print(f"{len(by_file)} unique source files referenced; auditing {len(pdf_files)} PDFs",
          file=sys.stderr)

    audit: dict[str, Any] = {
        "audited_at": datetime.now(timezone.utc).isoformat(),
        "files": {},
        "mismatches": [],
    }

    for filename, pdf_path in pdf_files:
        idx_rows = by_file[filename]
        try:
            res = audit_file(filename, pdf_path, idx_rows)
        except Exception as exc:
            print(f"  ⚠ {filename} failed: {exc}", file=sys.stderr)
            audit["files"][filename] = {"error": str(exc)}
            continue

        verdicts = res.get("verdicts") or []
        audit["files"][filename] = {
            "rows_audited": len(idx_rows),
            "verdicts": verdicts,
        }
        for v in verdicts:
            if v.get("verdict") == "mismatch":
                audit["mismatches"].append({
                    "source_file": filename,
                    "global_row_index": v.get("global_row_index"),
                    "row_name": v.get("row_name"),
                    "fields": v.get("fields"),
                    "suggested_correction": v.get("suggested_correction"),
                    "confidence": v.get("confidence"),
                    "note": v.get("note"),
                })
        n_match = sum(1 for v in verdicts if v.get("verdict") == "match")
        n_mismatch = sum(1 for v in verdicts if v.get("verdict") == "mismatch")
        n_unver = sum(1 for v in verdicts if v.get("verdict") == "unverifiable")
        print(f"  {filename}: match={n_match}  mismatch={n_mismatch}  unverifiable={n_unver}",
              file=sys.stderr)

    OUT.write_text(json.dumps(audit, indent=2, ensure_ascii=False))
    print(
        f"\nWrote {OUT}\n"
        f"Total mismatches found: {len(audit['mismatches'])}",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
