"""Ingest refill rates and AMC tariffs (when Bharati provides them).

Refilling is a huge fraction of inbox traffic that the agent currently can't
quote on. Same for AMC. This script lets Bharati hand us a rate sheet and
plugs the data into a JSON the agent reads alongside the catalog.

Usage:
  .venv/bin/python scripts/ingest_refill_amc.py refill data/refill_rates.csv
  .venv/bin/python scripts/ingest_refill_amc.py amc    data/amc_tariffs.csv

CSV format for refill (columns):
  type, capacity, refill_charge_inr, notes
A template is provided at data/refill_rates_template.csv.

CSV format for AMC (columns):
  service_level, fleet_size_min, fleet_size_max, charge_per_unit_inr, notes
e.g.
  basic,    1,   50,  150,  Annual visit + pressure check + topup as needed
  premium, 51, 200,  120,  Quarterly visits
"""
from __future__ import annotations

import csv
import json
import os
import sys
from pathlib import Path

DATA = Path(os.environ.get("DATA_DIR", "/Users/arnav/Downloads/fire/agent/data"))


def parse_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows = []
        for row in reader:
            row = {k.strip().lower(): (v.strip() if isinstance(v, str) else v)
                   for k, v in row.items() if k}
            # Drop fully-empty rows.
            if not any(row.values()):
                continue
            # Normalize numeric fields where applicable.
            for k in ("refill_charge_inr", "charge_per_unit_inr",
                      "fleet_size_min", "fleet_size_max"):
                if k in row and row[k]:
                    s = str(row[k]).replace(",", "").replace("Rs.", "").strip()
                    try:
                        row[k] = float(s) if "." in s else int(s)
                    except ValueError:
                        pass
            rows.append(row)
        return rows


def main() -> None:
    if len(sys.argv) < 3 or sys.argv[1] not in ("refill", "amc"):
        print(__doc__)
        sys.exit(1)
    kind = sys.argv[1]
    src = Path(sys.argv[2])
    if not src.exists():
        raise SystemExit(f"File not found: {src}")
    rows = parse_csv(src)
    if not rows:
        raise SystemExit("Parsed 0 rows.")

    out_path = DATA / f"{kind}_rates.json"
    out_path.write_text(json.dumps({"rows": rows, "source": src.name}, indent=2,
                                   ensure_ascii=False))
    print(f"Wrote {out_path} with {len(rows)} rows.", file=sys.stderr)
    print(f"Add this to .env if not already there: ENABLE_{kind.upper()}_QUOTES=1",
          file=sys.stderr)


if __name__ == "__main__":
    main()
