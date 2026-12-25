"""Identity email tests in SQLite: how often one may run, and when the last one passed."""

import math
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from calendar_sync.application.identity.administration import AdministratorRequired
from calendar_sync.application.identity.identity_email import (
    EmailTest,
    IdentityEmailStorageUnavailable,
    IdentityEmailTestThrottled,
)
from calendar_sync.application.shared.ports import IdGenerator
from calendar_sync.domain.access import UserId
from calendar_sync.infrastructure.persistence.connections import (
    sqlite_failures_as,
    transaction,
)


@contextmanager
def _readiness_transaction(database: Path) -> Iterator[sqlite3.Connection]:
    with (
        sqlite_failures_as(IdentityEmailStorageUnavailable),
        transaction(database, timeout=0.1) as connection,
    ):
        yield connection


def _recipient(connection: sqlite3.Connection, actor: UserId) -> str | None:
    row = connection.execute(
        "SELECT email FROM users WHERE id = ? AND role = 'installation_administrator' "
        "AND state = 'active' AND email IS NOT NULL",
        (actor.value,),
    ).fetchone()
    return str(row[0]) if row else None


class SqliteIdentityEmailTests:
    def __init__(self, database: Path, ids: IdGenerator) -> None:
        self._database = database
        self._ids = ids

    def tested_at(self, fingerprint: str) -> datetime | None:
        with _readiness_transaction(self._database) as connection:
            row = connection.execute(
                "SELECT fingerprint, tested_at FROM identity_email_readiness WHERE singleton = 1",
            ).fetchone()
        if row is None:
            raise IdentityEmailStorageUnavailable
        try:
            return datetime.fromisoformat(str(row[1])) if row[0] == fingerprint else None
        except ValueError:
            raise IdentityEmailStorageUnavailable from None

    def admit(self, actor: UserId, fingerprint: str, at: datetime) -> EmailTest:
        with _readiness_transaction(self._database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if _recipient(connection, actor) is None:
                raise AdministratorRequired
            _require_allowance(connection, actor, at)
            row = connection.execute(
                "SELECT generation FROM identity_email_readiness WHERE singleton = 1"
            ).fetchone()
            if row is None:
                raise IdentityEmailStorageUnavailable
            test = EmailTest(self._ids.new(), actor, int(row[0]), fingerprint)
            connection.execute(
                "INSERT INTO identity_email_test_attempts(id, user_id, admitted_at) "
                "VALUES (?, ?, ?)",
                (test.id, actor.value, at.isoformat()),
            )
        return test

    def record_success(self, test: EmailTest, recipient: str, at: datetime) -> bool:
        with _readiness_transaction(self._database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if _recipient(connection, test.actor) != recipient:
                return False
            attempt = connection.execute(
                "SELECT 1 FROM identity_email_test_attempts WHERE id = ? AND user_id = ?",
                (test.id, test.actor.value),
            ).fetchone()
            if attempt is None:
                return False
            result = connection.execute(
                "UPDATE identity_email_readiness SET fingerprint = ?, tested_at = ? "
                "WHERE singleton = 1 AND generation = ?",
                (test.fingerprint, at.isoformat(), test.generation),
            )
            return result.rowcount == 1

    def purge(self, before: datetime, limit: int) -> int:
        if limit <= 0:
            return 0
        with _readiness_transaction(self._database) as connection:
            result = connection.execute(
                "DELETE FROM identity_email_test_attempts WHERE id IN "
                "(SELECT id FROM identity_email_test_attempts "
                "WHERE julianday(admitted_at) < julianday(?) "
                "ORDER BY julianday(admitted_at), id LIMIT ?)",
                (before.isoformat(), limit),
            )
            return result.rowcount


def _require_allowance(connection: sqlite3.Connection, actor: UserId, at: datetime) -> None:
    rows = connection.execute(
        "SELECT admitted_at FROM identity_email_test_attempts "
        "WHERE user_id = ? AND julianday(admitted_at) > julianday(?) "
        "ORDER BY julianday(admitted_at)",
        (actor.value, (at - timedelta(hours=1)).isoformat()),
    ).fetchall()
    if len(rows) >= 3:
        available = datetime.fromisoformat(str(rows[len(rows) - 3][0])) + timedelta(hours=1)
        raise IdentityEmailTestThrottled(max(1, math.ceil((available - at).total_seconds())))
