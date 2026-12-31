# ADR 028 — The CMS process retries webhooks and publishes scheduled changesets

**Status:** Proposed (to be accepted when it merges). Supersedes the fire-and-forget delivery in
[ADR 006](006-webhooks-for-build-triggers.md); the rest of ADR 006 stands.  
**Date:** 2026-12-30

---

## Context

- The editor offers *Schedule…*, but a changeset only went out if something ran `cms scheduler run`. A
  deployment that did not set that up had changesets that stayed scheduled forever.
- That command builds a CMS with no document types, so it skips draft validation and reference checks, and it
  exited before its webhook was sent.
- A webhook was tried once. One failed deploy call left a published post off the site until the next publish.

## Decision

Both run inside the CMS process, tied to its lifespan (`cms.background`).

- **Schedule:** every `scheduler_interval` seconds (30 by default, `None` for off), and once at startup, so a
  changeset that came due during a restart goes out late rather than never.
- **Webhooks:** temporary failures are retried after 2 s, 10 s, 1 min and 5 min.

Publishing reads the changeset's status inside its transaction, so two checks at once still publish it once.

## Alternatives considered

- **A cron job that runs the CLI.** Needs setting up in every deployment, and can't validate.
- **A cron job that calls the HTTP API.** Validates, but still needs setting up, and fails silently if it isn't.
- **A webhook queue in the database.** Survives a restart. Not worth a table and its upkeep while the only
  receiver is an idempotent build hook that the next publish calls again. Reopen this if a receiver needs every
  event.

## Consequences

- Receivers can see an event twice. Build hooks don't mind.
- Retries waiting when the process stops are lost, and logged.
- ADR 015's rule against a scheduler in the CMS is about gateways, which run long jobs against outside
  services. It still holds.
