"""File parameters and results as an operation and its caller see them."""

import errno
import gc
import json
import logging
import os
import threading
from collections.abc import Callable, Iterator
from io import BytesIO
from pathlib import Path
from typing import Any

import anyio
import pytest
from demo_mcp import DemoClient, Settings
from demo_mcp.operations import read, write
from demo_mcp.operations import server as demo
from pydantic import BaseModel, ConfigDict, create_model
from support import Backend, eventually, file_param, new_server

from mcp_plinth import (
    ROOT,
    UNSET,
    FileLinks,
    InputFile,
    LocalFiles,
    Operation,
    ToolError,
    Unset,
    use_files,
)
from mcp_plinth.testing import connect

pytestmark = pytest.mark.anyio

ORIGIN = "https://files.example"


def off(_: Path) -> None:
    """The process has not called `use_files`."""


def local(directory: Path) -> None:
    use_files(LocalFiles(directory))


def links(directory: Path) -> None:
    use_files(FileLinks(directory, ORIGIN))


Mode = Callable[[Path], None]


OFF = "File transfer is not set up on this server, so no file is accepted."


@pytest.mark.parametrize(
    ("mode", "fields", "told", "example"),
    [
        (off, "file: uri", OFF, ""),
        (local, "file: uri", LocalFiles.takes, '{"file": "file:///home/user/report.pdf"}'),
        (
            links,
            "file: uri, token: str",
            FileLinks.takes,
            '{"file": "<file>", "token": "<token>"}',
        ),
    ],
)
async def test_help_schema_and_errors_say_what_to_pass(
    mode: Mode, fields: str, told: str, example: str, tmp_path: Path
) -> None:
    mode(tmp_path)
    assert example in told
    async with connect(demo, DemoClient(settings=Settings())) as session:
        text = await session.call(write, "help", {"search": "attach"})
        assert text.count(f"\n  InputFile: {{{fields}}} - {told}") == 1
        for operation, name in (("AttachmentAdd", "file"), ("ReportAttach", "report")):
            assert f"{operation}({name}: InputFile)" in text
            schema = json.loads(await session.call(write, "schema", {"op": operation}))
            shown = schema["$defs"]["InputFile"]
            assert shown["description"] == told
            assert ", ".join(shown["required"]) == ", ".join(shown["properties"])
            assert list(shown["properties"]) == [field.split(":")[0] for field in fields.split(", ")]
            with pytest.raises(ToolError) as raised:
                wrong = {"file": "https://elsewhere.example/a"}
                await session.call(write, operation, {name: wrong})
            assert told in str(raised.value)


async def test_an_upload_says_how_to_go_on(tmp_path: Path) -> None:
    links(tmp_path)
    async with connect(demo, DemoClient(settings=Settings())) as session:
        answer = json.loads(await session.call(write, "upload", {"name": "a.txt"}))
    saved = FileLinks(tmp_path, ORIGIN).save("a.txt", [b"a"])
    for told in (answer, saved):
        assert '{"file": "<file>", "token": "<token>"}' in told["hint"]
        assert told["token"] not in told["hint"]


async def test_a_file_is_given_only_for_its_token(tmp_path: Path) -> None:
    server, backend = new_server(), Backend()
    group = server.group("one", "One.")

    @server.op(group)
    def take(file: InputFile) -> None:
        """Take a file."""
        backend.calls.append(file.file.read())

    files = FileLinks(tmp_path, ORIGIN)
    use_files(files)
    saved, other = (files.save("a.txt", [text]) for text in (b"mine", b"other"))
    async with connect(server, backend) as session:
        for token, message in (
            ({}, "token of this link is missing"),
            ({"token": ""}, "not the token of this link"),
            ({"token": other["token"]}, "not the token of this link"),
            ({"token": "\u00e9"}, "not the token of this link"),
            ({"token": None}, "token - Input should be a valid string"),
        ):
            with pytest.raises(ToolError, match=message):
                await session.call(group, "Take", {"file": {"file": saved["file"], **token}})
        assert backend.calls == []
        await session.call(group, "Take", {"file": file_param(saved)})
    assert backend.calls == [b"mine"]


