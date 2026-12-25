import json
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Annotated, Any, Literal, NotRequired, TypedDict

import pytest
from demo_mcp import DemoClient, Settings
from demo_mcp.operations import read
from demo_mcp.operations import server as demo
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, create_model, with_config
from support import Backend, new_server

from mcp_plinth import ROOT, UNSET, Group, Operation, Server, Unset
from mcp_plinth.testing import connect


def note_get() -> None:
    """Get a note."""


def operation(name: str, group: Group, **config: Any) -> Operation:
    closed = ConfigDict(extra="forbid")
    params = create_model("Params", __config__=config.get("config", closed), id=(int, ...))
    return Operation(name, group, config.get("doc", "Do."), params, print)


def test_operation_names_are_unique_across_groups() -> None:
    server = new_server()
    one, two = server.group("one", "One."), server.group("two", "Two.")
    server.op(one)(note_get)
    for group in (one, two):
        with pytest.raises(RuntimeError, match="NoteGet is already taken"):
            server.add(operation("NoteGet", group))


@pytest.mark.parametrize("name", ["help", "schema"])
def test_meta_operations_cannot_be_replaced(name: str) -> None:
    server = new_server()
    with pytest.raises(RuntimeError, match="already taken"):
        server.add(operation(name, server.group("one", "One.")))


def test_tool_names_are_unique() -> None:
    server = new_server()
    server.group("one", "One.")
    server.op(ROOT)(note_get)
    with pytest.raises(RuntimeError, match="one is already taken"):
        server.group("one", "Again.")
    with pytest.raises(RuntimeError, match="note_get is already taken"):
        server.op(ROOT)(note_get)
    with pytest.raises(RuntimeError, match="note_get is already taken"):
        server.group("note_get", "A group.")
    with pytest.raises(RuntimeError, match="one is already taken"):
        server.add(operation("one", ROOT))


@pytest.mark.parametrize(
    ("doc", "message"),
    [
        ("one(operation='NoteGet')", "hardcodes an operation name"),
        ('one(operation = "help")', "hardcodes an operation name"),
        ('{"operation": "NoteGet"}', "hardcodes an operation name"),
        ("Start with NoteGet.", "hardcodes an operation name"),
        ("one(operation='$NoteGte')", "unknown placeholder: 'NoteGte'"),
    ],
)
def test_wrong_group_description_does_not_build(doc: str, message: str) -> None:
    server = new_server()
    server.op(server.group("one", doc))(note_get)
    with pytest.raises(RuntimeError, match=message):
        server.build()


def test_group_without_operations_does_not_build() -> None:
    server = new_server()
    server.group("one", "One.")
    with pytest.raises(RuntimeError, match="one has no operations"):
        server.build()


def test_group_of_another_server_is_refused() -> None:
    server, other = new_server(), new_server()
    server.group("one", "One.")
    with pytest.raises(RuntimeError, match="not a group of this server"):
        server.add(operation("NoteGet", other.group("one", "One.")))


def test_nothing_is_added_after_build() -> None:
    server = new_server()
    group = server.group("one", "One.")
    server.op(group)(note_get)
    server.build()
    with pytest.raises(RuntimeError, match="after build"):
        server.add(operation("NoteList", group))


class Loose(BaseModel):
    name: str


def test_model_that_drops_unknown_fields_is_refused() -> None:
    server = new_server()
    group = server.group("one", "One.")
    with pytest.raises(RuntimeError, match="Params drops unknown fields"):
        server.add(operation("NoteGet", group, config=ConfigDict()))

    def nested(items: list[Loose]) -> None:
        """Take nested models."""

    with pytest.raises(RuntimeError, match="Loose drops unknown fields"):
        server.op(group)(nested)


def test_aliased_parameter_is_refused() -> None:
    server = new_server()

    def aliased(id: int = Field(alias="number")) -> None:
        """Take an alias."""

    with pytest.raises(RuntimeError, match="alias"):
        server.op(server.group("one", "One."))(aliased)


def test_unset_is_not_a_type_for_model_fields() -> None:
    with pytest.raises(TypeError, match="model_fields_set"):
        create_model("Nested", due=(str | Unset, UNSET))


def test_function_must_describe_its_input() -> None:
    server = new_server()
    group = server.group("one", "One.")

    def open_ended(**fields: int) -> None:
        """Take anything."""

    def untyped(id: int) -> None:
        """Take an id."""

    del untyped.__annotations__["id"]

    def undocumented(id: int) -> None: ...

    for fn, message in (
        (open_ended, "cannot be told"),
        (untyped, "'id' has no type"),
        (undocumented, "no description"),
    ):
        with pytest.raises(RuntimeError, match=message):
            server.op(group)(fn)


@pytest.mark.anyio
async def test_help_and_schema_describe_the_same_input() -> None:
    async with connect(demo, DemoClient(settings=Settings())) as session:
        tools = {tool.name: tool for tool in (await session.client.list_tools()).tools}
        description = tools["demo_read"].description or ""
        assert description.splitlines()[-2:] == [
            'demo_read(operation="NoteList", params={"state": "open"})',
            'demo_read(operation="<OpName>", params={...})',
        ]
        assert "$" not in description
        assert tools["demo_read"].input_schema == {
            "type": "object",
            "additionalProperties": False,
            "required": ["operation"],
            "properties": {
                "operation": {"type": "string"},
                "params": {
                    "type": "object",
                    "additionalProperties": True,
                    "default": {},
                    "description": "Parameters of the operation.",
                },
            },
        }

        text = await session.call(read, "help", {"search": "NoteList"})
        assert (
            "  NoteList(state?: str|None, pinned?: bool|None, page?: int|None, "
            "labels?: list[str]|None, limit?: int=50) - List notes.\n"
            "    state: open or closed.\n"
        ) in text + "\n"
        assert "UNSET" not in text

        schema = json.loads(await session.call(read, "schema", {"op": "NoteList"}))
        assert schema == {
            "description": "List notes.",
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "state": {
                    "anyOf": [{"type": "string"}, {"type": "null"}],
                    "description": "open or closed.",
                },
                "pinned": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
                "page": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                "labels": {
                    "anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]
                },
                "limit": {"type": "integer", "default": 50},
            },
        }


