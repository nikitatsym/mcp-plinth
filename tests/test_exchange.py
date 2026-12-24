"""Files go from the caller to a service and back, through servers that run as they do in use."""

import json
import re
import shlex
import shutil
import socket
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import AbstractContextManager, asynccontextmanager
from hashlib import file_digest
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx2
import pytest
from demo_mcp.operations import read, write
from mcp.client import Client
from support import CI, eventually, file_param, free_port, running
from test_transports import over_http, over_stdio

from mcp_plinth import ToolError
from mcp_plinth.testing import Session

pytestmark = pytest.mark.anyio

Process = subprocess.Popen[bytes]


@pytest.fixture
def report(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    folder = tmp_path_factory.mktemp("caller")
    path = folder / "r\u00e9sum\u00e9 1.pdf"
    path.write_bytes(bytes(range(256)) * 4000)
    yield path
    shutil.rmtree(folder)


def digest(path: Path) -> str:
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


async def ask(session: Session, group: Any, operation: str, **params: Any) -> dict[str, Any]:
    answer: dict[str, Any] = json.loads(await session.call(group, operation, params))
    return answer


async def test_a_local_server_uses_the_disk(ci: CI, report: Path) -> None:
    async with over_stdio(ci.url) as session:
        for operation, name in (("AttachmentAdd", "file"), ("ReportAttach", "report")):
            attached = await ask(session, write, operation, **{name: {"file": report.as_uri()}})
            assert attached == {"name": report.name, "sha256": digest(report)}
        fetched = await ask(session, read, "AttachmentGet", name=report.name)
    path = Path.from_uri(fetched.pop("file"))
    size = report.stat().st_size
    assert fetched == {"name": report.name, "bytes": size, "sha256": digest(report)}
    assert path.name == report.name
    assert digest(path) == digest(report)
    shutil.rmtree(path.parent)


async def test_http_without_a_host_takes_no_files(ci: CI, report: Path) -> None:
    async with over_http(ci.url) as session:
        with pytest.raises(ToolError, match="File transfer is not set up"):
            await session.call(write, "AttachmentAdd", {"file": {"file": report.as_uri()}})


class Host:
    """Two processes that share a directory: one runs operations, the other serves files."""

    def __init__(self, directory: Path, ci: CI) -> None:
        self._directory, self._ci = directory, ci
        self._port = free_port()

    def files(self) -> AbstractContextManager[Process]:
        return self._process("files", self._port)

    @asynccontextmanager
    async def mcp(self) -> AsyncIterator[tuple[Session, Process]]:
        port = free_port()
        with self._process("mcp", port) as process:
            async with Client(f"http://127.0.0.1:{port}/mcp") as client:
                yield Session(client), process

    def _process(self, role: str, port: int) -> AbstractContextManager[Process]:
        script = str(Path(__file__).parent / "file_host.py")
        origin = f"http://127.0.0.1:{self._port}"
        command = [sys.executable, script, role, str(self._directory), origin, str(port)]
        return running(command, port, {"DEMO_CI_URL": self._ci.url})


@pytest.fixture
def host(tmp_path: Path, ci: CI) -> Host:
    return Host(tmp_path, ci)


def curl(told: str, link: dict[str, Any], path: Path) -> subprocess.CompletedProcess[str]:
    """Run the command that the caller is told, with the values filled in."""
    (command,) = re.findall(r'curl .*? "<file>"', told)
    values = {"<token>": link["token"], "<file>": link["file"]}
    values |= {"report.pdf": str(path), "<path>": str(path)}
    words = shlex.split(command)
    for placeholder, value in values.items():
        words = [word.replace(placeholder, value) for word in words]
    return subprocess.run([*words, "--silent"], capture_output=True, text=True, check=False)


async def test_behind_a_gateway_files_go_by_links(host: Host, report: Path, tmp_path: Path) -> None:
    with host.files():
        async with host.mcp() as (session, _):
            schema = await ask(session, write, "schema", op="ReportAttach")
            send = schema["$defs"]["InputFile"]["description"]
            link = await ask(session, write, "upload", name=report.name)
            assert link.keys() == {"file", "token", "max_bytes", "expires_at", "hint"}
            sent = curl(send, link, report)
            facts = {"name": report.name, "bytes": report.stat().st_size, "sha256": digest(report)}
            assert json.loads(sent.stdout) == facts
            assert curl(link["hint"], link, report).returncode == 22, "a second file was accepted"

            for operation, name in (("AttachmentAdd", "file"), ("ReportAttach", "report")):
                attached = await ask(session, write, operation, **{name: file_param(link)})
                assert attached == {"name": report.name, "sha256": digest(report)}

            fetched = await ask(session, read, "AttachmentGet", name=report.name)
            assert fetched.keys() == {"file", "token", "expires_at", "hint"} | facts.keys()
            assert facts.items() <= fetched.items()
            assert "browser" in fetched["hint"]
            assert fetched["token"] not in fetched["hint"]
            copy = report.with_name("copy.pdf")
            assert curl(fetched["hint"], fetched, copy).returncode == 0
            assert digest(copy) == digest(report)

            passed_on = await ask(session, write, "AttachmentAdd", file=file_param(fetched))
            assert passed_on["sha256"] == digest(report)

            for secret in ("file:///etc/mcps.toml", report.as_uri()):
                with pytest.raises(ToolError, match="not a file link of this server"):
                    file = {"file": secret, "token": link["token"]}
                    await session.call(write, "AttachmentAdd", {"file": file})


def put_half(link: dict[str, Any]) -> socket.socket:
    address = urlsplit(link["file"])
    login = httpx2.BasicAuth("file", link["token"])._auth_header
    connection = socket.create_connection((address.hostname, address.port))
    connection.sendall(
        f"PUT {address.path} HTTP/1.1\r\nHost: files\r\nAuthorization: {login}\r\n"
        "Content-Length: 100\r\n\r\nhalf".encode()
    )
    return connection


async def test_each_process_works_while_the_other_is_down(
    host: Host, report: Path, tmp_path: Path
) -> None:
    def put(link: dict[str, Any]) -> int:
        body = report.read_bytes()
        return httpx2.put(link["file"], auth=("file", link["token"]), content=body).status_code

    async with host.mcp() as (session, _):
        with host.files() as files:
            ready = await ask(session, write, "upload", name=report.name)
            assert put(ready) == 201
            broken = await ask(session, write, "upload", name=report.name)
            with put_half(broken):
                eventually(lambda: list(tmp_path.glob("*/*.part")))
                files.kill()
                files.wait()
        assert list(tmp_path.glob("*/*.part")), "the process was not killed in the middle"
        attached = await ask(session, write, "AttachmentAdd", file=file_param(ready))
        assert attached["sha256"] == digest(report)
        with pytest.raises(ToolError, match="No file has been sent"):
            await session.call(write, "AttachmentAdd", {"file": file_param(broken)})
        fetched = await ask(session, read, "AttachmentGet", name=report.name)

    with host.files():
        copy = report.with_name("copy.pdf")
        assert curl(fetched["hint"], fetched, copy).returncode == 0
        assert digest(copy) == digest(report)
        assert put(broken) == 201


def peak_memory(process: Process) -> int:
    status = Path(f"/proc/{process.pid}/status").read_text()
    (kilobytes,) = re.findall(r"VmHWM:\s+(\d+) kB", status)
    return int(kilobytes) * 1024


# test-skip: peak memory is read from /proc, which only Linux has
@pytest.mark.skipif(sys.platform != "linux", reason="peak memory is read from /proc")
async def test_a_large_file_does_not_fill_the_memory(host: Host, report: Path) -> None:
    async def round_trip() -> None:
        link = await ask(session, write, "upload", name=report.name)
        with report.open("rb") as file:
            httpx2.put(link["file"], auth=("file", link["token"]), content=file, timeout=60)
        attached = await ask(session, write, "AttachmentAdd", file=file_param(link))
        assert attached["sha256"] == digest(report)
        fetched = await ask(session, read, "AttachmentGet", name=report.name)
        copy = report.with_name("copy.pdf")
        assert curl(fetched["hint"], fetched, copy).returncode == 0
        assert digest(copy) == digest(report)

    size = 256 * 1024**2
    with host.files() as files:
        async with host.mcp() as (session, mcp):
            await round_trip()
            before = [peak_memory(process) for process in (files, mcp)]
            with report.open("r+b") as file:
                file.truncate(size)
            await round_trip()
            after = [peak_memory(process) for process in (files, mcp)]
    growth = [new - old for old, new in zip(before, after, strict=True)]
    assert max(growth) < size // 8
