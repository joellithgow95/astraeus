# Astraeus — Agent Instructions

This is the Astraeus monorepo. Read this file before doing anything else.

---

## What this repo is

**Astraeus** is a governed data platform for Python/Starlette developers. Eight packages:

- **`starlette-cms`** — headless CMS (block registry, document API, webhooks, schema versioning)
- **`starlette-editor`** — visual editing UI (ProseMirror-based, auto-generated from block schema)
- **`astraeus-media`** — media management (S3-compatible storage, IIIF Image API, presigned uploads)
- **`starlette-cms-gateways`** — framework for pulling external service data into the CMS as documents
- **`starlette-cms-feedback`** — feedback and bug reports: admin page, auth-gated HTTP API on the CMS, MCP tools
- **`starlette-chat`** — governed AI chat collaborator with live ProseMirror collab
- **`astraeus-otel`** — shared OpenTelemetry configuration and testing utilities
- **`astraeus-portal`** — central navigation hub linking all admin interfaces

Each package is built to be independently installable. **None are published to PyPI yet** — there are no release tags and the `version` fields are hand-set and stale, so a consumer depends on this workspace by path (see `joellithgow/pyproject.toml`). Versioning becomes worth setting up when the first package is actually published.

**Reading the rest of this file with that in mind:** "publish independently" below means *can be*, not *are*. `uv.lock` and `packages/starlette-editor/package-lock.json` are committed, so every checkout and CI test the same versions. Consumers resolve their own.

**Why it exists:** Joel needed an agentic content backend for his personal site (joellithgow.com) and future client work. He wanted something he could use across projects — not a one-off backend. The agentic layer (MCP servers) is a first-class design goal, not a bolt-on.

**What it turned out to be:** Through real-world use, Astraeus has proven useful well beyond editorial content. Any structured data artifact that needs version history, authorship, approval workflow, and audit trail is a natural fit — intake forms, actuarial rule tables, AI pipeline prompts, eval datasets, curated test cases. The same primitives (blocks, documents, singletons, references, webhooks) serve all of these. See `docs/use-cases/` for worked examples.

---

## Before writing any code

1. Read `docs/architecture.md` — full system diagram and package relationships
2. Read `docs/roadmap.md` — phased implementation plan, what's done, what's next
3. Read the relevant ADR(s) in `docs/decisions/` for the area you're working in. ADRs are **immutable once accepted** (see *Key decisions*): follow the newest one, and note that a later ADR may supersede part of an earlier one
4. Check the relevant package's `README.md`. The original specs live on Joel's own machine (`~/Desktop/Personal/personal-starlette-plugins/`), outside this repo and unreachable from a cloud session: skip this step when the path does not exist, and ask Joel only if a question genuinely needs them

---

## Repo structure

```
astraeus/
├── CLAUDE.md                      ← you are here
├── pyproject.toml                 ← UV workspace root (no package here)
├── uv.lock                        ← resolved lockfile, committed
├── .python-version                ← 3.12
├── packages/
│   ├── starlette-cms/             ← implement first, everything depends on it
│   ├── starlette-editor/          ← implements after starlette-cms Phase 1
│   ├── astraeus-media/                  ← mostly independent, parallels starlette-cms
│   ├── starlette-cms-gateways/    ← gateway framework: sync loop, ownership, cursor state (ADR 015, 023)
│   ├── starlette-chat/            ← governed AI chat with live collab
│   ├── astraeus-otel/             ← OpenTelemetry config & test helpers
│   └── astraeus-portal/           ← central nav hub for admin interfaces
├── docs/
│   ├── architecture.md            ← system design and package relationships
│   ├── roadmap.md                 ← phased implementation plan
│   └── decisions/                 ← ADRs (numbered, immutable once written)
└── examples/
    └── demo/                      ← minimal full-stack integration example
```

---

## Development workflow