async def test_a_local_file_has_no_token(tmp_path: Path) -> None:
    local(tmp_path)
    (tmp_path / "a.txt").touch()
    passed = {"file": (tmp_path / "a.txt").as_uri(), "token": "any"}
    async with connect(demo, DemoClient(settings=Settings())) as session:
        with pytest.raises(ToolError, match="A file on this machine has no token"):
            await session.call(write, "AttachmentAdd", {"file": passed})


async def test_a_wrong_call_keeps_the_token_out_of_the_log(
    tmp_path: Path, report_log: pytest.LogCaptureFixture
) -> None:
    files = FileLinks(tmp_path, ORIGIN)
    use_files(files)
    link = files.upload("a.txt")
    token = link["token"]
    right = file_param(link)
    wrong_params: list[Any] = [
        {"file": right},
        {"file": {"token": token}},
        {"file": {"file": link["file"], "tokn": token}},
        {"file": {"file": f"{link['file']}?{token}", "token": token}},
        {"file": json.dumps(right)},
        {"file": f"{link['file']} {token}"},
        {"file": [link["file"], token]},
        {"report": right},
        json.dumps({"file": right}),
    ]
    calls = [{"operation": "AttachmentAdd", "params": params} for params in wrong_params]
    calls.append({"operation": "AttachmentAdd", "file": right})
    calls.append({"operation": "AttachmentAdd", "token": token})
    async with connect(demo, DemoClient(settings=Settings())) as session:
        with report_log.at_level(logging.INFO):
            for call in calls:
                with pytest.raises(ToolError):
                    await session.tool("demo_write", call)
    refused = [r for r in report_log.records if "demo_write" in r.getMessage()]
    assert len(refused) == len(calls)
    assert token not in report_log.text


async def test_a_broken_store_is_not_blamed_on_the_caller(
    tmp_path: Path, report_log: pytest.LogCaptureFixture
) -> None:
    files = FileLinks(tmp_path, ORIGIN)
    use_files(files)
    link = files.save("a.txt", [b"a"])
    (record,) = tmp_path.glob("*/link.json")
    record.write_text(record.read_text()[:-1])
    async with connect(demo, DemoClient(settings=Settings())) as session:
        with pytest.raises(ToolError) as raised:
            await session.call(write, "AttachmentAdd", {"file": file_param(link)})
    for text in (str(raised.value), report_log.text):
        assert "Traceback" in text
        assert "Invalid JSON" in text
        assert link["token"] not in text


@pytest.mark.parametrize("mode", [off, local, links])
async def test_upload_exists_only_where_it_is_needed(mode: Mode, tmp_path: Path) -> None:
    mode(tmp_path)
    async with connect(demo, DemoClient(settings=Settings())) as session:
        for group in (read, write):
            names = json.loads(await session.call(group, "schema"))["operations"]
            text = await session.call(group, "help")
            found = await session.call(group, "help", {"search": "upload"})
            assert text.startswith(f"{len(names)} operations available.")
            assert len(text.splitlines()) == len(names) + 1
            if mode is links and group is write:
                assert json.loads(await session.call(group, "upload", {"name": "a.txt"}))["file"]
                schema = json.loads(await session.call(group, "schema", {"op": "upload"}))
                assert "255 bytes" in schema["properties"]["name"]["description"]
                assert "upload" in names
                assert "\n  upload - Get a link" in text
                assert "\n  upload(name: str) - Get a link" in found
                continue
            assert "upload" not in names
            assert "  upload" not in text
            assert found.startswith("No operations in")
            assert ("Found in other groups: demo_write: upload" in found) == (mode is links)
            for operation, params in (("upload", {"name": "a"}), ("schema", {"op": "upload"})):
                with pytest.raises(ToolError, match="Unknown operation 'upload'"):
                    await session.call(group, operation, params)


