"""Files behind a gateway: the caller sends and fetches them over HTTP, by links from the tools.

Processes that run operations share a directory with the one that serves `FileLinks.app()`. Each
link has a subdirectory with its record and, once the file is complete, the content.
"""

import asyncio
import base64
import os
import re
import secrets
import shutil
import time
from collections import Counter
from collections.abc import AsyncIterator, Iterable
from contextlib import ExitStack, asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send
from tackbox_report import notify, report_error, report_panic

from .files import InputFile, Refused, Writer, check_name, safe_name, too_large

_ID = re.compile(r"[0-9a-f]{32}")
_ORIGIN = re.compile(r"https?://[^/?#\s]+/?")
_RECORD = "link.json"
_CONTENT = "content"
_PART = ".part"
_SWEEP_INTERVAL = 60.0

_SEND = 'curl --fail-with-body -u "file:<token>" -T report.pdf "<file>"'
_PASS = '{"file": "<file>", "token": "<token>"}'
_FETCH = (
    "To get the file, open the link in a browser and enter the token as the password, "
    'or run curl --fail-with-body -u "file:<token>" -o "<path>" "<file>". '
    f"To pass it to an operation, use {_PASS} as the file parameter."
)


class _Link(BaseModel):
    # The input has the token, and an error may get into the log.
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    name: str
    token: str
    expires_at: int
    max_bytes: int | None
    """The limit of a link for sending a file. A link to a file of the server has none."""

    def has_token(self, token: bytes) -> bool:
        return secrets.compare_digest(token, self.token.encode())


