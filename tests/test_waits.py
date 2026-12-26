import functools
import json
import threading
import time
from collections.abc import Callable
from typing import Any

import anyio
import httpx2
import pytest
from support import Backend, new_server

from mcp_plinth import APIError, Server, ToolError, wait_until_done
from mcp_plinth.testing import connect

pytestmark = pytest.mark.anyio

RUNNING = {"status": "running"}
SUCCESS = {"status": "success"}
HINT = "Not finished in 0.5 s. Call again with the same parameters to go on."


def http_error(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("GET", "https://ci.example/builds/1")
    response = httpx2.Response(status, request=request)
    return httpx2.HTTPStatusError(f"status {status}", request=request, response=response)


BLIP = APIError(502, "GET", "/builds/1?token=hunter2", "bad gateway")
TRANSIENT = [
    BLIP,
    APIError(429, "GET", "/builds/1", "slow down"),
    http_error(503),
    http_error(429),
    httpx2.ConnectError("refused"),
    httpx2.ReadTimeout("too slow"),
    httpx2.RemoteProtocolError("disconnected"),
]
FINAL = [
    (APIError(404, "GET", "/builds/1", "gone"), "API 404 GET /builds/1: gone"),
    (APIError(200, "GET", "/builds/1", "<html>"), "API 200 GET /builds/1: <html>"),
    (APIError(600, "GET", "/builds/1", "odd"), "API 600 GET /builds/1: odd"),
    (http_error(404), "GET /builds/1 failed: HTTPStatusError: status 404"),
    (httpx2.UnsupportedProtocol("no scheme"), "UnsupportedProtocol: no scheme"),
    (ToolError("bad build"), "bad build"),
    (KeyError("status"), "KeyError: 'status'"),
]


class Script:
    """A poll that goes through `steps`; the last one repeats."""

    def __init__(self, *steps: dict[str, str] | Exception) -> None:
        self.steps = list(steps)
        self.polls = 0

    def __call__(self) -> dict[str, str]:
        self.polls += 1
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, Exception):
            raise step
        return step


def waiting(poll: Callable[[], Any], enrich: Any = None, **options: Any) -> Server[Backend]:
    server = new_server()

    @server.op(server.group("bare_read", "Read."))
    async def watch() -> dict[str, Any]:
        """Wait for build 1."""
        limits: dict[str, Any] = {"interval": 0.01, "limit": 5.0} | options
        return await wait_until_done(
            poll, lambda build: build["status"] == "success", enrich, **limits
        )

    return server


async def watch(server: Server[Backend]) -> Any:
    async with connect(server, Backend()) as session:
        return json.loads(await session.call("bare_read", "Watch"))


async def refusal(server: Server[Backend]) -> str:
    async with connect(server, Backend()) as session:
        with pytest.raises(ToolError) as raised:
            await session.call("bare_read", "Watch")
        return str(raised.value)


async def test_holds_the_call_until_the_end() -> None:
    poll = Script(RUNNING, RUNNING, SUCCESS)
    assert await watch(waiting(poll)) == {"finished": True, "result": SUCCESS}
    assert poll.polls == 3


async def test_a_repeated_call_goes_on_after_the_limit() -> None:
    poll = Script(RUNNING)
    server = waiting(poll, interval=10, limit=0.5)
    started = time.monotonic()
    assert await watch(server) == {"finished": False, "hint": HINT, "result": RUNNING}
    assert time.monotonic() - started < 5, "the interval outweighed the limit"
    poll.steps = [SUCCESS]
    assert await watch(server) == {"finished": True, "result": SUCCESS}


async def test_the_server_chooses_the_hint() -> None:
    def hint(build: dict[str, str] | None) -> str | None:
        if build is None:
            return "never answered"
        return "deployed" if build == SUCCESS else None

    for poll, expected in (
        (Script(SUCCESS), "deployed"),
        (Script(BLIP), "never answered"),
        (Script(RUNNING), HINT),
    ):
        answer = await watch(waiting(poll, hint=hint, limit=0.5))
        assert answer["hint"] == expected
        assert answer["finished"] is (expected == "deployed")


