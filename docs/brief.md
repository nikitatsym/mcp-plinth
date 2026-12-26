# Summaries of long texts

Part of [mcp-plinth](../README.md).

A list should not return whole texts, but it has to show what each is about. So a
long text, such as the body of an issue, has a `<brief>summary</brief>` in it, and
lists show that in the place of the text. To the service the tag is plain text.
To try it, add this to the server from the README, above `mcp = server.build()`:

```python
from typing import Annotated

from mcp_plinth import brief_of, with_brief

write = server.group("notes_write", 'Change notes, see notes_write(operation="$help").')


@server.op(write)
def note_create(text: Annotated[str, with_brief("The note as markdown.")]) -> Any:
    """Create a note."""
    response = server.get_client().http.post("/notes", json={"text": text})
    return response.raise_for_status().json()


@server.op(read)
def note_latest() -> list[dict[str, Any]]:
    """List the latest notes with their summaries."""
    notes = server.get_client().get("/notes/latest")
    return [{"id": note["id"], "brief": brief_of(note["text"])} for note in notes]
```

- `with_brief` refuses a text without a summary, or with an empty or a too long
  one, before the operation runs. `help` and `schema` tell what to write.
- The `text` above is required. To let the caller omit it, give it a default, and
  to let null through, a type with `| None`:
  `text: Annotated[str | None | Unset, with_brief("...")] = UNSET`.
- `brief_of` returns the first summary as one line, or `None`. It takes plain
  text: if the service has a document format, get the text out of it first.
- `MCP_BRIEF_MAX` is the most characters of a summary, counted in this one line,
  100 by default. With 0 no text needs one, but lists still show those that are
  there.
- A person may write a longer summary in the service. Lists show as many
  characters of it as the limit allows, or 100 with 0, and then `...`.
- The limit is for all servers of a process, as they show it in `help` and
  `schema`. `with_brief` reads it when the operation is defined.
- `brief_max()` returns the limit, for instance to make a parameter required only
  if its text needs a summary.
