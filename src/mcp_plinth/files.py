"""Files in the parameters and answers of operations.

Operations do not know where the files are: the program that starts the server chooses, with
`use_files`.
"""

import hashlib
import os
import re
import shutil
import tempfile
from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Final, Protocol, runtime_checkable

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import GetCoreSchemaHandler, GetJsonSchemaHandler, ValidationInfo
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import core_schema

_MAX_NAME_BYTES = 255

NAME_RULE: Final = (
    f"A plain file name such as report.pdf: at most {_MAX_NAME_BYTES} bytes in UTF-8, "
    "without /, \\, line feeds and null characters, not . or .."
)
# The route of a link does not match a line feed, and a lone surrogate has no bytes in UTF-8.
_NOT_IN_A_NAME = re.compile(r"[/\\\x00\n\ud800-\udfff]")


@dataclass(frozen=True, slots=True, eq=False)
class InputFile:
    """Declare a parameter with this type to take a file.

    The caller says which file, the operation gets it open for reading. It is closed when the
    operation returns.
    """

    name: str
    size: int
    file: BinaryIO

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        text = core_schema.str_schema()
        passed = core_schema.typed_dict_schema(
            {
                "file": core_schema.typed_dict_field(text),
                "token": core_schema.typed_dict_field(text, required=False),
            },
            extra_behavior="forbid",
        )
        # The ref makes it a named type, so that help explains it once.
        return core_schema.with_info_after_validator_function(
            cls._open, passed, ref=f"{cls.__module__}.{cls.__qualname__}"
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        shown = handler(schema)
        named = handler.resolve_ref_schema(shown)
        named.clear()
        named.update(FILE_SCHEMA)
        return shown

    @classmethod
    def _open(cls, passed: dict[str, str], info: ValidationInfo[ExitStack]) -> InputFile:
        # Pydantic takes a ValueError, and only that, for a mistake of the caller.
        try:
            opened = current_files().open(passed["file"], passed.get("token"))
        except ToolError as exc:
            raise ValueError(str(exc)) from exc
        except ValueError as exc:
            raise RuntimeError("the file cannot be opened") from exc
        info.context.enter_context(opened.file)
        return opened


FILE_SCHEMA: Final = {
    "type": "object",
    "description": "Replaced by `file_schema()` whenever the schema is shown.",
}


class Files(Protocol):
    """How files get to the operations of this process, and from them to the caller."""

    @property
    def takes(self) -> str:
        """What to pass in a file parameter: shown in help, in the schema and in errors."""

    @property
    def needs_token(self) -> bool: ...

    def open(self, uri: str, token: str | None) -> InputFile:
        """Raise `ToolError` if the caller may not have this file."""

    def save(self, name: str, chunks: Iterable[bytes]) -> dict[str, Any]:
        """Store a file for the caller and return the answer that leads to it."""


@runtime_checkable
class TakesUploads(Protocol):
    """`Files` that the caller must send a file to first."""

    def upload(self, name: str) -> dict[str, Any]:
        """The docstring of the implementation is what the caller reads about it."""


class _NoFiles:
    takes = "File transfer is not set up on this server, so no file is accepted."
    needs_token = False

    def open(self, uri: str, token: str | None) -> InputFile:
        raise ToolError(self.takes)

    def save(self, name: str, chunks: Iterable[bytes]) -> dict[str, Any]:
        raise ToolError("File transfer is not set up on this server, so it cannot return a file.")


_files: Files = _NoFiles()


def use_files(files: Files) -> None:
    """Choose, for all servers of this process, where files are. Until then every file is refused.

    `Server.run()` chooses `LocalFiles` for stdio. A host behind a gateway passes `FileLinks`.
    """
    global _files
    _files = files


def current_files() -> Files:
    return _files


def file_schema() -> dict[str, Any]:
    """The JSON Schema of a file parameter in the current mode."""
    fields = {"file": {"type": "string", "format": "uri"}}
    if _files.needs_token:
        fields["token"] = {"type": "string"}
    return {
        "type": "object",
        "description": _files.takes,
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


class LocalFiles:
    """The caller shares the disk with the server: files are `file://` URIs both ways."""

    takes = (
        'Pass {"file": "file:///home/user/report.pdf"} for a file on this machine, '
        "with special characters percent-encoded."
    )
    needs_token = False

    def __init__(self, directory: Path | None = None) -> None:
        """Files for the caller go to `directory`, by default a temporary one of the system."""
        # /tmp is often kept in memory, and a file may be large.
        on_disk = Path("/var/tmp")
        usable = os.access(on_disk, os.W_OK)
        self._directory = directory or (on_disk if usable else Path(tempfile.gettempdir()))

    def open(self, uri: str, token: str | None) -> InputFile:
        if token is not None:
            raise ToolError(f"A file on this machine has no token. {self.takes}")
        if "?" in uri or "#" in uri:
            raise ToolError(f"A file name has ? as %3F and # as %23. {self.takes}")
        try:
            path = Path.from_uri(uri)
        except ValueError as exc:
            raise ToolError(f"{exc}. {self.takes}") from exc
        if not path.is_file():
            raise ToolError(f"There is no file {path} on this machine.")
        try:
            file = path.open("rb")
        except OSError as exc:
            raise ToolError(f"Cannot read {path}: {exc.strerror}.") from exc
        return InputFile(path.name, os.fstat(file.fileno()).st_size, file)

    def save(self, name: str, chunks: Iterable[bytes]) -> dict[str, Any]:
        folder = Path(tempfile.mkdtemp(prefix="mcp-", dir=self._directory))
        path = folder / safe_name(name)
        with ExitStack() as on_failure:
            on_failure.callback(shutil.rmtree, folder)
            with path.open("xb") as file:
                writer = Writer(file)
                writer.write_all(chunks)
            on_failure.pop_all()
        return {"file": path.as_uri(), "name": path.name} | writer.summary()


class Refused(ToolError):
    """A file cannot be taken or given out; over HTTP the answer has this `status`."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def too_large(max_bytes: int) -> Refused:
    return Refused(413, f"The file is over the limit of {max_bytes} bytes.")


class Writer:
    """Counts and hashes the file while writing it, so that it need not be read again."""

    def __init__(self, file: BinaryIO, max_bytes: int | None = None) -> None:
        self._file = file
        self._max_bytes = max_bytes
        self._size = 0
        self._digest = hashlib.sha256()

    def write(self, chunk: bytes) -> None:
        self._size += len(chunk)
        if self._max_bytes is not None and self._size > self._max_bytes:
            raise too_large(self._max_bytes)
        self._digest.update(chunk)
        self._file.write(chunk)

    def write_all(self, chunks: Iterable[bytes]) -> None:
        for chunk in chunks:
            self.write(chunk)

    def sync(self) -> None:
        self._file.flush()
        os.fsync(self._file.fileno())

    def summary(self) -> dict[str, Any]:
        return {"bytes": self._size, "sha256": self._digest.hexdigest()}


def safe_name(name: str) -> str:
    """`name` as a plain file name: a service may return one with slashes."""
    name = _NOT_IN_A_NAME.sub("_", name).encode()[:_MAX_NAME_BYTES].decode(errors="ignore")
    return "file" if name in ("", ".", "..") else name


def check_name(name: str) -> None:
    if safe_name(name) != name:
        raise ToolError(f"{name!r} is not accepted. {NAME_RULE}")
