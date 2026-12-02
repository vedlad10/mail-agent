"""Fire-extinguisher selection guide (data/collateral/shared/product_application_guide.pdf).

Reads it once, decides when a customer's message would actually benefit from
it, and exposes its text (for the draft prompt) and bytes (to attach).

The guide covers product SELECTION for standard portable/modular units --
"what type covers what risk" -- and carries no pricing. It is only useful to
a customer who hasn't yet said what TYPE they want; if they already named one
(ABC, CO2, foam, etc.) it would just be noise.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

DATA = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parents[1] / "data"))
GUIDE_PATH = DATA / "collateral" / "shared" / "product_application_guide.pdf"
GUIDE_ATTACH_NAME = "Bharati_Fire_Extinguisher_Selection_Guide.pdf"

_RELEVANT_INTENTS = {"product_info", "quotation", "availability", "specs"}

# If the customer already named one of these, they know the type they want.
_KNOWN_TYPE_RE = re.compile(
    r"\b(?:abc|map[\s-]?90|co2|carbon\s*dioxide|dcp|\bbc\b|sbc|afff|mechanical\s*foam|"
    r"clean\s*agent|hfc|novec|lith[\s-]?ex|lithium|modular|ceiling\s*(?:type|mounted)?|"
    r"trolley|water\s*(?:co2|stored)?)\b",
    re.IGNORECASE,
)

_bytes: bytes | None = None
_text: str | None = None


def _load() -> None:
    global _bytes, _text
    if _bytes is not None:
        return
    if not GUIDE_PATH.exists():
        _bytes, _text = b"", ""
        return
    _bytes = GUIDE_PATH.read_bytes()
    from attachment_text import extract_attachment_text
    _text = extract_attachment_text(
        filename=GUIDE_PATH.name, mime_type="application/pdf", data=_bytes, max_chars=8000,
    ) or ""


def is_relevant(
    inp,
    classification: dict,
    *,
    attachment_dependent: bool,
    technical_prequote: bool,
) -> bool:
    """True when the customer needs help choosing a TYPE, not just a price."""
    _load()
    if not _bytes:
        return False
    intent = (classification.get("intent") or "").lower()
    if intent not in _RELEVANT_INTENTS:
        return False
    # Attachment-dependent / technical-prequote requests are handled by a
    # human before any product recommendation -- see agent.py's safety flags.
    if attachment_dependent or technical_prequote:
        return False
    named = " ".join(classification.get("products_mentioned") or [])
    haystack = f"{named} {inp.subject} {inp.body or ''}"
    return not _KNOWN_TYPE_RE.search(haystack)


def guidance_text() -> str:
    _load()
    return _text


def guide_bytes() -> bytes:
    _load()
    return _bytes


def guide_filename() -> str:
    return GUIDE_ATTACH_NAME
