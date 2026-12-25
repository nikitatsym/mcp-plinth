"""The links that the caller sends files to and fetches them from."""

import errno
import json
import os
import socket
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import anyio
import crash
import httpx2
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.types import Receive, Scope, Send
from support import application, eventually, serving

from mcp_plinth import FileLinks, InputFile, ToolError
from mcp_plinth.files import Writer

pytestmark = pytest.mark.anyio

ORIGIN = "https://files.example"
TTL = 3600
MAX_BYTES = 1000


@pytest.fixture
def links(tmp_path: Path) -> FileLinks:
    return FileLinks(tmp_path, ORIGIN, ttl=TTL, max_bytes=MAX_BYTES)


@pytest.fixture
async def http(links: FileLinks) -> AsyncIterator[httpx2.AsyncClient]:
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(application(links))) as client:
        yield client


def login(link: dict[str, Any]) -> tuple[str, str]:
    return ("file", link["token"])


def opened(links: FileLinks, link: dict[str, Any]) -> InputFile:
    return links.open(link["file"], link["token"])


def slot(directory: Path, link: dict[str, Any]) -> Path:
    return directory / str(link["file"]).split("/")[-2]


def expire(directory: Path, link: dict[str, Any], seconds: int = 0) -> None:
    record = slot(directory, link) / "link.json"
    deadline = {"expires_at": int(time.time()) + seconds}
    record.write_text(json.dumps(json.loads(record.read_text()) | deadline))


async def test_a_file_is_sent_and_fetched(links: FileLinks, http: httpx2.AsyncClient) -> None:
    name = "50% of #1?.pdf"
    sent = links.upload(name)
    assert sent["max_bytes"] == MAX_BYTES
    answer = await http.put(sent["file"], auth=login(sent), content=b"report")
    assert answer.status_code == 201
    digest = sha256(b"report").hexdigest()
    assert answer.json() == {"name": name, "bytes": 6, "sha256": digest}
    for _ in range(2):
        with opened(links, sent).file as file:
            assert file.read() == b"report"

    saved = links.save(name, [b"rep", b"ort"])
    assert (saved["bytes"], saved["sha256"]) == (6, digest)
    # A browser asks for any user name, and the token is the password.
    fetched = await http.get(saved["file"], auth=("ari", saved["token"]))
    assert (fetched.status_code, fetched.content) == (200, b"report")
    assert fetched.headers["content-disposition"].startswith("attachment;")
    rest = await http.get(saved["file"], auth=login(saved), headers={"Range": "bytes=2-"})
    assert (rest.status_code, rest.content) == (206, b"port")


@pytest.mark.parametrize("method", ["GET", "PUT"])
async def test_a_link_needs_its_own_token(
    links: FileLinks, http: httpx2.AsyncClient, method: str
) -> None:
    link, other = (
        links.upload("a.txt") if method == "PUT" else links.save("a.txt", [b"a"]) for _ in "12"
    )
    token = link["token"]
    for header in (
        {},
        {"Authorization": f"Bearer {token}"},
        {"Authorization": f"Basic {token}"},
        {"Authorization": "Basic x"},
        {"Authorization": httpx2.BasicAuth("file", other["token"])._auth_header},
        {"Authorization": httpx2.BasicAuth(token, "")._auth_header},
    ):
        answer = await http.request(method, link["file"], headers=header)
        assert answer.status_code == 401, header
        assert answer.headers["www-authenticate"].startswith("Basic ")
    allowed = await http.request(method, link["file"], auth=login(link))
    assert allowed.is_success


async def test_what_is_not_there_is_not_found(
    links: FileLinks, http: httpx2.AsyncClient, tmp_path: Path
) -> None:
    sent, saved = links.upload("a.txt"), links.save("a.txt", [b"a"])

    async def status(method: str, link: dict[str, Any], url: str | None = None) -> int:
        return (await http.request(method, url or link["file"], auth=login(link))).status_code

    assert await status("GET", sent) == 404
    assert await status("PUT", sent) == 201
    assert await status("GET", sent) == 404
    assert await status("PUT", saved) == 404
    for link in (sent, saved):
        base = link["file"].removesuffix("a.txt")
        for url in (f"{base}b.txt", f"{base}link.json", f"{base}content", base):
            assert await status("GET", link, url) == 404
    for link_id in ("0" * 32, "0", "..", "%2e%2e"):
        assert await status("GET", saved, f"{ORIGIN}/files/{link_id}/a.txt") == 404

    expired = links.upload("a.txt")
    assert await status("GET", saved) == 200
    for link, method in ((saved, "GET"), (expired, "PUT")):
        expire(tmp_path, link)
        assert await status(method, link) == 404
        with pytest.raises(ToolError, match="has expired"):
            opened(links, link)