@pytest.mark.parametrize("mode", [local, links])
async def test_a_server_without_file_parameters_does_not_change(mode: Mode, tmp_path: Path) -> None:
    server = new_server()
    group = server.group("one", "One.")
    params = create_model("Params", __config__=ConfigDict(extra="forbid"), id=(int, ...))
    server.add(Operation("upload", group, "Its own operation.", params, lambda id: id))

    async with connect(server, Backend()) as session:

        async def seen() -> list[str]:
            return [
                (await session.client.list_tools()).model_dump_json(),
                await session.call(group, "help"),
                await session.call(group, "schema", {"op": "upload"}),
                await session.call(group, "upload", {"id": 7}),
            ]

        before = await seen()
        mode(tmp_path)
        assert await seen() == before


REFUSED = [
    (off, "file:///etc/hostname", "not set up"),
    (local, "/etc/hostname", "missing a 'file:' scheme"),
    (local, "file://elsewhere/etc/hostname", "only on localhost"),
    (local, "file:///{folder}/part#1.txt", "# as %23"),
    (local, "file:///{folder}/part?.txt", "%3F"),
    (local, "file:///{folder}", "There is no file"),
    (local, "file:///{folder}/pipe", "There is no file"),
    (local, "file:///{folder}/absent", "There is no file"),
    (links, "file:///etc/mcps.toml", "not a file link of this server"),
    (links, "file:///{folder}/part", "not a file link of this server"),
    (links, "/etc/mcps.toml", "not a file link of this server"),
    (links, "https://elsewhere.example/files/" + "0" * 32 + "/a", "not a file link"),
    (links, f"{ORIGIN}/files/{'0' * 32}/a", "unknown or has expired"),
    (links, f"{ORIGIN}/files/../part", "unknown or has expired"),
    (links, f"{ORIGIN}/files/%2Fetc/mcps.toml", "unknown or has expired"),
]


@pytest.mark.parametrize(("mode", "uri", "message"), REFUSED)
async def test_other_uris_are_refused(mode: Mode, uri: str, message: str, tmp_path: Path) -> None:
    (tmp_path / "part").write_text("a truncated URI would lead here")
    os.mkfifo(tmp_path / "pipe")
    server, backend = new_server(), Backend()
    group = server.group("one", "One.")

    @server.op(group)
    def take(file: InputFile) -> None:
        """Take a file."""
        backend.calls.append(file)

    mode(tmp_path)
    passed = {"file": uri.replace("/{folder}", str(tmp_path))}
    if mode is links:
        passed["token"] = "any"
    async with connect(server, backend) as session:
        with pytest.raises(ToolError, match=message):
            await session.call(group, "Take", {"file": passed})
    assert backend.calls == []


def test_a_local_file_that_cannot_be_read_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "secret").touch()

    def denied(*_: Any) -> None:
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(Path, "open", denied)
    with pytest.raises(ToolError, match=r"Cannot read .*/secret: Permission denied"):
        LocalFiles(tmp_path).open((tmp_path / "secret").as_uri(), None)


class Attachment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file: InputFile
    title: str = ""


async def test_a_file_parameter_may_be_optional_and_nested(tmp_path: Path) -> None:
    server, backend = new_server(), Backend()
    group = server.group("one", "One.")

    @server.op(group)
    def take(
        parts: list[Attachment], cover: InputFile | None = None, icon: InputFile | Unset = UNSET
    ) -> None:
        """Take files."""
        texts = [part.file.file.read() for part in parts]
        backend.calls.append((texts, cover and cover.name, UNSET if icon is UNSET else icon.size))

    files = []
    for name in ("a b.txt", "50%.txt", "part#1.txt"):
        (tmp_path / name).write_text(name)
        files.append({"file": (tmp_path / name).as_uri()})
    parts = [{"file": file} for file in files]

    use_files(LocalFiles(tmp_path))
    async with connect(server, backend) as session:
        await session.call(group, "Take", {"parts": parts})
        await session.call(group, "Take", {"parts": [], "cover": files[0], "icon": files[1]})
    texts = [b"a b.txt", b"50%.txt", b"part#1.txt"]
    assert backend.calls == [(texts, None, UNSET), ([], "a b.txt", 7)]


