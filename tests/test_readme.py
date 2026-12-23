import re
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_plinth.testing import connect


def notes(request: httpx2.Request) -> httpx2.Response:
    if request.url.path == "/version":
        return httpx2.Response(503, text="maintenance")
    return httpx2.Response(200, json=[str(request.url)])


@pytest.mark.anyio
async def test_readme_example_is_a_working_server() -> None:
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    (example,) = re.findall(r"```python\n(.*?)```", readme, re.DOTALL)
    module: dict[str, Any] = {"__name__": "readme"}
    exec(example, module)  # noqa: S102 - the example is part of this repository

    client = module["NotesClient"](settings=module["Settings"]())
    client.http = httpx2.Client(
        base_url="https://n.example", transport=httpx2.MockTransport(notes)
    )
    async with connect(module["server"], client) as session:
        listed = await session.call("notes_read", "NoteList", {"state": "open"})
        assert listed == '["https://n.example/notes?state=open"]'
        with pytest.raises(ToolError, match="API 503 GET /version: maintenance"):
            await session.tool("notes_version")
