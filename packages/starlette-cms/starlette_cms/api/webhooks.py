"""Webhook registration and delivery — /api/webhooks"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx
import structlog
from nanoid import generate
from opentelemetry import trace
from opentelemetry.trace import StatusCode
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from starlette_cms.auth import require_auth
from starlette_cms.tables import CMSWebhook

if TYPE_CHECKING:
    from starlette_cms.app import CMS

logger = structlog.get_logger(__name__)
tracer = trace.get_tracer(__name__)


# ---------------------------------------------------------------------------
# Delivery, in the background
# ---------------------------------------------------------------------------


#: Seconds to wait before each retry of a failed delivery.
RETRY_DELAYS: tuple[float, ...] = (2, 10, 60, 300)

#: Refusals worth another try. Any other 4xx says the request itself is wrong.
_RETRY_STATUSES = frozenset({408, 425, 429})


async def deliver(cms: CMS, url: str, payload: dict[str, Any]) -> None:
    """
    POST *payload* to *url*, retrying what looks temporary (ADR 028).

    Never raises. A receiver can get the same event twice: a response that is lost
    or late looks the same from here as one that never came.
    """
    for delay in (*RETRY_DELAYS, None):
        if await _attempt(url, payload, will_retry=delay is not None):
            return
        if delay is None or not await cms.background.pause(delay):
            break
    logger.error(
        "starlette_cms.webhook.gave_up",
        host=urlsplit(url).hostname,
        webhook_event=payload.get("event", ""),
    )


async def _attempt(url: str, payload: dict[str, Any], *, will_retry: bool) -> bool:
    """One POST. ``True`` when there is nothing left to do: delivered, or refused for good."""
    event = payload.get("event", "")
    # A webhook URL is a credential, so logs and traces only get its host.
    host = urlsplit(url).hostname
    with tracer.start_as_current_span("cms.webhooks.deliver") as span:
        span.set_attribute("host", host or "")
        span.set_attribute("event", event)
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(url, json=payload)
        except Exception as exc:  # noqa: BLE001
            span.set_status(StatusCode.ERROR, type(exc).__name__)
            logger.warning(
                "starlette_cms.webhook.delivery_error",
                host=host,
                webhook_event=event,
                error=type(exc).__name__,
                will_retry=will_retry,
            )
            return False

        status = resp.status_code
        if status < 400:
            logger.debug(
                "starlette_cms.webhook.delivered",
                host=host,
                webhook_event=event,
                status_code=status,
            )
            return True

        temporary = status >= 500 or status in _RETRY_STATUSES
        span.set_status(StatusCode.ERROR, f"HTTP {status}")
        logger.warning(
            "starlette_cms.webhook.delivery_failed",
            host=host,
            webhook_event=event,
            status_code=status,
            will_retry=temporary and will_retry,
        )
        return not temporary


async def fire_event(
    cms: CMS,
    event: str,
    doc_id: str,
    doc_type: str,
    slug: str,
    *,
    extra: dict[str, Any] | None = None,
) -> None:
    """
    Dispatch *event* to all matching active webhooks as fire-and-forget tasks,
    and broadcast it to in-process document-event subscribers (the shell's
    live document list).

    Piccolo doesn't support native JSON-contains queries on SQLite, so we
    fetch all active webhooks and filter in Python.

    :param cms: The CMS instance (webhook filtering + event-bus broadcast).
    :param event: Event name, e.g. ``"document.published"``.
    :param doc_id: The document's nanoid.
    :param doc_type: The registered document type name.
    :param slug: The document's slug.
    :param extra: Optional extra fields merged into the webhook payload
        (e.g. ``{"singleton": True}``).
    """
    rows = await CMSWebhook.select().where(CMSWebhook.active == True).run()  # noqa: E712

    payload: dict[str, Any] = {
        "event": event,
        "document_id": doc_id,
        "document_type": doc_type,
        "slug": slug,
        "timestamp": datetime.now(UTC).isoformat(),
    }
    if extra:
        payload.update(extra)

    # Single chokepoint → browsers (live list) and webhooks stay in sync,
    # covering AI and human writes alike.
    await cms.event_bus.broadcast(payload)

    for row in rows:
        raw_events = row.get("events", "[]")
        if isinstance(raw_events, str):
            try:
                events_list = json.loads(raw_events)
            except (json.JSONDecodeError, TypeError):
                logger.warning(
                    "starlette_cms.webhooks.events_parse_failed",
                    webhook_id=row.get("id"),
                )
                events_list = []
        else:
            events_list = raw_events if isinstance(raw_events, list) else []

        if event in events_list:
            cms.background.spawn(deliver(cms, row["url"], payload))


# ---------------------------------------------------------------------------
# CRUD routes
# ---------------------------------------------------------------------------


def _row_to_dict(row: dict[str, Any]) -> dict[str, Any]:
    """Convert a raw Piccolo CMSWebhook row to a JSON-serialisable dict."""
    result: dict[str, Any] = {}
    for key, value in row.items():
        if key == "events":
            if isinstance(value, str):
                try:
                    result[key] = json.loads(value)
                except (json.JSONDecodeError, TypeError):
                    logger.warning(
                        "starlette_cms.webhooks.row_field_parse_failed",
                        key=key,
                    )
                    result[key] = []
            else:
                result[key] = value
        elif isinstance(value, datetime):
            result[key] = value.isoformat()
        else:
            result[key] = value
    return result


#: Every event the CMS fires. Dispatch is an exact string match, so anything
#: outside this set can only ever be a subscription that never fires.
WEBHOOK_EVENTS: frozenset[str] = frozenset(
    {
        "document.created",
        "document.updated",
        "document.published",
        "document.unpublished",
        "document.deleted",
        # Publishing a changeset fires this once instead of one
        # document.published per member document (ADR 018 §4), so a consumer
        # that only wants rebuilds needs it as well.
        "changeset.published",
    }
)


def make_webhook_routes(cms: CMS) -> list[Route]:
    """Build and return all webhook CRUD routes, closed over ``cms``."""

    async def list_webhooks(request: Request) -> JSONResponse:
        # Always authenticated, whatever ``read_auth`` says: a webhook's URL is
        # a credential (a Netlify build hook is just a URL anyone can POST to),
        # so listing it is not a public read like listing published documents.
        if (err := await require_auth(request, cms)) is not None:
            return err

        rows = await CMSWebhook.select().order_by(CMSWebhook.created_at, ascending=False).run()
        return JSONResponse({"webhooks": [_row_to_dict(r) for r in rows]})

    async def create_webhook(request: Request) -> JSONResponse:
        if (err := await require_auth(request, cms)) is not None:
            return err

        try:
            data = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

        url = data.get("url")
        if not url:
            return JSONResponse({"error": "url is required"}, status_code=422)

        events = data.get("events")
        if not events:
            return JSONResponse(
                {"error": "events is required and must be a non-empty list"},
                status_code=422,
            )
        if not isinstance(events, list) or len(events) == 0:
            return JSONResponse(
                {"error": "events must be a non-empty list"},
                status_code=422,
            )

        # Dispatch matches the event name exactly, so a name that is never
        # fired produces a webhook that looks registered and active and does
        # nothing. A subscription to "document.publish" rather than
        # "document.published" went unnoticed for months because of this.
        unknown = [e for e in events if e not in WEBHOOK_EVENTS]
        if unknown:
            return JSONResponse(
                {
                    "error": f"unknown event(s): {', '.join(sorted(unknown))}",
                    "valid_events": sorted(WEBHOOK_EVENTS),
                },
                status_code=422,
            )

        webhook_id = generate(size=21)
        now = datetime.now(UTC)

        await CMSWebhook.insert(
            CMSWebhook(
                id=webhook_id,
                url=url,
                events=json.dumps(events),
                created_at=now,
                active=True,
            )
        ).run()

        rows = await CMSWebhook.select().where(CMSWebhook.id == webhook_id).run()
        return JSONResponse(_row_to_dict(rows[0]), status_code=201)

    async def delete_webhook(request: Request) -> Response:
        if (err := await require_auth(request, cms)) is not None:
            return err  # type: ignore[return-value]

        webhook_id = request.path_params["id"]
        rows = await CMSWebhook.select().where(CMSWebhook.id == webhook_id).run()
        if not rows:
            return JSONResponse({"error": "Webhook not found"}, status_code=404)

        await CMSWebhook.delete().where(CMSWebhook.id == webhook_id).run()
        return Response(status_code=204)

    return [
        Route("/api/webhooks", endpoint=list_webhooks, methods=["GET"]),
        Route("/api/webhooks", endpoint=create_webhook, methods=["POST"]),
        Route("/api/webhooks/{id}", endpoint=delete_webhook, methods=["DELETE"]),
    ]