class Recorded:
    """Remembers what it has opened."""

    takes = "Anything."
    needs_token = False

    def __init__(self) -> None:
        self.opened: list[InputFile] = []
        self.threads: set[int] = set()

    def open(self, uri: str, token: str | None) -> InputFile:
        self.threads.add(threading.get_ident())
        self.opened.append(InputFile(uri, 3, BytesIO(b"abc")))
        return self.opened[-1]

    def save(self, name: str, chunks: Any) -> dict[str, Any]:
        raise NotImplementedError


async def test_files_are_closed_after_the_operation() -> None:
    server = new_server()
    group = server.group("one", "One.")

    @server.op(group)
    def blocking(file: InputFile, fail: bool) -> str:
        """Read in a worker thread."""
        if fail:
            raise ToolError("failed")
        return file.file.read().decode()

    @server.op(group)
    async def on_loop(file: InputFile, fail: bool) -> str:
        """Read on the event loop."""
        await anyio.sleep(0.01)
        return blocking(file, fail)

    params = create_model(
        "P", __config__=ConfigDict(extra="forbid"), file=(InputFile, ...), fail=(bool, ...)
    )
    late = Operation("Late", group, "Return a coroutine.", params, lambda **kw: on_loop(**kw))
    server.add(late)

    files = Recorded()
    use_files(files)
    async with connect(server, Backend()) as session:
        for operation in ("Blocking", "OnLoop", "Late"):
            file = {"file": "a"}
            assert await session.call(group, operation, {"file": file, "fail": False}) == "abc"
            for fail in (True, "not a bool"):
                with pytest.raises(ToolError):
                    await session.call(group, operation, {"file": file, "fail": fail})
    assert [file.file.closed for file in files.opened] == [True] * 9
    assert threading.get_ident() not in files.threads, "opened on the event loop"


async def test_a_cancelled_operation_keeps_its_file_to_the_end() -> None:
    server = new_server()
    group = server.group("one", "One.")
    started, go_on = threading.Event(), threading.Event()
    read: list[bytes] = []

    @server.op(group)
    def blocking(file: InputFile) -> None:
        """Read in a worker thread, which a cancellation does not stop."""
        read.append(file.file.read(1))
        started.set()
        go_on.wait(30)
        read.append(file.file.read())

    @server.op(group)
    async def on_loop(file: InputFile) -> None:
        """Read on the event loop, where a cancellation arrives."""
        read.append(file.file.read(1))
        started.set()
        try:
            await anyio.sleep(30)
        finally:
            read.append(file.file.read())

    files = Recorded()
    use_files(files)
    async with connect(server, Backend()) as session:
        for operation in ("Blocking", "OnLoop"):
            started.clear()
            async with anyio.create_task_group() as calls:
                calls.start_soon(session.call, group, operation, {"file": {"file": "a"}})
                await anyio.to_thread.run_sync(started.wait, 30)
                calls.cancel_scope.cancel()
            await anyio.wait_all_tasks_blocked()
            go_on.set()
            eventually(lambda: files.opened[-1].file.closed)
    assert read == [b"a", b"bc"] * 2


async def test_a_file_is_closed_if_the_call_is_cancelled_while_it_is_opened(
    recwarn: pytest.WarningsRecorder,
) -> None:
    server = new_server()
    group = server.group("one", "One.")
    started, go_on = threading.Event(), threading.Event()

    @server.op(group)
    async def on_loop(file: InputFile) -> None:
        """Read on the event loop."""
        raise AssertionError("the call was cancelled")

    class Slow(Recorded):
        def open(self, uri: str, token: str | None) -> InputFile:
            started.set()
            go_on.wait(30)
            return super().open(uri, token)

    files = Slow()
    use_files(files)
    async with connect(server, Backend()) as session:
        async with anyio.create_task_group() as calls:
            calls.start_soon(session.call, group, "OnLoop", {"file": {"file": "a"}})
            await anyio.to_thread.run_sync(started.wait, 30)
            calls.cancel_scope.cancel()
        await anyio.wait_all_tasks_blocked()
        go_on.set()
        eventually(lambda: files.opened and files.opened[0].file.closed)
    gc.collect()
    assert [str(warning.message) for warning in recwarn] == []


