"""Load and render refill / AMC rate sheets for the drafting prompt.

The ingester writes small JSON files next to the product catalog:
  - data/refill_rates.json
  - data/amc_rates.json

This module keeps the runtime side deliberately boring: read the JSON, score
rows by token overlap, and render only exact rates that the drafter may quote.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from catalog import DATA, tokens


def _enabled(kind: str) -> bool:
    raw = os.environ.get(f"ENABLE_{kind.upper()}_QUOTES")
    if raw is None:
        return True
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class ServiceRateBook:
    kind: str
    rows: list[dict]
    source: str = ""
    enabled: bool = True
    path: Path | None = None

    @classmethod
    def load(cls, kind: str, path: Path | None = None) -> "ServiceRateBook":
        path = path or DATA / f"{kind}_rates.json"
        enabled = _enabled(kind)
        if not enabled or not path.exists():
            return cls(kind=kind, rows=[], enabled=enabled, path=path)
        data = json.loads(path.read_text())
        return cls(
            kind=kind,
            rows=data.get("rows") or [],
            source=data.get("source", ""),
            enabled=enabled,
            path=path,
        )

    def search(self, query: str, top_k: int = 8) -> list[dict]:
        if not self.enabled or not self.rows:
            return []
        q = set(tokens(query))
        if not q:
            return []
        scored: list[tuple[int, dict]] = []
        for row in self.rows:
            hay = " ".join(str(v) for v in row.values() if v is not None)
            overlap = len(q & set(tokens(hay)))
            if overlap:
                scored.append((overlap, row))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [row for score, row in scored[:top_k] if score > 0]

    def render(self, rows: list[dict]) -> str:
        if not self.enabled:
            return f"({self.kind} quoting disabled by ENABLE_{self.kind.upper()}_QUOTES)"
        if not self.rows:
            return f"(no {self.kind} rate file found at {self.path})"
        if not rows:
            return f"(no matching {self.kind} rates in {self.source or self.path})"
        lines = []
        for row in rows:
            if self.kind == "refill":
                bits = [
                    str(row.get("type") or row.get("product_type") or "").strip(),
                    str(row.get("capacity") or "").strip(),
                ]
                rate = row.get("refill_charge_inr")
                if rate not in (None, ""):
                    bits.append(f"refill=Rs.{rate}")
            else:
                bits = [str(row.get("service_level") or "AMC").strip()]
                lo = row.get("fleet_size_min")
                hi = row.get("fleet_size_max")
                if lo not in (None, "") or hi not in (None, ""):
                    bits.append(f"fleet={lo or '?'}-{hi or '?'} units")
                rate = row.get("charge_per_unit_inr")
                if rate not in (None, ""):
                    bits.append(f"amc=Rs.{rate}/unit")
            if row.get("notes"):
                bits.append(f"notes={str(row['notes'])[:140]}")
            lines.append(" - " + " | ".join(b for b in bits if b))
        return "\n".join(lines)


def price_values(rows: list[dict]) -> set[int]:
    out: set[int] = set()
    for row in rows:
        for key in ("refill_charge_inr", "charge_per_unit_inr"):
            value = row.get(key)
            if value in (None, ""):
                continue
            try:
                out.add(int(float(str(value).replace(",", ""))))
            except ValueError:
                continue
    return out
