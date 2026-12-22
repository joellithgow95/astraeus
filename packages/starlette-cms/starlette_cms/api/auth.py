"""Session auth endpoints — /api/auth/login, /api/auth/logout, /api/auth/me"""

from __future__ import annotations

from html import escape
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import bcrypt
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from starlette_cms.oidc import OIDCClient, OIDCError
from starlette_cms.session import generate_session_token, validate_session_token

if TYPE_CHECKING:
    from starlette_cms.app import CMS

_SESSION_COOKIE = "cms_session"
_OIDC_TX_COOKIE = "cms_oidc_tx"
_COOKIE_MAX_AGE = 86400  # 24 hours


def _is_https(request: Request) -> bool:
    return (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto") == "https"
    )


def _safe_next(request: Request, next_url: str) -> str:
    is_localhost = request.url.hostname in ("localhost", "127.0.0.1", "::1")
    if next_url and (
        (next_url.startswith("/") and not next_url.startswith("//"))
        or (is_localhost and next_url.startswith("http://localhost"))
    ):
        return next_url
    return "/"


def _session_cookie_header(request: Request, token: str, *, max_age: int) -> str:
    secure_flag = "Secure; " if _is_https(request) else ""
    return (
        f"{_SESSION_COOKIE}={token}; "
        f"HttpOnly; {secure_flag}SameSite=Lax; "
        f"Max-Age={max_age}; Path=/"
    )


def _login_html(
    error: str | None = None,
    next_url: str = "",
    mount: str = "",
    *,
    show_password: bool = True,
    oidc_provider: str | None = None,
) -> str:
    error_block = f'<p class="error">{escape(error)}</p>' if error else ""
    next_value = escape(next_url, quote=True)
    next_field = f'<input type="hidden" name="next" value="{next_value}">' if next_url else ""
    oidc_href = f"{mount}/api/auth/oidc/login"
    if next_url:
        oidc_href += f"?{urlencode({'next': next_url})}"
    oidc_block = (
        f'<a class="oidc-btn" href="{escape(oidc_href, quote=True)}">'
        f"Sign in with {escape(oidc_provider)}</a>"
        if oidc_provider
        else ""
    )
    divider = '<hr class="divider">' if (oidc_provider and show_password) else ""
    password_block = (
        f"""<form method="POST">
      {next_field}
      <label for="username">Username</label>
      <input type="text" id="username" name="username" autocomplete="username" required>
      <label for="password">Password</label>
      <input type="password" id="password" name="password" autocomplete="current-password" required>
      <button type="submit">Sign in</button>
    </form>"""
        if show_password
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>CMS Login</title>
  <link rel="stylesheet" href="{mount}/static/tokens.css">
  <script src="{mount}/static/theme.js"></script>
  <style>
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      background: var(--bg-base);
      color: var(--text-primary);
      font-family: var(--font-sans);
      display: flex;
      align-items: center;
      justify-content: center;
      /* 100vh excludes the iOS URL bar. */
      min-height: 100dvh;
      padding: var(--space-4);
    }}
    .card {{
      background: var(--bg-surface);
      border: 1px solid var(--border-default);
      border-radius: var(--radius-lg);
      padding: var(--space-8);
      width: 100%;
      max-width: 360px;
    }}
    h1 {{
      font-size: var(--font-size-xl);
      font-weight: 600;
      margin-bottom: var(--space-6);
      color: var(--text-primary);
    }}
    label {{
      display: block;
      font-size: var(--font-size-md);
      font-weight: 500;
      color: var(--text-secondary);
      margin-bottom: var(--space-1);
    }}
    input[type="text"], input[type="password"] {{
      width: 100%;
      min-height: var(--target-min);
      padding: var(--space-2) var(--space-3);
      background: var(--bg-input);
      border: 1px solid var(--border-default);
      border-radius: var(--radius-sm);
      color: var(--text-primary);
      /* iOS zooms the page when focusing anything below 16px. */
      font-size: var(--font-size-input);
      margin-bottom: var(--space-4);
      outline: none;
      transition: border-color var(--transition-fast);
    }}
    input[type="text"]:focus, input[type="password"]:focus {{
      border-color: var(--border-focus);
    }}
    button {{
      width: 100%;
      min-height: var(--target-min);
      padding: var(--space-2);
      background: var(--accent);
      color: var(--accent-on);
      border: none;
      border-radius: var(--radius-sm);
      font-family: var(--font-sans);
      font-size: var(--font-size-input);
      font-weight: 500;
      cursor: pointer;
      transition: background var(--transition-fast);
    }}
    button:hover {{ background: var(--accent-hover); }}
    .oidc-btn {{
      display: flex;
      align-items: center;
      justify-content: center;
      width: 100%;
      min-height: var(--target-min);
      padding: var(--space-2);
      background: var(--accent);
      color: var(--accent-on);
      border-radius: var(--radius-sm);
      font-size: var(--font-size-input);
      font-weight: 500;
      text-decoration: none;
    }}
    .oidc-btn:hover {{ background: var(--accent-hover); }}
    .divider {{
      border: 0;
      border-top: 1px solid var(--border-default);
      margin: var(--space-5) 0;
    }}
    .error {{
      color: var(--pending);
      font-size: var(--font-size-md);
      margin-bottom: var(--space-4);
      padding: var(--space-2) var(--space-3);
      background: var(--pending-dim);
      border: 1px solid var(--pending);
      border-radius: var(--radius-sm);
    }}
  </style>
</head>
<body>
  <div class="card">
    <h1>CMS Login</h1>
    {error_block}
    {oidc_block}
    {divider}
    {password_block}
  </div>