async def test_the_limit_holds_when_a_poll_or_the_enrichment_hangs() -> None:
    released = threading.Event()

    def in_thread(*result_and_extras: Any) -> None:
        if result_and_extras:
            result_and_extras[1]["log"] = "written while the thread goes on"
        released.wait(10)

    async def on_loop(*_: Any) -> None:
        await anyio.sleep(10)

    silent = {
        "finished": False,
        "hint": HINT,
        "result": None,
        "poll_error": "no answer before the time ran out",
    }
    late = {
        "finished": True,
        "result": SUCCESS,
        "enrichment_error": "the time ran out; call again with the same parameters",
    }
    try:
        for hang in (in_thread, on_loop):
            started = time.monotonic()
            assert await watch(waiting(hang, limit=0.5)) == silent
            assert await watch(waiting(Script(SUCCESS), hang, limit=0.5)) == late
            assert time.monotonic() - started < 5
    finally:
        released.set()


@pytest.mark.parametrize("failure", TRANSIENT, ids=repr)
async def test_a_transient_failure_is_retried(
    failure: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    poll = Script(failure, failure, RUNNING, failure, failure, SUCCESS)
    assert await watch(waiting(poll)) == {"finished": True, "result": SUCCESS}
    assert caplog.text.count("poll failed, retrying") == 4
    assert "hunter2" not in caplog.text


async def test_a_long_outage_is_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mcp_plinth.waits._MAX_OUTAGE", 0.1)
    poll = Script(RUNNING, BLIP)
    assert await refusal(waiting(poll)) == "API 502 GET /builds/1: bad gateway"
    assert poll.polls > 3


async def test_an_answer_between_failures_ends_the_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mcp_plinth.waits._MAX_OUTAGE", 0.2)
    poll = Script(BLIP, RUNNING, BLIP, RUNNING, BLIP, SUCCESS)
    assert await watch(waiting(poll, interval=0.15)) == {"finished": True, "result": SUCCESS}


async def test_an_old_result_says_why_it_is_old() -> None:
    answer = await watch(waiting(Script(RUNNING, BLIP), interval=0.5, limit=0.9))
    assert (answer["finished"], answer["result"]) == (False, RUNNING)
    assert answer["poll_error"] == "API 502 GET /builds/1: bad gateway"


@pytest.mark.parametrize(("failure", "message"), FINAL)
async def test_any_other_failure_ends_the_call_at_once(failure: Exception, message: str) -> None:
    poll = Script(RUNNING, failure)
    assert message in await refusal(waiting(poll))
    assert poll.polls == 2


async def test_a_crash_in_done_ends_the_call() -> None:
    poll = Script({"state": "success"})
    assert (await refusal(waiting(poll))).endswith("KeyError: 'status'")
    assert poll.polls == 1


@pytest.mark.parametrize("failure", [BLIP, KeyError("token: hunter2")], ids=repr)
async def test_failed_enrichment_keeps_the_result(
    failure: Exception,
    report_log: pytest.LogCaptureFixture,
    reported: Callable[[], list[dict[str, Any]]],
) -> None:
    def enrich(build: dict[str, str], extras: dict[str, Any]) -> None:
        extras["jobs"] = [build["status"]]
        raise failure

    answer = await watch(waiting(Script(RUNNING, SUCCESS), enrich))
    error = answer.pop("enrichment_error")
    assert answer == {"finished": True, "result": SUCCESS, "enrichment": {"jobs": ["success"]}}
    if failure is BLIP:
        assert error == "API 502 GET /builds/1: bad gateway"
        assert error in report_log.text
        assert reported() == []
        return
    assert error.startswith("Traceback (most recent call last):\n")
    assert error.endswith("KeyError: 'token: <redacted>")
    assert ", in enrich\n" in error
    assert ", in enrich\n" in report_log.text
    (event,) = reported()
    assert event["exception"]["values"][-1]["type"] == "KeyError"
    assert ".enrich KeyError" in event["tags"]["source"]


class NoLog:
    def __call__(self, *_: Any) -> None:
        raise KeyError("log")


@pytest.mark.parametrize(
    ("enrich", "error"),
    [
        (NoLog(), "KeyError: 'log'"),
        (functools.partial(NoLog()), "KeyError: 'log'"),
        (dict.__getitem__, "TypeError: "),
    ],
)
async def test_any_callable_may_enrich(enrich: Callable[..., None], error: str) -> None:
    answer = await watch(waiting(Script(SUCCESS), enrich))
    assert (answer["finished"], answer["result"]) == (True, SUCCESS)
    assert error in answer["enrichment_error"]


async def test_enrichment_comes_with_the_result() -> None:
    async def enrich(build: dict[str, str], extras: dict[str, Any]) -> None:
        extras["log"] = f"{build['status']}, 3 jobs"

    assert await watch(waiting(Script(SUCCESS), enrich)) == {
        "finished": True,
        "result": SUCCESS,
        "enrichment": {"log": "success, 3 jobs"},
    }