class FileLinks:
    """Pass it to `use_files` where operations run, and serve `app()` where the caller can reach it.

    `directory` is the same for both, `base_url` is the public origin of `app()`.
    """

    takes = (
        "To pass a file, send it first: operation='upload' of this tool with "
        f"params={{'name': 'report.pdf'}} returns a `file` link and its `token`; run {_SEND} "
        f"and, if it succeeds, pass {_PASS} here. "
        "The `file` and `token` in the answer of another operation are accepted too. "
        "They can be passed many times until the link expires."
    )
    needs_token = True

    def __init__(
        self, directory: Path, base_url: str, *, ttl: int = 3600, max_bytes: int = 2 * 1024**3
    ) -> None:
        if not _ORIGIN.fullmatch(base_url):
            raise ValueError(f"{base_url!r} is not an origin such as https://files.example.com")
        if not (directory.is_dir() and os.access(directory, os.W_OK)):
            raise ValueError(f"{directory} is not a writable directory")
        self._directory = directory
        self._prefix = f"{base_url.rstrip('/')}/files/"
        self._ttl = ttl
        self._max_bytes = max_bytes
        self._in_use: Counter[str] = Counter()

    def upload(self, name: str) -> dict[str, Any]:
        """Get a link for sending one file.

        Send it with curl --fail-with-body -u "file:<token>" -T report.pdf "<file>" and, if it
        succeeds, pass {"file": "<file>", "token": "<token>"} as the file parameter of an operation.
        """
        check_name(name)
        slot = self._new_slot()
        link = self._issue(slot, name, self._max_bytes)
        return {
            "file": self._url(slot, link),
            "token": link.token,
            "max_bytes": link.max_bytes,
            "expires_at": _iso(link.expires_at),
            "hint": f"Run {_SEND} and, if it succeeds, pass {_PASS} as the file parameter.",
        }

    def save(self, name: str, chunks: Iterable[bytes]) -> dict[str, Any]:
        slot = self._new_slot()
        with ExitStack() as on_failure:
            on_failure.callback(shutil.rmtree, slot)
            with (slot / _CONTENT).open("xb") as file:
                writer = Writer(file, self._max_bytes)
                writer.write_all(chunks)
                writer.sync()
            link = self._issue(slot, safe_name(name), None)
            on_failure.pop_all()
        return {
            "file": self._url(slot, link),
            "token": link.token,
            "name": link.name,
            **writer.summary(),
            "expires_at": _iso(link.expires_at),
            "hint": _FETCH,
        }

    def open(self, uri: str, token: str | None) -> InputFile:
        if not uri.startswith(self._prefix):
            raise ToolError(f"This is not a file link of this server. {self.takes}")
        if token is None:
            raise ToolError(f"The token of this link is missing. {self.takes}")
        link_id, _, name = uri.removeprefix(self._prefix).partition("/")
        slot, link = self._find(link_id, unquote(name))
        if not link.has_token(token.encode()):
            raise ToolError(f"This is not the token of this link. {self.takes}")
        try:
            file = open(slot / _CONTENT, "rb", opener=_not_a_symlink)
        except FileNotFoundError as exc:
            raise ToolError(f"No file has been sent to this link yet. {self.takes}") from exc
        return InputFile(link.name, os.fstat(file.fileno()).st_size, file)

    def app(self) -> Starlette:
        """The HTTP side, for one process. It also removes expired files, so do not mount it: a
        mounted application has no lifespan.
        """
        return Starlette(
            routes=[
                Route(
                    "/files/{id}/{name}",
                    self._serve,
                    methods=["GET", "PUT"],
                    middleware=[Middleware(self._holding)],
                )
            ],
            exception_handlers={Refused: _refuse, ClientDisconnect: _drop, Exception: _crash},
            lifespan=self._sweeping,
        )

    def sweep(self) -> None:
        """Remove what has expired and what a crash left behind, except what `app()` is using."""
        for slot in self._directory.iterdir():
            if not _ID.fullmatch(slot.name):
                continue
            try:
                # In this order: a request marks the link first and checks the deadline after that.
                if self._is_over(slot) and slot.name not in self._in_use:
                    shutil.rmtree(slot)
            except (OSError, ValueError) as exc:
                # One bad link must not keep the others.
                tags = {"link": slot.name}
                if slot.exists():
                    report_error("a file link cannot be removed", exc, tags, "files.remove-link")
                else:
                    notify("another process removed the file link", exc, tags, "files.link-gone")

    def _new_slot(self) -> Path:
        slot = self._directory / secrets.token_hex(16)
        slot.mkdir(mode=0o700)
        return slot

    def _issue(self, slot: Path, name: str, max_bytes: int | None) -> _Link:
        link = _Link(
            name=name,
            token=secrets.token_urlsafe(24),
            expires_at=int(time.time()) + self._ttl,
            max_bytes=max_bytes,
        )
        # Appears whole or not at all: the sweep of another process may read it at any time.
        draft = slot / f"{_RECORD}.new"
        with draft.open("xb") as file:
            writer = Writer(file)
            writer.write(link.model_dump_json().encode())
            writer.sync()
        draft.rename(slot / _RECORD)
        return link

    def _url(self, slot: Path, link: _Link) -> str:
        return f"{self._prefix}{slot.name}/{quote(link.name, safe='')}"

    def _find(self, link_id: str, name: str) -> tuple[Path, _Link]:
        unknown = "This file link is unknown or has expired."
        if not _ID.fullmatch(link_id):
            raise Refused(404, unknown)
        slot = self._directory / link_id
        try:
            link = _read(slot)
        except FileNotFoundError as exc:
            raise Refused(404, unknown) from exc
        if link.name != name or link.expires_at <= time.time():
            raise Refused(404, unknown)
        return slot, link

    def _is_over(self, slot: Path) -> bool:
        now = time.time()
        if (slot / _RECORD).exists():
            return _read(slot).expires_at <= now
        # Another process is still making this link, or has died doing so.
        return all(path.stat().st_mtime <= now - self._ttl for path in (slot, *slot.iterdir()))

    @asynccontextmanager
    async def _sweeping(self, _: Starlette) -> AsyncIterator[None]:
        async def sweep_regularly() -> None:
            while True:
                try:
                    await asyncio.to_thread(self.sweep)
                # check-skip: a failed sweep is reported and must not end the loop, nothing else frees the disk
                except Exception as exc:  # noqa: BLE001
                    report_panic("mcp_plinth.links.sweep", exc)
                await asyncio.sleep(_SWEEP_INTERVAL)

        task = asyncio.create_task(sweep_regularly())
        yield
        task.cancel()

    def _holding(self, app: ASGIApp) -> ASGIApp:
        """Keep the sweep away from a link until the answer has been sent."""

        async def hold(scope: Scope, receive: Receive, send: Send) -> None:
            link_id = scope["path_params"]["id"]
            self._in_use[link_id] += 1
            try:
                await app(scope, receive, send)
            finally:
                self._in_use[link_id] -= 1
                if not self._in_use[link_id]:
                    del self._in_use[link_id]

        return hold

    async def _serve(self, request: Request) -> Response:
        link_id, name = request.path_params["id"], request.path_params["name"]
        slot, link = await asyncio.to_thread(self._find, link_id, name)
        _check_token(request, link)
        if request.method == "PUT":
            return await _receive(request, slot, link)
        if link.max_bytes is not None:
            raise Refused(404, "This link only takes a file, it does not return it.")
        return FileResponse(slot / _CONTENT, filename=link.name)


