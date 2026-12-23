# mcp-plinth

Common core for MCP servers that put many operations behind a few tools. A tool
is called with an `operation` and its `params`; `help` lists the operations,
`schema` shows their inputs.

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
        """Called before serving; raises if the service does not answer."""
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
    """Wait up to 9 minutes for an export and fetch its log on completion."""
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
  an error. The default `UNSET` tells an omitted parameter from null, `false`,
  `0` and empty values. Types are strict, except that in a `Literal` or an enum
  Pydantic does not tell `true` from 1 and `false` from 0.
- **Operations** come from functions, as above, or from data:
  `server.add(Operation(name, group, doc, params_model, run))`.
  `server.operations` holds all that are registered.
- **Errors**: `ValueError`, `APIError`, `httpx2.HTTPError` and `ToolError` reach
  the agent with credentials removed. The text of any other exception stays in
  the server log.
- **Blocking operations** run in a worker thread, async ones on the event loop.
- **Running**: `main` serves stdio, or streamable HTTP with `--http`. HTTP has
  no authentication and accepts any `Host`: keep the port private, behind an
  authenticating gateway.
- **Hosting**: export `mcp`, `Settings`, `client_var` and one `*Client` in
  `__all__`. A host that serves several instances sets `client_var` around each
  request.
- **Testing**: `mcp_plinth.testing.connect(server, client)` opens an MCP session
  in the test process. Its calls may come from any task or thread.

## Waiting

`wait_until_done` polls until `done` accepts the result or the time runs out: by
default 9 minutes, for a gateway that drops a call after 10. Typical answers:

```json
{"finished": true, "result": {"id": 7, "status": "done"}, "enrichment": {"log": "..."}}
{"finished": false, "hint": "Not finished in 540 s. Call again with the same parameters to go on.", "result": {"id": 7, "status": "running"}}
```

- Waits are stateless. The parameters must identify the job in the service, so
  that the call can be repeated, even after a restart of the server.
- `poll` is retried after a network error, an HTTP 5xx or 429, until the outage
  has lasted a minute. Any other failure of `poll` is raised at once.
- `hint=` takes a function from the last result to another text, or to None for
  the usual one. It can also add a hint to a finished answer, for instance that
  there was nothing to wait for.
- `poll_error` appears when the last poll failed or did not answer in time, so
  `result` may be out of date.
- If `enrich` fails, the answer keeps `result` and what `enrich` has fetched,
  with the cause in `enrichment_error`. If it runs out of time, `enrichment` is
  absent.
- Polling stops when the caller disconnects. A blocking `poll` or `enrich` may
  outlive the wait, so give the HTTP client a timeout. Async ones must allow
  cancellation, and `done` must not block.

## Development

```
./dev.py check       # ruff, mypy --strict, tackbox, pytest
./dev.py consumers   # tests of the servers that use the library
./dev.py hook        # install the pre-commit gate
```
