# mcp-plinth

Common core for MCP servers that put many operations behind a few tools.

A server registers operations in groups. Each group is one MCP tool, called with
an `operation` and its `params`; `help` and `schema` describe the operations to
the agent.

```python
from typing import Any

import httpx2
from pydantic_settings import BaseSettings

from mcp_plinth import ROOT, UNSET, APIError, Server, Unset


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
read = server.group("notes_read", 'Read notes. Start with notes_read(operation="$help").')


@server.op(read)
def note_list(state: str | Unset = UNSET) -> Any:
    """List notes."""
    return server.get_client().get("/notes", {} if state is UNSET else {"state": state})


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
  stay distinct.
- **Operations** come from functions, as above, or from data:
  `server.add(Operation(name, group, doc, params_model, run))`.
- **Errors**: `ValueError`, `APIError`, `httpx2.HTTPError` and `ToolError` reach
  the agent as tool errors with credentials removed. Any other exception is a
  crash, and its text stays in the server log.
- **Blocking operations** run in a worker thread, async ones on the event loop.
- **Waits**: `server.waits.start()` polls in the background with retries;
  `server.add_waits(group)` adds the operations to read, cancel and list waits.
- **Running**: `main` serves stdio, or streamable HTTP with `--http`.
- **Hosting**: a process that serves several instances imports `mcp` and sets
  `client_var` around each request. Clients do not see each other's waits.
- **Testing**: `mcp_plinth.testing.connect(server, client)` opens an MCP session
  in the test process.

## Development

```
./dev.py check       # ruff, mypy --strict, tackbox, pytest
./dev.py consumers   # tests of the servers that use the library
./dev.py hook        # install the pre-commit gate
```
