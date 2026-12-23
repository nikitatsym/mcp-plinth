"""The demo server over stdio and --http, as its own process, and in memory."""

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager

import anyio
import pytest
from demo_mcp import DemoClient, Settings
from demo_mcp.operations import read, server, write
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp.server.mcpserver.exceptions import ToolError
from support import free_port

from mcp_plinth.testing import Session, connect

pytestmark = pytest.mark.anyio

COMMAND = [sys.executable, "-m", "demo_mcp"]


@asynccontextmanager
async def over_memory() -> AsyncIterator[Session]:
    async with connect(server, DemoClient(settings=Settings())) as session:
        yield session


@asynccontextmanager
async def over_stdio() -> AsyncIterator[Session]:
    async with Client(StdioServerParameters(command=COMMAND[0], args=COMMAND[1:])) as client:
        yield Session(client)


@contextmanager
def http_server() -> Iterator[str]:
    port = free_port()
    process = subprocess.Popen([*COMMAND, "--http", "--port", str(port)])
    try:
        while True:
            assert process.poll() is None, "the server exited"
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.05)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        process.terminate()
        process.wait()


@asynccontextmanager
async def over_http() -> AsyncIterator[Session]:
    with http_server() as url:
        async with Client(url) as client:
            yield Session(client)


Transport = Callable[[], AbstractAsyncContextManager[Session]]


@pytest.fixture(params=[over_memory, over_stdio, over_http])
def transport(request: pytest.FixtureRequest) -> Transport:
    chosen: Transport = request.param
    return chosen


async def test_serves_operations_of_both_sources(transport: Transport) -> None:
    async with transport() as session:
        tools = {tool.name for tool in (await session.client.list_tools()).tools}
        assert tools == {"demo_version", "demo_read", "demo_write"}

        from_function = await session.call(read, "Received", {"count": 0})
        assert from_function == '{"count":0}'
        from_table = await session.call(read, "NoteList", {"pinned": False})
        assert json.loads(from_table) == {
            "backend": "own",
            "method": "GET",
            "path": "/notes",
            "sent": {"pinned": False, "limit": 50},
        }
        assert await session.tool("demo_version") == '{"name":"own"}'

        with pytest.raises(ToolError, match="'NoteCreate' belongs to 'demo_write'"):
            await session.call(read, "NoteCreate", {"title": "x"})


async def test_blocking_operation_does_not_hold_the_event_loop(transport: Transport) -> None:
    """Hold blocks until Release, which can only run if the loop is free."""
    results: list[str] = []

    async with transport() as session:

        async def hold() -> None:
            results.append(await session.call(write, "Hold"))

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(hold)
            await anyio.sleep(0.2)
            assert await session.call(write, "Release") == '{"status":"ok"}'

    assert results == ["true"]


async def test_wait_outlives_the_call_that_started_it(transport: Transport) -> None:
    async with transport() as session:
        started = json.loads(await session.call(read, "BuildWait", {"build_id": "quick"}))
        assert (started["state"], started["status"]) == ("watching", "queued")

        ended = json.loads(
            await session.call(read, "WaitPoll", {"wait_id": started["wait_id"], "max_block": 5})
        )
        assert (ended["state"], ended["status"]) == ("finished", "success")
        assert ended["enrichment"] == {"log": "quick on own"}


def test_refuses_to_start_with_a_bad_credential() -> None:
    result = subprocess.run(
        COMMAND,
        env=os.environ | {"DEMO_TOKEN": "bad"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "API 401 GET /whoami" in result.stderr
