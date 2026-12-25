"""Fixtures the adapter tests share by name."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from calendar_sync.infrastructure.persistence import connections


@pytest.fixture
def patient_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let every transaction wait up to 5 seconds for a lock.

    Public identity requests give up after 0.1 seconds. A test of who wins a race, not of that
    limit, would otherwise fail when the machine running it is busy.
    """
    open_connection = connections.open_connection

    def patient(database: Path, *, timeout: float) -> sqlite3.Connection:
        return open_connection(database, timeout=max(timeout, connections.BUSY_TIMEOUT_SECONDS))

    monkeypatch.setattr(connections, "open_connection", patient)
