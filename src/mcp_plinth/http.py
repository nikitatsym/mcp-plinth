"""Streamable HTTP: only for this machine, or for those who have the bearer token."""

import os
import secrets
from typing import Any, Final

import uvicorn
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

TOKEN_VARIABLE: Final = "MCP_BEARER_TOKEN"

# For these the SDK refuses a foreign `Host` or `Origin` unless it is told otherwise.
_LOOPBACK = ("127.0.0.1", "localhost", "::1")


class _OneToken:
    """The `TokenVerifier` of the SDK for a fixed token."""

    def __init__(self, token: str) -> None:
        self._token = token.encode()

    async def verify_token(self, token: str) -> AccessToken | None:
        # Starlette decodes headers as Latin-1.
        if not secrets.compare_digest(token.encode("latin-1"), self._token):
            return None
        return AccessToken(token=token, client_id="bearer", scopes=[])


def require_bearer_token(app: ASGIApp, token: str) -> ASGIApp:
    """Answer 401 to a request without `Authorization: Bearer <token>`, and pass the others on."""
    if not token:
        raise ValueError("the bearer token is empty")
    closed = AuthenticationMiddleware(
        RequireAuthMiddleware(app, required_scopes=[]), BearerAuthBackend(_OneToken(token))
    )

    async def entry(scope: Scope, receive: Receive, send: Send) -> None:
        # The start and the stop of the server are not requests, but the SDK would refuse them too.
        await (app if scope["type"] == "lifespan" else closed)(scope, receive, send)

    return entry


def token_for(host: str) -> str | None:
    """The token from the environment. Exits if there is none and others can reach `host`."""
    token = os.environ.get(TOKEN_VARIABLE)
    if not token and host not in _LOOPBACK:
        raise SystemExit(
            f"Not listening on {host} without a bearer token: whoever reaches this address could "
            f"call every operation. Set {TOKEN_VARIABLE}, or listen on {_LOOPBACK[0]}."
        )
    return token or None


def serve_http(mcp: MCPServer[Any], host: str, port: int, token: str | None) -> None:
    # A proxy forwards its public name as Host, and a foreign web site does not know the token.
    security = TransportSecuritySettings(enable_dns_rebinding_protection=False) if token else None
    # A gateway opens a session per call.
    app: ASGIApp = mcp.streamable_http_app(
        stateless_http=True, host=host, transport_security=security
    )
    if token:
        app = require_bearer_token(app, token)
    uvicorn.run(app, host=host, port=port, log_config=None)
