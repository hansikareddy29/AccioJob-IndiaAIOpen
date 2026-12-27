"""PII masking utilities for LLM prompts and application logs (M6)."""

from __future__ import annotations

import re
from typing import Optional

_PHONE_RE = re.compile(r"(?:\+?91[\s-]?)?[6-9]\d{9}\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def mask_pii(
    text: str,
    *,
    customer_name: Optional[str] = None,
    customer_phone: Optional[str] = None,
    customer_address: Optional[str] = None,
) -> tuple[str, dict[str, str]]:
    """Replace PII in `text` with reversible placeholders before sending to an LLM or log."""
    if not text:
        return text, {}

    mapping: dict[str, str] = {}
    masked = text

    if customer_phone and customer_phone in masked:
        mapping["[PHONE_1]"] = customer_phone
        masked = masked.replace(customer_phone, "[PHONE_1]")

    if customer_name and len(customer_name.strip()) > 2 and customer_name in masked:
        mapping["[NAME_1]"] = customer_name
        masked = masked.replace(customer_name, "[NAME_1]")

    if customer_address and len(customer_address.strip()) > 4 and customer_address in masked:
        mapping["[ADDR_1]"] = customer_address
        masked = masked.replace(customer_address, "[ADDR_1]")

    phone_idx = 2 if "[PHONE_1]" in mapping else 1
    for match in _PHONE_RE.findall(masked):
        placeholder = f"[PHONE_{phone_idx}]"
        mapping[placeholder] = match
        masked = masked.replace(match, placeholder, 1)
        phone_idx += 1

    email_idx = 1
    for match in _EMAIL_RE.findall(masked):
        placeholder = f"[EMAIL_{email_idx}]"
        mapping[placeholder] = match
        masked = masked.replace(match, placeholder, 1)
        email_idx += 1

    return masked, mapping


def mask_for_log(text: str) -> str:
    """One-way PII scrubbing for logs."""
    masked, _ = mask_pii(text)
    return masked
