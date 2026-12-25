"""Reads for the answer to a completed registration, once the new User exists.

A SQLite failure here raises SignInStorageUnavailable, so the person is told to sign in instead.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Self

from calendar_sync.application.identity.errors import SignInStorageUnavailable
from calendar_sync.application.identity.ports import UserDirectory
from calendar_sync.application.operations.instant_sync import InstantSyncStatus
from calendar_sync.domain.access import User, UserId
from calendar_sync.domain.accounts import ProviderKind
from calendar_sync.domain.model import ConnectedAccountId
from calendar_sync.domain.watches import Availability
from calendar_sync.infrastructure.persistence.connections import (
    sqlite_failures_as,
    transaction,
)


@dataclass(frozen=True, slots=True)
class RegistrationSessionReads:
    users: UserDirectory
    status: InstantSyncStatus
    sends_email: bool

    @property
    def instant_sync_status(self) -> Self:
        return self

    def get(self, user: UserId) -> User | None:
        with sqlite_failures_as(SignInStorageUnavailable):
            return self.users.get(user)

    def availability(self, user: UserId) -> Availability:
        with sqlite_failures_as(SignInStorageUnavailable):
            return self.status.availability(user)


@dataclass(frozen=True, slots=True)
class RegistrationProviderKinds:
    """Provider Kinds for account IDs from the signed-in User's scoped watches only.

    Like provider routing, this reads metadata alone, with no access to credentials.
    """

    database: Path

    def provider_of(self, account: ConnectedAccountId) -> ProviderKind | None:
        with transaction(self.database, timeout=0.1) as connection:
            row = connection.execute(
                "SELECT provider FROM connected_accounts WHERE id = ?", (account.value,)
            ).fetchone()
        return ProviderKind(str(row["provider"])) if row is not None else None
