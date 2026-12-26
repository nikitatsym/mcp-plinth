import json
from datetime import date
from enum import IntEnum, StrEnum
from typing import Any, Literal, TypedDict

import pytest
from demo_mcp import DemoClient, Settings
from demo_mcp.operations import read
from demo_mcp.operations import server as demo
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, create_model, with_config
from support import Backend, new_server

from mcp_plinth import ROOT, Operation, Server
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


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user: str
    # Not a name that `redact` knows.
    phrase: str


@pytest.mark.parametrize(
    ("params", "missing"),
    [
        ({"note": "hunter2"}, "login - Field required"),
        ({"note": "x", "login": {"phrase": "hunter2"}}, "login.user - Field required"),
    ],
)
async def test_a_refusal_for_a_missing_field_does_not_show_its_neighbours(
    params: dict[str, Any], missing: str
) -> None:
    server = new_server()
    group = server.group("bare_write", "Write.")

    @server.op(group)
    def save(note: str, login: Login) -> None:
        """Save a login."""

    async with connect(server, Backend()) as session:
        with pytest.raises(ToolError, match=missing) as refused:
            await session.call(group, "Save", params)
    assert "hunter2" not in str(refused.value)


class Level(IntEnum):
    LOW = 1


class Colour(StrEnum):
    RED = "red"


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int = 0
    level: Literal[1, 2] = 1


class Ranked(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: Literal[1, 2] = Field(alias="rank")


@with_config(ConfigDict(extra="forbid"))
class Scale(TypedDict):
    level: Level


def taking(kind: Any) -> tuple[Server[Backend], Backend]:
    server, backend = new_server(), Backend()
    group = server.group("bare_read", "Read.")

    def run(arg: Any) -> None:
        """Take a value."""
        backend.calls.append(arg)

    run.__annotations__["arg"] = kind
    server.op(group)(run)
    server.op(ROOT)(run)
    model = create_model("TakeParams", __config__=ConfigDict(extra="forbid"), arg=(kind, ...))
    server.add(Operation("Take", group, "Take a value.", model, run))
    return server, backend


@pytest.mark.parametrize(
    ("kind", "sent", "path"),
    [
        (int, True, ()),
        (int, "1", ()),
        (float, True, ()),
        (float, "1.5", ()),
        (bool, 0, ()),
        (bool, "true", ()),
        (str, 1, ()),
        (str, False, ()),
        (int | None, "1", ()),
        (Literal[1, 2], "1", ()),
        (Level, "1", ()),
        (Literal[1, 2], True, ()),
        (Literal[0, "off"], False, ()),
        (Literal[True], 1, ()),
        (Level, True, ()),
        (Level | None, True, ()),
        (list[Level], [1, True], (1,)),
        (list[Item], [{"level": 1}, {"level": True}], (1, "level")),
        (tuple[Level, ...], [1, True], (1,)),
        (Scale, {"level": True}, ("level",)),
        (Ranked, {"rank": True}, ("rank",)),
        (set[Literal[1, 2]], [2, True], (1,)),
        (frozenset[Level], [True], (0,)),
        (list[int], [1, True], (1,)),
        (dict[str, bool], {"on": 1}, ("on",)),
        (list[Item], [{"count": 1}, {"count": "1"}], (1, "count")),
        (dict[str, list[Item]], {"all": [{"count": True}]}, ("all", 0, "count")),
    ],
)
async def test_a_value_of_another_type_is_refused(
    kind: Any, sent: Any, path: tuple[int | str, ...]
) -> None:
    server, backend = taking(kind)
    where = ".".join(map(str, ("arg", *path)))
    async with connect(server, backend) as session:
        for call in (
            session.call("bare_read", "Run", {"arg": sent}),
            session.call("bare_read", "Take", {"arg": sent}),
            session.tool("run", {"arg": sent}),
        ):
            with pytest.raises(ToolError) as raised:
                await call
            assert f"  - {where} - Input should" in str(raised.value)
    assert backend.calls == []


@pytest.mark.parametrize(
    ("kind", "sent", "received"),
    [
        (date, "2026-12-23", date(2026, 12, 23)),
        (Colour, "red", Colour.RED),
        (Level, 1, Level.LOW),
        (bool | int, True, True),
        (bool | Literal[1, 2], True, True),
        (bool | Literal[1, 2], 1, 1),
        (Literal[True, "auto"], True, True),
        (Scale, {"level": 1}, {"level": Level.LOW}),
        (float, 2, 2.0),
        (list[Item], [{"level": 2}], [Item(level=2)]),
        (Ranked, {"rank": 1}, Ranked(rank=1)),
        (set[Level], [1], {Level.LOW}),
        (set[bool | int], [True, 2], {True, 2}),
        (dict[str, Any], {"a": [True, 1, "1", None]}, {"a": [True, 1, "1", None]}),
    ],
)
async def test_a_value_in_its_json_form_is_accepted(kind: Any, sent: Any, received: Any) -> None:
    server, backend = taking(kind)
    async with connect(server, backend) as session:
        await session.call("bare_read", "Run", {"arg": sent})
        await session.call("bare_read", "Take", {"arg": sent})
        await session.tool("run", {"arg": sent})
    assert repr(backend.calls) == repr([received] * 3)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"operation": "Received", "count": 1}, "count - Extra inputs are not permitted"),
        ({"operation": 1}, "operation - Input should be a valid string"),
        ({"operation": "Received", "params": [1]}, "params - Input should be an object"),
        ({"operation": "Received", "params": "{}"}, "params - Input should be an object"),
        ({"operation": "Received", "params": None}, "params - Input should be an object"),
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
