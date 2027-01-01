"""Common core for MCP servers."""

from mcp.server.mcpserver.exceptions import ToolError

from .brief import brief_max, brief_of, with_brief
from .client import APIClient
from .errors import APIError, error_text, redact
from .files import InputFile, LocalFiles, use_files
from .http import require_bearer_token
from .links import FileLinks
from .operation import ROOT, UNSET, Group, Operation, Unset
from .reports import report_crashes
from .server import Client, Server
from .waits import wait_until_done

__all__ = [
    "ROOT",
    "UNSET",
    "APIClient",
    "APIError",
    "Client",
    "FileLinks",
    "Group",
    "InputFile",
    "LocalFiles",
    "Operation",
    "Server",
    "ToolError",
    "Unset",
    "brief_max",
    "brief_of",
    "error_text",
    "redact",
    "report_crashes",
    "require_bearer_token",
    "use_files",
    "wait_until_done",
    "with_brief",
]
