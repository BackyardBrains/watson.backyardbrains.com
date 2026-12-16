#!/usr/bin/env python3
"""
The claude.ai connector at /connector/mcp signs in with the BYB Auth0 login.

Checks that Claude can discover the sign-in, that only Claude's callback can
register, that the sign-in asks Auth0 for this connector's API, and that the
connector accepts only an Auth0-signed token with the watson:access
permission (or the shared key). /mcp keeps working as before.

Signs test tokens with a throwaway RSA key in place of Auth0's.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}},
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo_root))
    try:
        import jwt
        from cryptography.hazmat.primitives.asymmetric import rsa
        from fastapi.testclient import TestClient
    except ImportError:
        print("SKIP: needs the service's packages (runs in the container image).")
        return 0

    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(DATA_PATH=tmp, API_SECRET="test-secret", MEMORY_API_KEY="x")
        import connector_auth as ca
        import main as watson  # type: ignore

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

        class FakeJWKS:
            def get_signing_key_from_jwt(self, token):
                class K:
                    pass

                k = K()
                k.key = key.public_key()
                return k

        ca._jwks_client = FakeJWKS()

        def token(**over):
            now = int(time.time())
            claims = {
                "iss": "https://login.backyardbrains.com/",
                "sub": "auth0|greg",
                "aud": [ca.AUDIENCE, "https://backyardbrains.us.auth0.com/userinfo"],
                "iat": now,
                "exp": now + 600,
                "permissions": ["watson:access"],
                "azp": ca.CLIENT_ID,
            }
            claims.update(over)
            claims = {k: v for k, v in claims.items() if v is not None}
            return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test"})

        with TestClient(watson.app) as client:
            # Discovery
            pr = client.get("/.well-known/oauth-protected-resource/connector/mcp").json()
            assert pr["resource"] == "https://watson.backyardbrains.com/connector/mcp", pr
            assert pr["authorization_servers"] == ["https://watson.backyardbrains.com"], pr
            assert client.get("/.well-known/oauth-protected-resource").json() == pr
            asm = client.get("/.well-known/oauth-authorization-server").json()
            assert asm["issuer"] == "https://watson.backyardbrains.com"
            assert asm["token_endpoint"] == "https://login.backyardbrains.com/oauth/token"
            assert asm["code_challenge_methods_supported"] == ["S256"]

            # Registration: only Claude's callbacks
            ok = client.post("/connector/register", json={"redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]})
            assert ok.status_code == 201 and ok.json()["client_id"] == ca.CLIENT_ID, ok.text
            assert ok.json()["token_endpoint_auth_method"] == "none"
            bad = client.post("/connector/register", json={"redirect_uris": ["https://evil.example/cb"]})
            assert bad.status_code == 400, bad.text
            assert client.post("/connector/register", json={}).status_code == 400
            assert client.post("/connector/register", json=["x"]).status_code == 400

            # Authorize: goes to the BYB login for this API
            r = client.get(
                "/connector/authorize",
                params={
                    "response_type": "code",
                    "client_id": ca.CLIENT_ID,
                    "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                    "code_challenge": "abc",
                    "code_challenge_method": "S256",
                    "state": "s1",
                    "resource": "https://watson.backyardbrains.com/connector/mcp/",
                    "scope": "watson:access",
                },
                follow_redirects=False,
            )
            assert r.status_code == 302, r.text
            loc = urllib.parse.urlparse(r.headers["location"])
            q = urllib.parse.parse_qs(loc.query)
            assert loc.netloc == "login.backyardbrains.com" and loc.path == "/authorize", loc
            assert q["audience"] == [ca.AUDIENCE] and "resource" not in q, q
            assert set(q["scope"][0].split()) == {"watson:access", "offline_access"}, q
            assert q["state"] == ["s1"] and q["code_challenge"] == ["abc"]

            # The connector refuses without a token and points at the metadata
            none = client.post("/connector/mcp", json=INIT, headers=MCP_HEADERS)
            assert none.status_code == 401, none.text
            assert 'resource_metadata="https://watson.backyardbrains.com/.well-known/oauth-protected-resource/connector/mcp"' in none.headers["www-authenticate"]
            assert client.post("/connector/mcp?key=test-secret", json=INIT, headers=MCP_HEADERS).status_code == 401

            def call(tok):
                return client.post("/connector/mcp", json=INIT, headers={**MCP_HEADERS, "Authorization": f"Bearer {tok}"})

            for label, bad_tok in [
                ("no permission", token(permissions=[])),
                ("other API", token(aud="https://mcp.backyardbrains.com/workshops")),
                ("expired", token(exp=int(time.time()) - 3600)),
                ("other issuer", token(iss="https://evil.auth0.com/")),
                ("garbage", "not-a-jwt"),
                ("other BYB app", token(azp="XBgVrhllXZi1IR3o3TiFAI6nFgwU8CYU")),
                ("no client", token(azp=None)),
                ("machine token", token(gty="client-credentials")),
            ]:
                resp = call(bad_tok)
                assert resp.status_code == 401, (label, resp.status_code, resp.text)
                assert 'error="invalid_token"' in resp.headers["www-authenticate"], label

            # A good token reaches Watson's MCP and its tools run without privateKey
            good = call(token())
            assert good.status_code == 200 and '"serverInfo"' in good.text, good.text
            sid = good.headers["mcp-session-id"]
            auth = {**MCP_HEADERS, "Authorization": f"Bearer {token()}", "mcp-session-id": sid}
            client.post("/connector/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=auth)
            called = client.post(
                "/connector/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_links", "arguments": {}}},
                headers=auth,
            )
            assert called.status_code == 200, called.text
            assert "Invalid or missing privateKey" not in called.text, called.text
            # Control: the same call on /mcp without a key does hit the key check,
            # so the assertion above can tell the two apart.
            plain = client.post("/mcp/", json=INIT, headers=MCP_HEADERS)
            psid = {**MCP_HEADERS, "mcp-session-id": plain.headers["mcp-session-id"]}
            client.post("/mcp/", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=psid)
            refused = client.post(
                "/mcp/",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_links", "arguments": {}}},
                headers=psid,
            )
            assert "Invalid or missing privateKey" in refused.text, refused.text

            # The shared key still works on the connector, and /mcp is unchanged
            assert call("test-secret").status_code == 200
            assert client.post("/mcp/", json=INIT, headers=MCP_HEADERS).status_code == 200

            # An Auth0 token does not open the REST routes
            assert client.get("/tasks", headers={"Authorization": f"Bearer {token()}"}).status_code == 401

    print("OK: the Watson connector signs in with BYB Auth0 and accepts only Greg's tokens.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
