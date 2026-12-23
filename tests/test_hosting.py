"""One process, one imported server, two clients: neither sees the other."""

import contextlib
import importlib
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from demo_mcp import DemoClient, Settings, client_var, mcp
from mcp.client import Client
from mcp.server.mcpserver.exceptions import ToolError
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.types import Receive, Scope, Send
from support import serving

from mcp_plinth.testing import Session

pytestmark = pytest.mark.anyio


async def assert_isolated(base: str) -> None:
    async with Client(f"{base}/a/mcp") as client_a, Client(f"{base}/b/mcp") as client_b:
        a, b = Session(client_a), Session(client_b)
        assert await a.tool("demo_version") == '{"name":"a"}'
        assert await b.tool("demo_version") == '{"name":"b"}'
        for session, name in ((a, "a"), (b, "b")):
            assert json.loads(await session.call("demo_read", "NoteList"))["backend"] == name

        started = json.loads(await a.call("demo_read", "BuildWait", {"build_id": "stuck"}))
        wait = {"wait_id": started["wait_id"]}
        assert await b.call("demo_read", "WaitsList") == "[]"
        for operation in ("WaitPoll", "WaitCancel"):
            with pytest.raises(ToolError, match="Unknown wait_id"):
                await b.call("demo_read", operation, wait)
        assert json.loads(await a.call("demo_read", "WaitPoll", wait))["state"] == "watching"

        finished = await b.call("demo_read", "BuildWait", {"build_id": "quick", "max_block": 5})
        assert json.loads(finished)["enrichment"] == {"log": "quick on b"}
        assert json.loads(await a.call("demo_read", "WaitCancel", wait))["state"] == "cancelled"


async def test_two_clients_bound_per_request() -> None:
    """The hosting contract: `client_var` is set around each request to a mounted app."""

    def mounted(name: str) -> Mount:
        client = DemoClient(settings=Settings(demo_name=name))
        app = mcp.streamable_http_app(stateless_http=True)
        managers.append(mcp.session_manager)

        async def bound(scope: Scope, receive: Receive, send: Send) -> None:
            token = client_var.set(client)
            try:
                await app(scope, receive, send)
            finally:
                client_var.reset(token)

        return Mount(f"/{name}", app=bound)

    managers: list[Any] = []
    routes = [mounted("a"), mounted("b")]

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with managers[0].run(), managers[1].run():
            yield

    with serving(Starlette(routes=routes, lifespan=lifespan)) as base:
        await assert_isolated(base)


async def test_mcps_host_serves_the_demo_server() -> None:
    pytest.importorskip(
        "mcps_host", reason="mcps-host is private; dev.py adds it from a checkout next to this one"
    )
    host = importlib.import_module("mcps_host.app")
    config = importlib.import_module("mcps_host.config").Config.model_validate(
        {
            "index": {"default": "unused"},
            "instances": {
                name: {"package": "demo-mcp", "settings": {"demo_name": name}} for name in "ab"
            },
        }
    )
    with serving(host.build(config)) as base:
        await assert_isolated(base)
