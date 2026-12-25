import json
import socket
import time
from collections.abc import Callable

import httpx2
import pytest
from support import Backend, new_server

from mcp_plinth import ROOT, APIError, ToolError, redact
from mcp_plinth.testing import connect


def refused(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("refused by https://bot:hunter2@api.example.com:8443/v1?key=hunter2")


def offline() -> None:
    raise httpx2.ConnectError("offline")


def unauthorized() -> None:
    raise APIError(401, "GET", "/v1/notes?access_token=hunter2", {"token": "hunter2"})


def unreachable() -> None:
    httpx2.Client(transport=httpx2.MockTransport(refused)).get("https://api.example.com/v1/notes?q=hunter2")


def deliberate() -> None:
    raise ToolError("Authorization: Bearer hunter2 was refused")


def moved() -> None:
    raise APIError(301, "PATCH", "/v1/notes", "nothing was done, use the new name")


def failed_status() -> None:
    request = httpx2.Request("GET", "https://api.example.com/v1/notes?q=hunter2")
    httpx2.Response(503, request=request).raise_for_status()


FAILURES = [
    (unauthorized, "API 401 GET /v1/notes: {'token': <redacted>}"),
    (
        unreachable,
        "GET /v1/notes failed: ConnectError: refused by https://api.example.com:8443/v1",
    ),
    (offline, "request failed: ConnectError: offline"),
    (
        failed_status,
        (
            "GET /v1/notes failed: HTTPStatusError: Server error '503 Service Unavailable' for url "
            "'https://api.example.com/v1/notes'\nFor more information check: "
            "https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/503"
        ),
    ),
    (moved, "API 301 PATCH /v1/notes: nothing was done, use the new name"),
    (deliberate, "Authorization: <redacted> was refused"),
]


def bug() -> None:
    raise TypeError("password: hunter2 is not a dict")


def not_json() -> None:
    json.loads("<html>")


def broken_contract() -> None:
    raise APIError(200, "GET", "/v1/notes?access_token=hunter2", "<html>")


def token_with_a_line_break() -> None:
    with socket.create_server(("127.0.0.1", 0)) as service:
        url = f"http://127.0.0.1:{service.getsockname()[1]}"
        httpx2.get(url, headers={"Authorization": "token hunter2\n"})


def no_address() -> None:
    httpx2.get("/v1/notes?q=hunter2")


CRASHES = [
    (bug, "TypeError: password: <redacted> is not a dict"),
    (not_json, "json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)"),
    (broken_contract, "mcp_plinth.errors.APIError: API 200 GET /v1/notes: <html>"),
    (token_with_a_line_break, "httpx2.LocalProtocolError: Illegal header value <redacted>"),
    (no_address, "httpx2.UnsupportedProtocol: Request URL is missing an 'http://"),
]


async def answers(fail: Callable[[], None]) -> list[str]:
    """What the caller reads if `fail` runs in a group and in ROOT, in a thread and on the loop."""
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

    texts = []
    async with connect(server, Backend()) as session:
        for call in (
            session.call(group, "Blocking"),
            session.call(group, "OnLoop"),
            session.tool("blocking"),
            session.tool("on_loop"),
        ):
            with pytest.raises(ToolError) as raised:
                await call
            texts.append(str(raised.value))
    return texts


@pytest.mark.anyio
@pytest.mark.parametrize(("fail", "message"), FAILURES)
async def test_a_refusal_is_told_by_its_message(
    fail: Callable[[], None], message: str, report_log: pytest.LogCaptureFixture
) -> None:
    assert await answers(fail) == [message] * 4
    assert "Traceback" not in report_log.text


@pytest.mark.anyio
@pytest.mark.parametrize(("fail", "message"), CRASHES)
async def test_a_crash_is_told_with_its_traceback(
    fail: Callable[[], None], message: str, report_log: pytest.LogCaptureFixture
) -> None:
    for text in await answers(fail):
        assert text.startswith("Traceback (most recent call last):\n")
        assert f", in {fail.__name__}\n" in text
        assert message in text
        assert "hunter2" not in text
    assert report_log.text.count(f", in {fail.__name__}\n") == 4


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
        ("2https://u:p@h.example/a", "2https://h.example/a"),
        ("'https://h.example?x=1'", "'https://h.example'"),
        ("GET /a/b?token=1, then", "GET /a/b, then"),
        ("GET /a/b?t=1:2: not found", "GET /a/b: not found"),
        ("GET a/b?token=1, then", "GET a/b, then"),
        (
            'GET https://h.example/O\'Neil.pdf?sig=hunter2 "HTTP/1.1 200 OK"',
            'GET https://h.example/O\'Neil.pdf "HTTP/1.1 200 OK"',
        ),
        ("GET https://h.example/a?by=O'Neil&sig=hunter2 failed", "GET https://h.example/a failed"),
        ("for url 'https://h.example/a?by='x',&sig=hunter2'\nFor", "for url 'https://h.example/a'\nFor"),
        ("API 404 GET /O'Neil.pdf?by=a,b&sig=hunter2: gone", "API 404 GET /O'Neil.pdf: gone"),
        ("postgres://u:pa'hunter2@db/x", "postgres://db/x"),
        ("postgres://u:pa'hunter2/x", "postgres://u/x"),
        ("['https://h.example','https://u:hunter2@db/x?y=1']", "['https://h.example','https://db/x']"),
        ("{'a': 'https://h.example:8443', 'b': 1}", "{'a': 'https://h.example:8443', 'b': 1}"),
        ("https://h.example/O'Neil#hunter2, a/b#12", "https://h.example/O'Neil, a/b#12"),
        ("{\"password\": \"pa'hunter2\", 'id': 1}", "{\"password\": <redacted>, 'id': 1}"),
        ("api_key=abc", "api_key=<redacted>"),
        ('{"client_secret": "a b", "id": 1}', '{"client_secret": <redacted>, "id": 1}'),
        ("authorization: Basic abc", "authorization: <redacted>"),
        ("Authorization: token abc, then", "Authorization: <redacted>, then"),
        ("Illegal header value b'token a\\'b\\n', then", "Illegal header value <redacted>, then"),
        ("Invalid params for NewToken:\n  - id - Field", "Invalid params for NewToken:\n  - id - Field"),
        ('pass {"token": "<token>"} here', 'pass {"token": "<token>"} here'),
        ("nothing to hide: 1/2", "nothing to hide: 1/2"),
    ],
)
def test_redact(text: str, expected: str) -> None:
    assert redact(text) == expected


@pytest.mark.parametrize(
    ("start", "repeated"),
    [
        ("", "x"),
        ("", "a1+.-"),
        ("https://", "x"),
        ("https://", "@"),
        ("https://[", "x"),
        ("", "/"),
        ("", "/a"),
        ("/a?", "x?"),
        ("/a?", "',"),
        ("", "a/b?"),
        ("", "a#"),
        ("", "a://"),
        ("https://", "',"),
        ("https://h/", "'"),
        ("https://h/#", ",'"),
        ("", "authorization"),
        ("authorization", " "),
        ("authorization: bearer", " "),
        ("", "illegal header value "),
        ("illegal header value '", "x\\'"),
        ("", "token"),
        ("token", " "),
        ('token: "', "x"),
    ],
)
def test_a_long_text_is_redacted_whole_and_soon(start: str, repeated: str) -> None:
    text = start + repeated * (60_000 // len(repeated)) + " password=hunter2 the end"
    began = time.process_time()
    redacted = redact(text)
    # Linear, it takes up to 20 ms; if a pattern tries every character anew, seconds.
    assert time.process_time() - began < 1
    assert "hunter2" not in redacted
    assert redacted.endswith(" the end")
