from __future__ import annotations

import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo


IST = ZoneInfo("Asia/Kolkata")


def format_inr(value: float) -> str:
    sign = "−" if value < 0 else ""
    integer, fraction = f"{abs(value):.2f}".split(".")
    if len(integer) > 3:
        prefix = integer[:-3]
        first = len(prefix) % 2 or 2
        grouped = prefix[:first] + "".join("," + prefix[index:index + 2] for index in range(first, len(prefix), 2))
        integer = grouped + "," + integer[-3:]
    return f"{sign}₹{integer}.{fraction}"


def format_ist(value: object) -> str:
    if not value:
        return "—"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")
    except (TypeError, ValueError):
        return "—"


def same_number(actual: object, expected: float) -> bool:
    try:
        return math.isclose(float(actual), expected, rel_tol=0.0, abs_tol=1e-9)
    except (TypeError, ValueError):
        return False


def safe_float(value: object, default: float | None = None) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default
