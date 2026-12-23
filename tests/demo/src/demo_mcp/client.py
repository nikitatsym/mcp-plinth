import threading

from pydantic_settings import BaseSettings

from mcp_plinth import APIError


class Settings(BaseSettings):
    demo_name: str = "own"
    demo_token: str = "good"


class DemoClient:
    """An in-memory backend."""

    def __init__(self, *, settings: Settings) -> None:
        self.name = settings.demo_name
        self._token = settings.demo_token
        self.released = threading.Event()
        self.builds = {"quick": ["queued", "running", "success"], "stuck": ["running"]}

    def check(self) -> dict[str, str]:
        if self._token != "good":
            raise APIError(401, "GET", "/whoami", "unknown credential")
        return {"name": self.name}

    def request(self, method: str, path: str, sent: dict[str, object]) -> dict[str, object]:
        return {"backend": self.name, "method": method, "path": path, "sent": sent}

    def build_status(self, build_id: str) -> str:
        """The next status on every call; the last one stays."""
        statuses = self.builds[build_id]
        return statuses.pop(0) if len(statuses) > 1 else statuses[0]
