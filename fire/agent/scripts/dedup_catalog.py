"""Dedup the catalog and tighten certification claims.

Reads data/catalog.json (the messy 222-product output of normalize_catalog.py)
and writes a canonical, deduped catalog with stricter certification handling.

Approach: send the entire catalog to Claude with explicit dedup + cert rules.
Output schema retains the original fields used by src/catalog.py (so search
works unchanged) but adds:
  - canonical_id: stable id used to detect dedup hits
  - certifications_explicit: list of certs that appear LITERALLY in source notes
                             (e.g., 'ISI Marked', 'CE Approved'). Empty list if
                             the source row didn't say.
  - source_files: which input files this canonical row came from

Backup of the input catalog is saved as catalog_v1.json before overwriting.
"""
from __future__ import annotations

import json
import os
import sys
import textwrap
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm import complete_json  # noqa: E402

DATA = Path(os.environ.get("DATA_DIR", "/Users/arnav/Downloads/fire/agent/data"))
SRC = DATA / "catalog.json"
OUT = DATA / "catalog.json"
BACKUP = DATA / "catalog_v1.json"


SYSTEM = textwrap.dedent("""
    You receive the existing product catalog of Bharati Fire Engineers (a fire
    safety equipment manufacturer in Mumbai, India). The catalog was extracted
    from 7 different price lists (customer + dealer + IS 15683 + Lith-Ex + FDSS
    + Aerosol + Lithex). Many rows are DUPLICATES of the same physical SKU
    appearing in multiple source files.

    Your task: produce ONE canonical row per physical SKU, merging prices from
    different source files into the same record, AND tighten certification
    claims so we never overstate what the source actually says.

    Return JSON:
      {
        "products": [
          {
            "canonical_id": "string — short stable id, e.g. 'FF-ABC-SP-4KG-IS15683-2006'",
            "name": "string — clean product name without source-file artefacts",
            "category": "string — short canonical category, e.g. 'ABC Stored Pressure'",
            "is_standard": "string|null — only if source row explicitly cites a standard",
            "capacity": "string|null — normalized form e.g. '4 Kg', '9 Ltr', '2 Kg'",
            "customer_price_inr": number|null,
            "customer_price_inr_variant": number|null,  // e.g. 'MAP 90%' premium variant
            "customer_price_variant_label": "string|null — what the variant is",
            "dealer_price_inr": number|null,
            "regional_prices": object|null,
            "fire_rating": "string|null",
            "temperature_range": "string|null",
            "certifications_explicit": ["string"],   // only certs LITERALLY in source notes
            "notes": "string|null — short, factual",
            "source_files": ["string"]
          }
        ]
      }

    DEDUP RULES:
      - Two rows are the same SKU if they share: product family (ABC stored
        pressure / CO2 / DCP / Lith-Ex / etc), capacity (e.g. '4 Kg'), AND
        standard (IS 15683:2006 vs IS 15683:2018 vs IS 10204 etc). Different
        standards = different SKUs (don't merge).
      - When merging, the dealer_price_inr from the dealer file goes onto the
        merged row alongside the customer_price_inr from the customer file.
      - If two source rows give DIFFERENT customer prices for the same merged
        SKU, keep the one from the most-recent / customer-facing file and put
        the other in `notes` so a human can reconcile.
      - 'FIRE FITE Brand' and 'FIRE FITE Premium' wording differ across files;
        if everything else matches (family + capacity + standard), they are the
        same SKU.

    CERTIFICATION RULES (HARD):
      - certifications_explicit is a list. Only include a string if the source
        row's name OR notes contain that exact certification verbatim.
        Examples: 'ISI Marked', 'CE Approved', 'IS 15683:2006', 'IS:14609'.
      - DO NOT infer 'ISI Marked' from a row that doesn't say so — even if a
        sibling capacity in the same file does.
      - DO NOT add 'ISI Marked' to is_standard. is_standard is the IS spec the
        product claims to comply with (IS 15683:2006). 'ISI Marked' goes in
        certifications_explicit only.

    OUTPUT QUALITY:
      - Drop rows that are entirely empty / signature-only / contact-info rows.
      - Preserve all real SKUs even if you have to keep them as separate
        records because they have different standards.
      - Ensure capacities are normalized: '500 gms' / '500 Gms' → '500 gm';
        '9 ltr' / '9 Ltr' / '9 Litres' → '9 Ltr'; '1 Kg' / '1 KG' → '1 Kg'.
      - Names should be clean and human-readable but unambiguous.
""").strip()


