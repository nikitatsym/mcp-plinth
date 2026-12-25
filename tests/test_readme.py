import json
import re
import runpy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from mcp.client import Client
from support import file_param

from mcp_plinth import FileLinks, InputFile, Server, ToolError, report_crashes, use_files
from mcp_plinth.testing import Session, connect


def notes(request: httpx2.Request) -> httpx2.Response:
    answers: dict[str, Any] = {
        "/exports/7": {"id": 7, "status": "done"},
        "/exports/7/log": ["3 notes"],
    }
    if request.url.path == "/version":
        return httpx2.Response(503, text="maintenance")
    return httpx2.Response(200, json=answers.get(request.url.path, [str(request.url)]))


README = (Path(__file__).parent.parent / "README.md").read_text()
SERVER, FILES, HOST = re.findall(r"```python\n(.*?)```", README, re.DOTALL)


def run(code: str, path: Path, names: dict[str, Any]) -> dict[str, Any]:
    path.write_text(code)
    return runpy.run_path(str(path), names)


@pytest.fixture
def example(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(**run(SERVER, tmp_path / "notes_mcp.py", {}))


@pytest.mark.anyio
async def test_readme_example_is_a_working_server(example: SimpleNamespace) -> None:
    exported: dict[str, Any] = {name: getattr(example, name) for name in example.__all__}
    client = exported["NotesClient"](settings=exported["Settings"]())
    client.http = httpx2.Client(
        base_url="https://n.example", transport=httpx2.MockTransport(notes)
    )
    exported["client_var"].set(client)
    async with Client(exported["mcp"]) as connection:
        session = Session(connection)
        listed = await session.call("notes_read", "NoteList", {"state": "open"})
        assert listed == '["https://n.example/notes?state=open"]'
        waited = await session.call("notes_read", "ExportWait", {"export_id": 7})
        assert json.loads(waited) == {
            "finished": True,
            "result": {"id": 7, "status": "done"},
            "enrichment": {"log": ["3 notes"]},
        }
        with pytest.raises(ToolError, match="API 503 GET /version: maintenance"):
            await session.tool("notes_version")


@pytest.mark.anyio
async def test_readme_file_examples_work_together(example: SimpleNamespace, tmp_path: Path) -> None:
    server = Server("files", settings=example.Settings, client=example.NotesClient)
    names: dict[str, Any] = {
        "server": server,
        "read": server.group("files_read", "Read."),
        "write": server.group("files_write", "Write."),
        "FileLinks": FileLinks,
        "InputFile": InputFile,
        "Path": Path,
        "Any": Any,
        "report_crashes": report_crashes,
        "use_files": use_files,
    }
    names = run(FILES, tmp_path / "files.py", names) | {"mcp": server.build()}
    names = run(HOST.replace("/srv/files", str(tmp_path)), tmp_path / "host.py", names)

    def service(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return httpx2.Response(200, content=b"from the service")
        return httpx2.Response(200, json={"received": request.read().decode()})

    client = example.NotesClient(settings=example.Settings())
    client.http = httpx2.Client(
        base_url="https://n.example", transport=httpx2.MockTransport(service)
    )
    caller = httpx2.AsyncClient(transport=httpx2.ASGITransport(names["app"]))
    async with connect(server, client) as session, caller:
        link = json.loads(await session.call("files_write", "upload", {"name": "a.pdf"}))
        await caller.put(link["file"], auth=("any", link["token"]), content=b"from the caller")
        note = {"note_id": 7, "attachment": file_param(link)}
        attached = json.loads(await session.call("files_write", "NoteAttach", note))
        assert 'filename="a.pdf"' in attached["received"]
        assert "from the caller" in attached["received"]

        saved = json.loads(await session.call("files_read", "NoteFile", {"file_id": 7}))
        fetched = await caller.get(saved["file"], auth=("any", saved["token"]))
        assert (saved["name"], fetched.content) == ("7.pdf", b"from the service")
