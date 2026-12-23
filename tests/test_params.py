"""Input is either used as given or refused before the operation runs."""

import json
from typing import Any

import pytest
from demo_mcp import DemoClient, Settings
from demo_mcp.operations import read
from demo_mcp.operations import server as demo
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, create_model
from support import Backend, new_server

from mcp_plinth import ROOT, Operation
from mcp_plinth.testing import connect

pytestmark = pytest.mark.anyio


class Label(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str


BAD_PARAMS = [
    ({"id": 1, "bogus": 2}, "bogus - Extra inputs are not permitted"),
    ({}, "id - Field required"),
    ({"id": "one"}, "id - Input should be a valid integer"),
    ({"id": None}, "id - Input should be a valid integer"),
    ({"id": 1, "label": {"name": "x", "colour": "red"}}, "label.colour - Extra inputs"),
]


@pytest.mark.parametrize(("params", "message"), BAD_PARAMS)
async def test_bad_input_is_refused_before_the_call(params: dict[str, Any], message: str) -> None:
    server, backend = new_server(), Backend()
    group = server.group("bare_read", "Read.")

    def run(id: int, label: Label | None = None) -> None:
        """Take an id."""
        backend.calls.append(id)

    server.op(group)(run)
    server.op(ROOT)(run)
    model = create_model(
        "TakeParams",
        __config__=ConfigDict(extra="forbid"),
        id=(int, ...),
        label=(Label | None, None),
    )
    server.add(Operation("Take", group, "Take an id.", model, run))

    async with connect(server, backend) as session:
        with pytest.raises(ToolError, match=message):
            await session.call(group, "Run", params)
        with pytest.raises(ToolError, match=message):
            await session.call(group, "Take", params)
        with pytest.raises(ToolError, match=message):
            await session.tool("run", params)
    assert backend.calls == []


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"operation": "Received", "count": 1}, "count - Extra inputs are not permitted"),
        ({"operation": "Received", "params": [1]}, "params - Input should be a valid dictionary"),
        ({"operation": "Received", "params": "{"}, "params - Value error"),
        ({"operation": "Recieved"}, "Unknown operation 'Recieved'"),
        ({"operation": "help", "params": {"serach": "x"}}, "serach - Extra inputs"),
        ({"operation": "schema", "params": {"op": "Nope"}}, "Unknown operation 'Nope'"),
        ({}, "operation - Field required"),
    ],
)
async def test_bad_group_call_is_refused(arguments: dict[str, Any], message: str) -> None:
    async with connect(demo, DemoClient(settings=Settings())) as session:
        with pytest.raises(ToolError, match=message):
            await session.tool("demo_read", arguments)


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"flag": None, "count": None, "text": None, "items": None},
        {"flag": False, "count": 0, "text": "", "items": []},
        {"count": 0},
        {"text": None},
    ],
)
async def test_omitted_null_and_empty_values_stay_distinct(params: dict[str, Any]) -> None:
    async with connect(demo, DemoClient(settings=Settings())) as session:
        assert json.loads(await session.call(read, "Received", params)) == params

        names = {"flag": "pinned", "count": "page", "text": "state", "items": "labels"}
        sent = {names[name]: value for name, value in params.items()}
        reply = json.loads(await session.call(read, "NoteList", sent))
        assert reply["sent"] == sent | {"limit": 50}


async def test_params_may_come_as_a_json_string() -> None:
    async with connect(demo, DemoClient(settings=Settings())) as session:
        arguments = {"operation": "Received", "params": '{"items": [0]}'}
        assert await session.tool("demo_read", arguments) == '{"items":[0]}'