def _slim_for_dedup(p: dict) -> dict:
    """Keep just the fields that matter for dedup. Drops verbose fields like
    long notes/regional_prices that bloat the prompt without helping merge."""
    out = {}
    for k in (
        "name", "category", "is_standard", "capacity",
        "customer_price_inr", "dealer_price_inr",
        "source_file",
    ):
        v = p.get(k)
        if v not in (None, "", [], {}):
            out[k] = v
    # Compact notes: keep only first 80 chars (often "ISI Mark and CE Approved...").
    if p.get("notes"):
        out["notes"] = (p["notes"] or "")[:80]
    return out


def _norm_cat(c: str | None) -> str:
    """Normalize category name so cross-file duplicates collide.
       'ABC Stored Pressure' ~= 'ABC Stored Pressure Fire Extinguisher'."""
    s = (c or "").lower()
    for tok in (" fire extinguisher", " extinguisher", " type"):
        s = s.replace(tok, "")
    return " ".join(s.split())


def _dedup_batch(model: str, batch: list[dict], batch_label: str) -> list[dict]:
    body = json.dumps(batch, ensure_ascii=False, separators=(",", ":"))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from llm import client  # noqa: E402

    sys_text = SYSTEM + "\n\nReturn ONLY valid JSON. No prose, no markdown fences."
    prompt = f"Catalog batch ({batch_label}):\n\n{body}"
    print(f"  → batch {batch_label}: {len(batch)} input rows, prompt {len(prompt):,} chars",
          file=sys.stderr, flush=True)

    full_text: list[str] = []
    chars_seen = 0
    t_start = time.monotonic()
    last_print = t_start
    with client().messages.stream(
        model=model,
        max_tokens=8192,  # well under the streaming-required threshold; safe
        temperature=0,
        system=sys_text,
        messages=[{"role": "user", "content": prompt}],
    ) as stream:
        for chunk in stream.text_stream:
            full_text.append(chunk)
            chars_seen += len(chunk)
            now = time.monotonic()
            if now - last_print > 5.0:
                print(f"     …{chars_seen:,} chars in {now - t_start:.1f}s",
                      file=sys.stderr, flush=True)
                last_print = now

    raw = "".join(full_text).strip()
    if raw and raw[0] not in "{[":
        i = raw.find("{")
        j = raw.rfind("}")
        if i != -1 and j != -1 and j > i:
            raw = raw[i : j + 1]
    try:
        result = json.loads(raw)
    except json.JSONDecodeError as exc:
        # Save partial output for forensics, but DO NOT stop the whole run.
        dbg = OUT.with_suffix(f".batch_{batch_label}.raw.txt")
        dbg.write_text(raw)
        print(f"     ⚠ batch {batch_label} JSON parse failed: {exc}; saved raw to {dbg}",
              file=sys.stderr, flush=True)
        return batch  # fall back to passing the input through unchanged

    out = result.get("products") if isinstance(result, dict) else result
    if not isinstance(out, list):
        print(f"     ⚠ batch {batch_label} returned non-list; passing through",
              file=sys.stderr, flush=True)
        return batch
    print(f"     ✓ batch {batch_label}: {len(batch)} → {len(out)}", file=sys.stderr, flush=True)
    return out


def main() -> None:
    raw = json.loads(SRC.read_text())
    products = raw.get("products") or raw
    n_in = len(products)

    if not BACKUP.exists():
        BACKUP.write_text(SRC.read_text())
        print(f"backup: wrote {BACKUP} ({n_in} products)", file=sys.stderr)

    slim = [_slim_for_dedup(p) for p in products]

    # Group by normalized category. Cross-file duplicates land in the same group.
    groups: dict[str, list[dict]] = {}
    for p in slim:
        groups.setdefault(_norm_cat(p.get("category")), []).append(p)
    print(f"{n_in} input products → {len(groups)} normalized category groups",
          file=sys.stderr, flush=True)

    model = os.environ.get("CLAUDE_DEDUP_MODEL", "claude-sonnet-4-6")
    canonical: list[dict] = []
    for label, batch in sorted(groups.items()):
        if not batch:
            continue
        if len(batch) == 1:
            # Nothing to dedup — but still send so cert tightening happens.
            pass
        merged = _dedup_batch(model, batch, label or "uncategorized")
        canonical.extend(merged)

    OUT.write_text(json.dumps({"products": canonical}, indent=2, ensure_ascii=False))
    print(
        f"wrote {OUT} — {len(canonical)} canonical products from {n_in} raw rows",
        file=sys.stderr, flush=True,
    )


if __name__ == "__main__":
    main()
