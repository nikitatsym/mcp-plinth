import threading
from collections.abc import Iterator
from typing import Any

import httpx2
from pydantic_settings import BaseSettings

from mcp_plinth import APIError, InputFile


class Settings(BaseSettings):
    demo_name: str = "own"
    demo_token: str = "good"
    demo_ci_url: str = ""


class DemoClient:
    """Only builds and attachments use HTTP."""

    def __init__(self, *, settings: Settings) -> None:
        self.name = settings.demo_name
        self._token = settings.demo_token
        self._ci = httpx2.Client(base_url=settings.demo_ci_url)
        self.released = threading.Event()

    def check(self) -> dict[str, str]:
        if self._token != "good":
            raise APIError(401, "GET", "/whoami", "unknown credential")
        return {"name": self.name}

    def request(self, method: str, path: str, sent: dict[str, object]) -> dict[str, object]:
        return {"backend": self.name, "method": method, "path": path, "sent": sent}

    def build(self, build_id: str) -> dict[str, Any]:
        response = self._ci.get(f"/builds/{build_id}")
        if response.is_error:
            raise APIError(response.status_code, "GET", response.url.path, response.text)
        build: dict[str, Any] = response.json()
        return build

    def attach(self, file: InputFile) -> Any:
        return self._ci.put(f"/attachments/{file.name}", content=file.file).json()

    def attachment(self, name: str) -> Iterator[bytes]:
        with self._ci.stream("GET", f"/attachments/{name}") as response:
            yield from response.iter_bytes()
