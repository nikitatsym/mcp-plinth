import threading
from typing import Any

import httpx2
from pydantic_settings import BaseSettings

from mcp_plinth import APIError


class Settings(BaseSettings):
    demo_name: str = "own"
    demo_token: str = "good"
    demo_ci_url: str = ""


class DemoClient:
    """An in-memory backend, except for the builds, which live in a service of their own."""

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
