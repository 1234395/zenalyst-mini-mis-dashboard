from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from difflib import SequenceMatcher
from typing import Any

DATE_FORMATS = (
    "%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y", "%d-%b-%y", "%d-%b-%Y",
    "%d %b %Y", "%Y-%m-%d", "%Y/%m/%d", "%d/%m/%y", "%d-%m-%y",
)


def clean_text(value: Any) -> str:
    text = "" if value is None else str(value)
    text = text.lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def compact_text(value: Any) -> str:
    return clean_text(value).replace(" ", "")


def parse_date(value: Any) -> date | None:
    if value is None:
        return None
    text = str(value).strip().strip('"')
    if not text:
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    # Last-resort ISO datetime parsing. Day-first formats are handled above.
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def date_text(value: date | None) -> str | None:
    return value.isoformat() if value else None


def parse_money(value: Any) -> Decimal:
    if value is None:
        return Decimal("0.00")
    text = str(value).strip().replace("₹", "").replace("INR", "").strip()
    if not text or text in {"-", "—", "–"}:
        return Decimal("0.00")
    negative = text.startswith("(") and text.endswith(")")
    text = text.strip("() ").replace(",", "").replace(" ", "")
    text = re.sub(r"[^0-9.\-]", "", text)
    try:
        number = Decimal(text or "0")
    except InvalidOperation:
        return Decimal("0.00")
    if negative:
        number = -abs(number)
    return number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def money_float(value: Decimal | int | float | str) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def similarity(left: Any, right: Any) -> float:
    a, b = clean_text(left), clean_text(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    # Token overlap complements edit-distance for reordered / abbreviated names.
    at, bt = set(a.split()), set(b.split())
    overlap = len(at & bt) / max(1, len(at | bt))
    seq = SequenceMatcher(None, a, b).ratio()
    return max(seq, 0.65 * overlap + 0.35 * seq)


def reference_tokens(value: Any) -> set[str]:
    text = str(value or "").upper()
    # Preserve useful alpha-numeric references, while dropping generic narration words.
    tokens = re.findall(r"[A-Z]{1,8}[-/]?\d{2,}[A-Z0-9/-]*|\d{4,}", text)
    return {re.sub(r"[^A-Z0-9]", "", token) for token in tokens if token}


def reference_present(reference: Any, haystack: Any) -> bool:
    ref = compact_text(reference)
    target = compact_text(haystack)
    if not ref or not target:
        return False
    if ref in target:
        return True
    # Reference like INV-2113 may be narrated as "Inv 2113".
    digits = re.sub(r"\D", "", str(reference or ""))
    return len(digits) >= 3 and digits in target


def month_key(value: date | None) -> str | None:
    return value.strftime("%Y-%m") if value else None
