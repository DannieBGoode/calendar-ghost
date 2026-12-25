"""Rate limits on changing a sign-in email, and the errors that report one."""

from collections.abc import Callable
from datetime import datetime
from typing import Protocol

from calendar_sync.application.shared.errors import ApplicationError, InfrastructureFailure


class EmailChangeThrottled(ApplicationError):
    def __init__(self, retry_after: int) -> None:
        super().__init__("Email change allowance exhausted")
        self.retry_after = retry_after


class EmailChangeStorageUnavailable(InfrastructureFailure):
    def __init__(self) -> None:
        super().__init__("Email change storage unavailable")


class EmailChangeAdmission(Protocol):
    """Requests, unusable links, and password attempts, each counted apart per client network."""

    def admit_request(self, network: str) -> None: ...

    def check_token(self, network: str, check: Callable[[], bool]) -> bool: ...

    def admit_completion(self, network: str) -> None: ...

    def purge(self, before: datetime, limit: int) -> int: ...
