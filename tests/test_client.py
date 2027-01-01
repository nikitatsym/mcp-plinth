import logging
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, nullcontext
from typing import Any

import httpx2
import pytest

from mcp_plinth import APIClient, APIError, ToolError

BASE = "https://api.example.com/v1"
STORAGE = "https://s3.example.com/files/7"
SIGNED = f"{STORAGE}?X-Amz-Signature=s1gned"

Answer = Callable[[httpx2.Request], httpx2.Response]


class Service:
    def __init__(self, answer: Answer) -> None:
        self._answer = answer
        self.requests: list[httpx2.Request] = []

    def client(self, **options: Any) -> APIClient:
        transport = httpx2.MockTransport(self._respond)
        return APIClient(base_url=options.pop("base_url", BASE), transport=transport, **options)

    def _respond(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self._answer(request)


class Body(httpx2.SyncByteStream):
    def __init__(self, chunks: Iterable[bytes]) -> None:
        self._chunks = chunks
        self.taken = 0
        self.closed = False

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self._chunks:
            self.taken += 1
            yield chunk

    def close(self) -> None:
        self.closed = True


def answering(status: int, **response: Any) -> Service:
    return Service(lambda request: httpx2.Response(status, **response))


def broken_off(*chunks: bytes) -> Iterator[bytes]:
    yield from chunks
    raise httpx2.ReadError("connection reset")


def get(client: APIClient, path: str, **options: Any) -> None:
    client.get(path, **options)


def request(client: APIClient, path: str, **options: Any) -> None:
    client.request("GET", path, **options)


def stream(client: APIClient, path: str, **options: Any) -> None:
    with client.stream("GET", path, **options):
        pytest.fail("the block runs only for an answer that is returned")


EVERY_WAY = pytest.mark.parametrize("ask", [get, request, stream])


@pytest.mark.parametrize(
    ("status", "content", "data"),
    [(200, b'{"id": 7}', {"id": 7}), (201, b"[]", []), (200, b"null", None), (200, b"", None), (204, b"", None)],
)
def test_data_are_the_json_of_the_answer_or_none(status: int, content: bytes, data: Any) -> None:
    client = answering(status, content=content).client()
    for method in (client.get, client.post, client.put, client.patch, client.delete):
        assert method("/notes/7") == data


def test_an_answer_that_is_not_json_breaks_the_contract() -> None:
    client = answering(200, html="<title>Log in</title>").client()
    with pytest.raises(APIError) as raised:
        client.get("/notes?token=hunter2")
    assert str(raised.value) == (
        "API 200 GET /notes: expected JSON, got text/html; charset=utf-8: "
        "Expecting value: line 1 column 1 (char 0)"
    )


@pytest.mark.parametrize(
    ("kind", "content", "why"),
    [
        (dict, b"[]", "expected a JSON object, got list"),
        (dict, b"null", "expected a JSON object, got NoneType"),
        (dict, b"", "expected a JSON object, got an empty answer"),
        (list, b"{}", "expected a JSON array, got dict"),
        (list, b"\xff", "expected a JSON array, got no content type: 'utf-8' codec can't decode"),
    ],
)
def test_an_answer_of_another_kind_breaks_the_contract(
    kind: type[Any], content: bytes, why: str
) -> None:
    client = answering(200, content=content).client()
    response = client.request("GET", "/notes")
    with pytest.raises(APIError) as raised:
        client.parse(response, kind)
    assert str(raised.value).startswith(f"API 200 GET /notes: {why}")


@EVERY_WAY
@pytest.mark.parametrize(
    ("content", "headers", "told"),
    [
        (b'{"message": "no such note"}', {}, '{"message": "no such note"}'),
        (b"", {}, ""),
        (b"\xff no", {}, "\ufffd no"),
        (b"\xe9t\xe9", {"Content-Type": "text/plain; charset=latin-1"}, "\u00e9t\u00e9"),
    ],
)
def test_a_refusal_says_what_the_service_says(
    ask: Callable[..., None], content: bytes, headers: dict[str, str], told: str
) -> None:
    body = Body([content])
    service = answering(404, stream=body, headers=headers)
    with pytest.raises(APIError) as raised:
        ask(service.client(), "/notes/7", params={"q": "private"})
    assert str(raised.value) == f"API 404 GET /notes/7: {told}"
    assert body.closed


@EVERY_WAY
def test_a_long_refusal_is_cut(ask: Callable[..., None]) -> None:
    body = Body([b"x" * 1000] * 100)
    with pytest.raises(APIError) as raised:
        ask(answering(502, stream=body).client(), "/notes")
    assert raised.value.body == "x" * 16384 + "... (cut after 16384 bytes)"
    assert body.taken == 17
    assert body.closed


def test_a_refusal_of_the_largest_size_is_whole() -> None:
    with pytest.raises(APIError) as raised:
        answering(502, stream=Body([b"x" * 16000, b"x" * 384])).client().get("/notes")
    assert raised.value.body == "x" * 16384


@EVERY_WAY
def test_a_refusal_that_breaks_off_keeps_its_status(ask: Callable[..., None]) -> None:
    body = Body(broken_off(b"no such "))
    with pytest.raises(APIError) as raised:
        ask(answering(404, stream=body).client(), "/notes/7")
    assert raised.value.status == 404
    assert raised.value.body == "no such ... (the rest is lost: ReadError: connection reset)"
    assert body.closed


def no_answer(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ReadTimeout("timed out", request=request)


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (lambda _: httpx2.Response(503), APIError),
        (lambda _: httpx2.Response(307, headers={"Location": "/v2/notes"}), APIError),
        (no_answer, httpx2.ReadTimeout),
    ],
    ids=["503", "307", "no-answer"],
)
def test_a_write_is_sent_once(answer: Answer, error: type[Exception]) -> None:
    service = Service(answer)
    with pytest.raises(error):
        service.client().post("/notes", json={"text": "milk"})
    assert len(service.requests) == 1


