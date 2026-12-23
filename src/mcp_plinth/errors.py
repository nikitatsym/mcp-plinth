"""What a caller learns about a failure, and what it never does."""

import re
from typing import Any

import httpx2
from mcp.server.mcpserver.exceptions import ToolError


class APIError(Exception):
    """An error answer of the backend, or a successful one that breaks its contract."""

    def __init__(self, status: int, method: str, path: str, body: Any) -> None:
        self.status = status
        self.method = method
        self.path = path
        self.body = body
        super().__init__(f"API {status} {method} {path}: {body}")


# Failures a caller can act on. Anything else is a crash, and its text stays in the server log.
EXPECTED: tuple[type[Exception], ...] = (ValueError, APIError, httpx2.HTTPError, ToolError)

# Keeps scheme, host, numeric port and path; user info, query and fragment go.
_URL = re.compile(
    r"""(?ix)
    ([a-z][a-z0-9+.-]*://)
    (?:[^\s/?\#'"<>]*@)?
    (\[[^\s\]/?\#'"<>]*\]|[^\s:/?\#'"<>]*)
    (:\d{1,5}(?![^\s/?\#'"<>]))?
    [^\s/?\#'"<>]*
    (/[^\s?\#'"<>]*)?
    (?:[?\#][^\s'"<>]*)?
    """
)
_RELATIVE_QUERY = re.compile(r"(/[^\s?,'\"<>]*)\?[^\s,'\"<>]*?(?=:?(?:[\s,'\"<>]|$))")
_AUTHORIZATION = re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer|basic|token)\s+[^\s,;]+")
_SECRET_VALUE = re.compile(
    r"""(?ix)
    (["']?(?:authorization|token|api[_-]?key|client[_-]?secret|access[_-]?secret|
    password|credential|dsn)["']?\s*[:=]\s*)
    (?:["'][^"']*["']|[^,\s}]+)
    """
)


def redact(text: str) -> str:
    """`text` without credentials and URL queries."""
    text = _URL.sub(r"\1\2\3\4", text)
    text = _RELATIVE_QUERY.sub(r"\1", text)
    text = _AUTHORIZATION.sub(r"\1<redacted>", text)
    return _SECRET_VALUE.sub(r"\1<redacted>", text)


def error_text(exc: Exception) -> str:
    """`exc` as the caller may see it: redacted, and only the type if it is a crash."""
    if isinstance(exc, httpx2.RequestError | httpx2.HTTPStatusError):
        cause = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        return redact(f"{_request_line(exc)} failed: {cause}")
    if isinstance(exc, EXPECTED):
        return redact(str(exc))
    return f"unexpected {type(exc).__name__}, see the server log"


def _request_line(exc: httpx2.HTTPError) -> str:
    try:
        request = exc.request
    except RuntimeError:
        # no-report: httpx2 raises this when the error was made without a request; the failure itself is reported
        return "request"
    return f"{request.method} {request.url.path}"