type State = Literal["open", "closed"]


class Query(BaseModel):
    """Generated parameters."""

    model_config = ConfigDict(extra="forbid")

    state: State | None = None


@pytest.mark.anyio
async def test_the_operation_describes_itself_not_its_model() -> None:
    server = new_server()
    group = server.group("one", "One.")
    server.add(Operation("NoteList", group, "List notes.", Query, print))
    async with connect(server, Backend()) as session:
        schema = json.loads(await session.call(group, "schema", {"op": "NoteList"}))
        assert schema["description"] == "List notes."
        found = await session.call(group, "help", {"search": "NoteList"})
        assert "NoteList(state?: 'open'|'closed'|None) - List notes." in found


CLOSED = ConfigDict(extra="forbid")


class Colour(StrEnum):
    RED = "red"
    BLUE = "blue"


class Author(BaseModel):
    """Who wrote it."""

    model_config = CLOSED

    name: str
    born: date | None = None


class Change(BaseModel):
    model_config = CLOSED

    path: Annotated[str, Field(description="Where it goes.")]
    action: Literal["create", "delete"] = "create"
    colour: Colour = Colour.RED
    author: Author | None = None
    parts: list[Change] = []


@with_config(CLOSED)
class Window(TypedDict):
    since: Annotated[AwareDatetime, Field(description="With an offset.")]
    until: NotRequired[AwareDatetime]


@with_config(CLOSED)
@dataclass
class Page:
    size: int = 50


type Labels = dict[str, list[int]]


def nested_server() -> tuple[Server[Backend], Group]:
    server = new_server()
    group = server.group("one", "One.")

    def apply(changes: list[Change], at: AwareDatetime, author: Author | Unset = UNSET) -> None:
        """Apply changes."""

    def find(window: Window, page: Page | None = None, labels: Labels | Unset = UNSET) -> None:
        """Find changes
        in a window.

        An empty window has none.
        """

    def sign(author: Author) -> None:
        """Sign changes."""

    for fn in (apply, find, sign):
        server.op(group)(fn)
    return server, group


@pytest.mark.anyio
async def test_help_describes_nested_objects_once() -> None:
    server, group = nested_server()
    async with connect(server, Backend()) as session:
        text = await session.call(group, "help", {"search": "changes"})
        found = await session.call(group, "help", {"search": "sign"})

    assert text.partition("\n")[2] == (
        "  Apply(changes: list[Change], at: datetime, author?: Author) - Apply changes.\n"
        "  Find(window: Window, page?: Page|None, labels?: Labels) - Find changes in a window.\n"
        "    An empty window has none.\n"
        "  Sign(author: Author) - Sign changes.\n"
        "\n"
        "Types:\n"
        "  Author: {name: str, born?: date|None} - Who wrote it.\n"
        "  Change: {path: str, action?: 'create'|'delete'='create', colour?: 'red'|'blue'='red', "
        "author?: Author|None, parts?: list[Change]=[]}\n"
        "    path: Where it goes.\n"
        "  Labels: dict[str, list[int]]\n"
        "  Page: {size?: int=50}\n"
        "  Window: {since: datetime, until?: datetime}\n"
        "    since: With an offset."
    )
    assert found.partition("\n")[2] == (
        "  Sign(author: Author) - Sign changes.\n"
        "\n"
        "Types:\n"
        "  Author: {name: str, born?: date|None} - Who wrote it."
    )


@pytest.mark.anyio
async def test_help_without_a_search_is_a_short_list() -> None:
    server, group = nested_server()
    async with connect(server, Backend()) as session:
        assert await session.call(group, "help") == (
            "3 operations available. "
            "Call operation='help', params={'search': '<OpName>'} for the parameters.\n"
            "  Apply - Apply changes.\n"
            "  Find - Find changes in a window.\n"
            "  Sign - Sign changes."
        )


def test_two_types_of_one_name_do_not_build() -> None:
    server, group = nested_server()
    other = create_model("Author", __config__=CLOSED, login=(str, ...))
    params = create_model("Params", __config__=CLOSED, author=(other, ...))
    server.add(Operation("Blame", group, "Blame.", params, print))
    with pytest.raises(RuntimeError, match="one has two different types named Author"):
        server.build()


def test_registered_operations_are_listed() -> None:
    server = new_server()
    group = server.group("one", "One.")
    server.op(ROOT)(note_get)
    server.op(group)(note_get)

    assert [(op.name, op.group) for op in server.operations] == [
        ("note_get", ROOT),
        ("NoteGet", group),
    ]


@pytest.mark.anyio
async def test_help_search_points_to_other_groups() -> None:
    async with connect(demo, DemoClient(settings=Settings())) as session:
        found = await session.call(read, "help", {"search": "note"})
        assert "operation='schema', params={'op': 'NoteList'}" in found
        assert "NoteList(" in found
        assert "BuildWait(" not in found
        assert "Also matching in other groups: demo_write: NoteCreate" in found

        elsewhere = await session.call(read, "help", {"search": "note_create"})
        assert "Found in other groups: demo_write: NoteCreate" in elsewhere
