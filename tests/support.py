import contextlib
import gzip
import hashlib
import json
import os
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp

from mcp_plinth import FileLinks, Server


class Settings:
    pass


class Backend:
    def __init__(self, *, settings: Settings | None = None) -> None:
        self.calls: list[object] = []

    def check(self) -> None:
        pass


def new_server() -> Server[Backend]:
    return Server("bare", settings=Settings, client=Backend)


class CI:
    """Its build state survives restarts of the MCP server."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.url = ""
        self.status = "running"
        self.polls = 0

    def app(self) -> Starlette:
        async def build(request: Request) -> JSONResponse:
            self.polls += 1
            return JSONResponse({"id": request.path_params["id"], "status": self.status})

        async def attachment(request: Request) -> Response:
            path = self.folder / request.path_params["name"]
            if request.method == "GET":
                return FileResponse(path)
            digest = hashlib.sha256()
            with path.open("wb") as file:
                async for chunk in request.stream():
                    digest.update(chunk)
                    file.write(chunk)
            return JSONResponse({"name": path.name, "sha256": digest.hexdigest()})

        return Starlette(
            routes=[
                Route("/builds/{id}", build),
                Route("/attachments/{name}", attachment, methods=["GET", "PUT"]),
            ]
        )


class GlitchTip:
    """Keeps the events that it is sent."""

    def __init__(self) -> None:
        self.dsn = ""
        self.events: list[dict[str, Any]] = []

    def app(self) -> Starlette:
        async def envelope(request: Request) -> JSONResponse:
            body = await request.body()
            if request.headers.get("content-encoding") == "gzip":
                body = gzip.decompress(body)
            _, item, event = map(json.loads, body.splitlines())
            assert item["type"] == "event"
            self.events.append(event)
            return JSONResponse({})

        return Starlette(routes=[Route("/api/1/envelope/", envelope, methods=["POST"])])


def application(links: FileLinks) -> Starlette:
    """Serves only the files."""
    app = Starlette()
    links.serve_in(app)
    return app


def file_param(answer: Mapping[str, Any]) -> dict[str, Any]:
    """What to pass to an operation for the file of an `upload` or of another answer."""
    return {name: answer[name] for name in ("file", "token") if name in answer}


def eventually(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline, "waited for 30 seconds"
        time.sleep(0.01)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@contextlib.contextmanager
def running(
    command: Sequence[str], port: int, env: Mapping[str, str]
) -> Iterator[subprocess.Popen[bytes]]:
    """Run a server that listens on `port` in a process of its own."""
    process = subprocess.Popen(command, env=os.environ | env)

    def listens() -> bool:
        assert process.poll() is None, "the server exited"
        with socket.socket() as probe:
            return probe.connect_ex(("127.0.0.1", port)) == 0

    try:
        eventually(listens)
        yield process
    finally:
        process.terminate()
        process.wait()


@contextlib.contextmanager
def serving(app: ASGIApp) -> Iterator[str]:
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning"))
    thread = threading.Thread(target=server.run)
    thread.start()

    def started() -> bool:
        assert thread.is_alive(), "the app did not start"
        return server.started

    try:
        eventually(started)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join()
