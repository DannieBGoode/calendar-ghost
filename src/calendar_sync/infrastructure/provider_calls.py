"""Counts and times calendar provider calls for the run that makes them. Every adapter reports
its calls here, so one tally covers a rule whose calendars belong to different providers.

Each measured context keeps its own tally in a context variable, so runs on different threads
never share one: the scheduler and the Web API run each rule's work on a worker thread, and the
calls a run makes happen on that thread. Log lines carry the operation name, the HTTP status, and
the duration only, never a request's parameters, so no calendar, event, or account reaches them.
"""

from __future__ import annotations

import logging
import threading
from contextlib import AbstractContextManager
from contextvars import ContextVar, Token
from datetime import datetime

from calendar_sync.application.sync.run_ports import ProviderCallCounts, ProviderCallTally
from calendar_sync.domain.accounts import ProviderKind
from calendar_sync.domain.model import ConnectedAccountId

logger = logging.getLogger(__name__)

# A call this slow is reported even when debug logging is off.
SLOW_CALL_SECONDS = 10.0

# A not-found answer tells the run what it asked; the call did not fail.
_ANSWERS = frozenset({404, 410})

_current: ContextVar[ProviderCallTally | None] = ContextVar("provider_call_tally", default=None)


class ContextProviderCallStats:
    """ProviderCallStats for every calendar adapter."""

    def measure(self) -> AbstractContextManager[ProviderCallTally]:
        return _Measuring(ProviderCallTally())


class _Measuring(AbstractContextManager[ProviderCallTally]):
    def __init__(self, tally: ProviderCallTally) -> None:
        self._tally = tally
        self._token: Token[ProviderCallTally | None] | None = None

    def __enter__(self) -> ProviderCallTally:
        self._token = _current.set(self._tally)
        return self._tally

    def __exit__(self, *_: object) -> None:
        assert self._token is not None
        _current.reset(self._token)


class CredentialReads(threading.local):
    """When this thread last read each account's credentials, for the failures they meet: it tells
    whether a Reauthorization has replaced them since (ADR 0027)."""

    def __init__(self) -> None:
        self._at: dict[ConnectedAccountId, datetime] = {}

    def record(self, account: ConnectedAccountId, moment: datetime) -> None:
        self._at[account] = moment

    def last(self, account: ConnectedAccountId, *, default: datetime) -> datetime:
        return self._at.get(account, default)


def record_call(
    provider: ProviderKind,
    operation: str,
    status: int | None,
    seconds: float,
    *,
    rate_limited: bool,
) -> None:
    """Add one finished provider call to the current run's tally, and log it.

    `status` is None when no HTTP answer arrived, such as when the provider could not be reached.
    """
    tally = _current.get()
    if tally is not None:
        tally.calls += 1
        tally.seconds += seconds
        tally.slowest_seconds = max(tally.slowest_seconds, seconds)
        if rate_limited:
            tally.rate_limited += 1
        if status is not None and status >= 500:
            tally.server_errors += 1
        counts = tally.providers.setdefault(provider, ProviderCallCounts())
        counts.calls += 1
        if rate_limited:
            counts.rate_limited += 1
        elif status is None or (status >= 400 and status not in _ANSWERS):
            counts.failed += 1
    shown = "none" if status is None else str(status)
    logger.debug(
        "provider call provider=%s op=%s status=%s took=%dms",
        provider.value,
        operation,
        shown,
        round(seconds * 1000),
    )
    if seconds >= SLOW_CALL_SECONDS:
        logger.warning(
            "slow provider call provider=%s op=%s status=%s took=%.1fs",
            provider.value,
            operation,
            shown,
            seconds,
        )


def record_token_refresh() -> None:
    """Count one access token renewal toward the current run, if a run is measuring."""
    tally = _current.get()
    if tally is not None:
        tally.token_refreshes += 1
