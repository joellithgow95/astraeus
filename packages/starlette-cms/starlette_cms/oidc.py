"""
OpenID Connect (authorization code + PKCE) login for starlette-cms.

Designed for self-hosted passkey IdPs like Pocket ID: verifies ID tokens
against the provider's JWKS, checks ``sub`` against an explicit allow-list
(fail-closed when empty), and hands off to the existing ``cms_session`` cookie.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt
from jwt.algorithms import ECAlgorithm, OKPAlgorithm, RSAAlgorithm
from starlette.requests import Request

_OIDC_TX_TTL = 600  # 10 minutes
_ALLOWED_ALGS = ["RS256", "PS256", "ES256", "EdDSA"]
_DISCOVERY_TTL = 3600


class OIDCError(Exception):
    """Raised when an OIDC login step fails safely."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


@dataclass(frozen=True)
class OIDCConfig:
    """OIDC provider configuration for ``CMS(oidc=...)``."""

    issuer: str
    client_id: str
    client_secret: str
    allowed_subjects: frozenset[str] = field(default_factory=frozenset)
    redirect_uri: str | None = None
    provider_name: str = "Pocket ID"
    scopes: str = "openid profile email"

    @property
    def normalized_issuer(self) -> str:
        return self.issuer.rstrip("/")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64url(value: str) -> bytes:
    pad = 4 - len(value) % 4
    if pad != 4:
        value += "=" * pad
    return base64.urlsafe_b64decode(value)


def _pkce_challenge(verifier: str) -> str:
    return _b64url(hashlib.sha256(verifier.encode()).digest())


def sign_tx(payload: dict[str, Any], secret: str) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode()
    sig = hmac.new(secret.encode(), raw, hashlib.sha256).digest()
    return f"{_b64url(raw)}.{_b64url(sig)}"


def verify_tx(token: str, secret: str) -> dict[str, Any] | None:
    parts = token.split(".")
    if len(parts) != 2:
        return None
    try:
        raw = _unb64url(parts[0])
        given_sig = _unb64url(parts[1])
    except Exception:
        return None
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, given_sig):
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("exp", 0) <= time.time():
        return None
    return data


def _jwk_to_key(jwk: dict[str, Any]) -> Any:
    kty = jwk.get("kty")
    raw = json.dumps(jwk)
    if kty == "RSA":
        return RSAAlgorithm.from_jwk(raw)
    if kty == "EC":
        return ECAlgorithm.from_jwk(raw)
    if kty == "OKP":
        return OKPAlgorithm.from_jwk(raw)
    raise OIDCError(400, f"Unsupported JWK key type: {kty!r}")


