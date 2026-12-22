"""Tests for starlette-cms OpenID Connect (Pocket ID) login."""

from __future__ import annotations

import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from jwt.algorithms import RSAAlgorithm
from starlette_cms import CMS, OIDCConfig

ISSUER = "https://auth.example.com"
CLIENT_ID = "astraeus-cms"
CLIENT_SECRET = "oidc-client-secret"
SESSION_SECRET = "cms-session-secret"
ALLOWED_SUB = "user-sub-123"


def _make_rsa_keypair():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_jwk = json.loads(RSAAlgorithm.to_jwk(priv.public_key()))
    pub_jwk["kid"] = "k1"
    pub_jwk["use"] = "sig"
    pub_jwk["alg"] = "RS256"
    return priv, pub_jwk


def _make_cms(tmp_path, *, admin_users=None, allowed_subjects=frozenset({ALLOWED_SUB})) -> CMS:
    return CMS(
        database_url=f"sqlite:///{tmp_path / 'content.db'}",
        auth="apikey",
        api_key="api-key",
        read_auth=True,
        mount_path="/",
        session_secret=SESSION_SECRET,
        admin_users=admin_users,
        oidc=OIDCConfig(
            issuer=ISSUER,
            client_id=CLIENT_ID,
            client_secret=CLIENT_SECRET,
            allowed_subjects=allowed_subjects,
        ),
    )


def _mock_provider(router: respx.MockRouter, pub_jwk: dict, id_token: str) -> None:
    router.get(f"{ISSUER}/.well-known/openid-configuration").mock(
        return_value=httpx.Response(
            200,
            json={
                "issuer": ISSUER,
                "authorization_endpoint": f"{ISSUER}/authorize",
                "token_endpoint": f"{ISSUER}/api/oidc/token",
                "jwks_uri": f"{ISSUER}/.well-known/jwks.json",
            },
        )
    )
    router.get(f"{ISSUER}/.well-known/jwks.json").mock(
        return_value=httpx.Response(200, json={"keys": [pub_jwk]})
    )
    router.post(f"{ISSUER}/api/oidc/token").mock(
        return_value=httpx.Response(200, json={"access_token": "at", "id_token": id_token})
    )


@pytest.mark.asyncio
async def test_oidc_only_login_redirects_and_sets_session_cookie(tmp_path) -> None:
    priv, pub_jwk = _make_rsa_keypair()
    cms = _make_cms(tmp_path)

    async with cms.lifespan(cms.app):
        async with AsyncClient(
            transport=ASGITransport(app=cms.app), base_url="http://hetzner-cloud:5200"
        ) as client:
            with respx.mock(assert_all_called=False) as router:
                router.get(f"{ISSUER}/.well-known/openid-configuration").mock(
                    return_value=httpx.Response(
                        200,
                        json={
                            "issuer": ISSUER,
                            "authorization_endpoint": f"{ISSUER}/authorize",
                            "token_endpoint": f"{ISSUER}/api/oidc/token",
                            "jwks_uri": f"{ISSUER}/.well-known/jwks.json",
                        },
                    )
                )

                # GET /api/auth/login with no admin_users redirects straight to OIDC login.
                r0 = await client.get("/api/auth/login?next=/editor/")
                assert r0.status_code == 302
                assert r0.headers["location"] == "/api/auth/oidc/login?next=%2Feditor%2F"

                r1 = await client.get(r0.headers["location"])
                assert r1.status_code == 302
                loc = urlsplit(r1.headers["location"])
                assert f"{loc.scheme}://{loc.netloc}{loc.path}" == f"{ISSUER}/authorize"
                qs = parse_qs(loc.query)
                assert qs["client_id"] == [CLIENT_ID]
                assert qs["code_challenge_method"] == ["S256"]
                assert qs["redirect_uri"] == [
                    "http://hetzner-cloud:5200/api/auth/oidc/callback"
                ]

                state = qs["state"][0]
                nonce = qs["nonce"][0]
                id_token = jwt.encode(
                    {
                        "iss": ISSUER,
                        "aud": CLIENT_ID,
                        "sub": ALLOWED_SUB,
                        "preferred_username": "joel",
                        "nonce": nonce,
                        "exp": int(time.time()) + 300,
                    },
                    priv,
                    algorithm="RS256",
                    headers={"kid": "k1"},
                )
                _mock_provider(router, pub_jwk, id_token)

                r2 = await client.get(f"/api/auth/oidc/callback?code=abc&state={state}")
                assert r2.status_code == 302
                assert r2.headers["location"] == "/editor/"

                # Tailnet HTTP session cookie must not carry Secure, so it is sent back.
                set_cookies = r2.headers.get_list("set-cookie")
                session_hdr = [h for h in set_cookies if h.startswith("cms_session=")][0]
                assert "HttpOnly" in session_hdr
                assert "Secure" not in session_hdr

                me = await client.get("/api/auth/me")
                assert me.status_code == 200
                assert me.json() == {"authenticated": True, "user": "joel"}


@pytest.mark.asyncio
async def test_oidc_rejects_disallowed_subject(tmp_path) -> None:
    priv, pub_jwk = _make_rsa_keypair()
    cms = _make_cms(tmp_path)

    async with cms.lifespan(cms.app):
        async with AsyncClient(
            transport=ASGITransport(app=cms.app), base_url="http://hetzner-cloud:5200"
        ) as client:
            with respx.mock(assert_all_called=False) as router:
                _mock_provider(router, pub_jwk, "placeholder")
                r1 = await client.get("/api/auth/oidc/login")
                qs = parse_qs(urlsplit(r1.headers["location"]).query)
                id_token = jwt.encode(
                    {
                        "iss": ISSUER,
                        "aud": CLIENT_ID,
                        "sub": "someone-else",
                        "nonce": qs["nonce"][0],
                        "exp": int(time.time()) + 300,
                    },
                    priv,
                    algorithm="RS256",
                    headers={"kid": "k1"},
                )
                _mock_provider(router, pub_jwk, id_token)

                r2 = await client.get(f"/api/auth/oidc/callback?code=abc&state={qs['state'][0]}")
                assert r2.status_code == 403
                assert (await client.get("/api/auth/me")).json() == {"authenticated": False}


@pytest.mark.asyncio
async def test_oidc_rejects_bad_state_and_bad_nonce(tmp_path) -> None:
    priv, pub_jwk = _make_rsa_keypair()
    cms = _make_cms(tmp_path)

    async with cms.lifespan(cms.app):
        async with AsyncClient(
            transport=ASGITransport(app=cms.app), base_url="http://hetzner-cloud:5200"
        ) as client:
            with respx.mock(assert_all_called=False) as router:
                _mock_provider(router, pub_jwk, "placeholder")
                await client.get("/api/auth/oidc/login")

                bad_state = await client.get("/api/auth/oidc/callback?code=abc&state=wrong")
                assert bad_state.status_code == 400

                # Re-start and send wrong nonce inside ID token.
                r1b = await client.get("/api/auth/oidc/login")
                qsb = parse_qs(urlsplit(r1b.headers["location"]).query)
                id_token = jwt.encode(
                    {
                        "iss": ISSUER,
                        "aud": CLIENT_ID,
                        "sub": ALLOWED_SUB,
                        "nonce": "wrong-nonce",
                        "exp": int(time.time()) + 300,
                    },
                    priv,
                    algorithm="RS256",
                    headers={"kid": "k1"},
                )
                _mock_provider(router, pub_jwk, id_token)
                bad_nonce = await client.get(
                    f"/api/auth/oidc/callback?code=abc&state={qsb['state'][0]}"
                )
                assert bad_nonce.status_code == 401
