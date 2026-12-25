"""Work after a decided outcome never changes it, and never fails unheard."""

import asyncio

import pytest

from calendar_sync.application.shared.best_effort import best_effort


def test_a_failure_is_logged_by_its_class_alone(caplog: pytest.LogCaptureFixture) -> None:
    with best_effort("Queueing an email"):
        try:
            raise ValueError("https://provider.example.test/person@example.test")
        except ValueError as error:
            raise RuntimeError("private@example.test") from error

    (record,) = caplog.records
    assert record.getMessage() == "Queueing an email failed (RuntimeError)"
    assert record.exc_info is None


def test_cancellation_still_stops_the_work(caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(asyncio.CancelledError), best_effort("Queueing an email"):
        raise asyncio.CancelledError

    assert caplog.records == []