def test_an_expected_status_is_returned() -> None:
    service = answering(404, json={"message": "gone"})
    client = service.client()
    response = client.request("GET", "/notes/7", expect={404})
    assert (response.status_code, client.parse(response, dict)) == (404, {"message": "gone"})
    with client.stream("GET", "/notes/7", expect={404}) as streamed:
        assert (streamed.status_code, client.parse(streamed)) == (404, {"message": "gone"})
    with pytest.raises(APIError, match="API 404"):
        client.request("GET", "/notes/7", expect={410})


def test_data_cannot_be_asked_for_with_an_expected_status() -> None:
    service = answering(404, json={"message": "gone"})
    with pytest.raises(TypeError, match="expect is for request"):
        service.client().get("/notes/7", expect={404})
    assert service.requests == []


def test_a_redirect_is_an_error_that_tells_where_to() -> None:
    body = Body([f'<a href="{SIGNED}">'.encode()])
    client = answering(302, headers={"Location": SIGNED}, stream=body).client()
    with pytest.raises(APIError) as raised:
        client.get("/files/7")
    assert str(raised.value) == f"API 302 GET /files/7: redirects to {STORAGE}"
    assert body.closed
    response = client.request("GET", "/files/7", expect=range(300, 400))
    assert response.headers["location"] == SIGNED


@pytest.mark.parametrize("text", ["", "elsewhere"])
def test_a_redirect_to_nowhere_says_what_the_service_says(text: str) -> None:
    with pytest.raises(APIError) as raised:
        answering(303, text=text).client().get("/files/7")
    assert str(raised.value) == f"API 303 GET /files/7: {text}"


@EVERY_WAY
def test_a_server_can_explain_the_errors_of_its_service(ask: Callable[..., None]) -> None:
    class Explaining(APIClient):
        def error(self, response: httpx2.Response, body: Any) -> APIError:
            if response.is_redirect:
                body = f"{body}. Use the new name."
            return super().error(response, body)

    moved = httpx2.Response(301, headers={"Location": "/v1/notes/new?key=hunter2"})
    client = Explaining(base_url=BASE, transport=httpx2.MockTransport(lambda _: moved))
    with pytest.raises(APIError) as raised:
        ask(client, "/notes/old")
    assert raised.value.body == "redirects to /v1/notes/new. Use the new name."


