# mcp-plinth

Common core for MCP servers that put many operations behind a few tools. A tool
is called with an `operation` and its `params`. `help` lists the operations in a
line each, `help` with a `search` shows the parameters of those it finds, and
`schema` describes one in full.

## A server

Install `mcp-plinth`, `httpx2` and `pydantic-settings` on Python 3.14 or later.
This is a whole server, `notes_mcp.py`:

```python
from typing import Any

import httpx2
from pydantic_settings import BaseSettings

from mcp_plinth import UNSET, APIError, Server, Unset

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
        """Raises if the service does not answer. `main` calls it before serving."""
        return self.get("/version")


server = Server("notes", settings=Settings, client=NotesClient)
read = server.group(
    "notes_read",
    """Read notes. notes_read(operation="$help") lists the operations;
    params={"search": "list"} shows the parameters of those that match.""",
)


@server.op(read)
def note_list(state: str | Unset = UNSET) -> Any:
    """List notes."""
    return server.get_client().get("/notes", {} if state is UNSET else {"state": state})


mcp = server.build()
client_var = server.client_var
main = server.main

if __name__ == "__main__":
    main()
```

Put the address of a running service into `NOTES_URL` and start
`python notes_mcp.py`: it asks the service for `/version`, then serves over stdio.

- **Operations** are registered before `server.build()`. `note_list` becomes
  `NoteList` in its group; in the group `ROOT` a function is a tool of its own.
  Operations made from data go to `server.add(Operation(...))`.
- **Parameters** are validated before the operation runs, and an unknown one is
  an error. The default `UNSET` tells an omitted parameter from null, `false`,
  `0` and empty values.
- **Types** are strict, with one gap: a `Literal` or an enum can take `true` for 1
  or `false` for 0, and the other way round, in rare shapes such as a `RootModel`,
  an object inside a `set` or an alias in a `TypedDict`.
- **Blocking operations** run in a worker thread, async ones on the event loop.
- **Tests** open an MCP session in their own process with
  `mcp_plinth.testing.connect(server, client)`.

More: [files](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/files.md),
[waiting for a job](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/waiting.md),
[summaries of long texts](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/brief.md),
[errors and GlitchTip](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/errors.md),
[several servers in one host](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/hosting.md).

## HTTP

`--http` serves at `http://127.0.0.1:8000/mcp`; `--host` and `--port` change
that. Who may call depends on the environment variable `MCP_BEARER_TOKEN`:

- Without it, only programs on this machine. The server refuses any `--host` but
  `127.0.0.1`, `localhost` and `::1`, and requests with a foreign `Host` or
  `Origin`, such as those that a web site makes through a browser.
- With it, whoever sends `Authorization: Bearer <token>`, also through a proxy.
  From another machine use HTTPS: over plain HTTP anyone on the way can read
  the token.

## Development

```
./dev.py check       # ruff, mypy --strict, tackbox, pytest
./dev.py consumers   # tests of the servers listed in it; needs Docker and port 3000
./dev.py hook        # install the pre-commit gate
```
