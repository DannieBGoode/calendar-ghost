"""The one place that opens SQLite connections, so every adapter gets the same settings.

Foreign keys are enforced, rows are read by column name, and a writer waits up to the busy
timeout for another's lock.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Literal

from calendar_sync.domain.access import UserId

BUSY_TIMEOUT_SECONDS = 5.0
USERS_PER_QUERY = 500
"""Users read together, well under SQLite's limit on bound values in one statement."""


def open_connection(
    database_path: Path,
    *,
    timeout: float = BUSY_TIMEOUT_SECONDS,
    mode: Literal["rwc", "rw", "ro"] = "rwc",
    isolation_level: Literal["DEFERRED", "IMMEDIATE", "EXCLUSIVE"] | None = "DEFERRED",
) -> sqlite3.Connection:
    """A connection with the installation's settings; the caller closes it."""
    target = database_path if mode == "rwc" else f"{database_path.absolute().as_uri()}?mode={mode}"
    connection = sqlite3.connect(
        target, timeout=timeout, isolation_level=isolation_level, uri=mode != "rwc"
    )
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
    except BaseException:
        connection.close()
        raise
    return connection


@contextmanager
def transaction(
    database_path: Path, *, timeout: float = BUSY_TIMEOUT_SECONDS
) -> Iterator[sqlite3.Connection]:
    """One short transaction: committed when the block succeeds, rolled back if it raises.

    The connection is closed either way, so no handle or lock outlives the block. A write waits up
    to `timeout` seconds for another writer's lock.
    """
    with closing(open_connection(database_path, timeout=timeout)) as connection, connection:
        yield connection


@contextmanager
def sqlite_failures_as(unavailable: type[Exception]) -> Iterator[None]:
    """Report a SQLite failure inside the block only as `unavailable`, never what SQLite said.

    Identity work answers strangers, so its callers learn that storage failed and nothing more.
    """
    try:
        yield
    except sqlite3.Error:
        raise unavailable from None


def user_batches(users: Collection[UserId]) -> Iterator[Sequence[str]]:
    """The distinct `users` as sorted keys, in runs one statement can bind."""
    return batches(sorted({user.value for user in users}))


def batches(users: Sequence[str]) -> Iterator[Sequence[str]]:
    """`users` in runs of USERS_PER_QUERY, so no statement passes SQLite's bound values."""
    for start in range(0, len(users), USERS_PER_QUERY):
        yield users[start : start + USERS_PER_QUERY]
