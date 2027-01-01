# mcp-plinth

Build a Python MCP server for a large API without sending the agent every
operation's parameters up front. Give it one tool per group, such as
`notes_read` or `notes_write`. The agent looks up operations as it needs them.

For example, [gitea-mcp](https://github.com/nikitatsym/gitea-mcp) exposes over
500 operations through 7 tools. Its tool list takes about 5,000 characters of
JSON. With one tool per operation and the same descriptions and parameter
schemas, the list would take over 300,000.

## What the agent sees

`help` lists the operations in a group. Search by name or description to see
parameters. Here the agent corrects a filter after a rejected call (replies
shortened):

```text
notes_read(operation="help")
  NoteList - List notes.
  NoteGet - Get a note by ID.

notes_read(operation="help", params={"search": "list"})
  NoteList(state?: 'open'|'done'='open') - List notes.

notes_read(operation="NoteList", params={"state": "closed"})
  - state - Input should be 'open' or 'done' (got 'closed')

notes_read(operation="NoteList", params={"state": "done"})
  [{"id":2,"state":"done","text":"Call Ann"}]
```

For the full JSON Schema, call
`notes_read(operation="schema", params={"op": "NoteList"})`.

## What you write

Plinth gets the operation names, help and parameter checks from your functions.
It rejects `"closed"` before `note_list` runs.

```python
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
```

[Build the server](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/server.md)
on Python 3.14+ and [try the calls](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/server.md#try-the-calls)
without a notes service. The example uses `APIClient` to make HTTP requests,
check the status and decode JSON.

## Files

To copy a PDF from one note to another, the agent can pass a reference between
operations without reading the PDF into context. Over stdio it passes a `file://`
URI. On a host with `FileLinks` it passes a temporary link and a separate token.
Standalone `--http` does not transfer files.

[Send and receive files](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/files.md)
with `InputFile` and `server.save_file`.

## Guides

- [Wait for a job without making the agent poll](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/waiting.md)
- [Show summaries instead of full texts in lists](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/brief.md)
- [Handle rejected calls and report crashes](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/errors.md)
- [Serve over HTTP](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/server.md#http)
  or [host several servers in one process](https://github.com/nikitatsym/mcp-plinth/blob/main/docs/hosting.md)

## Development

```sh
./dev.py check   # ruff, mypy --strict, tackbox, pytest
./dev.py hook    # install the pre-commit gate
```
