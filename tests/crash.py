"""Actions of a process that dies halfway."""

import multiprocessing
import os
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import anyio
import httpx2
from support import application

from mcp_plinth import FileLinks

_PIECE = "crash.piece"
_DIED = 9

# Imports once, then forks for each run.
_fork = multiprocessing.get_context("forkserver")
_fork.set_forkserver_preload([__name__])


def dies(step: int, directory: Path, action: Callable[..., None], *args: str) -> bool:
    """Run `action` in a process that dies right before the given step, if it gets that far.

    A step is a call to the file system that touches the directory, or the next piece of a file.
    """
    process = _fork.Process(target=_run, args=(step, str(directory), action, args))
    process.start()
    process.join(30)
    assert process.exitcode in (0, _DIED)
    return process.exitcode == _DIED


def _run(step: int, directory: str, action: Callable[..., None], args: tuple[str, ...]) -> None:
    links = FileLinks(Path(directory), "https://files.example")
    left = step

    def count(event: str, details: tuple[Any, ...]) -> None:
        nonlocal left
        if event == _PIECE or any(directory in str(detail) for detail in details):
            if left == 0:
                os._exit(_DIED)
            left -= 1

    sys.addaudithook(count)
    action(links, *args)


def _pieces() -> Iterator[bytes]:
    for piece in (b"one, ", b"two"):
        sys.audit(_PIECE)
        yield piece


def upload(links: FileLinks) -> None:
    links.upload("a.txt")


def save(links: FileLinks) -> None:
    links.save("a.txt", _pieces())


def receive(links: FileLinks, url: str, token: str) -> None:
    async def body() -> AsyncIterator[bytes]:
        for piece in _pieces():
            yield piece

    async def put() -> None:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(application(links))) as http:
            answer = await http.put(url, auth=("file", token), content=body())
        assert answer.status_code == 201, answer.text

    anyio.run(put)
