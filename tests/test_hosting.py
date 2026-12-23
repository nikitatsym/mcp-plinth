"""One process, one imported server, two clients: each request is served by its own."""

import contextlib
import importlib
import json
from collections.abc import AsyncIterator
from typing import Any

import anyio
import pytest
from demo_mcp import DemoClient, Settings, client_var, mcp
from mcp.client import Client
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.types import Receive, Scope, Send
from support import CI, serving

from mcp_plinth.testing import Session

pytestmark = pytest.mark.anyio


async def assert_isolated(base: str, ci: CI) -> None:
    async with Client(f"{base}/a/mcp") as client_a, Client(f"{base}/b/mcp") as client_b:
        a, b = Session(client_a), Session(client_b)
        assert await a.tool("demo_version") == '{"name":"a"}'
        assert await b.tool("demo_version") == '{"name":"b"}'
        for session, name in ((a, "a"), (b, "b")):
            assert json.loads(await session.call("demo_read", "NoteList"))["backend"] == name

        logs: dict[str, str] = {}

        async def wait(session: Session, name: str) -> None:
            answer = await session.call("demo_read", "BuildWait", {"build_id": "7"})
            logs[name] = json.loads(answer)["enrichment"]["log"]

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(wait, a, "a")
            tasks.start_soon(wait, b, "b")
            await anyio.sleep(0.2)
            ci.status = "success"
        assert logs == {"a": "7 on a", "b": "7 on b"}


async def test_two_clients_bound_per_request(ci: CI) -> None:
    """The hosting contract: `client_var` is set around each request to a mounted app."""

    def mounted(name: str) -> Mount:
        client = DemoClient(settings=Settings(demo_name=name, demo_ci_url=ci.url))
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
        await assert_isolated(base, ci)


async def test_mcps_host_serves_the_demo_server(ci: CI) -> None:
    pytest.importorskip(
        "mcps_host", reason="mcps-host is private; dev.py adds it from a checkout next to this one"
    )
    host = importlib.import_module("mcps_host.app")
    config = importlib.import_module("mcps_host.config").Config.model_validate(
        {
            "index": {"default": "unused"},
            "instances": {
                name: {
                    "package": "demo-mcp",
                    "settings": {"demo_name": name, "demo_ci_url": ci.url},
                }
                for name in "ab"
            },
        }
    )
    with serving(host.build(config)) as base:
        await assert_isolated(base, ci)
