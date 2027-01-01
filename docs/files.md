# Files

Part of [mcp-plinth](../README.md).

To copy a PDF between notes, call `NoteFile` and pass the returned `file` and,
if present, `token` as the fields of `NoteAttach`'s `attachment`. Add both
operations to [the notes server](server.md) before `mcp = server.build()`:

```python
from mcp_plinth import InputFile


@server.op(write)
def note_attach(note_id: int, attachment: InputFile) -> Any:
    """Attach a file to a note."""
    files = {"file": (attachment.name, attachment.file)}
    return server.get_client().post(f"/notes/{note_id}/files", files=files)


@server.op(read)
def note_file(file_id: int) -> dict[str, Any]:
    """Get an attached PDF."""
    with server.get_client().stream("GET", f"/files/{file_id}") as response:
        return server.save_file(f"{file_id}.pdf", response.iter_bytes())
```

What the caller passes and gets depends on how the server runs, not on the
operation:

| Server | `InputFile` takes | `save_file` returns |
| --- | --- | --- |
| stdio | `{"file": "file:///home/user/report.pdf"}` | `file`: a `file://` URI in a temporary directory |
| in a host with [`FileLinks`](hosting.md#files) | `{"file": "<link>", "token": "<token>"}` from the `upload` operation or from an answer with a file | `file`: a link, its `token` and a `hint` how to fetch it and pass it on |
| `--http`, or a host without `use_files` | nothing | an error |

`help` and `schema` tell the caller what to pass, so do not describe it in the
operation.

## Taking a file

- `attachment` has the `name`, the `size` and the open binary `file`. Read it in
  pieces: it may be large. If the API takes base64 inside JSON, check `size`
  first.
- The file is closed when the operation ends. An async operation must not leave
  it to a thread that outlives it.
- Cancelling a call does not stop a blocking operation: it may still read the
  file and finish its write.
- `InputFile` may be nested or optional, also in a model made from data. It does
  not work in `ROOT`, because `upload` needs a group.
- If the service has limits of its own, name the operation that shows them in
  the description of the parameter.

## Returning a file

- `save_file` blocks while it reads the chunks. Call it from a synchronous
  operation inside the `with` block. `APIClient.stream` checks the status before
  entering the block. With another client, check it before saving or you may
  save an error page as the file.
- Over stdio, the server leaves the files it returns in a temporary directory.

In tests, choose where files are with `use_files(LocalFiles(tmp_path))`.
