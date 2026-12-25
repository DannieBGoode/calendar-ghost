"""The service writes its own log lines to standard error at the configured level."""

from __future__ import annotations

import asyncio
import errno
import gc
import logging
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from uvicorn.logging import DefaultFormatter

from calendar_sync.bootstrap.config import Settings
from calendar_sync.bootstrap.container import service_container
from calendar_sync.bootstrap.logs import (
    FILE_HANDLER,
    HANDLER,
    LOGGER,
    PrivateErrorFilter,
    RequestPathFilter,
    configure_logging,
)
from calendar_sync.infrastructure.log_files import RotatingLogFiles
from calendar_sync.interfaces.api.app import create_app


@pytest.fixture
def service_logger() -> Iterator[logging.Logger]:
    """The service logger, restored afterwards so other tests capture its records as before."""
    logger = logging.getLogger(LOGGER)
    handlers, level, propagate = list(logger.handlers), logger.level, logger.propagate
    yield logger
    logger.handlers[:] = handlers
    logger.setLevel(level)
    logger.propagate = propagate


def own_handlers(logger: logging.Logger) -> list[logging.Handler]:
    return [handler for handler in logger.handlers if handler.get_name() == HANDLER]


def test_lines_are_written_once_to_stderr_with_a_utc_timestamp(
    service_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging("info")
    configure_logging("INFO")

    logging.getLogger("calendar_sync.application.sync.sync_run").info(
        "run started rule=r1 run=ab12"
    )
    logging.getLogger("calendar_sync.application.sync.sync_run").debug("google call op=events.get")

    assert len(own_handlers(service_logger)) == 1
    err = capsys.readouterr().err
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z INFO calendar_sync\.application\.sync\.sync_run "
        r"run started rule=r1 run=ab12\n",
        err,
    )


