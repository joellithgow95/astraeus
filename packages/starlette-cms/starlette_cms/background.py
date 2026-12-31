"""Work a CMS does outside a request: webhook deliveries and the changeset scheduler."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


class BackgroundTasks:
    """
    Tasks that belong to one CMS and end with it.

    Holds a reference to each task (the event loop alone may let one be collected
    mid-run), logs what they raise, and lets shutdown finish what is in flight::

        cms.background.spawn(deliver(cms, url, payload))
    """

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[Any]] = set()
        self._closing = asyncio.Event()

    def open(self) -> None:
        """Start a new lifespan (a CMS may be started more than once, as tests do)."""
        self._closing = asyncio.Event()

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        """Run *coro* in the background. Call it outside any database transaction."""
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.error("starlette_cms.background.task_failed", exc_info=exc)

    async def pause(self, seconds: float) -> bool:
        """Sleep, cut short by shutdown. ``False`` means stop: the CMS is closing."""
        try:
            await asyncio.wait_for(self._closing.wait(), timeout=seconds)
        except TimeoutError:
            return True
        return False

    async def wait(self) -> None:
        """Wait until every task is done, retries included."""
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def close(self, timeout: float = 5.0) -> None:
        """End every pause, give running work *timeout* seconds, then cancel it."""
        self._closing.set()
        try:
            await asyncio.wait_for(self.wait(), timeout=timeout)
        except TimeoutError:
            logger.warning("starlette_cms.background.cancelled_at_shutdown")
