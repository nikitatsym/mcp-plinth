"""Run the calls in the README and combine the guides' examples in one server."""

import importlib
import json
import re
import runpy
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp.client import Client
from mcp.types import TextContent
from support import file_param

from mcp_plinth import APIError, ToolError
from mcp_plinth.testing import Session, connect

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).parent.parent
BUILD = "mcp = server.build()\n"


def blocks(document: str, language: str = "python") -> list[str]:
    return re.findall(rf"```{language}\n(.*?)```", (ROOT / document).read_text(), re.DOTALL)


def service(request: httpx2.Request) -> httpx2.Response:
    if request.method in ("POST", "PATCH"):
        return httpx2.Response(200, json={"received": request.read().decode()})
    match request.url.path:
        case "/version":
            return httpx2.Response(503, text="maintenance")
        case "/exports/7":
            return httpx2.Response(200, json={"id": 7, "status": "done"})
        case "/exports/7/log":
            return httpx2.Response(200, json=["3 notes"])
        case "/files/7":
            return httpx2.Response(200, content=b"from the service")
        case "/files/8":
            return httpx2.Response(403, content=iter([b"restore it first"]))
        case "/notes/latest":
            texts = ["<brief>milk</brief> and more", "no summary"]
            rows = [{"id": number, "text": text} for number, text in enumerate(texts)]
            return httpx2.Response(200, json=rows)
    return httpx2.Response(200, json=[str(request.url)])


ADDITIONS = {
    "example server": (),
    "with the additions": ("waiting", "files", "brief"),
}


@pytest.fixture(params=ADDITIONS)
def notes(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Any]:
    code, _ = blocks("docs/server.md")
    added = [part for name in ADDITIONS[request.param] for part in blocks(f"docs/{name}.md")]
    code = code.replace(BUILD, "\n\n".join([*added, BUILD]))
    (tmp_path / "notes_mcp.py").write_text(code)
    monkeypatch.syspath_prepend(tmp_path)
    monkeypatch.setenv("NOTES_URL", "https://n.example")
    monkeypatch.delenv("MCP_BRIEF_MAX", raising=False)
    module = importlib.import_module("notes_mcp")
    exported: dict[str, Any] = {name: getattr(module, name) for name in module.__all__}
    client = exported["NotesClient"](
        settings=exported["Settings"](), transport=httpx2.MockTransport(service)
    )
    token = exported["client_var"].set(client)
    try:
        yield module
    finally:
        exported["client_var"].reset(token)
        del sys.modules["notes_mcp"]
        client.close()


@pytest.mark.parametrize("notes", ["example server"], indirect=True)
async def test_readme_dialogue(notes: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, demo = blocks("docs/server.md")
    script = tmp_path / "try_notes.py"
    script.write_text(demo)
    example = runpy.run_path(str(script))
    await example["main"]()
    printed = iter(line.strip() for line in capsys.readouterr().out.splitlines())
    transport = httpx2.MockTransport(example["service"])
    client = notes.NotesClient(settings=notes.Settings(), transport=transport)
    (dialogue,) = blocks("README.md", "text")
    try:
        async with connect(notes.server, client) as session:
            for exchange in dialogue.strip().split("\n\n"):
                call, *lines = exchange.splitlines()
                match = re.fullmatch(r'(\w+)\(operation="(\w+)"(?:, params=(.*))?\)', call)
                assert match, call
                tool, operation, params = match.groups()
                arguments = {"operation": operation, "params": json.loads(params or "{}")}
                result = await session.client.call_tool(tool, arguments)
                (reply,) = result.content
                assert isinstance(reply, TextContent)
                assert result.is_error == (arguments["params"].get("state") == "closed")
                assert lines
                for line in lines:
                    assert line.strip() in reply.text, (call, reply)
                    assert line.strip() in printed, call
    finally:
        client.close()


async def test_the_server_works(notes: Any) -> None:
    async with Client(notes.mcp) as connection:
        session = Session(connection)
        listed = await session.call("notes_read", "NoteList")
        edited = await session.call("notes_write", "NoteEdit", {"note_id": 7, "due": None})
    assert listed == '["https://n.example/notes?state=open"]'
    assert json.loads(json.loads(edited)["received"]) == {"due": None}
    with pytest.raises(APIError, match="API 503 GET /version: maintenance"):
        notes.client_var.get().check()


@pytest.mark.parametrize("notes", ["with the additions"], indirect=True)
async def test_the_summaries_work(notes: Any) -> None:
    async with Client(notes.mcp) as connection:
        session = Session(connection)
        with pytest.raises(ToolError, match="must contain a <brief>summary</brief>"):
            await session.call("notes_write", "NoteCreate", {"text": "milk"})
        await session.call("notes_write", "NoteCreate", {"text": "<brief>milk</brief>"})
        latest = json.loads(await session.call("notes_read", "NoteLatest"))
    assert latest == [{"id": 0, "brief": "milk"}, {"id": 1, "brief": None}]


@pytest.mark.parametrize("notes", ["with the additions"], indirect=True)
async def test_the_additions_work_in_the_host(notes: Any, tmp_path: Path) -> None:
    files = tmp_path / "files"
    files.mkdir()
    (host,) = blocks("docs/hosting.md")
    (tmp_path / "host.py").write_text(host.replace("/srv/files", str(files)))
    app = runpy.run_path(str(tmp_path / "host.py"))["app"]
    caller = httpx2.AsyncClient(transport=httpx2.ASGITransport(app))
    async with Client(notes.mcp) as connection, caller:
        session = Session(connection)
        waited = json.loads(await session.call("notes_read", "ExportWait", {"export_id": 7}))
        assert waited == {
            "finished": True,
            "result": {"id": 7, "status": "done"},
            "enrichment": {"log": ["3 notes"]},
        }

        link = json.loads(await session.call("notes_write", "upload", {"name": "a.pdf"}))
        note = {"note_id": 7, "attachment": file_param(link)}
        with pytest.raises(ToolError, match="No file has been sent"):
            await session.call("notes_write", "NoteAttach", note)
        await caller.put(link["file"], auth=("any", link["token"]), content=b"from the caller")
        attached = json.loads(await session.call("notes_write", "NoteAttach", note))
        assert 'filename="a.pdf"' in attached["received"]
        assert "from the caller" in attached["received"]

        with pytest.raises(ToolError, match="API 403 GET /files/8: restore it first"):
            await session.call("notes_read", "NoteFile", {"file_id": 8})
        saved = json.loads(await session.call("notes_read", "NoteFile", {"file_id": 7}))
        copied = await session.call(
            "notes_write", "NoteAttach", {**note, "attachment": file_param(saved)}
        )
        assert "from the service" in json.loads(copied)["received"]
        fetched = await caller.get(saved["file"], auth=("any", saved["token"]))
        assert (saved["name"], fetched.content) == ("7.pdf", b"from the service")
