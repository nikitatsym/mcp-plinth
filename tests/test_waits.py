"""Waits: retries and their limit, the ways a wait ends, and what is kept when it does."""

import json
from collections.abc import Callable
from typing import Any

import anyio
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from support import Backend, new_server

from mcp_plinth import APIError, Poll, Server
from mcp_plinth.testing import Session, connect

pytestmark = pytest.mark.anyio

RUNNING = Poll("running", False, {"id": 1})
SUCCESS = Poll("success", True, {"id": 1, "result": "ok"})
BLIP = APIError(502, "GET", "/builds/1?token=hunter2", "bad gateway")

type Enrich = Callable[[Any, dict[str, Any]], None]


def waiting(*script: Poll | Exception, enrich: Enrich | None = None, **options: Any) -> Server[Backend]:
    """A server whose Watch goes through `script`; the last item repeats."""
    server = new_server()
    group = server.group("bare_read", "Read.")
    steps = list(script)

    def poll() -> Poll:
        step = steps.pop(0) if len(steps) > 1 else steps[0]
        if isinstance(step, Exception):
            raise step
        return step

    @server.op(group)
    async def watch(max_block: float = 5.0) -> dict[str, Any]:
        """Wait for build 1."""
        limits: dict[str, Any] = {"interval": 0.01, "max_block": max_block} | options
        return await server.waits.start("build", {"id": 1}, poll, enrich, **limits)

    server.add_waits(group)
    return server


async def call(session: Session, operation: str, **params: Any) -> Any:
    return json.loads(await session.call("bare_read", operation, params))


async def run(server: Server[Backend]) -> Any:
    async with connect(server, Backend()) as session:
        return await call(session, "Watch")


async def test_finishes_with_the_last_payload_and_the_history() -> None:
    wait = await run(waiting(RUNNING, RUNNING, SUCCESS))
    assert (wait["state"], wait["status"], wait["polls"]) == ("finished", "success", 3)
    assert wait["target"] == {"id": 1}
    assert wait["payload"] == {"id": 1, "result": "ok"}
    assert [step["status"] for step in wait["transitions"]] == ["running", "success"]
    assert "error" not in wait
    assert "poll_failures" not in wait


async def test_failures_in_a_row_are_retried_up_to_the_limit() -> None:
    recovered = await run(waiting(RUNNING, BLIP, BLIP, RUNNING, BLIP, BLIP, SUCCESS))
    assert (recovered["state"], recovered["poll_failures"]) == ("finished", 4)
    assert recovered["last_poll_error"] == "API 502 GET /builds/1: bad gateway"

    exhausted = await run(waiting(RUNNING, BLIP, max_poll_failures=2))
    assert (exhausted["state"], exhausted["poll_failures"]) == ("failed", 2)
    assert exhausted["error"] == (
        "2 failed polls in a row, the last: API 502 GET /builds/1: bad gateway"
    )
    assert exhausted["status"] == "running"


@pytest.mark.parametrize(("status", "polls"), [(404, 2), (429, 4), (500, 4)])
async def test_only_a_final_answer_ends_the_wait_at_once(status: int, polls: int) -> None:
    wait = await run(waiting(RUNNING, APIError(status, "GET", "/builds/1", "")))
    assert (wait["state"], wait["polls"]) == ("failed", polls)


async def test_first_poll_failure_is_an_error_of_the_call() -> None:
    async with connect(waiting(BLIP), Backend()) as session:
        with pytest.raises(ToolError, match="API 502 GET /builds/1: bad gateway"):
            await call(session, "Watch")
        assert await call(session, "WaitsList") == []


@pytest.mark.parametrize("script", [(SUCCESS,), (RUNNING, SUCCESS)])
async def test_enrichment_failure_keeps_the_result(script: tuple[Poll, ...]) -> None:
    def enrich(payload: Any, extras: dict[str, Any]) -> None:
        extras["jobs"] = [payload["result"]]
        raise ValueError("no log: token=hunter2")

    wait = await run(waiting(*script, enrich=enrich))
    assert (wait["state"], wait["status"]) == ("finished", "success")
    assert wait["enrichment"] == {"jobs": ["ok"]}
    assert wait["enrichment_error"] == "no log: token=<redacted>"


async def test_crash_in_the_background_is_named_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    wait = await run(waiting(RUNNING, KeyError("hunter2"), max_poll_failures=1))
    assert wait["state"] == "failed"
    assert wait["last_poll_error"] == "unexpected KeyError, see the server log"
    assert "KeyError: 'hunter2'" in caplog.text


async def test_expires_without_a_terminal_status() -> None:
    wait = await run(waiting(RUNNING, max_lifetime=0.05))
    assert (wait["state"], wait["error"]) == ("expired", "no terminal status in 0.05s")

    endless = waiting(RUNNING, max_lifetime=0)
    async with connect(endless, Backend()) as session:
        assert (await call(session, "Watch", max_block=0.1))["state"] == "watching"


async def test_poll_returns_when_its_time_is_up_and_the_wait_goes_on() -> None:
    async with connect(waiting(RUNNING), Backend()) as session:
        wait_id = (await call(session, "Watch", max_block=0))["wait_id"]
        first = await call(session, "WaitPoll", wait_id=wait_id, max_block=0.05)
        await anyio.sleep(0.05)
        second = await call(session, "WaitPoll", wait_id=wait_id)
        assert first["state"] == second["state"] == "watching"
        assert second["polls"] > first["polls"]


async def test_cancel_stops_polling_and_wakes_a_blocked_reader() -> None:
    async with connect(waiting(RUNNING), Backend()) as session:
        wait_id = (await call(session, "Watch", max_block=0))["wait_id"]
        seen: list[str] = []

        async def reader() -> None:
            seen.append((await call(session, "WaitPoll", wait_id=wait_id, max_block=30))["state"])

        with anyio.fail_after(5):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(reader)
                await anyio.sleep(0.05)
                cancelled = await call(session, "WaitCancel", wait_id=wait_id)
        assert seen == [cancelled["state"]] == ["cancelled"]

        await anyio.sleep(0.05)
        again = await call(session, "WaitCancel", wait_id=wait_id)
        assert again == cancelled


async def test_list_filters_and_stays_compact() -> None:
    async with connect(waiting(RUNNING, SUCCESS), Backend()) as session:
        done = await call(session, "Watch")
        (listed,) = await call(session, "WaitsList", state="finished", kind="build")
        assert listed["wait_id"] == done["wait_id"]
        assert "payload" not in listed
        assert await call(session, "WaitsList", state="watching") == []
        assert await call(session, "WaitsList", kind="run") == []
        with pytest.raises(ToolError, match="state - Input should be"):
            await call(session, "WaitsList", state="done")


async def test_ended_wait_is_dropped_after_an_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    async with connect(waiting(SUCCESS), Backend()) as session:
        first = await call(session, "Watch")
        assert len(await call(session, "WaitsList")) == 1
        monkeypatch.setattr("mcp_plinth.waits._KEEP_SECONDS", 0)
        second = await call(session, "Watch")
        assert [wait["wait_id"] for wait in await call(session, "WaitsList")] == [second["wait_id"]]
        with pytest.raises(ToolError, match="Unknown wait_id"):
            await call(session, "WaitPoll", wait_id=first["wait_id"])
