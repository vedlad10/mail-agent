"""Company literature to attach alongside a draft, gated by audience.

Files in data/collateral/customer/ and data/collateral/dealer/ are picked up
automatically. Dealer material never crosses into customer/unknown replies;
unknown sales enquiries receive the public customer catalogue as the safe
default.
"""
from __future__ import annotations

import os
from pathlib import Path

import application_guide

DATA = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parents[1] / "data"))
COLLATERAL_DIR = DATA / "collateral"

_MIME_BY_SUFFIX = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}

CATALOGUE_INTENTS = {
    "quotation",
    "product_info",
    "availability",
    "specs",
    "order_confirmation",
    "wrong_product",
    "introduction",
}


def _audience_dir_files(audience: str) -> list[tuple[str, bytes, str]]:
    d = COLLATERAL_DIR / audience
    if not d.is_dir():
        return []
    out: list[tuple[str, bytes, str]] = []
    for f in sorted(d.iterdir()):
        if not f.is_file():
            continue
        mime = _MIME_BY_SUFFIX.get(f.suffix.lower())
        if not mime:
            continue
        out.append((f.name, f.read_bytes(), mime))
    return out


def catalogue_for(*, audience: str, intent: str | None) -> list[tuple[str, bytes, str]]:
    """Return the appropriate price catalogue for a sales reply.

    Unknown audiences deliberately fall back to the customer catalogue. The
    dealer catalogue is confidential and is returned only when classification
    explicitly says dealer.
    """
    if (intent or "").lower() not in CATALOGUE_INTENTS:
        return []
    tier = "dealer" if audience == "dealer" else "customer"
    return _audience_dir_files(tier)


def catalogue_names_for(*, audience: str, intent: str | None) -> list[str]:
    """Filename-only version for the control-panel preview."""
    if (intent or "").lower() not in CATALOGUE_INTENTS:
        return []
    tier = "dealer" if audience == "dealer" else "customer"
    d = COLLATERAL_DIR / tier
    if not d.is_dir():
        return []
    return [
        f.name for f in sorted(d.iterdir())
        if f.is_file() and f.suffix.lower() in _MIME_BY_SUFFIX
    ]


def select_for(
    *,
    audience: str,
    intent: str | None,
    guide_relevant: bool,
) -> list[tuple[str, bytes, str]]:
    """Return [(filename, bytes, mime_type), ...] to attach to this draft.

    guide_relevant is computed once by the caller (agent.draft() already runs
    this same check to decide whether to inject the guide text into the
    prompt) so it isn't recomputed here.
    """
    attachments = catalogue_for(audience=audience, intent=intent)
    if guide_relevant:
        attachments.append((
            application_guide.guide_filename(),
            application_guide.guide_bytes(),
            "application/pdf",
        ))
    return attachments
