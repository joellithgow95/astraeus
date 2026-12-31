"""Changesets publish all or nothing, and a revert undoes what publishing did."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport
from starlette_cms import CMS, DocumentRef, TextField


@pytest_asyncio.fixture
async def cms(tmp_path: Path) -> AsyncGenerator[CMS, None]:
    instance = CMS(
        database_url=f"sqlite:///{tmp_path}/t.db",
        auth="none",
        read_auth=False,
        default_changeset="Staging",
    )

    @instance.document("post")
    class Post:
        title: str = TextField(required=True)

    @instance.document("holder")
    class Holder:
        title: str = TextField(required=True)
        ref: str = DocumentRef(block_type="post", on_delete="block")

    async with instance.lifespan_context(None):
        yield instance


@pytest_asyncio.fixture
async def client(cms: CMS) -> AsyncGenerator[httpx.AsyncClient, None]:
    async with httpx.AsyncClient(transport=ASGITransport(app=cms.app), base_url="http://test") as c:
        yield c


@pytest.fixture
def events(cms: CMS, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Every (event, document id) broadcast, which is also what webhooks are sent."""
    seen: list[tuple[str, str]] = []

    async def record(payload: dict) -> None:
        seen.append((payload["event"], payload.get("document_id", "")))

    monkeypatch.setattr(cms.event_bus, "broadcast", record)
    return seen


async def _ok(request) -> dict:
    resp = await request
    assert resp.status_code < 300, resp.text
    return resp.json()


async def _create(client, slug: str, doc_type: str = "post", **body) -> str:
    body = {"title": slug, **body}
    data = {"doc_type": doc_type, "slug": slug, "body": body}
    return (await _ok(client.post("/api/documents", json=data)))["id"]


async def _live(client, slug: str) -> str:
    doc_id = await _create(client, slug)
    await _ok(client.post(f"/api/documents/{doc_id}/publish"))
    return doc_id


async def _changeset(client, title: str = "batch") -> tuple[str, dict[str, str]]:
    cs_id = (await _ok(client.post("/api/changesets", json={"title": title})))["id"]
    return cs_id, {"x-active-changeset-id": cs_id}


async def _retitle(client, doc_id: str, title: str, headers: dict | None = None) -> None:
    await _ok(
        client.patch(f"/api/documents/{doc_id}", json={"body": {"title": title}}, headers=headers)
    )


async def _doc(client, doc_id: str) -> dict:
    return await _ok(client.get(f"/api/documents/{doc_id}"))


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0.005)


async def test_a_blocked_deletion_publishes_nothing(client):
    """The deletion is refused after an earlier document was already promoted."""
    edited, deleted = await _live(client, "edited"), await _live(client, "deleted")
    await _create(client, "holder", "holder", ref=deleted)
    cs_id, headers = await _changeset(client)
    await _retitle(client, edited, "new title", headers)
    await _ok(
        client.post(
            f"/api/documents/{deleted}/draft-delete", json={"deleted": True}, headers=headers
        )
    )

    resp = await client.post(f"/api/changesets/{cs_id}/publish")

    assert resp.status_code == 400
    assert (await _doc(client, edited))["body"]["title"] == "edited"
    draft = await _ok(client.get(f"/api/documents/{edited}", params={"draft": "true"}))
    assert draft["body"]["title"] == "new title"
    assert (await _ok(client.get(f"/api/changesets/{cs_id}")))["status"] == "open"


async def test_two_publishes_of_one_changeset_ship_it_once(client):
    doc_id = await _live(client, "post")
    cs_id, headers = await _changeset(client)
    await _retitle(client, doc_id, "new", headers)

    results = await asyncio.gather(
        *(client.post(f"/api/changesets/{cs_id}/publish") for _ in range(2))
    )

    assert sorted(r.status_code for r in results) == [200, 400]


async def test_reverting_an_edit_restores_the_text_and_rebuilds(client, events):
    doc_id = await _live(client, "post")
    cs_id, headers = await _changeset(client)
    await _retitle(client, doc_id, "new", headers)
    await _ok(client.post(f"/api/changesets/{cs_id}/publish"))
    await _settle()
    events.clear()

    await _ok(client.post(f"/api/changesets/{cs_id}/revert"))
    await _settle()

    doc = await _doc(client, doc_id)
    assert (doc["body"]["title"], doc["published"]) == ("post", True)
    assert events == [("document.published", doc_id)]


async def test_reverting_a_new_post_takes_it_down_and_keeps_its_text(client, events):
    doc_id = await _create(client, "post")
    cs_id, headers = await _changeset(client)
    await _retitle(client, doc_id, "final text", headers)
    await _ok(client.post(f"/api/changesets/{cs_id}/publish"))
    await _settle()
    events.clear()

    await _ok(client.post(f"/api/changesets/{cs_id}/revert"))
    await _settle()

    doc = await _doc(client, doc_id)
    assert (doc["body"]["title"], doc["published"]) == ("final text", False)
    assert events == [("document.unpublished", doc_id)]
    # A draft in no changeset is one nobody sees: it waits in the default one.
    staging = await _ok(client.get("/api/changesets/default"))
    assert doc_id in str(staging)


async def test_reverting_a_takedown_puts_the_post_back(client):
    doc_id = await _live(client, "post")
    cs_id, headers = await _changeset(client)
    await _ok(
        client.post(
            f"/api/documents/{doc_id}/draft-publish-state",
            json={"published": False},
            headers=headers,
        )
    )
    await _ok(client.post(f"/api/changesets/{cs_id}/publish"))
    assert (await _doc(client, doc_id))["published"] is False

    await _ok(client.post(f"/api/changesets/{cs_id}/revert"))

    assert (await _doc(client, doc_id))["published"] is True


async def test_revert_is_refused_whole_when_one_post_was_published_since(client):
    """Including by its own Publish button, which belongs to no changeset."""
    first, second = await _live(client, "first"), await _live(client, "second")
    cs_id, headers = await _changeset(client)
    await _retitle(client, first, "first new", headers)
    await _retitle(client, second, "second new", headers)
    await _ok(client.post(f"/api/changesets/{cs_id}/publish"))
    await _retitle(client, second, "second newest")
    await _ok(client.post(f"/api/documents/{second}/publish"))

    resp = await client.post(f"/api/changesets/{cs_id}/revert")

    assert resp.status_code == 409
    assert (await _doc(client, first))["body"]["title"] == "first new"
    assert (await _doc(client, second))["body"]["title"] == "second newest"


async def test_revert_says_which_deletions_it_could_not_undo(client):
    edited, deleted = await _live(client, "edited"), await _live(client, "deleted")
    cs_id, headers = await _changeset(client)
    await _retitle(client, edited, "new", headers)
    await _ok(
        client.post(
            f"/api/documents/{deleted}/draft-delete", json={"deleted": True}, headers=headers
        )
    )
    await _ok(client.post(f"/api/changesets/{cs_id}/publish"))

    alone = await client.post(f"/api/changesets/{cs_id}/revert/{deleted}")
    result = await _ok(client.post(f"/api/changesets/{cs_id}/revert"))

    assert alone.status_code == 409
    assert result["document_ids"] == [edited]
    assert result["not_restored"] == [deleted]
