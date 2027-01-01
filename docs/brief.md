# Summaries of long texts

Part of [mcp-plinth](../README.md).

Store a `<brief>summary</brief>` in a note as plain text. `NoteLatest` lists
summaries so the agent can decide which notes to read in full with `NoteGet`.
Add this to [the notes server](server.md) before `mcp = server.build()`:

```python
from typing import Annotated

from mcp_plinth import brief_of, with_brief


@server.op(write)
def note_create(text: Annotated[str, with_brief("The note as markdown.")]) -> Any:
    """Create a note."""
    return server.get_client().post("/notes", json={"text": text})


@server.op(read)
def note_latest() -> list[dict[str, Any]]:
    """List the latest notes with their summaries."""
    notes = server.get_client().get("/notes/latest")
    return [{"id": note["id"], "brief": brief_of(note["text"])} for note in notes]
```

- `with_brief` rejects a missing, empty or overly long summary before the
  operation runs. `help` and `schema` tell the caller what to write.
- To require a summary when `NoteEdit` changes the text, move the imports above
  `note_edit` and change its `text` parameter to
  `text: Annotated[str | Unset, with_brief("The note as markdown.")] = UNSET`.
  The default lets the caller omit `text`. Add `| None` to accept null too.
- `brief_of` returns the first summary as one line, or `None`. It takes plain
  text: if the service has a document format, get the text out of it first.
- `MCP_BRIEF_MAX` limits the one-line summary to 100 characters by default.
  Set it to 0 to make summaries optional and skip the length check.
- `brief_of` truncates longer summaries from the service to the limit (100 if
  set to 0), then appends `...`.
- The limit is for all servers of a process, as they show it in `help` and
  `schema`. `with_brief` reads it when the operation is defined.
- `brief_max()` returns the limit, for instance to make a parameter required only
  if its text needs a summary.