async def test_a_link_takes_one_file(links: FileLinks, http: httpx2.AsyncClient) -> None:
    link = links.upload("a.txt")
    with pytest.raises(ToolError, match="No file has been sent"):
        opened(links, link)
    statuses = [
        (await http.put(link["file"], auth=login(link), content=text)).status_code
        for text in (b"first", b"second")
    ]
    assert statuses == [201, 409]
    assert opened(links, link).file.read() == b"first"


async def test_a_file_over_the_limit_is_refused(
    links: FileLinks, http: httpx2.AsyncClient, tmp_path: Path
) -> None:
    async def undeclared() -> AsyncIterator[bytes]:
        for _ in range(MAX_BYTES + 1):
            yield b"x"

    link = links.upload("a.txt")
    for content in (b"x" * (MAX_BYTES + 1), undeclared()):
        answer = await http.put(link["file"], auth=login(link), content=content)
        assert answer.status_code == 413
        assert [path.name for path in slot(tmp_path, link).iterdir()] == ["link.json"]
    answer = await http.put(link["file"], auth=login(link), content=b"x" * MAX_BYTES)
    assert answer.status_code == 201

    with pytest.raises(ToolError, match=f"over the limit of {MAX_BYTES} bytes"):
        links.save("a.txt", [b"x"] * (MAX_BYTES + 1))


async def test_a_refusal_does_not_wait_for_the_file(
    links: FileLinks, http: httpx2.AsyncClient
) -> None:
    async def body() -> AsyncIterator[bytes]:
        raise AssertionError("the body was read")
        yield b""

    async def refusal(size: int) -> int:
        headers = {"Content-Length": str(size)}
        answer = await http.put(link["file"], auth=login(link), content=body(), headers=headers)
        return answer.status_code

    link = links.upload("a.txt")
    assert await refusal(MAX_BYTES + 1) == 413
    await http.put(link["file"], auth=login(link), content=b"first")
    assert await refusal(1) == 409


class Upload:
    """A file that is sent in two halves, with a pause of any length between them."""

    def __init__(self, http: httpx2.AsyncClient, link: dict[str, Any], half: bytes) -> None:
        self._http, self._link, self._half = http, link, half
        self.half_sent, self.go_on = anyio.Event(), anyio.Event()
        self.status = 0

    async def _halves(self) -> AsyncIterator[bytes]:
        yield self._half
        self.half_sent.set()
        await self.go_on.wait()
        yield self._half

    async def run(self) -> None:
        answer = await self._http.put(
            self._link["file"], auth=login(self._link), content=self._halves()
        )
        self.status = answer.status_code


async def test_of_two_uploads_at_once_one_wins(links: FileLinks, http: httpx2.AsyncClient) -> None:
    link = links.upload("a.txt")
    one, two = Upload(http, link, b"one"), Upload(http, link, b"two")
    with anyio.fail_after(30):
        async with anyio.create_task_group() as both:
            for upload in (one, two):
                both.start_soon(upload.run)
                await upload.half_sent.wait()
            two.go_on.set()
            while not two.status:
                await anyio.sleep(0.01)
            one.go_on.set()
    assert (one.status, two.status) == (409, 201)
    assert opened(links, link).file.read() == b"twotwo"


async def test_a_link_may_expire_while_its_file_is_being_sent(
    links: FileLinks, http: httpx2.AsyncClient, tmp_path: Path
) -> None:
    link = links.upload("a.txt")
    expire(tmp_path, link, seconds=2)
    upload = Upload(http, link, b"half")
    with anyio.fail_after(30):
        async with anyio.create_task_group() as sending:
            sending.start_soon(upload.run)
            await upload.half_sent.wait()
            await anyio.sleep(2)
            links.sweep()
            assert list(slot(tmp_path, link).glob("*.part")), "removed while it is being sent"
            upload.go_on.set()
    assert upload.status == 404
    assert [path.name for path in slot(tmp_path, link).iterdir()] == ["link.json"]
    links.sweep()
    assert not slot(tmp_path, link).exists()


