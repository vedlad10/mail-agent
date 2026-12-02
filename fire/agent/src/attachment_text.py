"""Best-effort text extraction for customer attachments.

The model can read PDFs/images directly, but deterministic extracted text is
still useful for classifier gates, line-item extraction, and Excel/CSV BoQs.
"""
from __future__ import annotations

import csv
import io
from pathlib import Path


TEXT_MIME_TYPES = {
    "text/plain",
    "text/csv",
    "application/csv",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def _decode_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _limit(text: str, max_chars: int) -> str:
    text = "\n".join(line.rstrip() for line in (text or "").splitlines())
    text = "\n".join(line for line in text.splitlines() if line.strip())
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "\n...[attachment text truncated]"


def _extract_csv(data: bytes, *, max_chars: int) -> str:
    text = _decode_text(data)
    rows = []
    reader = csv.reader(io.StringIO(text))
    for idx, row in enumerate(reader):
        if idx >= 250:
            rows.append("...[csv rows truncated]")
            break
        rows.append("\t".join((cell or "").strip() for cell in row))
        if sum(len(r) for r in rows) > max_chars:
            break
    return _limit("\n".join(rows), max_chars)


def _extract_xlsx(data: bytes, *, max_chars: int) -> str:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    chunks: list[str] = []
    for ws in wb.worksheets[:6]:
        chunks.append(f"Sheet: {ws.title}")
        for idx, row in enumerate(ws.iter_rows(values_only=True)):
            if idx >= 250:
                chunks.append("...[sheet rows truncated]")
                break
            vals = ["" if cell is None else str(cell).strip() for cell in row]
            # Keep sparse BoQ rows readable without dumping a huge empty grid.
            while vals and vals[-1] == "":
                vals.pop()
            if vals:
                chunks.append("\t".join(vals))
            if sum(len(c) for c in chunks) > max_chars:
                return _limit("\n".join(chunks), max_chars)
    return _limit("\n".join(chunks), max_chars)


def _extract_pdf(data: bytes, *, max_chars: int) -> str:
    import pdfplumber

    chunks: list[str] = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page_no, page in enumerate(pdf.pages[:12], start=1):
            text = page.extract_text(x_tolerance=1, y_tolerance=3) or ""
            if text.strip():
                chunks.append(f"Page {page_no}\n{text.strip()}")
            if sum(len(c) for c in chunks) > max_chars:
                break
    return _limit("\n\n".join(chunks), max_chars)


def extract_attachment_text(
    *,
    filename: str,
    mime_type: str,
    data: bytes,
    max_chars: int = 12000,
) -> str | None:
    """Return extracted text for supported attachment types, else None."""
    name = (filename or "").lower()
    mime = (mime_type or "").lower()
    suffix = Path(name).suffix
    try:
        if mime == "application/pdf" or suffix == ".pdf":
            return _extract_pdf(data, max_chars=max_chars)
        if suffix == ".xlsx" or mime == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
            return _extract_xlsx(data, max_chars=max_chars)
        if suffix in (".csv", ".tsv", ".txt") or mime in TEXT_MIME_TYPES:
            return _extract_csv(data, max_chars=max_chars)
    except Exception as exc:
        return f"[attachment text extraction failed: {type(exc).__name__}: {exc}]"
    return None