</body>
</html>"""


def make_auth_routes(cms: CMS) -> list[Route]:
    """Build and return the session auth routes, closed over ``cms``."""

    oidc_client = OIDCClient(cms.oidc) if cms.oidc is not None else None

    async def login_get(request: Request) -> Response:
        raw_error = request.query_params.get("error")
        next_url = request.query_params.get("next", "")
        mount = cms.mount_path.rstrip("/")

        # When OIDC is the only configured login method, go straight to the IdP
        # unless we are displaying an error (avoids redirect loops).
        if oidc_client is not None and not cms.admin_users and not raw_error:
            target = f"{mount}/api/auth/oidc/login"
            if next_url:
                target += f"?{urlencode({'next': next_url})}"
            return RedirectResponse(target, status_code=302)

        error_msg: str | None = None
        if raw_error == "1":
            error_msg = "Invalid username or password."
        elif raw_error:
            error_msg = raw_error

        return HTMLResponse(
            _login_html(
                error=error_msg,
                next_url=next_url,
                mount=mount,
                show_password=bool(cms.admin_users),
                oidc_provider=cms.oidc.provider_name if cms.oidc else None,
            )
        )

    async def login_post(request: Request) -> Response:
        if cms.session_secret is None:
            return Response(
                "CMS_SESSION_SECRET not configured",
                status_code=500,
                media_type="text/plain",
            )

        form = await request.form()
        username = str(form.get("username", ""))
        password = str(form.get("password", ""))
        next_url = str(form.get("next", ""))

        error_url = "/api/auth/login?error=1"
        if next_url:
            error_url += f"&{urlencode({'next': next_url})}"

        admin_users = cms.admin_users or {}
        stored_hash = admin_users.get(username)
        if stored_hash is None:
            return RedirectResponse(error_url, status_code=302)

        if not bcrypt.checkpw(password.encode(), stored_hash.encode()):
            return RedirectResponse(error_url, status_code=302)

        token = generate_session_token(username, cms.session_secret)
        response = RedirectResponse(_safe_next(request, next_url), status_code=302)
        response.headers["Set-Cookie"] = _session_cookie_header(
            request, token, max_age=_COOKIE_MAX_AGE
        )
        return response

    async def oidc_login(request: Request) -> Response:
        if oidc_client is None or cms.session_secret is None:
            return Response("OIDC not configured", status_code=404, media_type="text/plain")
        mount = cms.mount_path.rstrip("/")
        next_url = request.query_params.get("next", "")
        try:
            auth_url, tx_value = await oidc_client.start_login(
                request,
                mount=mount,
                next_url=next_url,
                session_secret=cms.session_secret,
            )
        except OIDCError as exc:
            return HTMLResponse(
                _login_html(
                    error=exc.message,
                    next_url=next_url,
                    mount=mount,
                    show_password=bool(cms.admin_users),
                    oidc_provider=cms.oidc.provider_name if cms.oidc else None,
                ),
                status_code=exc.status_code,
            )
        secure_flag = "Secure; " if _is_https(request) else ""
        response = RedirectResponse(auth_url, status_code=302)
        response.headers["Set-Cookie"] = (
            f"{_OIDC_TX_COOKIE}={tx_value}; "
            f"HttpOnly; {secure_flag}SameSite=Lax; Max-Age=600; Path=/"
        )
        return response

    async def oidc_callback(request: Request) -> Response:
        if oidc_client is None or cms.session_secret is None:
            return Response("OIDC not configured", status_code=404, media_type="text/plain")
        mount = cms.mount_path.rstrip("/")
        secure_flag = "Secure; " if _is_https(request) else ""
        clear_tx = (
            f"{_OIDC_TX_COOKIE}=; HttpOnly; {secure_flag}SameSite=Lax; Max-Age=0; Path=/"
        )
        try:
            user, next_url = await oidc_client.finish_login(
                request,
                tx_cookie=request.cookies.get(_OIDC_TX_COOKIE),
                session_secret=cms.session_secret,
            )
        except OIDCError as exc:
            response = HTMLResponse(
                _login_html(
                    error=exc.message,
                    mount=mount,
                    show_password=bool(cms.admin_users),
                    oidc_provider=cms.oidc.provider_name if cms.oidc else None,
                ),
                status_code=exc.status_code,
            )
            response.headers["Set-Cookie"] = clear_tx
            return response

        token = generate_session_token(user, cms.session_secret)
        response = RedirectResponse(_safe_next(request, next_url), status_code=302)
        response.headers.append("Set-Cookie", clear_tx)
        response.headers.append(
            "Set-Cookie",
            _session_cookie_header(request, token, max_age=_COOKIE_MAX_AGE),
        )
        return response

    async def logout(request: Request) -> Response:
        response = RedirectResponse("/api/auth/login", status_code=302)
        response.headers["Set-Cookie"] = _session_cookie_header(request, "", max_age=0)
        return response

    async def me(request: Request) -> JSONResponse:
        token = request.cookies.get(_SESSION_COOKIE)
        result: dict[str, object] = {"authenticated": False}

        if token and cms.session_secret:
            user_id = validate_session_token(token, cms.session_secret)
            if user_id:
                result = {"authenticated": True, "user": user_id}

        response = JSONResponse(result)
        response.headers["Cache-Control"] = "no-store"
        return response

    routes = [
        Route("/api/auth/login", endpoint=login_get, methods=["GET"]),
        Route("/api/auth/login", endpoint=login_post, methods=["POST"]),
        Route("/api/auth/logout", endpoint=logout, methods=["POST"]),
        Route("/api/auth/me", endpoint=me, methods=["GET"]),
    ]
    if oidc_client is not None:
        routes.extend(
            [
                Route("/api/auth/oidc/login", endpoint=oidc_login, methods=["GET"]),
                Route("/api/auth/oidc/callback", endpoint=oidc_callback, methods=["GET"]),
            ]
        )
    return routes