def redirecting(location: str, answer: Answer) -> Answer:
    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url == location:
            return answer(request)
        return httpx2.Response(302, headers={"Location": location})

    return respond


def denied(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(403, text="AccessDenied")


@EVERY_WAY
def test_a_refusal_after_a_redirect_names_its_source(ask: Callable[..., None]) -> None:
    service = Service(redirecting(SIGNED, denied))
    with pytest.raises(APIError) as raised:
        ask(service.client(), "/files/7", follow_redirects=True)
    assert str(raised.value) == f"API 403 GET {STORAGE}: AccessDenied"


@pytest.mark.parametrize(
    ("location", "trusted"),
    [
        ("http://api.example.com/files/7", True),
        ("https://api.example.com/v1/files/7", False),
        ("http://api.example.com:8080/v1/files/7", False),
        (SIGNED, False),
    ],
    ids=["same", "https", "port", "host"],
)
@pytest.mark.parametrize(
    "credentials",
    [
        {"auth": ("b\u00f6t", "hunter2"), "headers": {"X-Api-Key": "hunter2"}},
        {"headers": {"Authorization": "token hunter2", "X-Api-Key": "hunter2"}},
    ],
    ids=["auth", "headers"],
)
def test_credentials_go_only_to_the_service(
    credentials: dict[str, Any], location: str, trusted: bool
) -> None:
    service = Service(redirecting(location, lambda _: httpx2.Response(200)))
    client = service.client(base_url="http://api.example.com/v1", **credentials)
    client.get("/files/7", follow_redirects=True)
    client.get(location)

    sent = [
        [name in request.headers for name in ("authorization", "x-api-key")]
        for request in service.requests
    ]
    assert sent == [[True, True], [trusted, trusted], [trusted, trusted]]


def test_a_call_can_have_its_own_credentials() -> None:
    service = answering(200)
    client = service.client(headers={"Authorization": "token hunter2"})
    client.get("/tokens", auth=("bot", "password"))
    client.get(STORAGE, headers={"Authorization": "for the storage"})
    client.get("/notes")
    basic, storage, own = [request.headers["authorization"] for request in service.requests]
    assert basic.startswith("Basic ")
    assert (storage, own) == ("for the storage", "token hunter2")


@pytest.mark.parametrize(
    ("path", "told"),
    [
        ("/notes/a%2Fb?q=private", "/notes/a%2Fb"),
        # Decoding %0A would split a log entry across two lines.
        ("/users/a%0Ab/tokens", "/users/a%0Ab/tokens"),
        ("https://api.example.com/files/7?q=private", "https://api.example.com/files/7"),
        ("https://bot:hunter2@api.example.com.evil.example/v1/x", "https://api.example.com.evil.example/v1/x"),
    ],
)
def test_an_error_names_the_address_without_secrets(path: str, told: str) -> None:
    with pytest.raises(APIError) as raised:
        answering(404).client().get(path)
    assert raised.value.path == told


@pytest.mark.parametrize("base", ["https://api.example.com", "https://api.example.com/"])
def test_errors_relative_to_the_site_root(base: str) -> None:
    client = answering(403).client(base_url=base)
    with pytest.raises(APIError) as local:
        client.get("/notes/7")
    assert local.value.path == "/notes/7"
    with pytest.raises(APIError) as other:
        client.get("https://api.example.com.au/notes/7")
    assert other.value.path == "https://api.example.com.au/notes/7"


def test_a_file_is_passed_on_in_pieces() -> None:
    body = Body([b"a", b"b", b"c"])
    with answering(200, stream=body).client().stream("GET", "/files/7") as response:
        assert body.taken == 0
        pieces = response.iter_bytes()
        assert (next(pieces), body.taken) == (b"a", 1)
        assert b"".join(pieces) == b"bc"


def test_a_stream_is_closed_after_an_error_in_the_block() -> None:
    body = Body([b"a", b"b"])
    client = answering(200, stream=body).client()
    with pytest.raises(OSError, match="disk full"), client.stream("GET", "/files/7") as response:
        # Keep the iterator alive so garbage collection cannot mask a missing close.
        pieces = response.iter_bytes()
        next(pieces)
        raise OSError("disk full")
    assert body.closed


def test_params_that_make_no_url_are_refused() -> None:
    service = answering(200)
    for path, params in (("/notes", {"q": "a" * 70_000}), ("/notes/a\nb", {})):
        with pytest.raises(ToolError, match="^Nothing was sent, the params do not make a URL: "):
            service.client().get(path, params=params)
    assert service.requests == []


@pytest.mark.parametrize(
    ("answer", "ending", "level", "outcome"),
    [
        (lambda _: httpx2.Response(200), nullcontext(), logging.INFO, "200"),
        (lambda _: httpx2.Response(404), pytest.raises(APIError), logging.WARNING, "404"),
        (lambda _: httpx2.Response(503), pytest.raises(APIError), logging.ERROR, "503"),
        (no_answer, pytest.raises(httpx2.ReadTimeout), logging.ERROR, "ReadTimeout"),
        (
            lambda _: httpx2.Response(200, stream=Body(broken_off(b"{"))),
            pytest.raises(httpx2.ReadError),
            logging.ERROR,
            "ReadError",
        ),
    ],
    ids=["200", "404", "503", "no-answer", "broken-off"],
)
def test_the_log_has_a_line_for_each_request(
    answer: Answer,
    ending: AbstractContextManager[Any],
    level: int,
    outcome: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="mcp_plinth")
    client = Service(answer).client(headers={"X-Api-Key": "hunter2"})
    with ending:
        client.get("/notes", params={"q": "hunter2"})
    [record] = [record for record in caplog.records if record.name == "mcp_plinth.client"]
    assert record.levelno == level
    line, duration = record.getMessage().rsplit(" ", 1)
    assert line == f"GET {BASE}/notes {outcome}"
    assert duration.removesuffix("ms").isdigit()


# More than five encodings make httpx2 fail before it reads the first chunk.
UNREADABLE = {"Content-Encoding": ", ".join(["gzip"] * 6)}


@pytest.mark.parametrize(
    ("answer", "error", "line"),
    [
        (redirecting(SIGNED, denied), APIError, f"GET {STORAGE} 403"),
        (redirecting(SIGNED, no_answer), httpx2.ReadTimeout, f"GET {STORAGE} ReadTimeout"),
        (
            lambda _: httpx2.Response(
                302, headers={"Location": SIGNED} | UNREADABLE, stream=Body([b"x"])
            ),
            httpx2.DecodingError,
            f"POST {BASE}/files DecodingError",
        ),
    ],
    ids=["refusal", "no-answer", "no-decoder"],
)
def test_the_log_names_the_address_that_has_failed(
    answer: Answer, error: type[Exception], line: str, caplog: pytest.LogCaptureFixture
) -> None:
    with pytest.raises(error):
        Service(answer).client().post("/files", follow_redirects=True)
    [record] = [record for record in caplog.records if record.name == "mcp_plinth.client"]
    assert record.getMessage().rsplit(" ", 1)[0] == line


def test_close_closes_the_transport() -> None:
    class Transport(httpx2.MockTransport):
        closed = False

        def close(self) -> None:
            self.closed = True

    transport = Transport(lambda _: httpx2.Response(200))
    client = APIClient(base_url=BASE, transport=transport)
    client.get("/notes")
    assert not transport.closed
    client.close()
    assert transport.closed


@pytest.mark.parametrize("headers", [{"Content-Encoding": "gzip"}, UNREADABLE])
@pytest.mark.parametrize(("status", "error"), [(200, httpx2.DecodingError), (404, APIError)])
def test_an_answer_that_cannot_be_decoded_is_closed(
    headers: dict[str, str], status: int, error: type[Exception]
) -> None:
    body = Body([b"not gzip", b"more"])
    with pytest.raises(error):
        answering(status, stream=body, headers=headers).client().get("/notes")
    assert body.closed