async def test_an_operation_fails_if_its_file_cannot_be_closed() -> None:
    server = new_server()
    group = server.group("one", "One.")

    @server.op(group)
    def blocking(file: InputFile) -> None:
        """Take a file in a worker thread."""

    @server.op(group)
    async def on_loop(file: InputFile) -> None:
        """Take a file on the event loop."""

    class Unclosable(BytesIO):
        def close(self) -> None:
            super().close()
            raise OSError("the disk is gone")

    class Broken(Recorded):
        def open(self, uri: str, token: str | None) -> InputFile:
            return InputFile(uri, 3, Unclosable(b"abc"))

    use_files(Broken())
    async with connect(server, Backend()) as session:
        for operation in ("Blocking", "OnLoop"):
            with pytest.raises(ToolError, match="the disk is gone"):
                await session.call(group, operation, {"file": {"file": "a"}})


def test_a_file_parameter_needs_a_group() -> None:
    def take(file: InputFile) -> None:
        """Take a file."""

    with pytest.raises(RuntimeError, match="must be in a group"):
        new_server().op(ROOT)(take)


def test_upload_is_reserved_where_files_are_taken() -> None:
    server = new_server()
    group = server.group("one", "One.")
    params = create_model("P", __config__=ConfigDict(extra="forbid"), file=(InputFile, ...))
    server.add(Operation("upload", group, "Take a file.", params, print))
    with pytest.raises(RuntimeError, match="upload"):
        server.build()


@pytest.mark.parametrize("mode", [local, links])
@pytest.mark.parametrize(
    ("name", "saved"),
    [
        (".gitignore", ".gitignore"),
        ("50% of #1?.txt", "50% of #1?.txt"),
        ("r\u00e9sum\u00e9.pdf", "r\u00e9sum\u00e9.pdf"),
        ("../a\\b.txt", ".._a_b.txt"),
        ("..", "file"),
        ("", "file"),
        ("\u00e9" * 200, "\u00e9" * 127),
    ],
)
async def test_a_saved_file_can_be_passed_on(
    mode: Mode, name: str, saved: str, tmp_path: Path
) -> None:
    server = new_server()
    group = server.group("one", "One.")

    @server.op(group)
    def get() -> dict[str, Any]:
        """Return a file."""
        return server.save_file(name, [b"one, ", b"two"])

    @server.op(group)
    def take(file: InputFile) -> list[str]:
        """Take a file."""
        return [file.name, file.file.read().decode()]

    mode(tmp_path)
    async with connect(server, Backend()) as session:
        answer = json.loads(await session.call(group, "Get"))
        taken = json.loads(await session.call(group, "Take", {"file": file_param(answer)}))
    assert answer["name"] == saved
    assert taken == [saved, "one, two"]


def broken() -> Iterator[bytes]:
    yield b"half"
    raise ValueError("the service broke off")


@pytest.mark.parametrize("mode", [off, local, links])
async def test_a_file_that_cannot_be_saved_leaves_nothing(mode: Mode, tmp_path: Path) -> None:
    server = new_server()

    @server.op(ROOT)
    def get() -> dict[str, Any]:
        """Return a file."""
        return server.save_file("a.txt", broken())

    mode(tmp_path)
    async with connect(server, Backend()) as session:
        with pytest.raises(ToolError, match="not set up" if mode is off else "broke off"):
            await session.tool("get")
    assert list(tmp_path.iterdir()) == []