async def test_a_link_may_expire_before_its_file_is_opened(
    links: FileLinks, http: httpx2.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = links.save("a.txt", [b"whole"])
    respond = FileResponse.__call__

    async def late(self: FileResponse, scope: Scope, receive: Receive, send: Send) -> None:
        expire(tmp_path, link)
        links.sweep()
        await respond(self, scope, receive, send)

    monkeypatch.setattr(FileResponse, "__call__", late)
    started = await http.get(link["file"], auth=login(link))
    assert (started.status_code, started.content) == (200, b"whole")
    assert (await http.get(link["file"], auth=login(link))).status_code == 404
    links.sweep()
    assert not slot(tmp_path, link).exists()


def test_an_expired_file_takes_space_until_its_last_reader_closes_it(tmp_path: Path) -> None:
    links = FileLinks(tmp_path, ORIGIN, max_total_bytes=4)
    link = links.save("a.txt", [b"1234"])
    readers = [opened(links, link).file for _ in range(2)]
    with pytest.raises(ToolError, match="not the token"):
        links.open(link["file"], "wrong")
    expire(tmp_path, link)
    with pytest.raises(ToolError, match="has expired"):
        opened(links, link)
    for reader in readers:
        links.sweep()
        with pytest.raises(ToolError, match="There is no room"):
            links.save("b.txt", [b"1"])
        with reader:
            assert reader.read() == b"1234"
    links.sweep()
    links.save("b.txt", [b"1234"])
    assert not slot(tmp_path, link).exists()


async def test_all_files_together_have_a_limit(tmp_path: Path) -> None:
    def limited() -> FileLinks:
        return FileLinks(tmp_path, ORIGIN, max_total_bytes=10)

    async def in_pieces() -> AsyncIterator[bytes]:
        yield b"1234"
        yield b"5"

    async def unread() -> AsyncIterator[bytes]:
        raise AssertionError("the body was read")
        yield b""

    links = limited()
    saved, link = links.save("a.txt", [b"123456"]), links.upload("b.txt")
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(application(links))) as http:
        for content, headers in ((unread(), {"Content-Length": "5"}), (in_pieces(), {})):
            refused = await http.put(
                link["file"], auth=login(link), content=content, headers=headers
            )
            assert refused.status_code == 507
            assert "all files together may take 10 bytes" in refused.text
            assert [path.name for path in slot(tmp_path, link).iterdir()] == ["link.json"]
        with pytest.raises(ToolError, match="all files together may take 10 bytes"):
            links.save("c.txt", [b"1234", b"5"])
        assert len(list(tmp_path.iterdir())) == 2

        # What was refused takes nothing.
        assert (await http.put(link["file"], auth=login(link), content=b"1234")).status_code == 201
    for full in (links, limited()):
        with pytest.raises(ToolError, match="There is no room"):
            full.save("c.txt", [b"1"])
        expire(tmp_path, saved)
        full.sweep()
        expire(tmp_path, full.save("c.txt", [b"123456"]))
        full.sweep()
        saved = full.save("a.txt", [b"123456"])


async def test_an_unfinished_upload_takes_space(tmp_path: Path) -> None:
    links = FileLinks(tmp_path, ORIGIN, max_total_bytes=10)
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(application(links))) as http:
        upload = Upload(http, links.upload("a.txt"), b"123456")
        with anyio.fail_after(30):
            async with anyio.create_task_group() as sending:
                sending.start_soon(upload.run)
                await upload.half_sent.wait()
                with pytest.raises(ToolError, match="There is no room"):
                    links.save("b.txt", [b"12345"])
                upload.go_on.set()
    assert upload.status == 507
    links.save("b.txt", [b"1234567890"])