class OIDCClient:
    """Async OIDC relying-party helper with cached discovery + JWKS."""

    def __init__(self, config: OIDCConfig) -> None:
        self.config = config
        self._discovery: dict[str, Any] | None = None
        self._discovery_at: float = 0.0
        self._jwks: list[dict[str, Any]] | None = None

    async def _get_discovery(self, client: httpx.AsyncClient) -> dict[str, Any]:
        now = time.time()
        if self._discovery is not None and (now - self._discovery_at) < _DISCOVERY_TTL:
            return self._discovery
        url = f"{self.config.normalized_issuer}/.well-known/openid-configuration"
        res = await client.get(url)
        if res.status_code != 200:
            raise OIDCError(502, "Could not fetch OIDC discovery document.")
        data = res.json()
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not data.get(key):
                raise OIDCError(502, f"OIDC discovery missing {key}.")
        self._discovery = data
        self._discovery_at = now
        return data

    async def _get_jwks(
        self, client: httpx.AsyncClient, jwks_uri: str, *, force_refresh: bool = False
    ) -> list[dict[str, Any]]:
        if self._jwks is not None and not force_refresh:
            return self._jwks
        res = await client.get(jwks_uri)
        if res.status_code != 200:
            raise OIDCError(502, "Could not fetch OIDC JWKS.")
        keys = res.json().get("keys")
        if not isinstance(keys, list) or not keys:
            raise OIDCError(502, "OIDC JWKS returned no keys.")
        self._jwks = keys
        return keys

    def _redirect_uri(self, request: Request, mount: str) -> str:
        if self.config.redirect_uri:
            return self.config.redirect_uri
        scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
        host = (
            request.headers.get("x-forwarded-host")
            or request.headers.get("host")
            or request.url.netloc
        )
        return f"{scheme}://{host}{mount}/api/auth/oidc/callback"

    async def start_login(
        self,
        request: Request,
        *,
        mount: str,
        next_url: str,
        session_secret: str,
    ) -> tuple[str, str]:
        """Return ``(authorization_url, signed_tx_cookie_value)``."""
        async with httpx.AsyncClient(timeout=15.0) as client:
            disc = await self._get_discovery(client)

        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        redirect_uri = self._redirect_uri(request, mount)

        tx_value = sign_tx(
            {
                "state": state,
                "nonce": nonce,
                "verifier": verifier,
                "redirect_uri": redirect_uri,
                "next": next_url,
                "exp": int(time.time()) + _OIDC_TX_TTL,
            },
            session_secret,
        )
        params = {
            "response_type": "code",
            "client_id": self.config.client_id,
            "redirect_uri": redirect_uri,
            "scope": self.config.scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": _pkce_challenge(verifier),
            "code_challenge_method": "S256",
        }
        sep = "&" if "?" in disc["authorization_endpoint"] else "?"
        return f"{disc['authorization_endpoint']}{sep}{urlencode(params)}", tx_value

    async def finish_login(
        self,
        request: Request,
        *,
        tx_cookie: str | None,
        session_secret: str,
    ) -> tuple[str, str]:
        """Validate callback, exchange code, verify ID token, and return ``(user, next_url)``."""
        if err := request.query_params.get("error"):
            desc = request.query_params.get("error_description") or err
            raise OIDCError(400, f"OIDC provider returned error: {desc}")

        code = request.query_params.get("code", "")
        state = request.query_params.get("state", "")
        if not code or not state or not tx_cookie:
            raise OIDCError(400, "Missing OIDC callback parameters or transaction cookie.")

        tx = verify_tx(tx_cookie, session_secret)
        if tx is None:
            raise OIDCError(400, "OIDC login session expired or invalid. Try signing in again.")

        if not hmac.compare_digest(str(tx.get("state", "")), state):
            raise OIDCError(400, "OIDC state mismatch.")

        async with httpx.AsyncClient(timeout=15.0) as client:
            disc = await self._get_discovery(client)
            token_res = await client.post(
                disc["token_endpoint"],
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": tx["redirect_uri"],
                    "client_id": self.config.client_id,
                    "client_secret": self.config.client_secret,
                    "code_verifier": tx["verifier"],
                },
                headers={"Accept": "application/json"},
            )
            if token_res.status_code != 200:
                raise OIDCError(401, "OIDC token exchange failed.")

            id_token = token_res.json().get("id_token")
            if not isinstance(id_token, str) or not id_token:
                raise OIDCError(401, "OIDC provider did not return an id_token.")

            claims = await self._verify_id_token(client, disc["jwks_uri"], id_token)

        expected_nonce = str(tx.get("nonce", ""))
        token_nonce = str(claims.get("nonce", ""))
        if not expected_nonce or not hmac.compare_digest(expected_nonce, token_nonce):
            raise OIDCError(401, "OIDC nonce mismatch.")

        sub = str(claims.get("sub", ""))
        if not self.config.allowed_subjects or sub not in self.config.allowed_subjects:
            raise OIDCError(403, "This account is not authorised to access the CMS.")

        user = str(claims.get("preferred_username") or claims.get("email") or sub)
        return user, str(tx.get("next", ""))

    async def _verify_id_token(
        self, client: httpx.AsyncClient, jwks_uri: str, id_token: str
    ) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError as exc:
            raise OIDCError(401, f"Malformed ID token: {exc}") from exc

        alg = header.get("alg")
        if alg not in _ALLOWED_ALGS:
            raise OIDCError(401, f"Disallowed ID token algorithm: {alg!r}")

        kid = header.get("kid")
        keys = await self._get_jwks(client, jwks_uri)
        jwk = _select_jwk(keys, kid)
        if jwk is None:
            keys = await self._get_jwks(client, jwks_uri, force_refresh=True)
            jwk = _select_jwk(keys, kid)
        if jwk is None:
            raise OIDCError(401, "No matching signing key in OIDC JWKS.")

        public_key = _jwk_to_key(jwk)
        try:
            return jwt.decode(
                id_token,
                key=public_key,
                algorithms=[alg],
                audience=self.config.client_id,
                issuer=self.config.normalized_issuer,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise OIDCError(401, f"Invalid ID token: {exc}") from exc


def _select_jwk(keys: list[dict[str, Any]], kid: str | None) -> dict[str, Any] | None:
    if kid is not None:
        for k in keys:
            if k.get("kid") == kid:
                return k
        return None
    if len(keys) == 1:
        return keys[0]
    return None
