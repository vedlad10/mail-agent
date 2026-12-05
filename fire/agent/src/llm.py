"""Thin wrapper around the Anthropic Claude SDK.

Centralizes:
  - client construction (reads ANTHROPIC_API_KEY from env)
  - default model selection
  - retry-with-backoff for transient errors (rate limits, 5xx, network)
  - a `complete_json` helper that asks the model for strict JSON output

Keeping this in one place means migration between models or providers later
touches one file rather than every prompt site.
"""
from __future__ import annotations

import inspect
import json
import os
import random
import re
import time
from typing import Any

import anthropic
from anthropic import Anthropic
from dotenv import load_dotenv

load_dotenv()

# Latest Claude as of 2026-04: Opus 4.7 for hard tasks, Sonnet 4.6 for everything else.
DEFAULT_MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-4-6")
HEAVY_MODEL = os.environ.get("CLAUDE_HEAVY_MODEL", "claude-opus-4-7")

# temperature/top_p/top_k are fully removed on these models -- sending any of
# them, even the default, is a 400. Prompting replaces sampling-param control
# on this tier, so complete_text() must omit the field entirely rather than
# pass a value.
_NO_SAMPLING_PARAMS_MODELS = {
    "claude-opus-4-7", "claude-opus-4-8", "claude-opus-5",
    "claude-fable-5", "claude-mythos-5",
}

_SDK_ACCEPTS_TEMPERATURE = "temperature" in inspect.signature(anthropic.resources.Messages.create).parameters
_client: Anthropic | None = None


def client() -> Anthropic:
    global _client
    if _client is None:
        _client = Anthropic()  # picks up ANTHROPIC_API_KEY
    return _client


_RETRYABLE = (
    anthropic.RateLimitError,
    anthropic.APIConnectionError,
    anthropic.APITimeoutError,
    anthropic.InternalServerError,
)


def _with_retry(fn, *, max_retries: int = 4, base_delay: float = 1.0):
    """Exponential backoff with jitter for transient API errors."""
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            return fn()
        except _RETRYABLE as exc:
            last_exc = exc
            if attempt == max_retries:
                break
            delay = base_delay * (2 ** attempt) + random.uniform(0, 0.5)
            time.sleep(delay)
    raise last_exc  # type: ignore[misc]


def _build_user_content(prompt: str, documents: list[dict] | None = None) -> list[dict]:
    """Build the message content list for a user message.

    documents: list of {"filename","mime_type","bytes"} entries. Supported MIME:
        - application/pdf      → sent as a 'document' content block (Claude reads PDF)
        - image/png|jpeg|gif|webp → sent as 'image' content block
    Anything else is skipped. Per-attachment hard size cap of 8 MiB to keep
    requests bounded.
    """
    import base64 as _b64
    parts: list[dict] = []
    for d in documents or []:
        mime = (d.get("mime_type") or "").lower()
        raw = d.get("bytes") or b""
        if not raw or len(raw) > 8 * 1024 * 1024:
            continue
        b64 = _b64.standard_b64encode(raw).decode()
        if mime == "application/pdf":
            parts.append({
                "type": "document",
                "source": {"type": "base64", "media_type": mime, "data": b64},
                "title": d.get("filename") or "attachment.pdf",
            })
        elif mime in ("image/png", "image/jpeg", "image/gif", "image/webp"):
            parts.append({
                "type": "image",
                "source": {"type": "base64", "media_type": mime, "data": b64},
            })
        # else: skip silently (Excel, etc. — not supported by Claude vision).
    parts.append({"type": "text", "text": prompt})
    return parts


def complete_text(
    prompt: str,
    *,
    system: str | None = None,
    model: str = DEFAULT_MODEL,
    max_tokens: int = 4096,
    temperature: float = 0.0,
    documents: list[dict] | None = None,
) -> str:
    user_content = _build_user_content(prompt, documents)
    kwargs: dict = dict(
        model=model,
        max_tokens=max_tokens,
        system=system or "",
        messages=[{"role": "user", "content": user_content}],
    )
    if _SDK_ACCEPTS_TEMPERATURE and model not in _NO_SAMPLING_PARAMS_MODELS:
        kwargs["temperature"] = temperature

    # Streaming is required for large max_tokens; otherwise normal call.
    if max_tokens >= 16000:
        def _stream():
            with client().messages.stream(**kwargs) as stream:
                return "".join(stream.text_stream)
        return _with_retry(_stream)

    def _create():
        msg = client().messages.create(**kwargs)
        parts = [b.text for b in msg.content if getattr(b, "type", None) == "text"]
        return "".join(parts)
    return _with_retry(_create)


_FENCE = re.compile(r"```(?:json)?\s*\n?(.*?)\n?```", re.DOTALL)


def complete_json(
    prompt: str,
    *,
    system: str | None = None,
    model: str = DEFAULT_MODEL,
    max_tokens: int = 8192,
    retries: int = 2,
    documents: list[dict] | None = None,
) -> Any:
    """Ask the model for JSON. Strips ``` fences and parses. Retries on parse failure."""
    sys_prompt = (system or "") + (
        "\n\nReturn ONLY valid JSON. No prose, no commentary, no markdown fences."
    )
    last_err: Exception | None = None
    last_raw = ""
    for attempt in range(retries + 1):
        raw = complete_text(prompt, system=sys_prompt, model=model,
                            max_tokens=max_tokens, documents=documents)
        last_raw = raw
        s = raw.strip()
        m = _FENCE.search(s)
        if m:
            s = m.group(1).strip()
        # Trim to outermost JSON object/array if there's leading/trailing prose.
        if s and s[0] not in "{[":
            for opener, closer in (("{", "}"), ("[", "]")):
                i = s.find(opener)
                j = s.rfind(closer)
                if i != -1 and j != -1 and j > i:
                    s = s[i : j + 1]
                    break
        try:
            return json.loads(s)
        except json.JSONDecodeError as e:
            last_err = e
            continue
    snippet = (last_raw[:300] + "…") if len(last_raw) > 300 else last_raw
    raise ValueError(f"complete_json failed after {retries+1} tries: {last_err}\nRaw response: {snippet!r}")
