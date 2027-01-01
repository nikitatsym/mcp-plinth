# Build a notes server

Part of [mcp-plinth](../README.md).

Use Python 3.14 or later. Install the example's dependencies:

```sh
python -m pip install mcp-plinth httpx2 pydantic-settings
```

Save this as `notes_mcp.py`:

```python
from typing import Any, Literal

import httpx2
from pydantic_settings import BaseSettings

from mcp_plinth import UNSET, APIClient, Server, Unset

__all__ = ["NotesClient", "Settings", "client_var", "main", "mcp"]


class Settings(BaseSettings):
    notes_url: str


class NotesClient(APIClient):
    def __init__(
        self, *, settings: Settings, transport: httpx2.BaseTransport | None = None
    ) -> None:
        super().__init__(base_url=settings.notes_url, transport=transport)

    def check(self) -> Any:
        return self.get("/version")


server = Server("notes", settings=Settings, client=NotesClient)
read = server.group("notes_read", 'Read notes. Use operation="$help" to list operations.')


@server.op(read)
def note_list(state: Literal["open", "done"] = "open") -> Any:
    """List notes."""
    return server.get_client().get("/notes", params={"state": state})


@server.op(read)
def note_get(note_id: int) -> Any:
    """Get a note by ID."""
    return server.get_client().get(f"/notes/{note_id}")


write = server.group("notes_write", 'Change notes. Use operation="$help" to list operations.')


@server.op(write)
def note_edit(
    note_id: int, text: str | Unset = UNSET, due: str | None | Unset = UNSET
) -> Any:
    """Change a note's text or due date. Pass null to remove the date."""
    given = {"text": text, "due": due}
    changes = {name: value for name, value in given.items() if value is not UNSET}
    return server.get_client().patch(f"/notes/{note_id}", json=changes)


mcp = server.build()
client_var = server.client_var
main = server.main

if __name__ == "__main__":
    main()
```

## Try the calls

Save this as `try_notes.py` next to `notes_mcp.py` and run `python try_notes.py`.
It prints the full replies to the calls in the README. No network or `NOTES_URL`
is needed: `connect` opens an MCP session in this process and `service` answers
HTTP requests for the list of notes.

```python
import asyncio
from contextlib import closing

import httpx2
from notes_mcp import NotesClient, Settings, read, server

from mcp_plinth import ToolError
from mcp_plinth.testing import connect

NOTES = [
    {"id": 1, "state": "open", "text": "Buy milk"},
    {"id": 2, "state": "done", "text": "Call Ann"},
]


def service(request: httpx2.Request) -> httpx2.Response:
    state = request.url.params["state"]
    return httpx2.Response(200, json=[note for note in NOTES if note["state"] == state])


async def main() -> None:
    settings = Settings(notes_url="https://notes.example")
    transport = httpx2.MockTransport(service)
    with closing(NotesClient(settings=settings, transport=transport)) as client:
        async with connect(server, client) as session:
            print(await session.call(read, "help"))
            print(await session.call(read, "help", {"search": "list"}))
            try:
                await session.call(read, "NoteList", {"state": "closed"})
            except ToolError as error:
                print(error)
            print(await session.call(read, "NoteList", {"state": "done"}))


if __name__ == "__main__":
    asyncio.run(main())
```

Only the last call reaches `service`. To list open notes, omit the filter:
`await session.call(read, "NoteList")` sends `GET /notes?state=open`.

## Connect a service

Set `NOTES_URL` to the base URL of a service that supports `GET /version`,
`GET /notes` and both `GET` and `PATCH` on `/notes/{id}`. Have your MCP client
launch `python notes_mcp.py`. Before serving over stdio, `main()` calls
`check()`. If your service requires credentials, have `check()` make a cheap
request that verifies them.

`APIClient` is synchronous. Pass `auth=(username, password)` for HTTP Basic
or `headers` for a token to its constructor. The client sends these defaults
only to the scheme, host and port of `base_url`. This restriction does not
cover credentials you supply on individual requests.

- `get`, `post`, `put`, `patch` and `delete` return decoded JSON or `None` for
  an empty body. Pass `params`, `json`, `files` or `timeout` as in httpx2.
- Use `request("GET", path)` for the full response, including status and
  headers, or `stream("GET", path)` to [download a file](files.md#returning-a-file).
  `client.parse(response, dict)` requires a JSON object; use `list` for an array.
- By default, only 2xx responses succeed. To handle a missing note yourself,
  use `client.request("GET", path, expect={404})` and check `response.status_code`.
  Only `request` and `stream` accept `expect`. See [Errors](errors.md) for what
  the agent gets on failure.
- The client does not retry. Redirects are errors unless you accept the status
  or pass `follow_redirects=True`, which can repeat a write at the new address.

You can use a different client. Plinth constructs it as `client(settings=settings())`
and calls its `check()` at startup. Operations get the current request's client
with `server.get_client()`.

## Add operations

Register groups and operations before `server.build()`. Each group becomes one
MCP tool. In group descriptions write `$help`, `$schema` or `$NoteList` so
`build()` can check the names. The agent sees them without the `$`.

- `@server.op(read)` registers `note_list` as `NoteList`. Give each function a
  docstring and type every parameter. `help` lists the first paragraph; a search
  shows the rest too. Operation names must be unique across groups.
- To expose a function as a separate tool under its Python name, import `ROOT`
  from `mcp_plinth` and use `@server.op(ROOT)`. For generated operations, use
  `server.add(Operation(name, group, description, params_model, run))`.
- Plinth runs `def` operations in worker threads and `async def` operations on
  the event loop. Don't make blocking requests on the event loop.

## Parameters

- A default lets the agent omit a parameter. `| None` lets it send JSON `null`.
  In `NoteEdit`, omitting `due` leaves the date alone; `"due": null` clears it.
  Test `is UNSET` to distinguish omission from `None`, `False`, `0` or an empty
  value. Inside a Pydantic model use `model_fields_set` instead.
- Plinth rejects unknown function parameters. Set `extra="forbid"` on Pydantic
  input models, including nested ones. Plinth refuses to register a model that
  silently drops fields.
- Validation is strict: `"7"` is not an integer. In some nested types a `Literal`
  or enum can still confuse `true` with `1` or `false` with `0`, in either
  direction. Examples include a `RootModel`, an object inside a `set` and an
  aliased field in a `TypedDict`.

## HTTP

`python notes_mcp.py --http` serves at `http://127.0.0.1:8000/mcp` instead of
using stdio. Change the address with `--host` and `--port`.

- Without `MCP_BEARER_TOKEN`, the server accepts only `127.0.0.1`, `localhost`
  and `::1` for `--host`. It rejects requests with a foreign `Host` or `Origin`.
- With `MCP_BEARER_TOKEN`, every request must send `Authorization: Bearer <token>`.
  Anyone with the token can call every operation. Use HTTPS through a proxy for
  remote access: plain HTTP exposes the token in transit.

Standalone `--http` does not transfer files. To serve files or run several
servers in one process, see [Hosting](hosting.md).
