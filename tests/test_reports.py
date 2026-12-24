"""What goes to GlitchTip, and that nothing goes there unless the process has turned it on."""

import json
import os
import subprocess
import sys
from collections.abc import Callable
from typing import Any

import pytest
import tackbox_report
from demo_mcp.operations import read
from support import Backend, GlitchTip, new_server
from test_errors import FAILURES
from test_transports import over_stdio

from mcp_plinth import ToolError
from mcp_plinth.testing import Session, connect

pytestmark = pytest.mark.anyio

SECRET = "hunter2hunter2"


async def crash(session: Session) -> None:
    with pytest.raises(ToolError, match="ValueError: nothing at https://ci.example/"):
        await session.call(read, "Crash", {"value": SECRET})


@pytest.mark.parametrize("variable", ["SENTRY_DSN", "GLITCHTIP_DSN"])
async def test_a_server_with_an_address_reports_a_crash(
    variable: str, glitchtip: GlitchTip
) -> None:
    async with over_stdio(**{variable: glitchtip.dsn}) as session:
        await crash(session)
    (event,) = glitchtip.events
    errors = event["exception"]["values"]
    assert [error["type"] for error in errors] == ["KeyError", "ValueError"]
    assert "crash" in [frame["function"] for frame in errors[-1]["stacktrace"]["frames"]]
    assert event["tags"] == {"source": "demo.Crash ValueError"}
    # It is in the variables of many frames, and in the text of both errors.
    assert SECRET not in json.dumps(event)


async def test_a_server_without_an_address_reports_nothing(glitchtip: GlitchTip) -> None:
    async with over_stdio() as session:
        await crash(session)
    assert glitchtip.events == []


def test_importing_a_server_turns_nothing_on(glitchtip: GlitchTip) -> None:
    script = "import demo_mcp, tackbox_report; print(tackbox_report.is_ready())"
    process = subprocess.run(
        [sys.executable, "-c", script],
        env=os.environ | {"SENTRY_DSN": glitchtip.dsn},
        capture_output=True,
        text=True,
        check=True,
    )
    assert process.stdout == "False\n"


def test_what_a_host_sends_itself_arrives_without_secrets(
    reported: Callable[[], list[dict[str, Any]]]
) -> None:
    tackbox_report.crumb("http", f"GET https://bot:{SECRET}@ci.example/?key={SECRET}")
    tackbox_report.verify()
    tackbox_report.report_error(f"refused, token: {SECRET}", dedup_key="host.start")
    message, error = reported()
    assert message["message"] == "report.Verify"
    assert "exception" not in message
    assert error["contexts"]["tackbox"]["msg"] == "refused, token: <redacted>"
    assert "GET https://ci.example/" in json.dumps(message)
    assert SECRET not in json.dumps([message, error])


async def test_one_crash_does_not_hide_another(
    reported: Callable[[], list[dict[str, Any]]]
) -> None:
    server = new_server()
    group = server.group("one", "One.")

    @server.op(group)
    def first(key: str) -> None:
        """Fail in one of two ways."""
        int({"a": "x"}[key])

    @server.op(group)
    def second() -> None:
        """Fail."""
        int("x")

    async with connect(server, Backend()) as session:
        for operation, params in (
            ("First", {"key": "a"}),
            ("First", {"key": "a"}),
            ("First", {"key": "b"}),
            ("Second", {}),
        ):
            with pytest.raises(ToolError):
                await session.call(group, operation, params)
    assert [event["tags"]["source"] for event in reported()] == [
        "bare.First ValueError",
        "bare.First KeyError",
        "bare.Second ValueError",
    ]


async def test_a_refusal_is_not_reported(reported: Callable[[], list[dict[str, Any]]]) -> None:
    server = new_server()
    group = server.group("one", "One.")

    @server.op(group)
    def refuse(index: int) -> None:
        """Fail as told."""
        FAILURES[index][0]()

    async with connect(server, Backend()) as session:
        for index in range(len(FAILURES)):
            with pytest.raises(ToolError):
                await session.call(group, "Refuse", {"index": index})
        for operation, params in (("Refuse", {"index": "0"}), ("Refuse", {}), ("Refused", {})):
            with pytest.raises(ToolError):
                await session.call(group, operation, params)
    assert reported() == []
