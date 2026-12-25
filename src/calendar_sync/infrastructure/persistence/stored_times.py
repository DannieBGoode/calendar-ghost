"""Times as SQLite rows keep them."""

from __future__ import annotations

from datetime import datetime


def optional_time(value: object) -> datetime | None:
    return None if value is None else datetime.fromisoformat(str(value))