def test_a_sweep_sees_a_request_that_came_just_before_the_deadline(
    links: FileLinks, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = links.save("a.txt", [b"a"])
    expire(tmp_path, link)
    is_over = links._is_over

    def is_over_by_now(path: Path) -> bool:
        links._in_use[path.name] += 1
        return is_over(path)

    monkeypatch.setattr(links, "_is_over", is_over_by_now)
    links.sweep()
    assert slot(tmp_path, link).exists()


def test_a_link_that_cannot_be_removed_does_not_keep_the_others(
    links: FileLinks,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    report_log: pytest.LogCaptureFixture,
    reported: Callable[[], list[dict[str, Any]]],
) -> None:
    report_log.clear()
    stuck, broken, *others = (links.save("a.txt", [b"a"]) for _ in range(4))
    for link in (stuck, *others):
        expire(tmp_path, link)
    (slot(tmp_path, broken) / "link.json").write_text(f'{{"token": "{broken["token"]}"')
    unlink = Path.unlink

    def unlink_unless_stuck(path: Path, missing_ok: bool = False) -> None:
        if path.parent == slot(tmp_path, stuck):
            raise PermissionError(errno.EACCES, "Permission denied")
        unlink(path, missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink_unless_stuck)
    # The bad ones come first.
    listed = [slot(tmp_path, link) for link in (stuck, broken, *others)]
    monkeypatch.setattr(Path, "iterdir", lambda _: iter(listed))
    links.sweep()
    assert [path.exists() for path in listed] == [True, True, False, False]
    assert [(record.levelname, vars(record)["tackbox"]["tags"]) for record in report_log.records] == [
        ("ERROR", {"link": slot(tmp_path, stuck).name}),
        ("ERROR", {"link": slot(tmp_path, broken).name}),
    ]
    assert broken["token"] not in str([vars(record) for record in report_log.records])
    # A repeated report is held back for a minute.
    (event,) = reported()
    assert event["tags"] == {"link": slot(tmp_path, stuck).name}
    assert event["exception"]["values"][-1]["type"] == "PermissionError"


def test_only_what_is_over_is_removed(links: FileLinks, tmp_path: Path) -> None:
    (tmp_path / "lost+found").mkdir()
    live, expired = links.upload("a"), links.save("a", [b"a"])
    expire(tmp_path, expired)
    links.sweep()
    assert set(tmp_path.iterdir()) == {slot(tmp_path, live), tmp_path / "lost+found"}


def test_a_sweep_leaves_a_link_that_is_being_made(
    links: FileLinks, monkeypatch: pytest.MonkeyPatch, report_log: pytest.LogCaptureFixture
) -> None:
    sync = Writer.sync

    def sync_and_sweep(writer: Writer) -> None:
        sync(writer)
        links.sweep()

    monkeypatch.setattr(Writer, "sync", sync_and_sweep)
    assert opened(links, links.save("a.txt", [b"a"])).file.read() == b"a"
    assert report_log.text == ""


def test_a_link_that_cannot_be_made_leaves_nothing(
    links: FileLinks, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def disk_is_full(_: Writer) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(Writer, "sync", disk_is_full)
    with pytest.raises(OSError, match="No space left"):
        links.upload("a.txt")
    with pytest.raises(OSError, match="No space left"):
        links.save("a.txt", [b"a"])
    assert list(tmp_path.iterdir()) == []


def test_a_restart_removes_only_what_is_unfinished(links: FileLinks, tmp_path: Path) -> None:
    (tmp_path / "lost+found").mkdir()
    cut_off, saved = links.upload("a.txt"), links.save("a.txt", [b"whole"])
    (slot(tmp_path, cut_off) / "0.part").write_bytes(b"ha")
    without_record = tmp_path / ("0" * 32)
    without_record.mkdir()
    (without_record / "content").write_bytes(b"ha")

    restarted = FileLinks(tmp_path, ORIGIN)

    kept = {slot(tmp_path, link) for link in (cut_off, saved)} | {tmp_path / "lost+found"}
    assert set(tmp_path.iterdir()) == kept
    assert [path.name for path in slot(tmp_path, cut_off).iterdir()] == ["link.json"]
    assert opened(restarted, saved).file.read() == b"whole"


async def test_the_application_removes_expired_files(
    links: FileLinks,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    report_log: pytest.LogCaptureFixture,
    reported: Callable[[], list[dict[str, Any]]],
) -> None:
    monkeypatch.setattr("mcp_plinth.links._SWEEP_INTERVAL", 0.01)
    sweep = links.sweep
    failures = [OSError("the disk is busy")]

    def fail_once() -> None:
        if failures:
            raise failures.pop()
        sweep()

    monkeypatch.setattr(links, "sweep", fail_once)
    link = links.upload("a.txt")
    expire(tmp_path, link)
    app = application(links)
    async with app.router.lifespan_context(app):
        with anyio.fail_after(5):
            while slot(tmp_path, link).exists():
                await anyio.sleep(0.01)
    assert "OSError: the disk is busy" in report_log.text
    (event,) = reported()
    assert event["exception"]["values"][-1]["value"] == "the disk is busy"


def test_the_application_keeps_its_own_routes_and_lifespan(links: FileLinks) -> None:
    stopped = False

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[dict[str, str]]:
        nonlocal stopped
        yield {"own": "of the application"}
        stopped = True

    async def own(request: Request) -> Response:
        return PlainTextResponse(request.state.own)

    app = Starlette(routes=[Mount("/", routes=[Route("/{path:path}", own)])], lifespan=lifespan)
    links.serve_in(app)
    link = links.save("a.txt", [b"a"])
    with serving(app) as base:
        for path in ("/", "/files", "/other/files/"):
            assert httpx2.get(f"{base}{path}").text == "of the application"
        got = httpx2.get(f"{base}{urlsplit(link['file']).path}", auth=login(link))
        assert got.content == b"a"
    assert stopped


async def test_a_crash_is_reported_and_the_client_learns_nothing(
    links: FileLinks,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reported: Callable[[], list[dict[str, Any]]],
) -> None:
    saved, sent = links.save("a.txt", [b"a"]), links.upload("a.txt")
    (slot(tmp_path, saved) / "link.json").write_text(f'{{"token": "{saved["token"]}"')

    def disk_is_full(*_: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(Writer, "write", disk_is_full)
    server = httpx2.ASGITransport(application(links), raise_app_exceptions=False)
    async with httpx2.AsyncClient(transport=server) as http:
        for method, link in (("GET", saved), ("PUT", sent)):
            answer = await http.request(method, link["file"], auth=login(link), content=b"a")
            assert (answer.status_code, answer.text) == (500, "Internal Server Error")
    events = reported()
    assert [event["exception"]["values"][-1]["type"] for event in events] == [
        "ValidationError",
        "OSError",
    ]
    for secret in (saved["token"], sent["token"], httpx2.BasicAuth(*login(sent))._auth_header):
        assert secret not in json.dumps(events)


async def test_a_refused_request_is_not_reported(
    links: FileLinks, http: httpx2.AsyncClient, reported: Callable[[], list[dict[str, Any]]]
) -> None:
    link = links.upload("a.txt")
    statuses = [
        (await http.put(link["file"], auth=("file", token), content=content)).status_code
        for token, content in (
            ("wrong", b"a"),
            (link["token"], b"x" * (MAX_BYTES + 1)),
            (link["token"], b"a"),
            (link["token"], b"a"),
        )
    ]
    statuses.append((await http.get(link["file"], auth=login(link))).status_code)
    assert statuses == [401, 413, 201, 409, 404]
    assert reported() == []


def start(base: str, method: str, link: dict[str, Any], rest: str) -> socket.socket:
    """Begin a request on a connection that the test can drop."""
    address, path = urlsplit(base), urlsplit(link["file"]).path
    credentials = httpx2.BasicAuth(*login(link))._auth_header
    head = f"{method} {path} HTTP/1.1\r\nHost: files\r\nAuthorization: {credentials}\r\n"
    connection = socket.create_connection((address.hostname, address.port))
    connection.sendall(f"{head}{rest}".encode())
    return connection


def test_a_client_that_leaves_a_download_is_not_reported(
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    reported: Callable[[], list[dict[str, Any]]],
) -> None:
    links = FileLinks(tmp_path, ORIGIN)
    # More than the buffers of a connection hold.
    link = links.save("a.bin", [bytes(1024**2)] * 64)
    with serving(application(links)) as base:
        with start(base, "GET", link, "\r\n") as connection:
            assert connection.recv(1000).startswith(b"HTTP/1.1 200")
            assert links._in_use
        eventually(lambda: not links._in_use)
    assert reported() == []
    assert "Traceback" not in capfd.readouterr().err


def test_a_broken_connection_leaves_the_link_open(
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    reported: Callable[[], list[dict[str, Any]]],
) -> None:
    whole = b"x" * 100
    # The second upload fits only if the first one takes no space any more.
    links = FileLinks(tmp_path, ORIGIN, max_total_bytes=len(whole))
    link = links.upload("a.txt")
    path = urlsplit(link["file"]).path
    with serving(application(links)) as base:
        with start(base, "PUT", link, "Content-Length: 100\r\n\r\nhalf"):
            eventually(lambda: list(slot(tmp_path, link).glob("*.part")))
        eventually(lambda: not list(slot(tmp_path, link).glob("*.part")))
        answer = httpx2.put(f"{base}{path}", auth=login(link), content=whole)
    assert answer.status_code == 201
    assert opened(links, link).file.read() == whole
    assert reported() == []
    assert "Traceback" not in capfd.readouterr().err


def test_a_crash_at_any_moment_leaves_an_open_link_or_a_whole_file(tmp_path: Path) -> None:
    links = FileLinks(tmp_path, ORIGIN)
    outcomes: list[bool] = []
    crashed = True
    while crashed:
        link = links.upload("a.txt")
        sent = (tmp_path, crash.receive, link["file"], link["token"])
        crashed = crash.dies(len(outcomes), *sent)
        ready = (slot(tmp_path, link) / "content").exists()
        outcomes.append(ready)
        if not ready:
            assert not crash.dies(-1, *sent)
        assert opened(links, link).file.read() == b"one, two"
    assert outcomes == sorted(outcomes)
    assert outcomes[0] is False
    assert outcomes[-2] is True, "it never died with the file ready"


@pytest.mark.parametrize("action", [crash.save, crash.upload])
def test_a_crash_while_a_link_is_made_leaves_only_what_is_removed(
    action: Callable[..., None], tmp_path: Path
) -> None:
    steps = 0
    while crash.dies(steps, tmp_path, action):
        steps += 1
        restarted = FileLinks(tmp_path, ORIGIN)
        for made in tmp_path.iterdir():
            expire(tmp_path, {"file": f"{made}/a.txt"})
        restarted.sweep()
        assert list(tmp_path.iterdir()) == []
    assert steps


def test_a_name_must_be_a_plain_file_name(links: FileLinks, tmp_path: Path) -> None:
    for name in ("a/b.txt", "a\nb.txt", "a.txt\n", "a\0.txt", "a\ud800.txt", "..", "", "x" * 256):
        with pytest.raises(ToolError, match="is not accepted. A plain file name"):
            links.upload(name)
    assert list(tmp_path.iterdir()) == []


async def test_every_name_that_is_accepted_or_made_has_a_working_link(
    links: FileLinks, http: httpx2.AsyncClient
) -> None:
    ascii_ = "".join(map(chr, range(128)))
    accepted = ascii_.translate(dict.fromkeys(map(ord, "/\\\0\n")))
    sent = links.upload(accepted)
    assert (await http.put(sent["file"], auth=login(sent), content=b"a")).status_code == 201
    assert opened(links, sent).name == accepted

    for from_service, made in (
        (ascii_, ascii_.translate(dict.fromkeys(map(ord, "/\\\0\n"), "_"))),
        ("a\nb.txt", "a_b.txt"),
        ("a.txt\n", "a.txt_"),
        ("\udcff.txt", "_.txt"),
        ("\n", "_"),
    ):
        saved = links.save(from_service, [b"a"])
        assert saved["name"] == made
        got = await http.get(saved["file"], auth=login(saved))
        assert (got.status_code, got.content) == (200, b"a")


def test_a_wrong_configuration_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for origin in ("", "files.example", f"{ORIGIN}/files", "file:///srv"):
        with pytest.raises(ValueError, match="not an origin"):
            FileLinks(tmp_path, origin)
    with pytest.raises(ValueError, match="not a writable directory"):
        FileLinks(tmp_path / "absent", ORIGIN)
    monkeypatch.setattr("os.access", lambda _, mode: mode != os.W_OK)
    with pytest.raises(ValueError, match="not a writable directory"):
        FileLinks(tmp_path, ORIGIN)
