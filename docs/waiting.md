# Waiting for a job

Part of [mcp-plinth](../README.md).

`wait_until_done` holds a call until a job in the service ends, so that the agent
does not poll. To try it, add this to the server from the README, above
`mcp = server.build()`:

```python
from mcp_plinth import wait_until_done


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
```

Typical answers:

```json
{"finished": true, "result": {"id": 7, "status": "done"}, "enrichment": {"log": "..."}}
{"finished": false, "hint": "Not finished in 540 s. Call again with the same parameters to go on.", "result": {"id": 7, "status": "running"}}
```

- The default limit of 9 minutes is for a gateway that drops a call after 10.
- Nothing is kept between calls. The parameters must identify the job in the
  service, so that the call can be repeated, even after a restart of the server.
- Give the HTTP client a timeout: a blocking `poll` or `enrich` may outlive the
  wait.
- `result` may be out of date if the answer has a `poll_error`.
- A failed `enrich` does not lose the `result`: the answer has the error in
  `enrichment_error`, and what was fetched before it in `enrichment`. If the time
  runs out during `enrich`, there is no `enrichment`.
- `hint=` replaces the text for the agent, for instance to say that there was
  nothing to wait for.
- Name the operation in the description of its group, as `$ExportWait`.

The docstring of `wait_until_done` has the rest: which failures are retried, and
what each function may do.