def _not_a_symlink(path: str, flags: int) -> int:
    # The process that shares the directory is public: broken into, it could point at our secrets.
    return os.open(path, flags | os.O_NOFOLLOW)


def _read(slot: Path) -> _Link:
    return _Link.model_validate_json((slot / _RECORD).read_bytes())


def _iso(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def _check_token(request: Request, link: _Link) -> None:
    refused = 'Send the token of this link as the password, with any user name: curl -u "file:<token>"'
    scheme, _, encoded = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic":
        raise Refused(401, refused)
    try:
        _, _, password = base64.b64decode(encoded).partition(b":")
    except ValueError as exc:
        raise Refused(401, refused) from exc
    if not link.has_token(password):
        raise Refused(401, refused)


async def _receive(request: Request, slot: Path, link: _Link) -> Response:
    if link.max_bytes is None:
        raise Refused(404, "This link only returns a file, it does not take one.")
    taken = "This link has received its file already. Get a new one for another file."
    if (slot / _CONTENT).exists():
        raise Refused(409, taken)
    if int(request.headers.get("content-length", 0)) > link.max_bytes:
        raise too_large(link.max_bytes)
    # Each request writes its own part, so that two at once cannot mix.
    part = slot / f"{secrets.token_hex(8)}{_PART}"
    try:
        with part.open("xb") as file:
            writer = Writer(file, link.max_bytes)
            async for chunk in request.stream():
                await asyncio.to_thread(writer.write, chunk)
            await asyncio.to_thread(writer.sync)
        if link.expires_at <= time.time():
            raise Refused(404, "This link expired while the file was being sent. Get a new one.")
        try:
            # Unlike a rename, it fails if another request was first.
            (slot / _CONTENT).hardlink_to(part)
        except FileExistsError as exc:
            raise Refused(409, taken) from exc
    finally:
        part.unlink(missing_ok=True)
    return JSONResponse({"name": link.name} | writer.summary(), status_code=201)


async def _refuse(_: Request, exc: Exception) -> Response:
    assert isinstance(exc, Refused)
    # Makes a browser ask for the token.
    headers = {"WWW-Authenticate": 'Basic realm="files"'} if exc.status == 401 else None
    return PlainTextResponse(f"{exc}\n", exc.status, headers)


async def _drop(_: Request, __: Exception) -> Response:
    """The client is gone, so nobody reads this answer; without it the log has a traceback."""
    return PlainTextResponse("", 400)


async def _crash(_: Request, exc: Exception) -> Response:
    """Unlike an agent, a client of this public address is not told what has failed."""
    report_panic(f"mcp_plinth.links.app {type(exc).__name__}", exc)
    return PlainTextResponse("Internal Server Error", 500)
