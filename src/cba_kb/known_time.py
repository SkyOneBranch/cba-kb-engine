"""UTC cutoffs for evidence that was available at a historical instant."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import re


def known_instant(value: object) -> datetime | None:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})", value,
    ):
        return None
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return instant.astimezone(timezone.utc) if instant.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class HistoricalCutoff:
    instant: datetime
    inclusive: bool

    @property
    def label(self) -> str:
        return self.instant.isoformat().replace("+00:00", "Z")

    def includes(self, value: object) -> bool:
        known = known_instant(value)
        return known is not None and (known < self.instant or (self.inclusive and known == self.instant))


def parse_as_of(value: object) -> HistoricalCutoff:
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            end = date.fromisoformat(value) + timedelta(days=1)
            return HistoricalCutoff(datetime.combine(end, time.min, timezone.utc), False)
        except (ValueError, OverflowError):
            pass
    instant = known_instant(value)
    if instant is None:
        raise ValueError("INVALID_AS_OF")
    return HistoricalCutoff(instant, True)
