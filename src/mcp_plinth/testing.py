"""Call operations the way an agent does: over an MCP session, naming the group."""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

from mcp.client import Client as MCPClient
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import TextContent

from .operation import Group
from .server import Client, Server


class Session:
    """An open MCP session. It works over any transport the SDK client was given."""

    def __init__(self, client: MCPClient) -> None:
        self.client = client

    async def call(
        self, group: Group | str, operation: str, params: Mapping[str, Any] | None = None
    ) -> str:
        """The operation's result as text: data is JSON. A failed call raises `ToolError`."""
        name = group if isinstance(group, str) else group.name
        return await self.tool(name, {"operation": operation, "params": params or {}})

    async def tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> str:
        """The same for a whole tool, such as one registered in `ROOT`."""
        result = await self.client.call_tool(name, dict(arguments or {}))
        text = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
        if result.is_error:
            raise ToolError(text)
        return text


@asynccontextmanager
async def connect[C: Client](server: Server[C], client: C | None = None) -> AsyncIterator[Session]:
    """Open a session with `server` in this process, bound to `client` as a host would bind it."""
    token = server.client_var.set(client)
    try:
        async with MCPClient(server.build()) as session:
            yield Session(session)
    finally:
        server.client_var.reset(token)
