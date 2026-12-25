# mcp-plinth

Common core for MCP servers that put many operations behind a few tools. A tool
is called with an `operation` and its `params`. `help` lists the operations in a
line each, `help` with a `search` shows the parameters of those it finds, and
`schema` describes one in full.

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
    """Read notes. notes_read(operation="$help") lists the operations;
    params={"search": "export"} shows the parameters of those that match.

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
- **Errors** are refusals or crashes, see [below](#errors).
- **Blocking operations** run in a worker thread, async ones on the event loop.
- **Running**: `main` serves stdio, or streamable HTTP with `--http`, see
  [below](#http).
- **Hosting**: export `mcp`, `Settings`, `client_var` and one `*Client` in
  `__all__`. A host that serves several instances sets `client_var` around each
  request.
- **Testing**: `mcp_plinth.testing.connect(server, client)` opens an MCP session
  in the test process. Its calls may come from any task or thread.

## HTTP

`--http` serves at `http://127.0.0.1:8000/mcp`; `--host` and `--port` change
that. Who may call depends on the environment variable `MCP_BEARER_TOKEN`:

- Without it, only programs on this machine: the server refuses to start on an
  address other than `127.0.0.1`, `localhost` and `::1`, and refuses requests
  that a web site makes through a browser, which have a foreign `Host` or
  `Origin`.
- With it, whoever sends `Authorization: Bearer <token>`; others get 401. The
  address may be any, also behind a proxy.

For access from another machine use HTTPS, for example from a reverse proxy:
over plain HTTP anyone on the way can read the token.

A host asks for a token with `require_bearer_token(app, token)`, which wraps any
ASGI application. Behind a proxy it also has to turn off the check of `Host` in
the SDK, with the `transport_security` of `streamable_http_app`: do that only
together with a token.

## Errors

A refusal is an answer to the agent, a crash is a bug or a wrong setup:

| | Refusal | Crash |
| --- | --- | --- |
| What | wrong parameters, `ToolError`, `APIError` and `httpx2.HTTPStatusError` with a status of 300-599, no answer from the service | any other exception |
| The agent gets | the message | the exception with its whole traceback |
| The log gets | the message, or only the names of wrong parameters | the traceback |
| GlitchTip gets | nothing | an event |

- To refuse a call, raise `ToolError`: `from mcp_plinth import ToolError`. A
  `ValueError` is a crash, because Python raises it for a broken answer of the
  service too. Only a Pydantic validator of a parameter refuses with
  `ValueError`.
- An `APIError` with a status of 200 is a crash: the service broke its contract.
- `redact` removes credentials from all that the agent and GlitchTip get. It
  finds them by their form, such as `token: ...`, so do not put a bare
  credential into the text of an exception. The local log is not redacted.
- `error_text(exc)` is the text that the agent would get, for an operation that
  returns a part of the answer along with an error.

### GlitchTip

Crashes go to GlitchTip or Sentry if `SENTRY_DSN` or `GLITCHTIP_DSN` has its
address; otherwise they are only logged. This includes the ones outside of a
call or that do not end it: a failed `enrich` of a wait, expired files that
cannot be removed, and a failure to receive or return a file over HTTP. The
client of that request gets a plain 500.

- A server needs only the variable: `Server.run()`, and so `main`, turns the
  reports on.
- A host calls `report_crashes()` once. Importing the library or a server turns
  nothing on.
- An event has the exceptions, the lines of code around and the names of the
  server and the operation. It has no local variables: in a host, they hold the
  credentials of all services.
- After `report_crashes()` a host may send its own events with `tackbox_report`.
  Their texts are redacted too.
- Each operation and type of exception is an issue of its own, sent at most once
  a minute.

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
  with the error in `enrichment_error`: a message or a traceback, as
  [above](#errors). If it runs out of time, `enrichment` is absent.
- Polling stops when the caller disconnects. A blocking `poll` or `enrich` may
  outlive the wait, so give the HTTP client a timeout. Async ones must allow
  cancellation, and `done` must not block.

## Files

A parameter of type `InputFile` takes a file, and `server.save_file` returns one:

```python
@server.op(write)
def note_attach(note_id: int, attachment: InputFile) -> Any:
    """Attach a file to a note."""
    files = {"file": (attachment.name, attachment.file)}
    response = server.get_client().http.post(f"/notes/{note_id}/files", files=files)
    return response.raise_for_status().json()


@server.op(read)
def note_file(file_id: int) -> dict[str, Any]:
    """Get an attached file."""
    with server.get_client().http.stream("GET", f"/files/{file_id}") as response:
        response.raise_for_status()
        return server.save_file(f"{file_id}.pdf", response.iter_bytes())
```

What the caller passes and gets depends on how the server runs, not on the operation:

| Server | `InputFile` takes | `save_file` returns |
| --- | --- | --- |
| stdio | `{"file": "file:///home/user/report.pdf"}` | `file`: a `file://` URI in a temporary directory |
| in a host with `FileLinks` | `{"file": "<link>", "token": "<token>"}` from the `upload` operation or from an answer with a file | `file`: a link, its `token` and a `hint` how to fetch it and pass it on |
| `--http`, or a host without `use_files` | nothing | an error |

`help` with a `search` and `schema` tell the caller what to pass, so do not
describe it in the operation. With `FileLinks` they also show `upload` in the
groups that take files.

- `attachment` has the `name`, the `size` and the open binary `file`. Read it in
  pieces: it may be large. If the API takes base64 inside JSON, check `size`
  first.
- The file is closed when the operation ends. Cancelling a call does not stop a
  blocking operation, so it can still read the file to the end. An async one
  must not leave the file to a thread that outlives it.
- `InputFile` works in a model made from data as well, also nested or optional,
  but not in `ROOT`: `upload` needs a group.
- If the service has limits of its own, name the operation that shows them in
  the description of the parameter.
- `save_file` blocks while it reads the chunks, so call it from a blocking
  operation. Check the status of the response first, or an error page becomes
  the file.
- With stdio the server does not remove the files it returned: the system cleans
  its temporary directory.
- In tests, choose where files are with `use_files(LocalFiles(tmp_path))`.

### Hosting files

A host behind a gateway serves the files itself, in the application that has its
servers:

```python
report_crashes()
files = FileLinks(Path("/srv/files"), "https://files.example.com")
use_files(files)  # once, for all servers of the process
app = mcp.streamable_http_app()  # or a Starlette application of your own
files.serve_in(app)
```

- `serve_in` adds the path `/files/` in front of the routes of the application,
  and removes expired files while it runs. Give it the application that you run
  with uvicorn: one that is mounted into another has no lifespan, so its files
  would never be removed.
- Only `/files/` has to be reachable for the caller. If the rest asks for a
  [bearer token](#http), wrap the routes and not the whole application: each
  file has a token of its own.
- The caller sends and fetches a file at `/files/<id>/<name>` with `PUT` and
  `GET`. Its token is the password of HTTP Basic, with any user name. A link
  from `upload` takes one file and does not return it.
- A link without its token gives no access, neither over HTTP nor to an
  operation, so it may appear in the log of a proxy. With the token, any server
  of the host accepts it.
- The log of a refused call has no token: it names the wrong parameters without
  their values.
- A link lives for an hour, a file has at most 2 GiB, and all files together,
  unfinished uploads included, at most 20 GiB. `ttl`, `max_bytes` and
  `max_total_bytes` change that. An operation whose file does not fit is refused.
- An expired file stays while it is being received or returned. A link that
  cannot be removed is reported and tried again every minute.
- The directory belongs to one `FileLinks` in one process. Links and complete
  files outlive a restart. An upload that it cut off can be repeated with the
  same link.
- Answers: 401 without the right token, 404 for an unknown or expired link, 409
  for a second file, 413 for a file over its limit, 507 if there is no room for
  it among the others.
- After an update that changes the layout of the directory, start with an empty
  one.

## Development

```
./dev.py check       # ruff, mypy --strict, tackbox, pytest
./dev.py consumers   # tests of the servers that use the library
./dev.py hook        # install the pre-commit gate
```
