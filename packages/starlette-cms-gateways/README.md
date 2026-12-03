# starlette-cms-gateways

Gateway framework for [starlette-cms](https://github.com/joellithgow95/astraeus) — pull data from external
services into your CMS as documents, with deduplication, incremental sync, and CLI tooling built in.

Part of the [Astraeus](https://github.com/joellithgow95/astraeus) data platform for Python/Starlette developers.

## Install

```bash
pip install starlette-cms-gateways
```

Optional extras:

```bash
pip install "starlette-cms-gateways[mcp]"   # MCP server tools
```

## Quickstart

Define a block type for your gateway data in your own app:

```python
from starlette_cms.registry import block
from starlette_cms.fields import TextField, URLField

@block("spotify_liked_song")
class SpotifyLikedSongBlock:
    track_name:  str = TextField()
    artist_name: str = TextField()
    spotify_url: str = URLField()
    liked_at:    str = TextField()
```

Implement the gateway:

```python
from starlette_cms_gateways import BaseGateway, GatewayItem
from collections.abc import AsyncIterator

class SpotifyLikedSongsGateway(BaseGateway):
    service_name = "spotify_liked_songs"
    block_type   = "spotify_liked_song"
    auto_publish = True

    async def fetch(self) -> AsyncIterator[GatewayItem]:
        async for track in self.spotify.iter_liked_songs():
            yield GatewayItem(
                import_ref=f"spotify:liked:{track['id']}",
                slug=f"spotify-liked-{track['id']}",
                body={
                    "track_name":  track["name"],
                    "artist_name": track["artists"][0]["name"],
                    "spotify_url": track["external_urls"]["spotify"],
                    "liked_at":    track["added_at"],
                },
            )
```

Register it as an entry point:

```toml
# pyproject.toml
[project.entry-points."starlette_cms_gateways.gateways"]
spotify-liked-songs = "myapp.gateways.spotify:SpotifyLikedSongsGateway"
```

Sync:

```bash
gateways sync spotify-liked-songs \
    --cms-url https://cms.example.com \
    --api-key $CMS_API_KEY
```

## How it works

The framework handles everything except the external API call:

- **Deduplication** — each `GatewayItem` carries an `import_ref` (stable external ID). On sync, the
  framework queries the CMS for an existing document with that `import_ref` and decides create / update /
  skip based on a content hash stored in `meta`.
- **Idempotent syncs** — running `sync` twice on the same data is safe; unchanged items are skipped
  (content hash comparison), so re-syncing is cheap and has no side effects.
- **The cursor and job history live in the CMS** — in its own database, so they persist and are
  backed up with the content. A worker outside the CMS process (the CLI, an MCP sidecar) reads and writes
  them through the gateway API, so there is one cursor however a run starts. The framework still does not
  inject a `since` into `fetch()`: a gateway that wants a datetime cursor calls `await
  self.resolve_window()` (see the iNaturalist example); one that doesn't need a cursor just fetches
  everything and lets the content-hash skip keep re-runs free (see the Spotify example). After any run that
  did not raise, the cursor moves to the run's start. Documents a run left alone (a person's draft is in the
  way) or failed on are *reported* in the result, not remembered: an incremental run meets them again only if
  the source changes, so catch them up with an `all_time` or `custom` run. `get_last_synced()` is for the
  admin page's "Last synced" label only, never a cursor. See ADR 023.
- **A run is one changeset, published once** (`auto_publish = True`): one publish, so one `changeset.published`
  webhook (one site build), all or nothing. If the publish fails the run raises and the cursor stays, so the
  next run finishes the documents. A gateway with `auto_publish = False` leaves the changeset open for review.

## CLI

```bash
gateways list                             # list installed gateways
gateways sync <name> --cms-url ... \      # run a sync; the cursor lives in the CMS
    --api-key ... [--range all_time]
```

## `BaseGateway` reference

| Attribute | Type | Description |
|---|---|---|
| `service_name` | `ClassVar[str]` | Unique service identifier |
| `block_type` | `ClassVar[str]` | CMS block type name for synced documents |
| `auto_publish` | `ClassVar[bool]` | Publish documents immediately on sync (default `False` — creates drafts) |
| `immutable` | `ClassVar[bool]` | Documentary marker: gateway records are append-only (default `False`) |

| Method | Signature | Description |
|---|---|---|
| `fetch` | `() → AsyncIterator[GatewayItem]` | **Implement this.** Yield items from the external service. |
| `sync` | `() → SyncResult` | Framework-provided. Calls `fetch()` and upserts all items. |

## `GatewayItem` reference

| Field | Type | Description |
|---|---|---|
| `import_ref` | `str` | Stable external ID, e.g. `"spotify:liked:abc123"` |
| `slug` | `str` | URL-safe CMS slug, e.g. `"spotify-liked-abc123"` |
| `body` | `dict` | Block field values |
| `published` | `bool` | Override per-item (default: gateway's `auto_publish`) |

## Examples

See [`examples/`](./examples/) for full implementations:

- [`examples/spotify_liked_songs/`](./examples/spotify_liked_songs/) — Spotify liked songs with the Spotipy library
- [`examples/inaturalist_outings/`](./examples/inaturalist_outings/) — iNaturalist observations grouped into outings

## Mutable vs. immutable gateway items

By default, synced documents are **mutable** — you can patch them via the CMS
API, the MCP server, or the editor UI after they are synced.  This lets you add
notes, tags, ratings, or any other annotations on top of the imported data.

To opt into **immutable** (audit-trail) behaviour for a gateway:

1. Register your block with `append_only=True`:

   ```python
   @block("my_event", append_only=True)
   class MyEventBlock:
       ...
   ```

2. Set `immutable = True` on your gateway class:

   ```python
   class MyGateway(BaseGateway):
       service_name = "my_service"
       block_type   = "my_event"
       immutable    = True          # ← declarative marker for tooling
   ```

The `immutable` flag on the gateway is documentary — the CMS enforces
`append_only` at the API layer.  Tooling (`gateways list`, MCP introspection)
reads `immutable` to describe the gateway's intent.

## Requirements

- Python 3.12+
- starlette-cms ≥ 0.5 (with `import_ref` support — schema version 2+)

## License

MIT
