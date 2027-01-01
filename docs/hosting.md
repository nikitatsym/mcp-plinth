# Hosting

Part of [mcp-plinth](../README.md).

A host runs one or more MCP servers in its own process. Save this as `host.py`
next to [notes_mcp.py](server.md). It serves the notes server and its
[files](files.md) behind a gateway on the same machine:

```python
from pathlib import Path

import uvicorn
from notes_mcp import mcp

from mcp_plinth import FileLinks, report_crashes, use_files

report_crashes()
files = FileLinks(Path("/srv/files"), "https://files.example.com")
use_files(files)  # once, for all servers of the process
app = mcp.streamable_http_app(stateless_http=True)
files.serve_in(app)

if __name__ == "__main__":
    uvicorn.run(app)
```

Before you start it, set `NOTES_URL` and create `/srv/files`, where the host must
be able to write. It listens only on this machine: the gateway calls
`http://127.0.0.1:8000/mcp`, and a proxy has to pass
`https://files.example.com/files/` on to `http://127.0.0.1:8000/files/`. The
callers reach nothing else.

## Servers

- Export `mcp`, `Settings`, `client_var` and one `*Client` class in `__all__`
  so a host can load your server.
- This example bypasses `main()` and its startup check. To require a working
  service at startup, call the client's `check()` in the host.
- A host that serves several instances of a server sets its `client_var` around
  each request.
- `require_bearer_token(app, token)` wraps any ASGI application and asks for a
  token. Wrap the servers and not `/files/`: each file has a token of its own.
- The SDK refuses a foreign `Host`, which a proxy may send. Turn this off with
  the `transport_security` of `streamable_http_app` only together with a token.
- `report_crashes()` turns on the [reports to GlitchTip](errors.md#glitchtip).

## Files

- `serve_in` adds `/files/` in front of the routes of the application, and
  removes expired files while it runs. Give it the application that you run: one
  that is mounted into another has no lifespan, so its files would never be
  removed.
- The caller sends and fetches a file at `/files/<id>/<name>` with `PUT` and
  `GET`. Its token is the password of HTTP Basic, with any user name. A link
  from `upload` takes one file and does not return it.
- A link without its token gives no access, so it may appear in the log of a
  proxy. With the token, any server of the host accepts it.
- A link lives for an hour, a file has at most 2 GiB, and all files together,
  unfinished uploads included, at most 20 GiB. `ttl`, `max_bytes` and
  `max_total_bytes` change that.
- An expired file stays, and takes space, while a request or an operation uses
  it. A link that cannot be removed is reported and tried again every minute.
- The directory belongs to one `FileLinks` in one process. Links and complete
  files outlive a restart. After an update that changes the layout of the
  directory, start with an empty one.
- If a `PUT` is interrupted, repeat it before the link expires. The answer 409
  means that the link has a file already, maybe from a `PUT` whose answer was
  lost. If you did not get the digest of that file, send it to a new link.

| Status | Why |
| --- | --- |
| 401 | without the right token |
| 404 | an unknown or expired link, or one for the other direction |
| 409 | the link has a file already |
| 413 | the file is over its limit |
| 500 | a crash: it is reported, the caller is not told what failed |
| 507 | no room for it among the others |
