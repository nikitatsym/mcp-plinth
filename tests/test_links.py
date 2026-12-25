"""The links that the caller sends files to and fetches them from."""

import errno
import json
import os
import shutil
import socket
import time
from collections.abc import AsyncIterator, Callable
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import anyio
import crash
import httpx2
import pytest
from starlette.responses import FileResponse
from starlette.types import Receive, Scope, Send
from support import eventually, serving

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
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(links.app())) as client:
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


def age(path: Path) -> None:
    """Make it look untouched for as long as a link lives."""
    long_ago = time.time() - TTL - 1
    for entry in (*path.iterdir(), path) if path.is_dir() else (path,):
        os.utime(entry, (long_ago, long_ago))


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
            # However long the sender pauses.
            age(slot(tmp_path, link))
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


def test_a_symlink_in_place_of_a_file_is_not_opened(links: FileLinks, tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("a token of the process that runs operations")
    link = links.upload("report.pdf")
    (slot(tmp_path, link) / "content").symlink_to(secret)
    with pytest.raises(OSError) as refused:
        opened(links, link)
    assert refused.value.errno == errno.ELOOP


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
    stuck, broken, vanished, *others = (links.save("a.txt", [b"a"]) for _ in range(5))
    for link in (stuck, vanished, *others):
        expire(tmp_path, link)
    (slot(tmp_path, broken) / "link.json").write_text(f'{{"token": "{broken["token"]}"')
    slot(tmp_path, stuck).chmod(0o500)
    remove = shutil.rmtree

    def removed_by_another_process(path: Path) -> None:
        remove(path)
        if path == slot(tmp_path, vanished):
            raise FileNotFoundError(path)

    monkeypatch.setattr("mcp_plinth.links.shutil.rmtree", removed_by_another_process)
    # The bad ones come first.
    listed = [slot(tmp_path, link) for link in (stuck, broken, vanished, *others)]
    monkeypatch.setattr(Path, "iterdir", lambda _: iter(listed))
    links.sweep()
    slot(tmp_path, stuck).chmod(0o700)
    assert [path.exists() for path in listed] == [True, True, False, False, False]
    assert [(record.levelname, vars(record)["tackbox"]["tags"]) for record in report_log.records] == [
        ("ERROR", {"link": slot(tmp_path, stuck).name}),
        ("ERROR", {"link": slot(tmp_path, broken).name}),
        ("WARNING", {"link": slot(tmp_path, vanished).name}),
    ]
    assert broken["token"] not in str([vars(record) for record in report_log.records])
    # A repeated report is held back for a minute, and one that is not a failure is not sent.
    (event,) = reported()
    assert event["tags"] == {"link": slot(tmp_path, stuck).name}
    assert event["exception"]["values"][-1]["type"] == "PermissionError"


def test_only_what_is_over_is_removed(links: FileLinks, tmp_path: Path) -> None:
    (tmp_path / "lost+found").mkdir()
    live, expired, abandoned = links.upload("a"), links.save("a", [b"a"]), links.upload("a")
    # The deadline is in the record: neither an old directory nor a fresh one moves it.
    age(slot(tmp_path, live))
    expire(tmp_path, expired)
    # What a crash leaves: a part of an upload, and a file that has no record yet.
    expire(tmp_path, abandoned)
    (slot(tmp_path, abandoned) / "0.part").touch()
    old, new = tmp_path / ("0" * 32), tmp_path / ("1" * 32)
    for unfinished in (old, new):
        unfinished.mkdir()
        (unfinished / "content").touch()
    age(old)
    for path in (old, tmp_path / "lost+found"):
        os.utime(path, (0, 0))

    links.sweep()
    assert set(tmp_path.iterdir()) == {slot(tmp_path, live), new, tmp_path / "lost+found"}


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
    app = links.app()
    async with app.router.lifespan_context(app):
        with anyio.fail_after(5):
            while slot(tmp_path, link).exists():
                await anyio.sleep(0.01)
    assert "OSError: the disk is busy" in report_log.text
    (event,) = reported()
    assert event["exception"]["values"][-1]["value"] == "the disk is busy"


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
    server = httpx2.ASGITransport(links.app(), raise_app_exceptions=False)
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
    with serving(links.app()) as base:
        with start(base, "GET", link, "\r\n") as connection:
            assert connection.recv(1000).startswith(b"HTTP/1.1 200")
            assert links._in_use
        eventually(lambda: not links._in_use)
    assert reported() == []
    assert "Traceback" not in capfd.readouterr().err


def test_a_broken_connection_leaves_the_link_open(
    links: FileLinks,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    reported: Callable[[], list[dict[str, Any]]],
) -> None:
    link = links.upload("a.txt")
    path = urlsplit(link["file"]).path
    with serving(links.app()) as base:
        with start(base, "PUT", link, "Content-Length: 100\r\n\r\nhalf"):
            eventually(lambda: list(slot(tmp_path, link).glob("*.part")))
        eventually(lambda: not list(slot(tmp_path, link).glob("*.part")))
        answer = httpx2.put(f"{base}{path}", auth=login(link), content=b"whole")
    assert answer.status_code == 201
    assert opened(links, link).file.read() == b"whole"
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
    links = FileLinks(tmp_path, ORIGIN, ttl=TTL)
    steps = 0
    while crash.dies(steps, tmp_path, action):
        steps += 1
        for made in tmp_path.iterdir():
            links.sweep()
            assert made.exists(), "removed while it is being made"
            if (made / "link.json").exists():
                expire(tmp_path, {"file": f"{made}/a.txt"})
            age(made)
        links.sweep()
        assert list(tmp_path.iterdir()) == []
    assert steps


def test_another_process_never_sees_half_a_record(
    links: FileLinks, monkeypatch: pytest.MonkeyPatch, report_log: pytest.LogCaptureFixture
) -> None:
    write = Writer.write
    halves: list[bytes] = []

    def slowly(writer: Writer, chunk: bytes) -> None:
        half = len(chunk) // 2
        for part in (chunk[:half], chunk[half:]):
            write(writer, part)
            writer.sync()
            links.sweep()
            halves.append(part)

    monkeypatch.setattr(Writer, "write", slowly)
    links.upload("a.txt")
    assert len(halves) == 2
    assert report_log.text == ""


def test_a_name_must_be_a_plain_file_name(links: FileLinks, tmp_path: Path) -> None:
    for name in ("a/b.txt", "..", "", "x" * 256):
        with pytest.raises(ToolError, match="is not accepted. A plain file name"):
            links.upload(name)
    assert list(tmp_path.iterdir()) == []


def test_a_wrong_configuration_is_refused(tmp_path: Path) -> None:
    for origin in ("", "files.example", f"{ORIGIN}/files", "file:///srv"):
        with pytest.raises(ValueError, match="not an origin"):
            FileLinks(tmp_path, origin)
    (tmp_path / "read-only").mkdir(mode=0o500)
    for name in ("absent", "read-only"):
        with pytest.raises(ValueError, match="not a writable directory"):
            FileLinks(tmp_path / name, ORIGIN)
