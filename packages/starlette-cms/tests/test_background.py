"""Scheduled changesets go out by themselves, and webhooks survive a bad moment."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from httpx import ASGITransport
from starlette_cms import CMS, TextField
from starlette_cms.api import webhooks
from starlette_cms.tables import CMSChangeset, CMSWebhook

HOOK = "https://hooks.example.com/deploy?key=s3cret"


def _cms(tmp_path: Path, **kwargs) -> CMS:
    cms = CMS(database_url=f"sqlite:///{tmp_path}/t.db", auth="none", **kwargs)

    @cms.document("post")
    class Post:
        title: str = TextField(required=True)

    return cms


def _client(cms: CMS) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=ASGITransport(app=cms.app), base_url="http://test")


async def _until(check, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while not await check():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.01)


async def _scheduled_post(cms: CMS, publish_at: datetime) -> tuple[str, str]:
    """A draft in a changeset scheduled for *publish_at*, which may be in the past."""
    async with _client(cms) as client:
        doc = await client.post(
            "/api/documents", json={"doc_type": "post", "slug": "p", "body": {"title": "T"}}
        )
        cs = await client.post("/api/changesets", json={"title": "Later"})
        doc_id, cs_id = doc.json()["id"], cs.json()["id"]
        await client.post(f"/api/changesets/{cs_id}/documents/{doc_id}")
    await (
        CMSChangeset.update({CMSChangeset.status: "scheduled", CMSChangeset.publish_at: publish_at})
        .where(CMSChangeset.id == cs_id)
        .run()
    )
    return doc_id, cs_id


async def _status(cs_id: str) -> str:
    rows = await CMSChangeset.select().where(CMSChangeset.id == cs_id).run()
    return rows[0]["status"]


async def _add_hook(*events: str) -> None:
    await CMSWebhook.insert(
        CMSWebhook(
            id="hook",
            url=HOOK,
            events=json.dumps(events),
            created_at=datetime.now(UTC),
            active=True,
        )
    ).run()


@pytest.fixture
def quick_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(webhooks, "RETRY_DELAYS", (0.01, 0.01))


async def test_a_running_cms_publishes_a_changeset_when_it_is_due(tmp_path):
    cms = _cms(tmp_path, scheduler_interval=0.02)
    async with cms.lifespan_context(None):
        doc_id, cs_id = await _scheduled_post(cms, datetime.now(UTC) + timedelta(seconds=0.3))
        assert await _status(cs_id) == "scheduled"

        async def published() -> bool:
            return await _status(cs_id) == "published"

        await _until(published)
        async with _client(cms) as client:
            assert (await client.get(f"/api/documents/{doc_id}")).json()["published"] is True


async def test_a_changeset_that_came_due_while_stopped_goes_out_at_startup(tmp_path):
    async with _cms(tmp_path, scheduler_interval=None).lifespan_context(None):
        cms = _cms(tmp_path, scheduler_interval=None)
        _, cs_id = await _scheduled_post(cms, datetime.now(UTC) - timedelta(hours=1))
        await asyncio.sleep(0.05)
        assert await _status(cs_id) == "scheduled"  # None really is off

    async with _cms(tmp_path, scheduler_interval=3600).lifespan_context(None):

        async def published() -> bool:
            return await _status(cs_id) == "published"

        await _until(published)


async def test_the_schedule_keeps_running_after_an_error(tmp_path, monkeypatch):
    calls = 0

    async def flaky(_cms: CMS) -> list[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("database is locked")
        return []

    monkeypatch.setattr("starlette_cms.scheduler.check_scheduled_changesets", flaky)
    async with _cms(tmp_path, scheduler_interval=0.01).lifespan_context(None):

        async def called_again() -> bool:
            return calls >= 3

        await _until(called_again)


@pytest.mark.parametrize("failure", [httpx.Response(502), httpx.ConnectError("refused")])
async def test_a_temporary_failure_is_retried(tmp_path, quick_retries, failure):
    cms = _cms(tmp_path, scheduler_interval=None)
    async with cms.lifespan_context(None):
        with respx.mock:
            route = respx.post(HOOK).mock(side_effect=[failure, httpx.Response(200)])
            await webhooks.deliver(cms, HOOK, {"event": "document.published"})
    assert route.call_count == 2


@pytest.mark.parametrize(("status", "calls"), [(500, 3), (429, 3), (403, 1), (404, 1)])
async def test_retries_end_and_a_refusal_gets_none(tmp_path, quick_retries, status, calls):
    cms = _cms(tmp_path, scheduler_interval=None)
    async with cms.lifespan_context(None):
        with respx.mock:
            route = respx.post(HOOK).mock(return_value=httpx.Response(status))
            await webhooks.deliver(cms, HOOK, {"event": "document.published"})
    assert route.call_count == calls


async def test_publishing_a_changeset_retries_its_webhook(tmp_path, quick_retries):
    cms = _cms(tmp_path, scheduler_interval=None)
    async with cms.lifespan_context(None):
        await _add_hook("changeset.published")
        _, cs_id = await _scheduled_post(cms, datetime.now(UTC) + timedelta(hours=1))
        with respx.mock:
            route = respx.post(HOOK).mock(side_effect=[httpx.Response(502), httpx.Response(200)])
            async with _client(cms) as client:
                await client.post(f"/api/changesets/{cs_id}/publish")
            await cms.background.wait()
    assert route.call_count == 2
    assert json.loads(route.calls.last.request.content)["changeset_id"] == cs_id


async def test_the_webhook_key_stays_out_of_the_logs(tmp_path, quick_retries, capsys, caplog):
    cms = _cms(tmp_path, scheduler_interval=None)
    async with cms.lifespan_context(None):
        for failure in (httpx.Response(500), httpx.ConnectError(f"refused: {HOOK}")):
            with respx.mock:
                respx.post(HOOK).mock(side_effect=[failure] * 3)
                await webhooks.deliver(cms, HOOK, {"event": "document.published"})
    out = capsys.readouterr()
    ours = "".join(r.getMessage() for r in caplog.records if r.name.startswith("starlette_cms"))
    assert "hooks.example.com" in out.out + out.err + ours
    assert "s3cret" not in out.out + out.err + ours


async def test_shutdown_does_not_wait_out_a_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(webhooks, "RETRY_DELAYS", (300,))
    cms = _cms(tmp_path)
    with respx.mock:
        respx.post(HOOK).mock(return_value=httpx.Response(500))
        async with cms.lifespan_context(None):
            cms.background.spawn(webhooks.deliver(cms, HOOK, {"event": "document.published"}))
            await asyncio.sleep(0.1)
            started = time.monotonic()
    assert time.monotonic() - started < 2
