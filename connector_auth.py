"""Auth0 sign-in for Watson's claude.ai custom connector.

The connector lives at /connector/mcp. Claude finds the sign-in through the
OAuth metadata below, sends Greg to the BYB Auth0 login, and then calls the
connector with an Auth0 access token. A token is accepted only when Auth0
signed it for this connector's API and it carries the watson:access
permission, which is granted to Greg's own Auth0 accounts.

/mcp is unchanged: agents keep using the shared key there.
"""

from __future__ import annotations

import os
import time
import urllib.parse
from typing import Any

import jwt
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

CONNECTOR_PATH = "/connector/mcp"
PERMISSION = "watson:access"

PUBLIC_URL = os.environ.get("WATSON_PUBLIC_URL", "https://watson.backyardbrains.com").rstrip("/")
AUTH0_TENANT_DOMAIN = os.environ.get("WATSON_AUTH0_TENANT_DOMAIN", "backyardbrains.us.auth0.com")
AUTH0_LOGIN_DOMAIN = os.environ.get("WATSON_AUTH0_LOGIN_DOMAIN", "login.backyardbrains.com")
# Public client (PKCE, no secret). The id is not a secret.
CLIENT_ID = os.environ.get("WATSON_CONNECTOR_CLIENT_ID", "GPPAVjVv6s5zF9PMpPe2EBDO94oMPy4n")
AUDIENCE = os.environ.get("WATSON_CONNECTOR_AUDIENCE", f"{PUBLIC_URL}{CONNECTOR_PATH}")
ISSUERS = {f"https://{AUTH0_TENANT_DOMAIN}/", f"https://{AUTH0_LOGIN_DOMAIN}/"}
ALLOWED_REDIRECTS = {
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
}
RESOURCE_METADATA_URL = f"{PUBLIC_URL}/.well-known/oauth-protected-resource{CONNECTOR_PATH}"

_jwks_client: jwt.PyJWKClient | None = None


def _jwks() -> jwt.PyJWKClient:
    global _jwks_client
    if _jwks_client is None:
        _jwks_client = jwt.PyJWKClient(
            f"https://{AUTH0_TENANT_DOMAIN}/.well-known/jwks.json", cache_keys=True, lifespan=3600
        )
    return _jwks_client


class TokenRejected(Exception):
    pass


def validate_token(token: str) -> dict[str, Any]:
    """Return the token's claims, or raise TokenRejected."""
    try:
        key = _jwks().get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=AUDIENCE,
            options={"require": ["exp", "iss", "aud", "sub"]},
            leeway=30,
        )
    except Exception as exc:  # any decode, signature, key or network failure
        raise TokenRejected(f"invalid token: {type(exc).__name__}") from exc
    if claims.get("iss") not in ISSUERS:
        raise TokenRejected("invalid token: issuer")
    if claims.get("azp") != CLIENT_ID or claims.get("gty") == "client-credentials":
        raise TokenRejected("invalid token: not issued to the Watson connector")
    if PERMISSION not in (claims.get("permissions") or []):
        raise TokenRejected("this account does not have Watson access")
    return claims


def is_connector_path(path: str) -> bool:
    return path == CONNECTOR_PATH or path.startswith(CONNECTOR_PATH + "/")


def unauthorized(detail: str, *, invalid_token: bool) -> JSONResponse:
    challenge = f'Bearer resource_metadata="{RESOURCE_METADATA_URL}"'
    if invalid_token:
        challenge += ', error="invalid_token"'
    return JSONResponse({"detail": detail}, status_code=401, headers={"WWW-Authenticate": challenge})


def rewrite_to_mcp(scope: dict) -> None:
    """Serve /connector/mcp[/...] from the same MCP app mounted at /mcp."""
    rest = scope["path"][len(CONNECTOR_PATH):] or "/"
    scope["path"] = "/mcp" + rest
    scope["raw_path"] = scope["path"].encode()


router = APIRouter()


def _protected_resource() -> dict[str, Any]:
    return {
        "resource": AUDIENCE,
        "authorization_servers": [PUBLIC_URL],
        "scopes_supported": [PERMISSION],
        "bearer_methods_supported": ["header"],
        "resource_name": "Watson",
    }


def _authorization_server() -> dict[str, Any]:
    return {
        "issuer": PUBLIC_URL,
        "authorization_endpoint": f"{PUBLIC_URL}/connector/authorize",
        "token_endpoint": f"https://{AUTH0_LOGIN_DOMAIN}/oauth/token",
        "registration_endpoint": f"{PUBLIC_URL}/connector/register",
        "jwks_uri": f"https://{AUTH0_LOGIN_DOMAIN}/.well-known/jwks.json",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": ["offline_access", PERMISSION],
    }


@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource" + CONNECTOR_PATH)
def protected_resource_metadata():
    return _protected_resource()


@router.get("/.well-known/oauth-authorization-server")
@router.get("/.well-known/oauth-authorization-server/connector")
def authorization_server_metadata():
    return _authorization_server()


@router.post("/connector/register")
async def register(request: Request):
    """Stand-in for dynamic client registration: every caller gets the one
    fixed public client, and only Claude's callback addresses are accepted."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    asked = body.get("redirect_uris") or []
    if not isinstance(asked, list):
        asked = []
    if not asked or any(uri not in ALLOWED_REDIRECTS for uri in asked):
        return JSONResponse(
            {"error": "invalid_redirect_uri", "error_description": "Only Claude's connector callback is allowed."},
            status_code=400,
        )
    return JSONResponse(
        {
            "client_id": CLIENT_ID,
            "client_id_issued_at": int(time.time()),
            "client_name": body.get("client_name") or "Claude",
            "redirect_uris": asked,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
        status_code=201,
    )


@router.get("/connector/authorize")
def authorize(request: Request):
    """Send the sign-in to Auth0 for this connector's API, so the token Claude
    gets back is one Watson can check."""
    params = dict(request.query_params)
    params.pop("resource", None)
    params["audience"] = AUDIENCE
    scopes = params.get("scope", "").split()
    for needed in ("offline_access", PERMISSION):
        if needed not in scopes:
            scopes.append(needed)
    params["scope"] = " ".join(scopes)
    return RedirectResponse(
        f"https://{AUTH0_LOGIN_DOMAIN}/authorize?{urllib.parse.urlencode(params)}", status_code=302
    )
