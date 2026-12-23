"""The example in the README is a server that works and that mcps-host loads."""

import importlib
import json
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2
import pytest
from mcp.client import Client
from mcp.server.mcpserver.exceptions import ToolError

from mcp_plinth.testing import Session


def notes(request: httpx2.Request) -> httpx2.Response:
    answers: dict[str, Any] = {
        "/exports/7": {"id": 7, "status": "done"},
        "/exports/7/log": ["3 notes"],
    }
    if request.url.path == "/version":
        return httpx2.Response(503, text="maintenance")
    return httpx2.Response(200, json=answers.get(request.url.path, [str(request.url)]))


@pytest.fixture
def example(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The example as an installed package `notes_mcp`."""
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    (source,) = re.findall(r"```python\n(.*?)```", readme, re.DOTALL)
    module = ModuleType("notes_mcp")
    exec(source, module.__dict__)  # noqa: S102 - the example is part of this repository
    monkeypatch.setitem(sys.modules, "notes_mcp", module)
    return module


@pytest.mark.anyio
async def test_readme_example_is_a_working_server(example: ModuleType) -> None:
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


def test_mcps_host_loads_the_readme_example(example: ModuleType) -> None:
    pytest.importorskip(
        "mcps_host", reason="mcps-host is private; dev.py adds it from a checkout next to this one"
    )
    package = importlib.import_module("mcps_host.app").Package.load("notes-mcp")
    assert (package.mcp, package.client_cls) == (example.mcp, example.NotesClient)
