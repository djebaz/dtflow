"""Gallery and Analysis date filter text to UTC bounds (local calendar days, DST-aware)."""

import re
from datetime import UTC, date, datetime, time, timedelta

from dtflow.core.models import ValidationError

DATE_RANGE = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})\s*\.\.\s*(\d{4}-\d{2}-\d{2})\s*$")


def local_midnight(day: date) -> str:
    # A naive local wall time lets the OS apply the date-specific DST rule before normalization to UTC.
    return datetime.combine(day, time.min).astimezone().astimezone(UTC).isoformat()


def date_bounds(text: str) -> tuple[str | None, str | None]:
    value = text.strip()
    if not value or value.casefold() == "all time":
        return None, None
    today = datetime.now().astimezone().date()
    lowered = value.casefold()
    if lowered == "today":
        return local_midnight(today), local_midnight(today + timedelta(days=1))
    if lowered == "last 7 days":
        return local_midnight(today - timedelta(days=6)), local_midnight(today + timedelta(days=1))
    if lowered == "last 30 days":
        return local_midnight(today - timedelta(days=29)), local_midnight(today + timedelta(days=1))
    match = DATE_RANGE.match(value)
    try:
        if match:
            first = date.fromisoformat(match.group(1))
            last = date.fromisoformat(match.group(2))
            if last < first:
                raise ValueError
            return local_midnight(first), local_midnight(last + timedelta(days=1))
        single = date.fromisoformat(value)
        return local_midnight(single), local_midnight(single + timedelta(days=1))
    except ValueError as exc:
        raise ValidationError(
            "Date filter must be All time, Today, Last 7 days, Last 30 days, YYYY-MM-DD, or START..END."
        ) from exc
