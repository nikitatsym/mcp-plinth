import threading
from collections.abc import Iterator
from typing import Any

from pydantic_settings import BaseSettings

from mcp_plinth import APIClient, APIError, InputFile


class Settings(BaseSettings):
    demo_name: str = "own"
    demo_token: str = "good"
    demo_ci_url: str = ""


class DemoClient:
    """Only builds and attachments use HTTP."""

    def __init__(self, *, settings: Settings) -> None:
        self.name = settings.demo_name
        self._token = settings.demo_token
        self._ci = APIClient(base_url=settings.demo_ci_url)
        self.released = threading.Event()

    def check(self) -> dict[str, str]:
        if self._token != "good":
            raise APIError(401, "GET", "/whoami", "unknown credential")
        return {"name": self.name}

    def request(self, method: str, path: str, sent: dict[str, object]) -> dict[str, object]:
        return {"backend": self.name, "method": method, "path": path, "sent": sent}

    def build(self, build_id: str) -> Any:
        return self._ci.get(f"/builds/{build_id}")

    def attach(self, file: InputFile) -> Any:
        return self._ci.put(f"/attachments/{file.name}", content=file.file)

    def attachment(self, name: str) -> Iterator[bytes]:
        with self._ci.stream("GET", f"/attachments/{name}") as response:
            yield from response.iter_bytes()
