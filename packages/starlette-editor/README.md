# starlette-editor

Visual editing UI for [starlette-cms](../starlette-cms/) — ProseMirror-based rich text, auto-generated form fields, block canvas, and image picker — all driven from your block schema.

Part of the [Astraeus](https://github.com/joellithgow95/astraeus) content stack.

---

## Install

```bash
pip install starlette-editor
```

## Quickstart

```python
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette_cms import CMS
from starlette_editor import Editor

cms = CMS(database_url="sqlite:///./content.db")
editor = Editor(cms=cms, mount_path="/editor")

app = Starlette(
    routes=[
        Mount("/", app=cms.app),
        Mount("/editor", app=editor.app),
    ],
    lifespan=cms.lifespan,
)
```

Editor UI available at: **`/editor/shell`**

---

## Configuration

```python
Editor(
    cms=cms,
    mount_path="/editor",        # where the editor sub-app is mounted (default: /editor)
    media_base="/media",         # optional: mount path of astraeus-media — enables Media and the image picker
    auth=lambda r: bool(r.user), # optional: callable (request) -> bool protecting /shell
)
```

**Media.** With `media_base` set, the shell has a **Media** section under the types (`/editor/#media` opens it): a grid of the library with a filter, upload by button or drop, and for a chosen image its URL for posts, alt text and tags, which save as they change, and Delete. It calls astraeus-media's HTTP API on the same origin with the login cookie, so the two need the same login. An `ImageField`, and a `JSONField` whose `schema` hint has `src` and `alt` properties (a post's card image, say), get a picker built from the same grid; picking fills `src` with the absolute 1200-wide IIIF URL and `alt` from the library's alt text. The code is in `editor_src/media/`.

**Initialization order:** Create the `CMS` instance first, register all blocks, then create `Editor`. `Editor.__init__` registers `/api/editor-schema` on the CMS via `register_extension_route()`.

---

## Auth

Pass any sync or async callable that takes a `Request` and returns `bool`:

```python
# Sync
Editor(cms=cms, auth=lambda r: r.headers.get("X-Admin") == "secret")

# Async
async def require_session(request):
    return await request.session.get("user") is not None

Editor(cms=cms, auth=require_session)
```

Unauthenticated requests to `/shell` receive a `401 Unauthorized` response.

---

## Frontend development

The editor frontend is a bundled vanilla JS application (no framework).
The built artifact at `starlette_editor/static/editor.js` is committed to the repo.

To rebuild after modifying source files in `editor_src/`:

```bash
cd packages/starlette-editor

# Install frontend dependencies (once)
npm ci

# Production build → starlette_editor/static/editor.js
npm run build

# Dev build with inline source maps
npm run build:dev

# JS unit tests
npm test

# Or use make:
make build-frontend
make test-js
```

Source layout:

```
editor_src/
  index.js              ← boot(), buildShell(), DOMContentLoaded handler
  api.js                ← authenticated fetch helpers
  state.js              ← shared state, setState()
  prosemirror/
    markdown.js         ← markdownToPmDoc(), pmDocToMarkdown()
    toolbar.js          ← toolbar command execution and active-state tracking
    mount.js            ← mountProseMirrorEditors(), destroyPmInstances()
  components/
    block-canvas.js     ← ListField / BlockField interactive card canvas
    image-picker.js     ← astraeus-media iframe picker widget
    toast.js            ← toast notification system
    confirm.js          ← confirmation dialog
    meta-panel.js       ← document metadata panel
  standard/
    utils.js            ← pure utility functions (humanizeType, docTitle, etc.)
    fields.js           ← fieldWidget() dispatch, buildFieldGroup()
    render.js           ← renderTypeList, renderDocList, renderHeader, renderForm
    actions.js          ← selectType, selectDoc, saveDocument, togglePublish, etc.
```

All ProseMirror packages are bundled from npm — no CDN dependency at runtime.

---

## How it works

1. `Editor.__init__` registers a `/api/editor-schema` endpoint on the CMS.
2. The browser loads `/editor/shell` — a server-rendered HTML page that injects config and loads the JS bundle.
3. `editor.js` boots, fetches `/api/editor-schema`, and auto-generates a form UI from the block schema.
4. CRUD operations go directly to the CMS's own `/api/documents/*` endpoints — the editor is a thin client.

---

## Inline editing on a static site

A site loads `/editor/embed.js` and the editor edits the page in place when you are logged in. The page tells it what is editable:

| Attribute | On | Meaning |
|---|---|---|
| `data-cms-id`, `data-cms-type` | a card | The document this card shows |
| `data-cms-field="title"` | an element in the card | The field that element edits |
| `data-cms-collapsible` | a body field | Show an Expand toggle instead of mounting the editor straight away |

### Showing drafts on a listing

A static site is built from published documents, so a post that has never been published has no card to edit. A listing can opt in to having the editor draw them in the browser for a logged-in visitor:

```html
<div data-cms-list="blog_post"> …the built cards… </div>

<template data-cms-draft-template="blog_post">
  <article>
    <time data-cms-fill="publish_date" data-cms-fill-format="date"></time>
    <span data-cms-field="title" data-cms-fill="title"></span>
    <p data-cms-field="description" data-cms-fill="description"></p>
    <div data-cms-field="body_markdown" data-cms-collapsible
         data-cms-fill="body_markdown" data-cms-fill-format="excerpt"></div>
  </article>
</template>
```

**Where a draft lands.** By default a drawn card goes on top of the list. A feed split over pages (by quarter, by year) should say which dates each page holds, and give each card its date, so a draft lands among the live posts at its own date, on its own page:

```html
<div data-cms-list="blog_post" data-cms-list-from="2026-10-01" data-cms-list-until="2027-01-01">
  <article data-cms-id="…" data-cms-date="2026-11-03T00:00:00.000Z">…</article>
</div>
```

`data-cms-list-from` is inclusive and `-until` exclusive. Either can be left out for an open end. Leave `until` off the newest page, because a draft with no date lands there. `data-cms-list-date` names the date field (default `publish_date`). Cards stay newest first, and a draft goes above live posts of the same date. Give every page the template, because a draft dated in an older page's range is drawn there and nowhere else. When a draft's date changes, it moves.

A feed can show several document types: name them space-separated (`data-cms-list="blog_post definition"`) and give each its own `<template data-cms-draft-template="…">`. A type with no template is not drawn.

The template holds one card, built from the same markup and classes as a real one so the site's own styles apply. `data-cms-fill="<field>"` sets that element's text from the draft; `data-cms-fill-format` is `date` or `excerpt` (plain text of a rich-text or text field, shortened). Fields the editor can edit (`data-cms-field`) are editable on the drawn card; a template with none draws a read-only preview.

**The site draws the rest.** A template can only fill text, and what else a card shows (slices of data, a beat form, images, tags) is the site's to draw with its own code, so the preview matches what its build makes. After drawing a draft card, and for a live card whose unpublished edits the lens includes, the editor dispatches a bubbling `astraeus:preview` event on the card:

| `detail` | |
|---|---|
| `doc` | The document with its draft applied (the API's `?draft=true` shape), or `null`: put the card back as built |
| `cmsBase`, `lens` | The CMS origin and the lens |
| `inLens(id)` | Whether an unpublished change to document `id` is in the lens, so a staged link that a draft post picks shows as staged |
| `changed` | Ids whose content changed since the last preview, for the site's caches |
| `waitUntil(promise)` | Hand back the drawing; the editor waits for it |

A site that does not listen gets the template's text alone. A list (`data-cms-list`) with no template draws no drafts, but its live cards are still previewed, so an older page of a feed shows its posts' unpublished edits too.

**It stays live.** While the lens shows anything beyond the live site, the editor listens on `/api/events` (the login cookie authorises it): a field changed anywhere (the shell, an agent over MCP, another tab) refills that card's template text, except fields being edited in place, and asks the site to draw it again; a change to another document asks the site to redraw every previewed card, naming the id; a document created, deleted or published draws the lens again (`embed/live-preview.js`).

The toolbar's picker decides which drafts appear: **Live + all drafts** (the default), **Live only**, or **Live + one open changeset**. The page follows it at once: the drafts it names are drawn on page load and redrawn when you pick another, read-only until you press **Edit**, which makes them editable like the built cards. Choosing a changeset also makes it the one edits are saved into. The choice is remembered per browser. Drawn drafts are labelled "Draft · not live"; live posts with unpublished edits are labelled "Unpublished edits". Neither Discard nor the single-document Publish fallback touches a drawn draft, so a post you only looked at is never wiped or shipped.

**Publish** ships the changeset you are working in. If this browser has not picked one (a phone, a fresh login), it ships the CMS's default changeset (`CMS(default_changeset=…)`, [ADR 025](../../docs/decisions/025-default-changeset.md)), and the confirm names it and how many documents it holds. With no default and nothing picked, it publishes the one post on the page.

Reload (Close, Discard, Publish) returns the page to what visitors see.

### The editor's own chrome

The changeset panel, chat panel, publish drawer and toasts are written against the shared design tokens and `editor.css` classes. A host site loads neither (and must not: `tokens.css` defines `:root` variables and `editor.css` styles `.btn`), so `embed/styles.js` supplies what they need, scoped to the editor's own elements, and `embed-styles.test.js` keeps its token values equal to `tokens.css`. Add a token to a panel and that test fails until it is in `CHROME_TOKENS`.

---

## Field type mapping

| Python field class | Editor widget |
|---|---|
| `RichTextField` | ProseMirror rich text editor |
| `TextField` | `<input type="text">` (or `<textarea>` for long-name fields) |
| `ImageField` | astraeus-media iframe picker (falls back to text input) |
| `ListField` / `BlockField` | Block canvas: a card per block with move up/down; the add menu lists each block type with its docstring. A collapsed card says what it holds (`2026-10-01 – 2026-10-31`, `Links: 3`, a tag); a new card opens, and open cards stay open across a re-render. Fields inside a card get the same widgets as at the top level (dates, tags, references), with their label and help text |
| `SelectField` | `<select>` dropdown |
| `NumberField` | `<input type="number">` with min/max |
| `BoolField` | Toggle switch |
| `DocumentRef` | `<select>` of documents of `block_type` (text input when untyped) |
| `ListField(DocumentRef(...))` | A row per referenced document (move up/down, remove; an ID whose document is gone is shown as missing); search box adds by title (`?q=`). Also inside block cards. When the target type has a `URLField` (a `link`), pasting a URL no document holds offers "Create link for this URL": a short form (the URL, a title made from it, today for a date, any other required text) that saves a draft in the active changeset, else the default one, and adds it |
| `TagsField` | Chips; type-ahead from `GET /api/tags`; typed tags lowercased and hyphenated |
| `TagField` | The same input holding one chip; suggestions come from the `suggest_from` type |
| `DateField` | `<input type="date">`; cleared, an optional date is stored as null |
| `LinksField` | A card per link (URL, title, description, date, tag chips); paste a URL to add, move up/down, remove |
| `JSONField` | `<textarea>` with JSON pretty-printing |

---

## Status

All implementation phases complete. Self-contained bundle — no CDN dependency.
