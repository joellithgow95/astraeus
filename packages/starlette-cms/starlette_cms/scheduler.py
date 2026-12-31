"""
Scheduler — publish changesets whose ``publish_at`` has passed.

A running CMS does this itself, every ``CMS(scheduler_interval=...)`` seconds.
Running it in another process works too, but use an instance with your document
types registered: one without them can't validate drafts or check references::

    published_ids = await check_scheduled_changesets(cms)
    await cms.background.wait()  # let the webhooks out before the process ends
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import structlog

from starlette_cms.tables import CMSChangeset

if TYPE_CHECKING:
    from starlette_cms.app import CMS

logger = structlog.get_logger(__name__)


async def check_scheduled_changesets(cms: CMS) -> list[str]:
    """
    Publish any changesets whose ``publish_at`` is in the past.

    One that can't be published is logged, stays scheduled and is tried again on
    the next call.

    :param cms: The CMS instance to publish against.
    :returns: List of changeset IDs that were published.
    """
    from starlette_cms.api.changesets import _publish_changeset_logic

    now = datetime.now(UTC)

    due_rows = (
        await CMSChangeset.select()
        .where(
            CMSChangeset.status == "scheduled",
            CMSChangeset.publish_at <= now,
        )
        .run()
    )

    published_ids: list[str] = []
    for row in due_rows:
        changeset_id = row["id"]
        try:
            result = await _publish_changeset_logic(changeset_id, cms)
            if result is not None:
                published_ids.append(changeset_id)
                logger.info(
                    "starlette_cms.scheduler.changeset_published",
                    changeset_id=changeset_id,
                    title=row.get("title", ""),
                )
        except Exception as exc:
            logger.error(
                "starlette_cms.scheduler.publish_failed",
                changeset_id=changeset_id,
                exc_info=exc,
            )

    return published_ids


async def run_scheduler(cms: CMS, interval: float) -> None:
    """Publish due changesets now and every *interval* seconds until the CMS closes."""
    while True:
        try:
            await check_scheduled_changesets(cms)
        except Exception as exc:
            logger.error("starlette_cms.scheduler.check_failed", exc_info=exc)
        if not await cms.background.pause(interval):
            return
