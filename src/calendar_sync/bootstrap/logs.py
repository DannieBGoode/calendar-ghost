"""The service's own log lines: one per record, on standard error, timestamped in UTC.

The `calendar_sync` logger writes application records. A Uvicorn access filter hides every query
string and Watch Notice identifiers, and authentication transport debug output is suppressed.
A logged traceback, the service's own or a library's, never says what the error said.
Uvicorn retains its handlers and other libraries keep Python's defaults.
"""

from __future__ import annotations

import logging
import sys
import traceback
from datetime import UTC, datetime

from calendar_sync.application.sync.watch_ports import NOTICE_PATH
from calendar_sync.infrastructure.log_files import RotatingLogFiles

LOGGER = "calendar_sync"
HANDLER = "calendar_sync.stderr"
FILE_HANDLER = "calendar_sync.file"
FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
ACCESS_LOGGER = "uvicorn.access"
ERROR_LOGGER = "uvicorn.error"


class _UtcFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__(FORMAT)

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:  # noqa: ARG002
        return datetime.fromtimestamp(record.created, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class PrivateTracebackFilter(logging.Filter):
    """Keeps what errors say out of logged tracebacks: an error's text can quote an address, a
    calendar, a link, or a provider's answer. The classes and lines of code stay, for the error
    and for each one that led to it."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info and record.exc_info[1] is not None:
            # A formatter prints this text as it is and does not format the error again.
            record.exc_text = _traceback_without_messages(record.exc_info[1])
        return True


def _traceback_without_messages(error: BaseException) -> str:
    """The error's traceback as Python prints it, oldest error first, with no error's message."""
    chain: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in chain:
        chain.append(current)
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return "\n".join(
        "Traceback (most recent call last):\n"
        + "".join(traceback.format_tb(each.__traceback__))
        + f"{type(each).__module__}.{type(each).__qualname__}"
        for each in reversed(chain)
    )


class AccessPathFilter(logging.Filter):
    """Keeps private values out of the paths Uvicorn's access log names. A query can hold an
    authorization code, or the event title or address someone searched for, so no line has one. A
    Watch Notice's path names its registration, which no log line may (ADR 0036), so the line
    keeps only the provider's slug: `/api/v1/watch-notices/<slug>/…`."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) > 2:
            path = str(args[2]).split("?", 1)[0]
            if path.startswith(NOTICE_PATH + "/"):
                slug = path[len(NOTICE_PATH) + 1 :].split("/", 1)[0]
                path = f"{NOTICE_PATH}/{slug}/…"
            record.args = (*args[:2], path, *args[3:])
        return True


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
        handler = logging.StreamHandler(sys.stderr)
        handler.set_name(HANDLER)
        handler.setFormatter(_UtcFormatter())
        handler.addFilter(PrivateTracebackFilter())
        logger.addHandler(handler)
    _add_filter_once(logging.getLogger(ACCESS_LOGGER), AccessPathFilter())
    _add_filter_once(logging.getLogger(ERROR_LOGGER), PrivateTracebackFilter())
    if logging.lastResort is not None:
        # Python's handler for a library that has none of its own, such as the MCP SDK.
        _add_filter_once(logging.lastResort, PrivateTracebackFilter())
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
        file_handler.addFilter(PrivateTracebackFilter())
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
