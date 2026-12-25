"""The service's own log lines: one per record, on standard error, timestamped in UTC.

The `calendar_sync` logger writes application records. A Uvicorn access filter hides every query
string and Watch Notice identifiers, and authentication transport debug output is suppressed.
A logged error, the service's own or a library's, never says what the error said.
Uvicorn retains its handlers and other libraries keep Python's defaults.
"""

from __future__ import annotations

import logging
import sys
import traceback
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import TextIO

from calendar_sync.application.sync.watch_ports import NOTICE_PATH
from calendar_sync.infrastructure.log_files import PrivateHandler, RotatingLogFiles

LOGGER = "calendar_sync"
HANDLER = "calendar_sync.stderr"
FILE_HANDLER = "calendar_sync.file"
FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
ACCESS_LOGGER = "uvicorn.access"
ERROR_LOGGER = "uvicorn.error"
TRACEBACK = "Traceback (most recent call last):"


class _UtcFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__(FORMAT)

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:  # noqa: ARG002
        return datetime.fromtimestamp(record.created, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class PrivateErrorFilter(logging.Filter):
    """Keeps what errors say out of logged lines: an error's text can quote an address, a
    calendar, a link, or a provider's answer. The classes and lines of code stay, for the error,
    each one that led to it, and each one it groups."""

    def filter(self, record: logging.LogRecord) -> bool:
        error = record.exc_info[1] if record.exc_info else None
        message = str(record.msg)
        if error is None and TRACEBACK in message:
            # Starlette hands Uvicorn a failed startup or shutdown as text it already printed.
            error = sys.exception()
            message = message.partition(TRACEBACK)[0] or "Application failed"
        elif error is None:
            return True
        if not record.args:
            # asyncio repeats the error on the lines below its first.
            record.msg = message.split("\n", 1)[0]
        # A formatter prints this text as it is and does not format the error again.
        record.exc_text = "\n".join(_tracebacks_without_messages(error, set()))
        return True


def _tracebacks_without_messages(error: BaseException | None, seen: set[int]) -> Iterator[str]:
    """The error's traceback as Python prints it, with no error's message: what led to it comes
    first, and what it groups comes last."""
    if error is None or id(error) in seen:
        return
    seen.add(id(error))
    earlier = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    yield from _tracebacks_without_messages(earlier, seen)
    frames = "".join(traceback.format_tb(error.__traceback__))
    yield f"{TRACEBACK}\n{frames}{type(error).__module__}.{type(error).__qualname__}"
    if isinstance(error, BaseExceptionGroup):
        for each in error.exceptions:
            yield from _tracebacks_without_messages(each, seen)


class RequestPathFilter(logging.Filter):
    """Keeps private values out of the paths Uvicorn's request lines name. A query can hold an
    authorization code, or the event title or address someone searched for, so no line has one. A
    Watch Notice's path names its registration, which no log line may (ADR 0036), so the line
    keeps only the provider's slug: `/api/v1/watch-notices/<slug>/…`."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                _public_path(each) if isinstance(each, str) else each for each in record.args
            )
        return True


def _public_path(target: str) -> str:
    before, notice, named = target.split("?", 1)[0].partition(f"{NOTICE_PATH}/")
    return f"{before}{notice}{named.split('/', 1)[0]}/…" if notice else before


class _StderrHandler(PrivateHandler, logging.StreamHandler[TextIO]):
    pass


def configure_logging(level: str, files: RotatingLogFiles | None = None) -> bool:
    """Write `calendar_sync` records at `level` and above to standard error, and to `files`.

    Calling it again changes the level without adding a second handler, so no line is doubled; new
    `files` replace the earlier ones. A log directory that cannot be used turns file logging off
    with one warning; the service runs.
    Returns whether records reach `files`, so Settings never offers files nothing writes to.
    """
    logger = logging.getLogger(LOGGER)
    logger.setLevel(level.strip().upper())
    if not any(handler.get_name() == HANDLER for handler in logger.handlers):
        handler = _StderrHandler(sys.stderr)
        handler.set_name(HANDLER)
        handler.setFormatter(_UtcFormatter())
        handler.addFilter(PrivateErrorFilter())
        logger.addHandler(handler)
    # Uvicorn writes a WebSocket's request line with its errors.
    for uvicorn in (logging.getLogger(ACCESS_LOGGER), logging.getLogger(ERROR_LOGGER)):
        _add_filter_once(uvicorn, RequestPathFilter())
        _add_filter_once(uvicorn, PrivateErrorFilter())
    if logging.lastResort is not None:
        # Python's handler for a library that has none of its own, such as the MCP SDK.
        _add_filter_once(logging.lastResort, PrivateErrorFilter())
    _quiet_auth_transport()
    attached = _write_to(logger, files)
    # Written here only, even when something else configures the root logger.
    logger.propagate = False
    return attached


def _add_filter_once(target: logging.Logger | logging.Handler, added: logging.Filter) -> None:
    """Filter another library's records once, however often logging is configured."""
    if not any(isinstance(each, type(added)) for each in target.filters):
        target.addFilter(added)


def _write_to(logger: logging.Logger, files: RotatingLogFiles | None) -> bool:
    """Write to `files` alone, detaching earlier ones even if `files` is unusable; whether it is.

    No `files`, or an unusable directory, leaves no file handler, so nothing keeps writing where
    Settings can no longer read or purge.
    """
    file_handler = _handler_for(logger, files) if files is not None else None
    for earlier in [h for h in logger.handlers if h.get_name() == FILE_HANDLER]:
        if earlier is not file_handler:
            logger.removeHandler(earlier)
            earlier.close()
    if file_handler is None:
        return False
    if file_handler not in logger.handlers:
        file_handler.set_name(FILE_HANDLER)
        file_handler.setFormatter(_UtcFormatter())
        file_handler.addFilter(PrivateErrorFilter())
        logger.addHandler(file_handler)
    return True


def _handler_for(logger: logging.Logger, files: RotatingLogFiles) -> logging.Handler | None:
    try:
        return files.handler()
    except OSError as error:
        logger.warning(
            "file logging is off: %s cannot be used (%s)",
            files.directory,
            error.__class__.__name__,
        )
        return None


def _quiet_auth_transport() -> None:
    """Authentication libraries must never emit token bodies or callback query strings."""
    roots = ("authlib", "requests", "urllib3")
    names = set(roots) | {
        name
        for name in logging.Logger.manager.loggerDict
        if name.startswith(tuple(root + "." for root in roots))
    }
    for name in names:
        logging.getLogger(name).setLevel(logging.WARNING)
