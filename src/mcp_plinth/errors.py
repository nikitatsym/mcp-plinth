import re
import traceback
from typing import Any

import httpx2
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError


class APIError(Exception):
    """A backend error, or a successful response that violates the API contract.

    With a `status` of 300-599 it is a refusal of the service, with any other one a crash.
    """

    def __init__(self, status: int, method: str, path: str, body: Any) -> None:
        self.status = status
        self.method = method
        self.path = path
        self.body = body
        super().__init__(f"API {status} {method} {path}: {body}")


# The service cannot be reached or has broken off.
NO_ANSWER = (
    httpx2.TimeoutException,
    httpx2.NetworkError,
    httpx2.RemoteProtocolError,
    httpx2.ProxyError,
)

# A URL may contain an apostrophe or a comma, so these end it only together with a space, a mark
# that a URL encodes, or the end of the text.
_END = r"""(?='?[,:;)\]}]{0,3}(?:[\s"<>]|$))"""

# These start at run boundaries, to avoid quadratic scans of long texts without spaces.
# Scheme, host and numeric port stay; user info goes, as does a password without a host after it.
# The next URL of a list without spaces must be left to a match of its own.
_AUTHORITY = re.compile(
    rf"""(?ix)
    (?<![a-z0-9+.-])([0-9+.-]*+[a-z][a-z0-9+.-]*+://)
    (?:[^\s/?\#"<>]*@)?
    (\[[^\s\]/?\#'"<>]*\]|[^\s:/?\#'"<>]*)
    (:\d{{1,5}}(?=[/?\#]|','|{_END}))?
    [^\s/?\#"<>]*?(?=[/?\#]|','|{_END})
    """
)
_QUERY = re.compile(rf"""(?<![^\s?"<>])([^\s?/"<>]*+/[^\s?"<>]*+)\?[^\s"<>]*?{_END}""")
# Only in a whole URL: elsewhere `#` is the number of an issue.
_FRAGMENT = re.compile(rf"""(?<![^\s#"<>])(?=[^\s#"<>]*://)([^\s#"<>]*+)#[^\s"<>]*?{_END}""")
_AUTHORIZATION = re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer|basic|token)\s+[^\s,;]+")
# h11 quotes a header that it refuses, such as a token from the settings with a line break.
_HEADER_VALUE = re.compile(
    r"""(?i)(illegal header value )b?(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")"""
)
# Not `<token>`: it stands for a token in the hints about files.
_SECRET_VALUE = re.compile(
    r"""(?ix)
    (["']?(?:authorization|token|api[_-]?key|client[_-]?secret|access[_-]?secret|
    password|credential|dsn)["']?[^\S\n]*[:=][^\S\n]*)
    (?!["']?<token>)(?:"[^"\n]*"|'[^'\n]*'|[^,\s}]+)
    """
)


def redact(text: str) -> str:
    """`text` without URL queries and what looks like a credential, such as `token: ...`."""
    text = _AUTHORITY.sub(r"\1\2\3", text)
    text = _QUERY.sub(r"\1", text)
    text = _FRAGMENT.sub(r"\1", text)
    text = _HEADER_VALUE.sub(r"\1<redacted>", text)
    text = _AUTHORIZATION.sub(r"\1<redacted>", text)
    return _SECRET_VALUE.sub(r"\1<redacted>", text)


def error_status(exc: Exception) -> int | None:
    """The HTTP status that the service has answered with."""
    if isinstance(exc, APIError):
        return exc.status
    return exc.response.status_code if isinstance(exc, httpx2.HTTPStatusError) else None


def is_refusal(exc: Exception) -> bool:
    """Whether the call was refused, by the server or the service, rather than broken by a bug.

    The server refuses with `ToolError`, the service with an HTTP error or redirect, or no answer.
    """
    if isinstance(exc, ToolError):
        return not isinstance(exc, UnexpectedToolError)
    status = error_status(exc)
    return isinstance(exc, NO_ANSWER) if status is None else 300 <= status < 600


def error_text(exc: Exception) -> str:
    """What the caller reads: the message of a refusal, the traceback of a crash; both redacted."""
    if not is_refusal(exc):
        return redact("".join(traceback.format_exception(exc)).rstrip())
    if isinstance(exc, httpx2.HTTPError):
        cause = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        return redact(f"{_request_line(exc)} failed: {cause}")
    return redact(str(exc))


def _request_line(exc: httpx2.HTTPError) -> str:
    try:
        request = exc.request
    except RuntimeError:
        # no-report: httpx2 raises this when the error was made without a request; the failure itself is reported
        return "request"
    return f"{request.method} {request.url.path}"
