"""Work that follows an outcome already decided, so its failure must not change that outcome."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

logger = logging.getLogger(__name__)


@contextmanager
def best_effort(work: str) -> Iterator[None]:
    """Run `work`, and only log it when it fails.

    The log names the error's class alone: its text, and the text of an error it interrupted, can
    hold an address, a link, or a provider's answer.
    """
    try:
        yield
    except Exception as error:
        logger.warning("%s failed (%s)", work, type(error).__name__)
