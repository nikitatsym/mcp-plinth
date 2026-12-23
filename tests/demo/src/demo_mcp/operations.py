"""Operations from both sources: functions with `op`, and `Operation`s made from a table."""

from typing import Any

from pydantic import ConfigDict, Field, create_model

from mcp_plinth import (
    ROOT,
    UNSET,
    Interval,
    MaxBlock,
    MaxLifetime,
    MaxPollFailures,
    Operation,
    Poll,
    Server,
    Unset,
)

from .client import DemoClient, Settings

server = Server("demo", settings=Settings, client=DemoClient)

read = server.group(
    "demo_read",
    """Read the demo backend.

    demo_read(operation="$help") lists the operations, "$schema" describes one.
    demo_read(operation="$NoteList", params={"state": "open"})
    demo_read(operation="<OpName>", params={...})""",
)
write = server.group("demo_write", 'Change the demo backend, see demo_write(operation="$help").')


@server.op(ROOT)
def demo_version() -> dict[str, str]:
    """Get the demo backend's name."""
    return server.get_client().check()


@server.op(read)
def received(
    flag: bool | None | Unset = UNSET,
    count: int | None | Unset = UNSET,
    text: str | None | Unset = UNSET,
    items: list[int] | None | Unset = UNSET,
) -> dict[str, Any]:
    """Show which parameters reached the function."""
    params = {"flag": flag, "count": count, "text": text, "items": items}
    return {name: value for name, value in params.items() if value is not UNSET}


@server.op(write)
def hold() -> bool:
    """Block a thread until Release is called, for 5 seconds at most."""
    return server.get_client().released.wait(timeout=5)


@server.op(write)
async def release() -> None:
    """Let Hold return."""
    server.get_client().released.set()


@server.op(read)
async def build_wait(
    build_id: str,
    interval: Interval = 0.01,
    max_poll_failures: MaxPollFailures = 3,
    max_lifetime: MaxLifetime = 60.0,
    max_block: MaxBlock = 0.0,
) -> dict[str, Any]:
    """Wait for a build."""
    client = server.get_client()

    def poll() -> Poll:
        status = client.build_status(build_id)
        return Poll(status, status == "success", {"id": build_id, "status": status})

    def enrich(build: dict[str, str], extras: dict[str, Any]) -> None:
        extras["log"] = f"{build['id']} on {client.name}"

    return await server.waits.start(
        "build",
        {"build_id": build_id},
        poll,
        enrich,
        interval=interval,
        max_poll_failures=max_poll_failures,
        max_lifetime=max_lifetime,
        max_block=max_block,
    )


server.add_waits(read)

# name, group, method, path, description, fields
TABLE: list[tuple[str, Any, str, str, str, dict[str, Any]]] = [
    (
        "NoteList",
        read,
        "GET",
        "/notes",
        "List notes.",
        {
            "state": (str | None, Field(UNSET, description="open or closed.")),
            "pinned": (bool | None, UNSET),
            "page": (int | None, UNSET),
            "labels": (list[str] | None, UNSET),
            "limit": (int, 50),
        },
    ),
    ("NoteCreate", write, "POST", "/notes", "Create a note.", {"title": (str, ...)}),
]


def _request(method: str, path: str) -> Any:
    def run(**sent: Any) -> dict[str, object]:
        return server.get_client().request(method, path, sent)

    return run


for name, group, method, path, doc, fields in TABLE:
    params = create_model(f"{name}Params", __config__=ConfigDict(extra="forbid"), **fields)
    server.add(Operation(name, group, doc, params, _request(method, path)))
