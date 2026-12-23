# mcp-plinth

Common core for MCP servers that put many operations behind a few tools.

A server registers operations in groups. Each group is one MCP tool, called with
an `operation` and its `params`; `help` and `schema` describe the operations to
the agent.

```python
from typing import Any

import httpx2
from pydantic_settings import BaseSettings

from mcp_plinth import ROOT, UNSET, APIError, Server, Unset, wait_until_done

__all__ = ["NotesClient", "Settings", "client_var", "main", "mcp"]


class Settings(BaseSettings):
    notes_url: str = ""


class NotesClient:
    def __init__(self, *, settings: Settings) -> None:
        self.http = httpx2.Client(base_url=settings.notes_url)

    def get(self, path: str, query: dict[str, Any] | None = None) -> Any:
        response = self.http.get(path, params=query)
        if response.is_error:
            raise APIError(response.status_code, "GET", path, response.text)
        return response.json()

    def check(self) -> Any:
        """Called before serving; raises if the URL or the credential is bad."""
        return self.get("/version")


server = Server("notes", settings=Settings, client=NotesClient)
read = server.group(
    "notes_read",
    """Read notes. Start with notes_read(operation="$help").

    To wait for an export, call $ExportWait instead of polling.""",
)


@server.op(read)
def note_list(state: str | Unset = UNSET) -> Any:
    """List notes."""
    return server.get_client().get("/notes", {} if state is UNSET else {"state": state})


@server.op(read)
async def export_wait(export_id: int) -> dict[str, Any]:
    """Wait for an export to end, for 9 minutes at most, and return it with its log."""
    client = server.get_client()

    def add_log(export: Any, extras: dict[str, Any]) -> None:
        extras["log"] = client.get(f"/exports/{export['id']}/log")

    return await wait_until_done(
        poll=lambda: client.get(f"/exports/{export_id}"),
        done=lambda export: export["status"] in ("done", "failed"),
        enrich=add_log,
    )


@server.op(ROOT)
def notes_version() -> Any:
    """Get the service status."""
    return server.get_client().check()


mcp = server.build()
client_var = server.client_var
main = server.main
```

- **Parameters** are validated before the operation runs, and an unknown one is
  an error. An omitted parameter (`UNSET`), null, `false`, `0` and empty values
  stay distinct. Types are strict: a string, a number and `true`/`false` are
  never converted into each other, except in a `Literal` or an enum, where
  Pydantic does not tell `true` from 1 and `false` from 0. Dates and string
  enums come as strings, as JSON has no form of its own for them.
- **Operations** come from functions, as above, or from data:
  `server.add(Operation(name, group, doc, params_model, run))`.
- **Errors**: `ValueError`, `APIError`, `httpx2.HTTPError` and `ToolError` reach
  the agent as tool errors with credentials removed. Any other exception is a
  crash, and its text stays in the server log.
- **Blocking operations** run in a worker thread, async ones on the event loop.
- **Running**: `main` serves stdio, or streamable HTTP with `--http`. HTTP has
  no authentication and accepts any `Host`: it is meant for a gateway in front
  that authenticates the callers, so do not expose the port itself.
- **Hosting**: a process that serves several instances of a server imports the
  names in `__all__`, one `*Client` among them, and sets `client_var` around
  each request.
- **Testing**: `mcp_plinth.testing.connect(server, client)` opens an MCP session
  in the test process.

## Waiting

`wait_until_done` makes one operation out of a wait that takes minutes, such as
`ExportWait` above. The call is held until `done` accepts the result or the time
is up. The default of 9 minutes suits a gateway that drops a call after 10. The
agent gets one of these:

```json
{"finished": true, "result": {"id": 7, "status": "done"}, "enrichment": {"log": "..."}}
{"finished": false, "hint": "Not finished in 540 s. Call again with the same parameters to go on.", "result": {"id": 7, "status": "running"}}
```

- The server remembers nothing between calls. The parameters must therefore
  identify what is awaited in the service itself; a repeated call then goes on
  after a restart of the server too.
- A network failure, a 5xx and a 429 of `poll` are retried until they have
  lasted a minute, then the next one is raised. Any other failure, a bug
  included, ends the call at once.
- `poll_error` appears when the last poll failed or did not answer in time, so
  `result` may be out of date.
- A failure of `enrich` does not lose the result: `enrichment_error` describes
  it, and `enrichment` keeps what was fetched before. If the time runs out
  instead, there is only `enrichment_error`.
- Polling stops when the caller goes away. A blocking `poll` that is under way
  runs to its end in its thread, so give the HTTP client a timeout. `done` must
  not block, and an async `poll` or `enrich` must let itself be cancelled.

## Development

```
./dev.py check       # ruff, mypy --strict, tackbox, pytest
./dev.py consumers   # tests of the servers that use the library
./dev.py hook        # install the pre-commit gate
```
