"""The examples of the documents, put together as the documents say."""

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
from support import file_param

from mcp_plinth import ToolError
from mcp_plinth.testing import Session

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).parent.parent
BUILD = "mcp = server.build()\n"


def example(document: str) -> str:
    (code,) = re.findall(r"```python\n(.*?)```", (ROOT / document).read_text(), re.DOTALL)
    return str(code)


def service(request: httpx2.Request) -> httpx2.Response:
    if request.method == "POST":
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
        case "/notes/latest":
            texts = ["<brief>milk</brief> and more", "no summary"]
            rows = [{"id": number, "text": text} for number, text in enumerate(texts)]
            return httpx2.Response(200, json=rows)
    return httpx2.Response(200, json=[str(request.url)])


ADDITIONS = {
    "as in the README": (),
    "with the additions": ("waiting", "files"),
    "with summaries": ("brief",),
}


@pytest.fixture(params=ADDITIONS)
def notes(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Any]:
    code = example("README.md")
    assert code.count(BUILD) == 1
    added = [example(f"docs/{name}.md") for name in ADDITIONS[request.param]]
    code = code.replace(BUILD, "\n\n".join([*added, BUILD]))
    (tmp_path / "notes_mcp.py").write_text(code)
    monkeypatch.syspath_prepend(tmp_path)
    monkeypatch.setenv("NOTES_URL", "https://n.example")
    monkeypatch.delenv("MCP_BRIEF_MAX", raising=False)
    module = importlib.import_module("notes_mcp")
    exported: dict[str, Any] = {name: getattr(module, name) for name in module.__all__}
    client = exported["NotesClient"](settings=exported["Settings"]())
    client.http = httpx2.Client(
        base_url=client.http.base_url, transport=httpx2.MockTransport(service)
    )
    exported["client_var"].set(client)
    yield module
    del sys.modules["notes_mcp"]


async def test_the_server_works(notes: Any) -> None:
    async with Client(notes.mcp) as connection:
        listed = await Session(connection).call("notes_read", "NoteList", {"state": "open"})
    assert listed == '["https://n.example/notes?state=open"]'
    with pytest.raises(Exception, match="API 503 GET /version: maintenance"):
        notes.client_var.get().check()


@pytest.mark.parametrize("notes", ["with summaries"], indirect=True)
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
    (tmp_path / "host.py").write_text(example("docs/hosting.md").replace("/srv/files", str(files)))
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

        saved = json.loads(await session.call("notes_read", "NoteFile", {"file_id": 7}))
        fetched = await caller.get(saved["file"], auth=("any", saved["token"]))
        assert (saved["name"], fetched.content) == ("7.pdf", b"from the service")
