"""Files behind a gateway: the caller sends and fetches them over HTTP, by links from the tools.

Each link has a subdirectory with its record and, once the file is complete, the content.
"""

import asyncio
import base64
import io
import os
import re
import secrets
import shutil
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import quote, unquote

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send
from tackbox_report import report_error, report_panic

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


class _Space:
    """What all files take together, the unfinished ones included. Many threads write them."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._used = 0
        self._lock = Lock()

    def check(self, size: int) -> None:
        if self._used + size > self._limit:
            raise Refused(
                507,
                f"There is no room for this file: all files together may take {self._limit} bytes. "
                "Each is removed when its link expires, so try again later.",
            )

    def add(self, size: int) -> None:
        """Count a file that is there already, even over the limit."""
        with self._lock:
            self._used += size

    @contextmanager
    def for_a_file(self) -> Iterator[Callable[[int], None]]:
        """Gives a function that takes space for a piece. If the file fails, all is free again."""
        taken = 0

        def take(size: int) -> None:
            nonlocal taken
            with self._lock:
                self.check(size)
                self._used += size
            taken += size

        with ExitStack() as on_failure:
            on_failure.callback(lambda: self.free(taken))
            yield take
            on_failure.pop_all()

    def free(self, size: int) -> None:
        with self._lock:
            self._used -= size


class _HeldFile(io.BufferedReader):
    """Keeps its link in use until it is closed."""

    def __init__(self, raw: io.FileIO, hold: ExitStack) -> None:
        self._hold = hold
        super().__init__(raw)

    def close(self) -> None:
        with self._hold:
            super().close()


class FileLinks:
    """Pass it to `use_files`, and serve the files with `serve_in`, in the same process.

    `directory` is for this object alone: what a crash has left unfinished there is removed now.
    `base_url` is the public origin of the application that serves the files.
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
        self,
        directory: Path,
        base_url: str,
        *,
        ttl: int = 3600,
        max_bytes: int = 2 * 1024**3,
        max_total_bytes: int = 20 * 1024**3,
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
        self._in_use_lock = Lock()
        self._space = _Space(max_total_bytes)
        for slot in self._slots():
            self._recover(slot)

    def upload(self, name: str) -> dict[str, Any]:
        """Get a link for sending one file.

        Send it with curl --fail-with-body -u "file:<token>" -T report.pdf "<file>" and, if it
        succeeds, pass {"file": "<file>", "token": "<token>"} as the file parameter of an operation.
        """
        check_name(name)
        with self._new_slot() as slot:
            link = self._issue(slot, name, self._max_bytes)
        return {
            "file": self._url(slot, link),
            "token": link.token,
            "max_bytes": link.max_bytes,
            "expires_at": _iso(link.expires_at),
            "hint": f"Run {_SEND} and, if it succeeds, pass {_PASS} as the file parameter.",
        }

    def save(self, name: str, chunks: Iterable[bytes]) -> dict[str, Any]:
        with self._space.for_a_file() as take, self._new_slot() as slot:
            with (slot / _CONTENT).open("xb") as file:
                writer = Writer(file, self._max_bytes)
                for chunk in chunks:
                    take(len(chunk))
                    writer.write(chunk)
                writer.sync()
            link = self._issue(slot, safe_name(name), None)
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
        with ExitStack() as hold:
            hold.enter_context(self._using(link_id))
            slot, link = self._find(link_id, unquote(name))
            if not link.has_token(token.encode()):
                raise ToolError(f"This is not the token of this link. {self.takes}")
            try:
                raw = io.FileIO(slot / _CONTENT)
            except FileNotFoundError as exc:
                raise ToolError(f"No file has been sent to this link yet. {self.takes}") from exc
            file = _HeldFile(raw, hold.pop_all())
        return InputFile(link.name, os.fstat(file.fileno()).st_size, file)

    def serve_in(self, app: Starlette) -> None:
        """Serve the files at `/files/` of `app`, and remove the expired ones while it runs.

        `app` is the one that the server runs: a mounted application has no lifespan.
        """
        files = Starlette(
            routes=[
                Route(
                    "/{id}/{name}",
                    self._serve,
                    methods=["GET", "PUT"],
                    middleware=[Middleware(self._holding)],
                )
            ],
            exception_handlers={Refused: _refuse, ClientDisconnect: _drop, Exception: _crash},
        )
        # Before the routes of `app`, one of which may match every path.
        app.router.routes.insert(0, Mount("/files", files))
        inner = app.router.lifespan_context

        @asynccontextmanager
        async def lifespan(app: Starlette) -> AsyncIterator[Any]:
            async with self._sweeping(), inner(app) as state:
                yield state

        app.router.lifespan_context = lifespan

    def sweep(self) -> None:
        """Remove the links that have expired, except those that are in use."""
        for slot in self._slots():
            try:
                # In this order: a user marks the link first and checks the deadline after that.
                if self._is_over(slot) and slot.name not in self._in_use:
                    self._remove(slot)
            except (OSError, ValueError) as exc:
                # One bad link must not keep the others.
                tags = {"link": slot.name}
                report_error("a file link cannot be removed", exc, tags, "files.remove-link")

    def _slots(self) -> Iterator[Path]:
        return (path for path in self._directory.iterdir() if _ID.fullmatch(path.name))

    def _recover(self, slot: Path) -> None:
        """Keep what a stopped process has finished: links, and the files that they have."""
        if not (slot / _RECORD).exists():
            shutil.rmtree(slot)
            return
        for part in slot.glob(f"*{_PART}"):
            part.unlink()
        self._space.add(_size(slot / _CONTENT))

    def _remove(self, slot: Path) -> None:
        # The file goes first: if the rest fails and is tried again, it must not be counted twice.
        content = slot / _CONTENT
        size = _size(content)
        content.unlink(missing_ok=True)
        self._space.free(size)
        shutil.rmtree(slot)

    @contextmanager
    def _new_slot(self) -> Iterator[Path]:
        """Removed if the link cannot be made: without a record, the sweep would leave it."""
        slot = self._directory / secrets.token_hex(16)
        slot.mkdir(mode=0o700)
        with ExitStack() as on_failure:
            on_failure.callback(shutil.rmtree, slot)
            yield slot
            on_failure.pop_all()

    def _issue(self, slot: Path, name: str, max_bytes: int | None) -> _Link:
        link = _Link(
            name=name,
            token=secrets.token_urlsafe(24),
            expires_at=int(time.time()) + self._ttl,
            max_bytes=max_bytes,
        )
        # Appears whole or not at all, whenever the process dies.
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
        # Without a record, the link is still being made.
        return (slot / _RECORD).exists() and _read(slot).expires_at <= time.time()

    @asynccontextmanager
    async def _sweeping(self) -> AsyncIterator[None]:
        async def sweep_regularly() -> None:
            while True:
                try:
                    await asyncio.to_thread(self.sweep)
                # check-skip: a failed sweep is reported and must not end the loop, nothing else frees the disk
                except Exception as exc:  # noqa: BLE001
                    report_panic("mcp_plinth.links.sweep", exc)
                await asyncio.sleep(_SWEEP_INTERVAL)

        task = asyncio.create_task(sweep_regularly())
        try:
            yield
        finally:
            task.cancel()

    @contextmanager
    def _using(self, link_id: str) -> Iterator[None]:
        """Keep the sweep away from a link, on the event loop and in the threads of operations."""
        with self._in_use_lock:
            self._in_use[link_id] += 1
        try:
            yield
        finally:
            with self._in_use_lock:
                self._in_use[link_id] -= 1
                if not self._in_use[link_id]:
                    del self._in_use[link_id]

    def _holding(self, app: ASGIApp) -> ASGIApp:
        async def hold(scope: Scope, receive: Receive, send: Send) -> None:
            with self._using(scope["path_params"]["id"]):
                await app(scope, receive, send)

        return hold

    async def _serve(self, request: Request) -> Response:
        link_id, name = request.path_params["id"], request.path_params["name"]
        slot, link = await asyncio.to_thread(self._find, link_id, name)
        _check_token(request, link)
        if request.method == "PUT":
            return await self._receive(request, slot, link)
        if link.max_bytes is not None:
            raise Refused(404, "This link only takes a file, it does not return it.")
        return FileResponse(slot / _CONTENT, filename=link.name)

    async def _receive(self, request: Request, slot: Path, link: _Link) -> Response:
        if link.max_bytes is None:
            raise Refused(404, "This link only returns a file, it does not take one.")
        taken = "This link has received its file already. Get a new one for another file."
        if (slot / _CONTENT).exists():
            raise Refused(409, taken)
        declared = int(request.headers.get("content-length", 0))
        if declared > link.max_bytes:
            raise too_large(link.max_bytes)
        self._space.check(declared)
        # Each request writes its own part, so that two at once cannot mix.
        part = slot / f"{secrets.token_hex(8)}{_PART}"
        with self._space.for_a_file() as take, ExitStack() as cleanup:
            cleanup.callback(part.unlink, missing_ok=True)
            with part.open("xb") as file:
                writer = Writer(file, link.max_bytes)
                async for chunk in request.stream():
                    take(len(chunk))
                    await asyncio.to_thread(writer.write, chunk)
                await asyncio.to_thread(writer.sync)
            if link.expires_at <= time.time():
                raise Refused(404, "This link expired while the file was being sent. Get a new one.")
            try:
                # Unlike a rename, it fails if another request was first.
                (slot / _CONTENT).hardlink_to(part)
            except FileExistsError as exc:
                raise Refused(409, taken) from exc
        return JSONResponse({"name": link.name} | writer.summary(), status_code=201)


def _size(path: Path) -> int:
    return path.stat().st_size if path.exists() else 0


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
