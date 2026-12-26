import json
import time
from typing import Annotated, Any

import pytest
from support import Backend, new_server

from mcp_plinth import UNSET, Server, ToolError, Unset, brief_max, brief_of, with_brief
from mcp_plinth.testing import connect

pytestmark = pytest.mark.anyio

NEEDED = "Include a <brief>summary</brief> of at most 5 characters, which lists show."


def saving() -> tuple[Server[Backend], Backend]:
    server, backend = new_server(), Backend()

    @server.op(server.group("bare_write", "Write."))
    def save(text: Annotated[str | None | Unset, with_brief("The text.")] = UNSET) -> None:
        """Save a text."""
        backend.calls.append(text)

    return server, backend


@pytest.mark.parametrize(
    ("text", "summary"),
    [
        (None, None),
        ("", None),
        ("no tag", None),
        ("<brief>not closed", None),
        ("</brief>closed first<brief>", None),
        ("<brief> \n </brief>", None),
        ("<brief>short</brief>\n\nThe rest.", "short"),
        ("The rest. <brief>\n  a\n\n  b \n</brief>", "a b"),
        ("<brief>one</brief> <brief>two</brief>", "one"),
        ("<brief>123456</brief>", "12345..."),
    ],
)
async def test_the_summary_is_one_short_line(
    text: str | None, summary: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_BRIEF_MAX", "5")
    assert brief_of(text) == summary


async def test_without_a_limit_a_long_summary_is_still_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_BRIEF_MAX", "0")
    assert brief_of(f"<brief>{'x' * 100}</brief>") == "x" * 100
    assert brief_of(f"<brief>{'x' * 101}</brief>") == "x" * 100 + "..."


async def test_many_opening_tags_do_not_block_a_list() -> None:
    start = time.monotonic()
    assert brief_of("<brief>" * 100_000) is None
    assert time.monotonic() - start < 1


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("no tag", "must contain a <brief>summary</brief> of at most 5 characters"),
        ("", "must contain a <brief>summary</brief> of at most 5 characters"),
        ("<brief> </brief>", "must contain a <brief>summary</brief> of at most 5 characters"),
        ("<brief>123456</brief>", "the <brief> has 6 characters, at most 5 are allowed"),
    ],
)
async def test_a_text_without_a_short_summary_is_refused(
    text: str, why: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_BRIEF_MAX", "5")
    server, backend = saving()
    async with connect(server, backend) as session:
        with pytest.raises(ToolError) as refused:
            await session.call("bare_write", "Save", {"text": text})
    assert f"  - text - {why}" in str(refused.value)
    assert backend.calls == []


async def test_a_short_summary_no_text_and_null_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_BRIEF_MAX", "5")
    server, backend = saving()
    text = "<brief>\n 1 2  3\n</brief> The rest."
    async with connect(server, backend) as session:
        for params in ({"text": text}, {}, {"text": None}):
            await session.call("bare_write", "Save", params)
    assert backend.calls == [text, UNSET, None]


async def test_with_the_limit_0_every_text_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_BRIEF_MAX", "0")
    server, backend = saving()
    texts = ["no tag", "<brief> </brief>", f"<brief>{'x' * 101}</brief>"]
    async with connect(server, backend) as session:
        for text in texts:
            await session.call("bare_write", "Save", {"text": text})
    assert backend.calls == texts


@pytest.mark.parametrize(
    ("limit", "told"),
    [("5", NEEDED), ("0", "Lists show the <brief>summary</brief> in it, if there is one.")],
)
async def test_help_and_schema_tell_what_to_write(
    limit: str, told: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_BRIEF_MAX", limit)
    server, backend = saving()
    async with connect(server, backend) as session:
        schema: dict[str, Any] = json.loads(
            await session.call("bare_write", "schema", {"op": "Save"})
        )
        shown = await session.call("bare_write", "help", {"search": "Save"})
    assert schema["properties"]["text"]["description"] == f"The text. {told}"
    assert f"    text: The text. {told}\n" in f"{shown}\n"


async def test_the_limit_is_100_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_BRIEF_MAX", raising=False)
    assert brief_max() == 100


@pytest.mark.parametrize("limit", ["", "-1", "1.5", "many"])
async def test_a_wrong_limit_stops_the_server(limit: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_BRIEF_MAX", limit)
    with pytest.raises(RuntimeError, match="MCP_BRIEF_MAX must be a whole number, 0 or greater"):
        saving()
