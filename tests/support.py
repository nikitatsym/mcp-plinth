"""What several test modules need: a bare server and a way to serve an app over HTTP."""

import contextlib
import socket
import threading
import time
from collections.abc import Iterator

import uvicorn
from starlette.types import ASGIApp

from mcp_plinth import Server


class Settings:
    pass


class Backend:
    def __init__(self, *, settings: Settings | None = None) -> None:
        self.calls: list[object] = []

    def check(self) -> None:
        pass


def new_server() -> Server[Backend]:
    return Server("bare", settings=Settings, client=Backend)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@contextlib.contextmanager
def serving(app: ASGIApp) -> Iterator[str]:
    """Serve `app` from a thread and yield its base URL."""
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning"))
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        while not server.started:
            assert thread.is_alive(), "the app did not start"
            time.sleep(0.01)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join()
