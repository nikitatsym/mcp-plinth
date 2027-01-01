"""Synchronous HTTP client for MCP operations."""

import logging
import re
import time
from base64 import b64encode
from collections.abc import Container, Generator, Mapping
from contextlib import closing, contextmanager
from typing import Any, Never, overload

import httpx2
from mcp.server.mcpserver.exceptions import ToolError

from .errors import APIError

_log = logging.getLogger(__name__)

# Error bodies go to the agent and may include entire HTML pages.
_MAX_ERROR_BYTES = 16 * 1024

_JSON: dict[type[Any] | None, str] = {None: "JSON", dict: "a JSON object", list: "a JSON array"}


class APIClient:
    """Check HTTP status without retrying. By default, non-2xx responses raise `APIError`.

    `get`, `post`, `put`, `patch` and `delete` return decoded JSON or None for an empty body.
    Pass httpx2 options such as `params`, `json`, `files` and `timeout` by keyword.
    With `follow_redirects=True`, a redirect can repeat a write at the new address.
    """

    def __init__(
        self,
        *,
        base_url: str,
        headers: Mapping[str, str] | None = None,
        auth: tuple[str, str] | None = None,
        timeout: httpx2.Timeout | float | None = 30.0,
        transport: httpx2.BaseTransport | None = None,
    ) -> None:
        """Use `auth=(username, password)` for HTTP Basic authentication.

        The client sends these credentials and default headers only to the origin of
        `base_url` (scheme, host and port). This does not cover per-request credentials.
        """
        self._own_headers = set(httpx2.Headers(headers).items())
        if auth is not None:
            login = b64encode(":".join(auth).encode()).decode()
            self._own_headers.add(("authorization", f"Basic {login}"))
        self._http = httpx2.Client(
            base_url=base_url,
            headers=headers,
            auth=auth,
            timeout=timeout,
            transport=transport,
            event_hooks={"request": [self._withhold_headers]},
        )

    def close(self) -> None:
        """Close the connection pool and transport."""
        self._http.close()

    def get(self, path: str, **kwargs: Any) -> Any:
        return self._data("GET", path, kwargs)

    def post(self, path: str, **kwargs: Any) -> Any:
        return self._data("POST", path, kwargs)

    def put(self, path: str, **kwargs: Any) -> Any:
        return self._data("PUT", path, kwargs)

    def patch(self, path: str, **kwargs: Any) -> Any:
        return self._data("PATCH", path, kwargs)

    def delete(self, path: str, **kwargs: Any) -> Any:
        return self._data("DELETE", path, kwargs)

    def request(
        self, method: str, path: str, *, expect: Container[int] = (), **kwargs: Any
    ) -> httpx2.Response:
        """Return the full response, including status and headers.

        `expect` accepts additional statuses besides 2xx, e.g. `{404}` or `range(300, 400)`.
        """
        return self._send(method, path, expect, False, **kwargs)

    @contextmanager
    def stream(
        self, method: str, path: str, *, expect: Container[int] = (), **kwargs: Any
    ) -> Generator[httpx2.Response]:
        """Like `request`, but read the body with `iter_bytes()` inside the `with` block."""
        with closing(self._send(method, path, expect, True, **kwargs)) as response:
            yield response

    @overload
    def parse(self, response: httpx2.Response, kind: None = None) -> Any: ...
    @overload
    def parse[T](self, response: httpx2.Response, kind: type[T]) -> T: ...
    def parse(self, response: httpx2.Response, kind: type[Any] | None = None) -> Any:
        """Decode JSON or return None for an empty body.

        Pass `dict` to require an object or `list` to require an array. A type mismatch
        or invalid JSON raises `APIError`.
        """
        content = response.read()
        data = None
        if content:
            try:
                data = response.json()
            except ValueError as exc:
                found = response.headers.get("content-type", "no content type")
                raise self._unexpected(response, kind, f"{found}: {exc}") from exc
        if kind is not None and not isinstance(data, kind):
            got = type(data).__name__ if content else "an empty answer"
            raise self._unexpected(response, kind, got)
        return data

    def error(self, response: httpx2.Response, body: Any) -> APIError:
        """Build an `APIError` for the URL that answered, even after a redirect.

        Override this to explain service-specific errors.
        """
        address = _address(response.url)
        base = _address(self._http.base_url).removesuffix("/")
        path = address.removeprefix(base) if address.startswith(base + "/") else address
        return APIError(response.status_code, response.request.method, path, body)

    def _unexpected(self, response: httpx2.Response, kind: type[Any] | None, got: str) -> APIError:
        return self.error(response, f"expected {_JSON.get(kind, kind)}, got {got}")

    def _data(self, method: str, path: str, kwargs: dict[str, Any]) -> Any:
        if "expect" in kwargs:
            raise TypeError("expect is for request() and stream(): data alone do not tell the status")
        return self.parse(self.request(method, path, **kwargs))

    def _send(
        self,
        method: str,
        path: str,
        expect: Container[int],
        stream: bool,
        /,
        *,
        auth: Any = httpx2.USE_CLIENT_DEFAULT,
        follow_redirects: bool = False,
        **options: Any,
    ) -> httpx2.Response:
        try:
            request = self._http.build_request(method, path, **options)
        except httpx2.InvalidURL as exc:
            # The constructor already parsed `base_url`; only the request is invalid.
            raise ToolError(f"Nothing was sent, the params do not make a URL: {exc}") from exc
        started = time.perf_counter()
        try:
            response = self._http.send(
                request, stream=True, auth=auth, follow_redirects=follow_redirects
            )
            request = response.request  # A redirect may have changed the method and URL.
            returned = response.is_success or response.status_code in expect
            if returned and not stream:
                # `read` leaves the response open if decoder setup fails.
                with closing(response):
                    response.read()
        except httpx2.HTTPError as exc:
            # `exc.request` raises if the exception has no request.
            failed = getattr(exc, "_request", None) or request
            _log_request(logging.ERROR, failed, type(exc).__name__, started)
            raise
        status = response.status_code
        _log_request(_level(status), request, status, started)
        if returned:
            return response
        with closing(response):
            self._refuse(response)

    def _refuse(self, response: httpx2.Response) -> Never:
        if response.has_redirect_location:
            where = re.split(r"[?#]", response.headers["location"], maxsplit=1)[0]
            raise self.error(response, f"redirects to {where}")
        body = bytearray()
        end = ""
        try:
            for chunk in response.iter_bytes():
                room = _MAX_ERROR_BYTES - len(body)
                body += chunk[:room]
                if len(chunk) > room:
                    end = f"... (cut after {_MAX_ERROR_BYTES} bytes)"
                    break
        except httpx2.RequestError as exc:
            # A read error must not hide the HTTP status or the part of the body we got.
            end = f"... (the rest is lost: {type(exc).__name__}: {exc})"
            raise self.error(response, _text(response, body) + end) from exc
        raise self.error(response, _text(response, body) + end)

    def _withhold_headers(self, request: httpx2.Request) -> None:
        # httpx2 may keep Authorization on HTTPS upgrades and does not strip custom API keys.
        if request.url.origin == self._http.base_url.origin:
            return
        for name, value in self._own_headers:
            if request.headers.get(name) == value:
                del request.headers[name]


def _address(url: httpx2.URL) -> str:
    """Omit credentials, query and fragment from URLs in logs and errors."""
    return str(url.copy_with(userinfo=b"", query=None, fragment=None))


def _log_request(level: int, request: httpx2.Request, outcome: object, started: float) -> None:
    duration_ms = int((time.perf_counter() - started) * 1000)
    # Include the host because several MCP servers may share this log.
    _log.log(level, "%s %s %s %dms", request.method, _address(request.url), outcome, duration_ms)


def _level(status: int) -> int:
    if status >= 500:
        return logging.ERROR
    return logging.WARNING if status >= 300 else logging.INFO


def _text(response: httpx2.Response, body: bytearray) -> str:
    return body.decode(response.encoding or "utf-8", errors="replace")
