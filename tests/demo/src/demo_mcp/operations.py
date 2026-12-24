from typing import Annotated, Any

from pydantic import ConfigDict, Field, create_model

from mcp_plinth import ROOT, UNSET, InputFile, Operation, Server, Unset, wait_until_done

from .client import DemoClient, Settings

server = Server("demo", settings=Settings, client=DemoClient)

read = server.group(
    "demo_read",
    """Read the demo backend.

    demo_read(operation="$help") lists the operations; params={"search": "note"} shows the
    parameters of those that match. "$schema" describes one operation in full.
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


@server.op(read)
def crash(value: str) -> None:
    """Hit a bug, with `value` in the variables and in the text of the errors."""
    try:
        raise KeyError(f"Authorization: Bearer {value}")
    except KeyError as exc:
        raise ValueError(f"nothing at https://bot:{value}@ci.example/?key={value}") from exc


@server.op(write)
def hold() -> bool:
    """Block until Release or a 5-second timeout."""
    return server.get_client().released.wait(timeout=5)


@server.op(write)
async def release() -> None:
    """Let Hold return."""
    server.get_client().released.set()


@server.op(read)
async def build_wait(build_id: str, limit: float = 30.0) -> dict[str, Any]:
    """Wait for a build."""

    def add_log(build: dict[str, Any], extras: dict[str, Any]) -> None:
        extras["log"] = f"{build['id']} on {server.get_client().name}"

    return await wait_until_done(
        poll=lambda: server.get_client().build(build_id),
        done=lambda build: build["status"] == "success",
        enrich=add_log,
        interval=0.02,
        limit=limit,
    )


@server.op(write)
def attachment_add(file: Annotated[InputFile, Field(description="What to attach.")]) -> Any:
    """Attach a file."""
    return server.get_client().attach(file)


@server.op(read)
def attachment_get(name: str) -> dict[str, Any]:
    """Get an attached file."""
    return server.save_file(name, server.get_client().attachment(name))


server.add(
    Operation(
        "ReportAttach",
        write,
        "Attach a report.",
        create_model(
            "ReportAttachParams",
            __config__=ConfigDict(extra="forbid"),
            report=(InputFile, Field(description="The report.")),
        ),
        lambda report: server.get_client().attach(report),
    )
)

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
