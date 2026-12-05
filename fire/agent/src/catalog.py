"""Load and query the product catalog produced by scripts/normalize_catalog.py.

Search strategy is deliberately simple: tokenize, score products by overlap of
catalog tokens against query tokens. Good enough at this scale (~200 products)
and far easier to debug than embeddings. Returns a small ranked subset that
gets injected into the drafting prompt.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

DATA = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parents[1] / "data"))

_TOKEN = re.compile(r"[a-z0-9]+")

# Stopwords are deliberately *not* including units (kg, litre, gm, l) because
# capacity matching is the most discriminating signal in product search:
# "4 kg ABC" and "4 Kg Capacity ABC stored pressure" must collide.
_STOP = set(
    """the and for with from your you our are this that have has but not all any can will fire
       extinguisher type brand premium new design please thank thanks regards hi hello dear sir
       madam firefite price prices priced rate rates rs inr cost capacity ltd pvt
       limited inc co""".split()
)

# Normalize unit aliases so "kgs", "kg", "Kg" all collapse to "kg".
_UNIT_ALIAS = {
    "kgs": "kg", "kg": "kg",
    "gms": "gm", "gm": "gm", "g": "gm", "grams": "gm", "gram": "gm",
    "ltr": "litre", "ltrs": "litre", "ltrs.": "litre", "ltr.": "litre",
    "litre": "litre", "litres": "litre", "liter": "litre", "liters": "litre",
    "l": "litre",
    "ml": "ml",
}

# Splits adjacent number-and-unit tokens like "4kg" → "4 kg" before tokenization.
_NUM_UNIT = re.compile(r"(\d+(?:\.\d+)?)\s*([a-zA-Z]+)")


def tokens(s: str) -> list[str]:
    s = (s or "").lower()
    s = _NUM_UNIT.sub(r"\1 \2", s)
    out: list[str] = []
    for t in _TOKEN.findall(s):
        if t in _STOP:
            continue
        # Drop bare 1-letter words EXCEPT digits.
        if len(t) < 2 and not t.isdigit():
            continue
        out.append(_UNIT_ALIAS.get(t, t))
    return out


@dataclass
class Product:
    raw: dict

    @property
    def name(self) -> str:
        return self.raw.get("name", "") or ""

    @property
    def category(self) -> str:
        return self.raw.get("category", "") or ""

    @property
    def capacity(self) -> str:
        return self.raw.get("capacity", "") or ""

    @property
    def customer_price(self):
        return self.raw.get("customer_price_inr")

    @property
    def customer_variant_price(self):
        return self.raw.get("customer_price_inr_variant")

    @property
    def customer_variant_label(self) -> str:
        return self.raw.get("customer_price_variant_label", "") or ""

    @property
    def dealer_price(self):
        return self.raw.get("dealer_price_inr")

    @property
    def dealer_variant_price(self):
        return self.raw.get("dealer_price_inr_variant")

    @property
    def dealer_variant_label(self) -> str:
        return self.raw.get("dealer_price_variant_label", "") or ""

    @property
    def source_file(self) -> str:
        return self.raw.get("source_file", "")

    @property
    def haystack(self) -> str:
        return " ".join([
            self.name,
            self.category,
            self.capacity,
            self.raw.get("is_standard", "") or "",
            self.raw.get("notes", "") or "",
            self.raw.get("sku", "") or "",
        ])


class Catalog:
    def __init__(self, products: list[Product]):
        self.products = products
        self._tokens = [set(tokens(p.haystack)) for p in products]
        # Family is a product's identity, so derive it from name + category only.
        # haystack also carries notes, and notes routinely mention a sibling
        # family's variant price ("ABC Powder price 25000.00" on a DCP row).
        # _family_of returns "abc" on sight of that token, so those rows were
        # being typed as ABC, then losing 5.0 to the cross-category penalty on
        # any DCP query -- landing on exactly 0.0 and getting cut by the s > 0
        # filter. The priced 75 Kg DCP rows were invisible to "DCP 75 kg".
        self._families = [
            self._family_of(set(tokens(f"{p.name} {p.category or ''}")))
            for p in products
        ]

    @classmethod
    def load(cls, path: Path | None = None) -> "Catalog":
        path = path or DATA / "catalog.json"
        if not path.exists():
            print(f"[catalog] warning: {path} not found; starting with empty catalog")
            return cls([])
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls([Product(p) for p in data["products"]])

    # Cross-category penalty: tokens that strongly identify a product family.
    # If the QUERY contains one of these but the CANDIDATE row's category does
    # NOT, that row gets penalized — prevents "9 Kg ABC" from matching a
    # "DCP IS 13849" row just because they share words like "9 Kg" + "Fire".
    _FAMILY_TOKENS = {
        "abc": ("abc",),
        "sbc": ("sbc",),       # SBC powder is a different grade — must NOT match ABC
        "co2": ("co2", "carbon", "dioxide"),
        "dcp": ("dcp",),       # generic DCP without ABC/SBC qualifier
        "afff": ("afff", "foam", "mechanical"),
        "lithex": ("lith", "lithex", "lithium"),
        "clean_agent": ("hfc", "novec", "clean", "agent"),
        "water": ("water",),
        "aerosol": ("aerosol", "stat-x"),
    }

    def _family_of(self, tokens_set: set[str]) -> str | None:
        """Best-effort family detection from tokens. ABC and SBC are distinct."""
        if "abc" in tokens_set:
            return "abc"
        if "sbc" in tokens_set:
            return "sbc"
        for family, tokens_for in self._FAMILY_TOKENS.items():
            if family in ("abc", "sbc"):
                continue
            if any(t in tokens_set for t in tokens_for):
                return family
        return None

    def search(self, query: str, top_k: int = 10, *, audience: str | None = None) -> list[Product]:
        q = set(tokens(query))
        if not q:
            return []
        query_family = self._family_of(q)

        def audience_ok(p: Product) -> bool:
            if audience == "customer":
                return p.customer_price is not None
            return True

        scored: list[tuple[float, Product]] = []
        for tset, row_family, p in zip(self._tokens, self._families, self.products):
            if not audience_ok(p):
                continue
            overlap = len(q & tset)
            if overlap == 0:
                continue
            score = overlap
            if p.capacity:
                cap_tokens = set(tokens(p.capacity))
                if cap_tokens & q:
                    score += 2
            # CROSS-CATEGORY PENALTY: if the customer asked for a specific family
            # (ABC, CO2, AFFF, ...) and this row is a DIFFERENT family, big penalty.
            if query_family is not None:
                if row_family is not None and row_family != query_family:
                    score -= 5.0  # heavy — pushes mismatched-family rows below the cutoff
            # Strong dealer-tier preference for dealer audience.
            if audience == "dealer":
                if p.dealer_price is not None:
                    score += 1.5
                elif p.customer_price is not None:
                    score -= 0.5
            scored.append((score, p))
        scored.sort(key=lambda x: x[0], reverse=True)
        # After the penalty, any row with score <= 0 is almost certainly the
        # wrong family — drop them to avoid leaking into the prompt.
        return [p for s, p in scored[:top_k] if s > 0]

    def categories(self) -> list[str]:
        seen: dict[str, int] = {}
        for p in self.products:
            if p.category:
                seen[p.category] = seen.get(p.category, 0) + 1
        return sorted(seen, key=lambda k: -seen[k])
