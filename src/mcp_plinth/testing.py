from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

from mcp.client import Client as MCPClient
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from .operation import Group
from .server import Client, Server


class Session:
    """Wraps an SDK client on any transport."""

    def __init__(self, client: MCPClient) -> None:
        self.client = client

    async def call(
        self, group: Group | str, operation: str, params: Mapping[str, Any] | None = None
    ) -> str:
        """The operation's result as text: data is JSON. A failed call raises `ToolError`."""
        name = group if isinstance(group, str) else group.name
        return await self.tool(name, {"operation": operation, "params": params or {}})

    async def tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> str:
        """Call a tool directly, such as a `ROOT` operation."""
        result = await self.client.call_tool(name, dict(arguments or {}))
        text = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
        if result.is_error:
            raise ToolError(text)
        return text


class _BoundClient[C: Client](MCPClient):
    """Binds the backend client anew for each call.

    An in-process server runs in the context of the caller, which may be another task or thread
    than the one that connected.
    """

    def __init__(self, server: Server[C], backend: C | None) -> None:
        super().__init__(server.build())
        self._backend_var = server.client_var
        self._backend = backend

    async def call_tool(self, *args: Any, **kwargs: Any) -> CallToolResult:
        token = self._backend_var.set(self._backend)
        try:
            return await super().call_tool(*args, **kwargs)
        finally:
            self._backend_var.reset(token)


@asynccontextmanager
async def connect[C: Client](server: Server[C], client: C | None = None) -> AsyncIterator[Session]:
    """Open an in-process MCP session whose calls use `client`, whatever task or thread makes them."""
    async with _BoundClient(server, client) as connection:
        yield Session(connection)