def test_calling_again_changes_the_level(
    service_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging("INFO")
    configure_logging("debug")

    logging.getLogger("calendar_sync.infrastructure.google").debug("google call op=events.get")

    assert service_logger.level == logging.DEBUG
    assert len(own_handlers(service_logger)) == 1
    assert capsys.readouterr().err.count("google call op=events.get") == 1


def test_uvicorn_logging_is_left_alone(service_logger: logging.Logger) -> None:
    error_logger = logging.getLogger("uvicorn.error")
    before = (list(error_logger.handlers), error_logger.level, error_logger.propagate)

    configure_logging("WARNING")

    assert (
        list(error_logger.handlers),
        error_logger.level,
        error_logger.propagate,
    ) == before


PRIVATE = ("calendar@example.test", "event-title", "recipient@example.test")


def _fail_privately() -> None:
    """An error whose text, cause, and context each quote something private."""
    calendar, title, recipient = PRIVATE
    try:
        try:
            raise KeyError(calendar)
        finally:
            int(title)
    except ValueError as cause:
        raise RuntimeError(recipient) from cause


def _assert_only_code_is_named(logged: str) -> None:
    assert not [text for text in PRIVATE if text in logged]
    # What finds a bug stays: every error's class, oldest first, and where each was raised.
    classes = [logged.index(f"builtins.{name}") for name in ("KeyError", "ValueError")]
    assert classes == sorted(classes)
    assert logged.rstrip().endswith("builtins.RuntimeError")
    assert "in _fail_privately" in logged


def test_a_logged_traceback_never_says_what_the_error_said(
    service_logger: logging.Logger, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    service_logger.handlers[:] = []
    configure_logging("INFO", RotatingLogFiles(tmp_path / "logs"))
    try:
        try:
            _fail_privately()
        except RuntimeError:
            logging.getLogger("calendar_sync.anything").exception("Delivery failed")
    finally:
        for handler in service_logger.handlers:
            handler.close()

    [file] = (tmp_path / "logs").iterdir()
    for logged in (capsys.readouterr().err, file.read_text()):
        assert "ERROR calendar_sync.anything Delivery failed" in logged
        _assert_only_code_is_named(logged)


def test_uvicorns_traceback_of_a_failed_request_never_says_what_the_error_said(
    service_logger: logging.Logger,
) -> None:
    configure_logging("INFO")
    configure_logging("INFO")
    error_logger = logging.getLogger("uvicorn.error")
    assert len([f for f in error_logger.filters if isinstance(f, PrivateErrorFilter)]) == 1
    try:
        _fail_privately()
    except RuntimeError as error:
        record = error_logger.makeRecord(
            error_logger.name,
            logging.ERROR,
            __file__,
            1,
            "Exception in ASGI application\n",
            (),
            (type(error), error, error.__traceback__),
        )

    assert error_logger.filter(record)

    _assert_only_code_is_named(DefaultFormatter("%(message)s").format(record))


def test_a_failed_startup_never_says_what_the_error_said(
    service_logger: logging.Logger, caplog: pytest.LogCaptureFixture
) -> None:
    """Starlette hands Uvicorn the traceback as text."""

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        _fail_privately()
        yield

    configure_logging("INFO")
    server = uvicorn.Server(uvicorn.Config(Starlette(lifespan=lifespan), port=0, log_config=None))
    with pytest.raises(SystemExit):
        server.run()

    logged = "\n".join(DefaultFormatter("%(message)s").format(each) for each in caplog.records)
    assert "Application failed\nTraceback (most recent call last):" in logged
    _assert_only_code_is_named(logged.partition("\nApplication startup failed")[0])


def test_an_error_nobody_awaited_never_says_what_it_said(
    service_logger: logging.Logger,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """asyncio writes the future, and the error in it, into its message."""

    async def forget() -> None:
        failed = asyncio.get_running_loop().create_future()
        try:
            _fail_privately()
        except RuntimeError as error:
            failed.set_exception(error)

    configure_logging("INFO")
    asyncio.run(forget())
    gc.collect()

    [record] = [each for each in caplog.records if each.name == "asyncio"]
    assert logging.lastResort is not None
    logging.lastResort.handle(record)

    logged = capsys.readouterr().err
    assert logged.startswith("Future exception was never retrieved\n")
    _assert_only_code_is_named(logged)


def test_a_group_of_errors_names_each_of_them(
    service_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    service_logger.handlers[:] = []
    configure_logging("INFO")
    try:
        try:
            _fail_privately()
        except RuntimeError as error:
            raise ExceptionGroup(PRIVATE[0], [error]) from None
    except ExceptionGroup:
        logging.getLogger("calendar_sync.anything").exception("Delivery failed")

    logged = capsys.readouterr().err
    assert "builtins.ExceptionGroup" in logged
    _assert_only_code_is_named(logged)


def test_a_full_disk_never_prints_the_error_a_line_was_about(
    service_logger: logging.Logger,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service_logger.handlers[:] = []
    configure_logging("INFO", RotatingLogFiles(tmp_path / "logs"))

    def full(*_: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    [file_handler] = [h for h in service_logger.handlers if h.get_name() == FILE_HANDLER]
    monkeypatch.setattr(file_handler, "shouldRollover", full)
    try:
        _fail_privately()
    except RuntimeError:
        logging.getLogger("calendar_sync.anything").exception("Delivery failed")
    finally:
        file_handler.close()

    logged = capsys.readouterr().err
    assert logged.endswith("a log line could not be written (OSError)\n")
    _assert_only_code_is_named(logged.removesuffix("a log line could not be written (OSError)\n"))


def test_an_unknown_level_stops_the_service_from_starting(service_logger: logging.Logger) -> None:
    with pytest.raises(ValueError, match="VERBOSE"):
        configure_logging("verbose")


def test_the_service_configures_logging_from_its_settings(
    service_logger: logging.Logger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CALENDAR_SYNC_DATABASE_PATH", str(tmp_path / "calendar-sync.db"))
    monkeypatch.setenv("CALENDAR_SYNC_LOG_LEVEL", "DEBUG")
    monkeypatch.delenv("CALENDAR_SYNC_MASTER_KEY", raising=False)

    create_app()

    assert service_logger.level == logging.DEBUG
    assert len(own_handlers(service_logger)) == 1


def test_log_directory_defaults_beside_the_database_and_can_be_turned_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CALENDAR_SYNC_DATABASE_PATH", str(tmp_path / "data" / "sync.db"))
    monkeypatch.delenv("CALENDAR_SYNC_LOG_DIR", raising=False)
    assert Settings.from_environment().log_directory == tmp_path / "data" / "logs"

    monkeypatch.setenv("CALENDAR_SYNC_LOG_DIR", str(tmp_path / "elsewhere"))
    assert Settings.from_environment().log_directory == tmp_path / "elsewhere"

    monkeypatch.setenv("CALENDAR_SYNC_LOG_DIR", "")
    assert Settings.from_environment().log_directory is None


@pytest.mark.parametrize("usable", [True, False])
def test_settings_shows_file_logging_as_off_when_its_directory_cannot_be_used(
    service_logger: logging.Logger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, usable: bool
) -> None:
    # Configured from scratch, so no file handler an earlier test left makes logging look on.
    service_logger.handlers[:] = []
    directory = tmp_path / "logs"
    if not usable:
        directory.write_text("a file where the directory should be")
    monkeypatch.setenv("CALENDAR_SYNC_DATABASE_PATH", str(tmp_path / "calendar-sync.db"))
    monkeypatch.setenv("CALENDAR_SYNC_LOG_DIR", str(directory))
    monkeypatch.delenv("CALENDAR_SYNC_MASTER_KEY", raising=False)

    try:
        logs = service_container().storage.usage().logs
    finally:
        for handler in service_logger.handlers:
            handler.close()

    assert (logs is not None) is usable


def _access_record(path: str) -> logging.LogRecord:
    """A line as Uvicorn's access logger writes it."""
    return logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("203.0.113.9:443", "POST", path, "1.1", 202),
        None,
    )


def test_uvicorns_access_log_never_names_a_watch_notices_registration(
    service_logger: logging.Logger,
) -> None:
    registration = "0123456789abcdef0123456789abcdef"
    notice = _access_record(f"/api/v1/watch-notices/google/{registration}")
    validation = _access_record(
        f"/api/v1/watch-notices/microsoft/{registration}?validationToken=synthetic"
    )
    other = _access_record("/api/v1/rules")

    configure_logging("INFO")
    configure_logging("INFO")

    access = logging.getLogger("uvicorn.access")
    filters = [each for each in access.filters if isinstance(each, RequestPathFilter)]
    assert len(filters) == 1
    assert all(filters[0].filter(record) for record in (notice, validation, other))
    assert '"POST /api/v1/watch-notices/google/… HTTP/1.1" 202' in notice.getMessage()
    assert '"POST /api/v1/watch-notices/microsoft/… HTTP/1.1" 202' in validation.getMessage()
    assert registration not in notice.getMessage() + validation.getMessage()
    assert '"POST /api/v1/rules HTTP/1.1" 202' in other.getMessage()


def test_a_websockets_request_line_is_as_private_as_any_other(
    service_logger: logging.Logger,
) -> None:
    """Uvicorn writes it to its error logger."""
    configure_logging("INFO")
    paths = {
        "/api/v1/oauth/google/callback?code=private-code": "/api/v1/oauth/google/callback",
        "/api/v1/watch-notices/google/private-id": "/api/v1/watch-notices/google/…",
    }
    for path, shown in paths.items():
        record = logging.LogRecord(
            "uvicorn.error",
            logging.INFO,
            __file__,
            1,
            '%s - "WebSocket %s" 403',
            ("203.0.113.9:443", path),
            None,
        )

        assert logging.getLogger("uvicorn.error").filter(record)

        assert record.getMessage() == f'203.0.113.9:443 - "WebSocket {shown}" 403'


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/sign-in/google/callback?code=private-code&state=private-state",
        "/api/v1/oauth/google/callback?state=private-state&code=private-code",
        "/api/v1/audit-entries?q=private-title&limit=50",
        "https://calendar.example.test/api/v1/audit-entries?q=private-title",
        "/api/v1/users?search=private-person%40example.test",
    ],
)
def test_no_query_is_ever_in_the_access_log(service_logger: logging.Logger, path: str) -> None:
    configure_logging("DEBUG")
    record = _access_record(path)

    assert logging.getLogger("uvicorn.access").filter(record)

    assert "private" not in record.getMessage()
    assert f'"POST {path.split("?")[0]} HTTP/1.1" 202' in record.getMessage()


def test_the_running_service_leaves_every_other_librarys_logging_off(
    service_logger: logging.Logger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """httpx names the calendar and event of every request at INFO, so nothing may turn it on."""
    monkeypatch.setenv("CALENDAR_SYNC_DATABASE_PATH", str(tmp_path / "calendar-sync.db"))
    monkeypatch.delenv("CALENDAR_SYNC_MASTER_KEY", raising=False)
    # As a new process has it; pytest's own handlers would keep a library from adding one.
    monkeypatch.setattr(logging.root, "handlers", [])
    monkeypatch.setattr(logging.root, "level", logging.WARNING)

    with TestClient(create_app()):
        assert logging.root.handlers == []
        assert logging.root.level == logging.WARNING


def test_auth_transport_debug_payloads_are_suppressed(service_logger: logging.Logger) -> None:
    for name in ("authlib", "authlib.oauth2", "urllib3", "urllib3.connectionpool", "requests"):
        logging.getLogger(name).setLevel(logging.DEBUG)
    configure_logging("DEBUG")
    for name in ("authlib", "authlib.oauth2", "urllib3", "urllib3.connectionpool", "requests"):
        assert not logging.getLogger(name).isEnabledFor(logging.DEBUG)
