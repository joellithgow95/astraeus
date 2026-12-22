# Threat Model — Astraeus

Repo-level threat model for [joellithgow95/astraeus](https://github.com/joellithgow95/astraeus),
used to triage security findings and guide hardening across its packages (`starlette-cms`,
`astraeus-media`, `starlette-editor`, `starlette-cms-gateways`, `astraeus-portal`).

---

## 1. System scope & assets

| Asset | Where it lives | Impact if compromised |
|---|---|---|
| Published & draft documents (`content.db`) | SQLite (or Postgres) + Litestream R2 backups | Unauthorized site edits, defacement on next static build, exposure of unpublished drafts |
| Media originals (`jlithgow-media` / private bucket) | Private S3/R2 bucket + `media.db` catalog | Exposure of unedited originals (e.g. raw TIFFs/EXIF), storage exhaustion |
| Public media renditions (`derivatives_bucket`) | Public R2/CDN bucket | Unauthorized image hosting, cache poisoning, storage cost growth |
| Auth secrets (`session_secret`, `api_key`, OIDC `client_secret`) | Host env / Kubernetes Secrets | Full admin write access to documents, webhooks, and media |
| Downstream credentials (R2 keys, Spotify/iNat tokens, deploy hook keys) | Host env / Kubernetes Secrets | Cloud storage tampering, unintended production site builds, third-party API abuse |

## 2. Deployment assumptions & trust boundaries

Astraeus is a library monorepo; security posture depends on how the host app exposes it.
The primary production deployment (`joellithgow.com`) enforces these boundaries:

1. **Public static site vs. CMS backend:** Static HTML/CSS/JS and pre-rendered media
   renditions are public. The CMS backend itself runs **tailnet-only** (no public ingress),
   with `read_auth=True` on `starlette-cms` and `require_read_auth=True` on `astraeus-media`.
2. **Cluster network boundary:** The CMS namespace denies ingress by default via Kubernetes
   `NetworkPolicy`, admitting only tailnet devices (excluding cluster node IPs) and
   intra-namespace workloads. Unrelated pods (such as AI sandboxes) cannot reach CMS or
   MCP ports.
3. **Human admin authentication:** Browser sessions authenticate through an external
   passkey OIDC provider (`OIDCConfig` — authorization code + PKCE, JWKS signature
   verification, fail-closed `allowed_subjects`) and receive a stateless HMAC-SHA256
   `HttpOnly; SameSite=Lax` `cms_session` cookie.
4. **Machine / agent authentication:** CI builds, gateways, and MCP servers authenticate
   with bearer API keys (`Authorization: Bearer ...`). MCP HTTP servers do not implement
   transport auth themselves and must sit behind an authenticating reverse proxy or run
   over stdio.

## 3. Attacker profiles

- **A1 — Unauthenticated internet attacker:** Can reach only public static assets and
  public R2 renditions (and the external OIDC IdP). Cannot reach the CMS or MCP endpoints
  in the recommended tailnet-only topology; if a deployment *does* expose Astraeus publicly,
  A1 can probe all HTTP/WebSocket routes.
- **A2 — Compromised cluster neighbor (lateral movement):** Code running in another
  namespace on the same k3s cluster (e.g. an agent sandbox with open egress) trying to
  reach CMS APIs, MCP sidecars, or metadata/internal services.
- **A3 — Compromised or prompt-injected MCP client:** Holds a valid MCP token or runs
  locally with tool access; can invoke registered CMS, gateway, or media MCP tools,
  including `upload_asset(source_url=...)`.
- **A4 — Authenticated admin mistake / CSRF / XSS:** An admin browser visiting an
  untrusted site while holding a `cms_session` cookie, or pasting untrusted HTML/SVG into
  a document.

## 4. Key attack scenarios & mitigations

### S1. Unauthenticated access to drafts, schema, or media originals
- **Risk:** With `read_auth=False` (CMS) or `require_read_auth=False` (media), anyone who
  can reach the service can read documents, list all media keys, or obtain presigned URLs
  for private originals (`astraeus#42`).
- **Mitigations:**
  - Set `read_auth=True` on `CMS(...)` and `require_read_auth=True` on `MediakitConfig`.
  - Serve public site images directly from `derivatives_public_url` (pre-rendered on
    upload) so `/media` never needs anonymous access.
  - Keep the CMS off public tunnels (tailnet + `NetworkPolicy`).

### S2. IIIF CPU / storage exhaustion (image bomb / unbounded transforms)
- **Risk:** If `/media/iiif/...` is reachable unauthenticated, an attacker can request
  arbitrary `(region, size)` combinations to trigger unbounded Pillow renders and R2
  object writes (`astraeus#41`), or upload decompression bombs.
- **Mitigations:**
  - `require_read_auth=True` + tailnet-only hosting prevents unauthenticated triggering.
  - Default `prerender_sizes` pre-renders the site's 1200px embed width on upload so
    readers hit static R2 objects directly.
- **Residual gap:** Pillow `MAX_IMAGE_PIXELS` uses library defaults and `parse_iiif_params`
  does not enforce a size allow-list yet for public IIIF deployments (`astraeus#41`).

### S3. SSRF via `astraeus-media` MCP `upload_asset(source_url=...)`
- **Risk:** A prompt-injected or compromised MCP client (A3) supplies an internal URL
  (`http://169.254.169.254/...`, cluster ClusterIP, tailnet IP, or redirect chain to a
  private IP) to exfiltrate internal responses or probe the cluster from inside the pod.
- **Mitigations:**
  - `astraeus_media/mcp/fetch.py` enforces `https://` only, resolves DNS and blocks
    loopback/private/link-local/CGNAT/reserved IP ranges before connecting, disables
    blind redirects (re-validating each hop), enforces image `Content-Type` and a 25 MiB
    size ceiling.
- **Residual gap:** DNS rebinding between pre-flight resolution and `httpx` connection is
  mitigated best by pairing `fetch.py` with cluster egress `NetworkPolicy` blocking RFC1918
  / CGNAT / metadata destinations from `cms-media-mcp`.

### S4. Session cookie / OIDC login bypass or account takeover
- **Risk:** Forged session cookie, OIDC CSRF (`state` omission), ID token replay
  (`nonce` omission), `alg: none` / key confusion, or unauthorized user at the IdP
  signing in.
- **Mitigations:**
  - `starlette_cms/oidc.py` enforces PKCE (`S256`), HMAC-signed `state`/`nonce` cookie
    with 10-minute TTL, strict algorithm allow-list (`RS256`, `PS256`, `ES256`, `EdDSA`),
    full JWKS signature + `iss`/`aud`/`exp`/`nonce` validation, and fail-closed
    `allowed_subjects` allow-listing.
  - Session cookies use `HttpOnly; SameSite=Lax`, HMAC-SHA256 (`hmac.compare_digest`),
    and `Secure` whenever served over HTTPS (`X-Forwarded-Proto: https` or `https://`).
  - Removing `CORS_ORIGINS` eliminates cross-origin credentialed requests.

### S5. Webhook SSRF / credential leakage
- **Risk:** An attacker with write auth registers a webhook pointing at an internal
  cluster service, or webhook payloads leak sensitive field values.
- **Mitigations:**
  - Webhook registration requires admin/API-key auth.
  - Webhook payloads carry document metadata/IDs only, never field values (ADR 027).
- **Residual gap:** Webhook target URLs are not SSRF-filtered at registration time;
  acceptable while only trusted admins/keys have write access.

### S6. Prompt-injected MCP tool abuse
- **Risk:** An agent reading untrusted web content is tricked into calling
  `delete_document`, `delete_asset`, or `publish_document`.
- **Mitigations:**
  - Destructive tools carry `ToolAnnotations(destructiveHint=True)` so clients prompt for
    approval.
  - New drafts land in a staging changeset (`default_changeset="Staging"`) rather than
    publishing immediately.
  - Continuous Litestream replication to R2 (with a separate backup-only R2 token)
    provides point-in-time recovery.

### S7. Stored XSS via rich text / SVG drawings
- **Risk:** Malicious HTML/JS injected into `RichTextField`, `DoodleField`, or
  `DrawingField` executes in the admin shell or on the public static site.
- **Mitigations:**
  - `verify_collab=True` (ADR 024) validates ProseMirror steps against the server schema.
  - `Doodle` and `Drawing` fields are validated as strict Pydantic coordinate/path models
    (`starlette_cms/drawing.py`), not raw SVG strings.
  - Consumer frontends must avoid rendering untrusted HTML without sanitization.

## 5. Verification & review triggers

Re-review this threat model whenever:
- Any CMS or MCP route is exposed to the public internet.
- Multi-user or untrusted-writer roles are introduced (reopens ADR 021/024 assumptions).
- A new external fetch, file upload parser, or webhook/OAuth flow is added.
