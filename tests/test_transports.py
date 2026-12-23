import asyncio
import contextvars
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager

import anyio
import httpx2
import pytest
from anyio.from_thread import start_blocking_portal
from demo_mcp import DemoClient, Settings
from demo_mcp.operations import read, server, write
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp.server.mcpserver.exceptions import ToolError
from support import CI, free_port

from mcp_plinth.testing import Session, connect

pytestmark = pytest.mark.anyio

COMMAND = [sys.executable, "-m", "demo_mcp"]


@asynccontextmanager
async def over_memory(ci_url: str = "") -> AsyncIterator[Session]:
    async with connect(server, DemoClient(settings=Settings(demo_ci_url=ci_url))) as session:
        yield session


@asynccontextmanager
async def over_stdio(ci_url: str = "") -> AsyncIterator[Session]:
    process = StdioServerParameters(
        command=COMMAND[0], args=COMMAND[1:], env={"DEMO_CI_URL": ci_url}
    )
    async with Client(process) as client:
        yield Session(client)


@contextmanager
def http_server(ci_url: str = "") -> Iterator[str]:
    port = free_port()
    process = subprocess.Popen(
        [*COMMAND, "--http", "--port", str(port)], env=os.environ | {"DEMO_CI_URL": ci_url}
    )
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
async def over_http(ci_url: str = "") -> AsyncIterator[Session]:
    with http_server(ci_url) as url:
        async with Client(url) as client:
            yield Session(client)


Transport = Callable[..., AbstractAsyncContextManager[Session]]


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


def named(name: str) -> DemoClient:
    return DemoClient(settings=Settings(demo_name=name))


async def test_each_session_keeps_its_client_in_any_task() -> None:
    async with connect(server, named("a")) as a, connect(server, named("b")) as b:
        for session, name in ((a, "a"), (b, "b")):
            here = await session.tool("demo_version")
            # An empty context is that of a task that was not started inside `connect`.
            elsewhere = asyncio.create_task(
                session.client.call_tool("demo_version", {}), context=contextvars.Context()
            )
            (answer,) = (await elsewhere).content
            assert here == answer.model_dump()["text"] == f'{{"name":"{name}"}}'


def test_a_session_keeps_its_client_in_another_thread() -> None:
    with (
        start_blocking_portal() as portal,
        portal.wrap_async_context_manager(connect(server, named("a"))) as session,
    ):
        assert portal.call(session.tool, "demo_version") == '{"name":"a"}'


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


async def polled(ci: CI, times: int) -> None:
    with anyio.fail_after(10):
        while ci.polls < times:
            await anyio.sleep(0.01)


async def polls_stopped(ci: CI) -> None:
    """Half a second without a poll is many polling intervals."""
    with anyio.fail_after(10):
        seen = -1
        while ci.polls != seen:
            seen = ci.polls
            await anyio.sleep(0.5)


async def test_wait_answers_when_the_build_ends(transport: Transport, ci: CI) -> None:
    async with transport(ci.url) as session, anyio.create_task_group() as tasks:

        async def finish() -> None:
            await polled(ci, 3)
            ci.status = "success"

        tasks.start_soon(finish)
        assert json.loads(await session.call(read, "BuildWait", {"build_id": "7"})) == {
            "finished": True,
            "result": {"id": "7", "status": "success"},
            "enrichment": {"log": "7 on own"},
        }


async def test_polls_stop_when_the_call_is_cancelled(transport: Transport, ci: CI) -> None:
    async with transport(ci.url) as session:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(session.call, read, "BuildWait", {"build_id": "7"})
            await polled(ci, 3)
            tasks.cancel_scope.cancel()
        await polls_stopped(ci)


async def test_polls_stop_when_the_connection_drops(ci: CI) -> None:
    """A gateway timeout drops the connection without an MCP cancellation."""
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "demo_read",
            "arguments": {"operation": "BuildWait", "params": {"build_id": "7"}},
        },
    }
    accept = {"Accept": "application/json, text/event-stream"}
    with http_server(ci.url) as url:
        async with httpx2.AsyncClient(headers=accept) as http, anyio.create_task_group() as tasks:

            async def give_up_waiting() -> None:
                await http.post(url, json=call, timeout=30)

            tasks.start_soon(give_up_waiting)
            await polled(ci, 3)
            tasks.cancel_scope.cancel()
        await polls_stopped(ci)


async def test_a_repeated_wait_survives_a_restart_of_the_server(ci: CI) -> None:
    build = {"build_id": "7", "limit": 0.2}
    async with over_http(ci.url) as session:
        answer = json.loads(await session.call(read, "BuildWait", build))
        assert (answer["finished"], answer["result"]["status"]) == (False, "running")

    ci.status = "success"
    async with over_http(ci.url) as session:
        answer = json.loads(await session.call(read, "BuildWait", build))
        assert (answer["finished"], answer["result"]["status"]) == (True, "success")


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
