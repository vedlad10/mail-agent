"""Deterministic post-generation validator for agent drafts.

The drafter prompt is strong but the LLM occasionally violates rules. This
module runs every drafted reply through programmatic checks BEFORE it gets
saved as a Gmail draft, catches invented prices/dates/names/certifications,
and either:
  - lets the agent regenerate ONCE with the issues fed back as feedback, or
  - labels the draft for explicit human review.

Checks are intentionally simple regex/string-match patterns so they're fast,
deterministic, and don't introduce new LLM hallucinations of their own.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field


# Known internal Bharati staff names that must NEVER appear in a customer-facing
# reply. The signature block uses "Sales Team" instead.
INTERNAL_STAFF_NAMES = {
    "geeta sawant", "vishakha parab", "nikita gaikwad", "gaurita sawant",
    "sonal lad", "vishakha madam", "geeta madam", "nikita madam", "gaurita madam",
}


# Phrases that violate the "cannot see attachments" rule.
ATTACHMENT_DENIAL_PATTERNS = [
    r"\b(attachment|attached file|attached document|po|boq|bill of quantit)[\w ,.]*\b(did not come through|was not received|is missing|is not visible|cannot view|unable to view|could not view|did not receive)\b",
    r"\b(?:please|kindly)\s+(?:re-)?send\b[^.]{0,80}\b(?:attachment|attached|copy|file|document|spreadsheet|pdf)\b",
    r"\b(?:we cannot|we are unable to|we could not)\s+(?:view|open|see|access)\b[^.]{0,30}\b(?:attached|attachment)\b",
]

# ISI-pending claims that are hallucinations unless catalog notes literally say so
PENDING_ISI_PATTERNS = [
    r"isi\s*(?:mark)?\s*(?:is\s*)?(?:currently\s*)?applied\s*for",
    r"isi\s*(?:mark)?\s*(?:is\s*)?(?:not\s*yet\s*)?confirmed",
    r"isi\s*(?:mark)?\s*(?:is\s*)?pending",
    r"isi\s*(?:certification|approval)\s*(?:is\s*)?(?:in\s*process|pending|underway)",
]


# --- Reviewer-correction guards (see docs/reviewer_corrections.md) ---

# R1: machine-register phrasings a human reviewer marked as "too AI".
AI_REGISTER_PATTERNS = [
    r"audience classification",
    r"(?:correct|appropriate)\s+pricing\s+tier",
    r"\bpending that confirmation\b",
    r"\bprices are as under\b",
    r"given the urgency indicated",
    r"to provide the correct quotation and product specification",
]

# R3 / R6: never disclose internal price-sheet state to a customer.
PRICE_SHEET_DISCLOSURE_PATTERNS = [
    r"price sheet i have at hand",
    r"not on (?:our|the)(?: current)?(?: customer)? price sheet",
    r"not on our standard price list",
    r"do not have\b[^.]{0,60}\bon our current[^.]{0,30}price sheet",
]

# That we price end-users and dealers differently is internal commercial
# information. An end-user told that dealers pay less will either claim to be
# one or feel over-charged, so the tier must be established by asking who the
# buyer is -- never by explaining why we are asking.
TIER_DISCLOSURE_PATTERNS = [
    # Lookbehinds keep tax/freight talk out of it: "GST rates differ by HSN
    # code" is a fact about tax, not a hint that we run two price books.
    r"(?<!gst )(?<!tax )(?<!duty )(?:our |the )?rates? "
    r"(?:differs?|vary|varies|are different|is different)\b",
    r"(?:our |the )?(?:prices?|pricing) (?:differs?|vary|varies|are different|is different)\b",
    r"\bdealer (?:rates?|pricing|prices?|discounts?)\b",
    r"\bend[- ]user (?:rates?|pricing|prices?)\b",
    r"\bdifferent (?:price |pricing )?tiers?\b",
    r"\b(?:two|different) (?:price|pricing) (?:levels?|structures?|tiers?)\b",
    r"\bdepending on (?:whether|if) you (?:are|buy)\b[^.]{0,40}\bdealer\b",
    r"\b(?:as per|depending on|based on) your category\b",
]

# R2: hard cap on questions asked back to the customer in one reply.
MAX_QUESTIONS = 2


# Regexes for specific dates that the agent may have invented.
# Matches things like "13-08-2024", "13/08/2024", "13 Aug 2024", "13-Aug-2024",
# "13th Aug 2024", "August 13, 2024", "13 November 2018".
_DATE_PATTERNS = [
    r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b",
    r"\b\d{1,2}\s*-?\s*(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s*-?\s*\d{2,4}\b",
    r"\b\d{1,2}(?:st|nd|rd|th)?\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{2,4}\b",
    r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},?\s+\d{2,4}\b",
]
_DATE_RE = re.compile("|".join(_DATE_PATTERNS), re.IGNORECASE)


# Regex for INR amounts.
_INR_RE = re.compile(r"\bRs\.?\s*([\d,]+)(?:\s*/-)?", re.IGNORECASE)


# Phrases that hint the draft is referring to a specific quote ref number.
_QUOTE_REF_RE = re.compile(r"\bBFE/QTN/FE/[\w/-]+", re.IGNORECASE)


@dataclass
class ValidationIssue:
    code: str
    severity: str  # "high" | "medium" | "low"
    message: str
    found: str = ""


@dataclass
class ValidationResult:
    issues: list[ValidationIssue] = field(default_factory=list)

    @property
    def has_high(self) -> bool:
        return any(i.severity == "high" for i in self.issues)

    @property
    def feedback_for_retry(self) -> str:
        """Return a human-readable summary the model can use to fix its draft."""
        if not self.issues:
            return ""
        parts = ["The draft you just produced violated these rules — please fix and try again:"]
        for i in self.issues:
            parts.append(f"  - [{i.severity.upper()}] ({i.code}) {i.message}"
                         + (f"  Offending text: {i.found!r}" if i.found else ""))
        return "\n".join(parts)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _parse_int_inr(s: str) -> int | None:
    try:
        return int(s.replace(",", "").strip())
    except Exception:
        return None


def validate(
    draft_body: str,
    *,
    classification: dict,
    catalog_hits: list,
    thread_text: str,
    quote_ref: str | None = None,
    quote_ref_in_db: bool = False,
    inquiry_quote_ref: str | None = None,
    allowed_prices: set[int] | None = None,
) -> ValidationResult:
    """Run all checks. Returns ValidationResult with any issues found.

    catalog_hits: the list of Product objects given to the drafter — used to
        verify any price quoted appears in this exact list.
    thread_text: full inquiry body + history (we'll search this for dates/refs
        the draft references).
    quote_ref: the reference assigned by the agent (e.g., BFE/QTN/FE/X-2627-AGT)
    quote_ref_in_db: True if the agent actually generated/stored this ref.
    inquiry_quote_ref: a prior quote reference extracted from the customer's
        message (e.g., for status_chase scenarios).
    """
    out = ValidationResult()
    if not draft_body:
        return out
    body_l = draft_body.lower()
    thread_l = (thread_text or "").lower()

    # 1. Internal staff names in customer-facing reply
    if classification.get("intent") not in ("internal_forward",):
        for name in INTERNAL_STAFF_NAMES:
            if name in body_l:
                out.issues.append(ValidationIssue(
                    code="internal_staff_name",
                    severity="high",
                    message=(f"Customer-facing draft mentions internal Bharati "
                             f"staff name '{name}'. Use 'Sales Team' instead."),
                    found=name,
                ))

    # 2. Attachment denial phrases
    for pat in ATTACHMENT_DENIAL_PATTERNS:
        m = re.search(pat, body_l, re.IGNORECASE)
        if m:
            out.issues.append(ValidationIssue(
                code="attachment_denial",
                severity="high",
                message=("Draft claims a customer attachment did not come through "
                         "/ is missing. We do not see attachments — never claim "
                         "they failed to arrive."),
                found=m.group(0)[:120],
            ))
            break

    # 3. Pending ISI-status fabrications
    catalog_notes_lower = " ".join((p.raw.get("notes", "") or "").lower() for p in catalog_hits)
    for pat in PENDING_ISI_PATTERNS:
        m = re.search(pat, body_l, re.IGNORECASE)
        if m:
            # Only allow if catalog row notes contain the same phrase
            phrase = m.group(0).lower()
            if phrase not in catalog_notes_lower:
                out.issues.append(ValidationIssue(
                    code="invented_isi_pending",
                    severity="high",
                    message=("Draft claims ISI marking is 'applied for' / 'pending' / "
                             "'not yet confirmed' but no catalog row's notes contain "
                             "that phrase. Either drop the caveat or quote it verbatim "
                             "from a catalog row."),
                    found=m.group(0),
                ))
                break

    # 4. Dates in draft that aren't in the inquiry
    for m in _DATE_RE.finditer(draft_body):
        date_str = m.group(0)
        # Skip "30 days" / "30-day validity" — they're durations, not dates.
        if re.search(r"\b\d+\s*(?:day|month|year)s?\b", date_str, re.IGNORECASE):
            continue
        if date_str.lower() not in thread_l:
            out.issues.append(ValidationIssue(
                code="invented_date",
                severity="high",
                message=(f"Draft references a specific date '{date_str}' that "
                         "does not appear in the customer's email or thread "
                         "history. Either quote a date verbatim from the thread "
                         "or remove the reference."),
                found=date_str,
            ))
            break  # one is enough to trigger retry

    # 5. INR amounts in draft must appear among catalog-hit prices
    catalog_prices = set()
    for p in catalog_hits:
        variant_values = (
            p.raw.get("customer_price_inr_variant"),
            p.raw.get("dealer_price_inr_variant"),
        )
        for v in (p.customer_price, p.dealer_price, *variant_values):
            if v is not None:
                catalog_prices.add(int(v))
    if allowed_prices:
        catalog_prices.update(allowed_prices)

    found_amounts = []
    for m in _INR_RE.finditer(draft_body):
        amt = _parse_int_inr(m.group(1))
        if amt is None or amt < 100:
            continue  # skip small numbers (e.g., GST percentages)
        found_amounts.append((amt, m.group(0)))

    # Allow amounts that match catalog OR that appear in the thread context
    for amt, snippet in found_amounts:
        if amt in catalog_prices:
            continue
        # Some prices come from sub-items (line totals = qty * unit). Allow
        # multiples of catalog prices up to 10000 nos to handle "Rs.13,200" =
        # "Rs.2,200 × 6" without false-positive.
        is_multiple = any(
            amt % cp == 0 and 1 <= amt // cp <= 10000
            for cp in catalog_prices if cp > 0
        )
        if is_multiple:
            continue
        # Allow if amount appears verbatim in the thread (customer cited their
        # own existing rate, or a target budget)
        if str(amt) in thread_text or f"{amt:,}" in thread_text:
            continue
        out.issues.append(ValidationIssue(
            code="invented_price",
            severity="high",
            message=(f"Draft quotes an INR amount '{snippet}' that does not match "
                     "any catalog row price (or any line total / multiple thereof) "
                     "and is not present in the customer's email."),
            found=snippet,
        ))
        break  # one is enough to trigger retry

    # 6. Quote ref consistency
    for m in _QUOTE_REF_RE.finditer(draft_body):
        ref_in_draft = m.group(0)
        # If the draft cites a quote ref, it must be:
        #   - the one we generated for this reply (quote_ref), OR
        #   - a prior ref the customer mentioned (inquiry_quote_ref)
        ok_refs = []
        if quote_ref:
            ok_refs.append(quote_ref)
        if inquiry_quote_ref:
            ok_refs.append(inquiry_quote_ref)
        if not any(_norm(ref_in_draft) == _norm(r) for r in ok_refs):
            out.issues.append(ValidationIssue(
                code="invented_quote_ref",
                severity="high",
                message=(f"Draft references quote ref '{ref_in_draft}' which is "
                         "neither the freshly-generated reference nor one cited "
                         "by the customer. Drop or replace the reference."),
                found=ref_in_draft,
            ))
            break

    # 7. Machine-register phrasing (reviewer note: "too AI — need to humanise it")
    for pat in AI_REGISTER_PATTERNS:
        m = re.search(pat, body_l, re.IGNORECASE)
        if m:
            out.issues.append(ValidationIssue(
                code="ai_register",
                severity="medium",
                message=("Draft uses machine-sounding phrasing the reviewer has "
                         "flagged before. Rewrite in plain Indian B2B register "
                         "(DRAFT_SYS R1)."),
                found=m.group(0)[:120],
            ))
            break

    # 8. Internal price-sheet state leaking into a customer-facing reply
    if classification.get("intent") not in ("internal_forward",):
        for pat in PRICE_SHEET_DISCLOSURE_PATTERNS:
            m = re.search(pat, body_l, re.IGNORECASE)
            if m:
                out.issues.append(ValidationIssue(
                    code="price_sheet_disclosure",
                    severity="medium",
                    message=("Draft tells the customer an item is missing from our "
                             "price sheet. Say we are confirming the rate and will "
                             "revert within 1 working day (DRAFT_SYS R3/R6)."),
                    found=m.group(0)[:120],
                ))
                break

    # 8b. Two-tier pricing structure disclosed to the buyer. Dealers who have
    # already identified themselves have raised the subject, so the check only
    # guards replies to everyone else.
    if classification.get("audience") != "dealer" and \
            classification.get("intent") not in ("internal_forward",):
        for pat in TIER_DISCLOSURE_PATTERNS:
            m = re.search(pat, body_l, re.IGNORECASE)
            if m:
                out.issues.append(ValidationIssue(
                    code="tier_disclosure",
                    severity="high",
                    message=("Draft reveals that end-user and dealer rates differ. "
                             "That is internal commercial information. Ask for the "
                             "company name / GSTIN and whether the material is for "
                             "their own premises or onward supply, without saying "
                             "why (DRAFT_SYS pricing rules)."),
                    found=m.group(0)[:120],
                ))
                break

    # 9. Too many questions back to the customer
    n_q = draft_body.count("?")
    if n_q > MAX_QUESTIONS:
        out.issues.append(ValidationIssue(
            code="too_many_questions",
            severity="medium",
            message=(f"Draft asks {n_q} questions; the cap is {MAX_QUESTIONS}. "
                     "Drop anything derivable from the email, the attachment text "
                     "or the customer records (DRAFT_SYS R2)."),
            found=f"{n_q} question marks",
        ))

    return out