```bash
# Install everything (all packages and extras, as CI does)
uv sync --all-packages --all-extras

# Run all tests
uv run pytest packages/

# Run one package's tests
uv run pytest packages/starlette-cms/

# Type check
uv run pyright packages/starlette-cms/

# Lint
uv run ruff check packages/
uv run ruff format packages/
```

---

## Conventions

### Code style
- Python 3.12+, type annotations everywhere
- Pydantic v2 for all data models
- `from __future__ import annotations` at the top of every file
- Async-first — all I/O is async
- Match the docstring style already in the codebase (brief summary, `::` code examples)

### Package boundaries
- `starlette-editor` depends on `starlette-cms` — never the reverse
- `astraeus-media` has no dependency on either CMS package
- `starlette-cms` has an optional soft dependency on `astraeus-media` via the `MediaBackend` protocol — it never imports astraeus-media directly

### Writing documents: every field is live (ADR 027)
A document is written two ways: the **collab path** (steps applied in order by a rich-text field's `CollabAuthority` and broadcast to every editor) and the **CRUD path** (`PATCH /api/documents/{id}`). Which one a change takes depends on the field:
- **Rich-text fields (post bodies) have one writer: the authority.** The editor sends steps over the WebSocket. Anything else sends **anchored edits** to `POST /api/documents/{id}/edit` (MCP `edit_document_body`): `{find, replace}`, `{section, replace}`, `{insert, after_heading | at}`, resolved against the live document, all or nothing. Never rewrite a whole body to change part of it.
- A whole rich-text replace through PATCH must carry `base_version` (the `draft_version` read with `?draft=true`); a stale one is refused with 409, and one is required while an editor has the field open.
- **Plain fields (title, tags, image, dates, refs) are last-writer-wins per field, and live:** every PATCH broadcasts the values it set as a `document.fields` event on `/api/events`, and the shell saves each changed field on its own (`editor_src/field-sync.js`), so there is no Save button for an existing document. Never put field values in a webhook payload. Lifecycle actions (publish, discard, changesets) stay commands, and any that changes a rich-text field must tell the authority (`CollabManager.apply_external_update`).
- New code that writes rich text from outside the editor goes through `CollabManager` (`edit_content`, `apply_external_update`), never straight to `draft_body`.

### Every feature has two editing surfaces: the shell and the live site
Content is edited in two places, and both are first-class: the **editor shell** (`/editor/`, forms generated from the block schema) and the **embed** (`editor_src/embed/`, the toolbar and inline editing on the published static site, see the editor README *Inline editing on a static site*). Joel previews and does his final edits on the live site before publishing, so a feature that only works in the shell is not done. When you add or change a field type, document type, slice, or anything that changes how a document renders:
- **Edit:** it needs a widget on both surfaces (`registerFieldWidget` is shared; the embed registers its own in `embed/index.js`), or the PR says why the embed doesn't need one.
- **Preview drafts:** a draft of it must show on the site before it is published, through the toolbar's lens (*Live + all drafts*, *Live + a changeset*), including a document type with no page or card of its own (it shows through whatever references it). Check what `embed/drafts.js` draws for it, not only what the shell shows.
- **UX on both:** when a request names only one surface, think through the other and say in the PR what it looks like there; ask Joel if the right behaviour isn't obvious.
- **Verify on both:** for a change to the embed, run it against a page that uses it (a site's listing with a draft in a changeset), not only the Vitest suite.

### Testing
- Every public function gets a test
- **Anything that touches draft, publish, changeset or sync-state semantics is tested against a real in-process CMS** (below), never against mocked HTTP: a mock can only say what you told it the CMS does. `respx` is for faking *external* services (iNaturalist, Spotify) and for pinning the request shape of pure client plumbing
- Use `starlette_cms.testing.RegistryTestCase` for tests that need a CMS instance — never share state between tests
- `httpx.AsyncClient` with `transport=ASGITransport(app=cms.app)` for HTTP endpoint tests

### Commits
- Conventional commits: `feat:`, `fix:`, `test:`, `docs:`, `chore:`
- End commit messages with a `Co-Authored-By:` line naming the model that wrote them

---

## Current status

See `docs/roadmap.md` for the full phased plan and current progress.

**Short version:** Phases 0–14 complete. starlette-cms: core, schema versioning, webhooks, testing utilities, field types, singletons, immutable fields, DocumentRef, list filters, MCP server, observability. astraeus-media: storage backend, catalog, upload flow, processing pipeline (EXIF strip, WebP conversion, dimension cap; opt-in with `keep_originals=False`, as originals are kept untouched by default and IIIF cuts every rendition from them), IIIF Image API Level 1, asset/references routes, auth, admin UI, MCP server, CLI. starlette-editor: fully polished and PyPI-ready — ProseMirror-based editor with npm-bundled assets (no CDN), real markdown serialization, 83 JS unit tests (Vitest), 19 Python integration tests, build pipeline (esbuild + Makefile). starlette-cms-gateways: gateway framework implemented and in use by joellithgow.com — `BaseGateway`/`CMSClient`/CLI/admin UI/MCP, field ownership with no-op re-syncs, sync ranges, and (ADR 023) a cursor and job history kept in the CMS database, with a run's writes published as one changeset. starlette-chat: governed AI chat collaborator (Phases CH-1 through CH-6). astraeus-portal: central nav hub with card grid and compose_app convenience (Phase POR-1).

---

## Key decisions already made (don't relitigate)

- UV workspace monorepo — one workspace resolve (`uv.lock` is committed); packages are built to publish independently, though none is published yet
- starlette-cms is headless-first — no built-in admin UI
- Plugin composition via `register_extension_route()` — editor extends CMS, not peer coupling
- MCP servers are optional HTTP client wrappers (`[mcp]` extra), not embedded in package core
- Webhooks handle build triggers — no direct Netlify/Vercel integration
- Content-addressed storage keys in astraeus-media (`originals/{sha256_prefix}/{filename}`)
- Two-form block decorator: `@cms.block()` (immediate) vs `@block()` (deferred/standalone)
- Every field is live: rich text through the collab authority (anchored edits from outside the editor), plain fields last-writer-wins per field (ADR 027, proposed)

See `docs/decisions/` for the full rationale on each.

**ADRs are immutable once written.** A decision that changes gets a *new* ADR that names what it supersedes; the old one only gains a status line pointing at it (ADR 015 → ADR 023 is the first case). Never amend an accepted ADR's decision in place. ADR 015's "Design History" amendments 1–4 predate this rule and stay as written.

---

## Use cases

See `docs/use-cases/` for the full set of worked examples. These are not just illustrations — they
directly inform roadmap priorities and surface new primitives.

**Primary (original design driver):**
- [`personal-site-joellithgow.md`](docs/use-cases/personal-site-joellithgow.md) — agent-driven publishing for joellithgow.com; drives MCP server, webhook→build trigger, editor auto-generation

**Extended (discovered through real-world application):**
- [`vpp-underwriting-intake.md`](docs/use-cases/vpp-underwriting-intake.md) — structured intake forms as governed documents
- [`vpp-rule-governance.md`](docs/use-cases/vpp-rule-governance.md) — actuarial rule tables as singleton governed config
- [`vpp-eval-dataset.md`](docs/use-cases/vpp-eval-dataset.md) — human-scored AI runs as documents with references
- [`vpp-test-case-library.md`](docs/use-cases/vpp-test-case-library.md) — curated test scenarios as authored fixtures
- [`vpp-prompt-versioning.md`](docs/use-cases/vpp-prompt-versioning.md) — AI pipeline prompts as versioned governed config

**Joel's personal site** (`github.com/joellithgow95/joellithgow`) lives in its own repo and is **not** in this monorepo. During development it points at local workspace packages via `[tool.uv.sources]`.
