"""Who may call a server that was started with `--http`."""

import json
import os
import subprocess

import httpx2
import pytest
from demo_mcp.operations import read
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from starlette.applications import Starlette
from support import GlitchTip, eventually
from test_transports import COMMAND, http_server, over_stdio

from mcp_plinth import ToolError, require_bearer_token
from mcp_plinth.testing import Session

pytestmark = pytest.mark.anyio

TOKEN = "hunter2hunter2"
ALLOWED = {"Authorization": f"Bearer {TOKEN}"}
FOREIGN = ({"Host": "mcp.example"}, {"Origin": "https://site.example"})


async def version(url: str, headers: dict[str, str]) -> str:
    async with (
        httpx2.AsyncClient(headers=headers) as http,
        Client(streamable_http_client(url, http_client=http)) as client,
    ):
        return await Session(client).tool("demo_version")


@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
async def test_with_a_token_only_its_owner_gets_in(host: str) -> None:
    with http_server("--host", host, MCP_BEARER_TOKEN=TOKEN) as url:
        for headers in ({}, {"Authorization": "Bearer other"}, {"Authorization": TOKEN}):
            for address in (url, url.removesuffix("/mcp")):
                refused = httpx2.post(address, headers=headers, json={})
                assert refused.status_code == 401
                assert refused.headers["www-authenticate"].startswith("Bearer ")
        for headers in ({}, *FOREIGN):
            assert await version(url, ALLOWED | headers) == '{"name":"own"}'


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
async def test_without_a_token_web_sites_are_refused(host: str) -> None:
    with http_server("--host", host) as url:
        assert await version(url, {}) == '{"name":"own"}'
        statuses = [httpx2.post(url, headers=headers, json={}).status_code for headers in FOREIGN]
    assert statuses == [421, 403]


@pytest.mark.parametrize("token", [{}, {"MCP_BEARER_TOKEN": ""}])
def test_others_cannot_reach_a_server_without_a_token(token: dict[str, str]) -> None:
    started = subprocess.run(
        [*COMMAND, "--http", "--host", "0.0.0.0", "--port", "0"],
        env=os.environ | token,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert started.returncode == 1
    assert "Set MCP_BEARER_TOKEN, or listen on 127.0.0.1" in started.stderr
    assert "Traceback" not in started.stderr


async def test_the_token_stays_out_of_logs_and_reports(
    glitchtip: GlitchTip, capfd: pytest.CaptureFixture[str]
) -> None:
    with http_server(MCP_BEARER_TOKEN=TOKEN, SENTRY_DSN=glitchtip.dsn) as url:
        async with (
            httpx2.AsyncClient(headers=ALLOWED) as http,
            Client(streamable_http_client(url, http_client=http)) as client,
        ):
            with pytest.raises(ToolError) as crashed:
                await Session(client).call(read, "Crash", {"value": "x"})
        refused = httpx2.post(url, headers={"Authorization": f"Bearer {TOKEN}x"}, json={})
        eventually(lambda: glitchtip.events)
    log = "".join(capfd.readouterr())
    assert "demo.Crash" in log
    for text in (log, json.dumps(glitchtip.events), str(crashed.value), refused.text):
        assert TOKEN not in text


async def test_stdio_needs_no_token() -> None:
    async with over_stdio(MCP_BEARER_TOKEN=TOKEN) as session:
        assert await session.tool("demo_version") == '{"name":"own"}'


async def test_an_empty_token_is_refused() -> None:
    with pytest.raises(ValueError, match="empty"):
        require_bearer_token(Starlette(), "")
