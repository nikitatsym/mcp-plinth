"""A failure reaches the caller as a tool error: with its cause, without secrets."""

import logging

import httpx2
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from support import Backend, new_server

from mcp_plinth import ROOT, APIError, redact
from mcp_plinth.testing import connect


def refused(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("refused by https://bot:hunter2@api.example.com:8443/v1?key=hunter2")


def offline() -> None:
    raise httpx2.ConnectError("offline")


def unauthorized() -> None:
    raise APIError(401, "GET", "/v1/notes?access_token=hunter2", {"token": "hunter2"})


def unreachable() -> None:
    httpx2.Client(transport=httpx2.MockTransport(refused)).get("https://api.example.com/v1/notes?q=hunter2")


def invalid() -> None:
    raise ValueError("password: hunter2 is too short")


def deliberate() -> None:
    raise ToolError("Authorization: Bearer hunter2 was refused")


FAILURES = [
    (unauthorized, "API 401 GET /v1/notes: {'token': <redacted>}"),
    (
        unreachable,
        "GET /v1/notes failed: ConnectError: refused by https://api.example.com:8443/v1",
    ),
    (offline, "request failed: ConnectError: offline"),
    (invalid, "password: <redacted> is too short"),
    (deliberate, "Authorization: <redacted> was refused"),
]


@pytest.mark.anyio
@pytest.mark.parametrize(("fail", "message"), FAILURES)
async def test_expected_failure_is_a_redacted_tool_error(fail, message: str) -> None:  # type: ignore[no-untyped-def]
    server = new_server()
    group = server.group("bare_read", "Read.")

    def blocking() -> None:
        """Fail in a worker thread."""
        fail()

    async def on_loop() -> None:
        """Fail on the event loop."""
        fail()

    server.op(group)(blocking)
    server.op(group)(on_loop)
    server.op(ROOT)(blocking)
    server.op(ROOT)(on_loop)

    async with connect(server, Backend()) as session:
        for call in (
            session.call(group, "Blocking"),
            session.call(group, "OnLoop"),
            session.tool("blocking"),
            session.tool("on_loop"),
        ):
            with pytest.raises(ToolError) as raised:
                await call
            assert str(raised.value) == message


@pytest.mark.anyio
async def test_crash_keeps_its_text_in_the_server_log(caplog: pytest.LogCaptureFixture) -> None:
    server = new_server()
    group = server.group("bare_read", "Read.")

    @server.op(ROOT)
    @server.op(group)
    def crash() -> None:
        """Hit a bug."""
        raise TypeError("hunter2 is not a dict")

    async with connect(server, Backend()) as session:
        for call in (session.call(group, "Crash"), session.tool("crash")):
            with pytest.raises(ToolError) as raised, caplog.at_level(logging.ERROR):
                await call
            assert "hunter2" not in str(raised.value)
    assert caplog.text.count("TypeError: hunter2 is not a dict") == 2


@pytest.mark.anyio
async def test_result_that_is_not_json_is_an_error() -> None:
    server = new_server()

    @server.op(ROOT)
    def handle() -> object:
        """Return something that has no JSON form."""
        return object()

    async with connect(server, Backend()) as session:
        with pytest.raises(ToolError, match="Unable to serialize unknown type"):
            await session.tool("handle")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("see https://u:p@h.example/a/b?x=1#f.", "see https://h.example/a/b"),
        ("https://h.example:8443/a", "https://h.example:8443/a"),
        ("https://[::1]:8443/a?x=1", "https://[::1]:8443/a"),
        ("dsn postgres://u:p@ss@db/x", "dsn postgres://db/x"),
        ("postgres://u:s3cret/x", "postgres://u/x"),
        ("postgres://u:12345678/x", "postgres://u/x"),
        ("'https://h.example?x=1'", "'https://h.example'"),
        ("GET /a/b?token=1, then", "GET /a/b, then"),
        ("GET /a/b?t=1:2: not found", "GET /a/b: not found"),
        ("api_key=abc", "api_key=<redacted>"),
        ('{"client_secret": "a b", "id": 1}', '{"client_secret": <redacted>, "id": 1}'),
        ("authorization: Basic abc", "authorization: <redacted>"),
        ("Authorization: token abc, then", "Authorization: <redacted>, then"),
        ("nothing to hide: 1/2", "nothing to hide: 1/2"),
    ],
)
def test_redact(text: str, expected: str) -> None:
    assert redact(text) == expected
