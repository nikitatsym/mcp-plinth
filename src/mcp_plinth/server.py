"""The server: a registry of operations, served as MCP tools for one or several clients."""

import argparse
import inspect
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Annotated, Any, Protocol
from weakref import WeakKeyDictionary

import pydantic_core
from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, ContentBlock, TextContent, Tool
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from .catalog import SCHEMA_HINT, Catalog
from .errors import EXPECTED, error_text
from .operation import ROOT, Group, Operation, bind, from_function, invoke, params_schema
from .waits import Waits, wait_operations


class Client(Protocol):
    def check(self) -> Any:
        """Make one cheap authenticated request; raise if the URL or the credential is bad."""


class ClientFactory[S, C](Protocol):
    def __call__(self, *, settings: S) -> C: ...


class Server[C: Client]:
    """Collects operations, then `build()`s the SDK server that answers for them."""

    def __init__[S](
        self, name: str, *, settings: Callable[[], S], client: ClientFactory[S, C]
    ) -> None:
        self.name = name
        self.client_var: ContextVar[C | None] = ContextVar(f"{name}_client", default=None)
        """The client of the current request. A host that serves several clients sets it."""
        self._new_client: Callable[[], C] = lambda: client(settings=settings())
        self._own_client: C | None = None
        self._groups: dict[str, Group] = {}
        self._operations: dict[str, Operation] = {}
        self._root: dict[str, Operation] = {}
        self._waits: WeakKeyDictionary[C, Waits] = WeakKeyDictionary()
        self._mcp: MCPServer[Any] | None = None

    def get_client(self) -> C:
        """The client bound to this request, or the server's own one, made from its settings."""
        if (bound := self.client_var.get()) is not None:
            return bound
        if self._own_client is None:
            self._own_client = self._new_client()
        return self._own_client

    @property
    def waits(self) -> Waits:
        """The waits of the current client. Other clients of this process do not see them."""
        client = self.get_client()
        if client not in self._waits:
            self._waits[client] = Waits()
        return self._waits[client]

    def group(self, name: str, doc: str) -> Group:
        """Add a group: one MCP tool for all operations registered in it.

        `doc` is the tool description. It names operations as `$OpName`, `$help` and `$schema`.
        """
        self._check_open(name)
        self._check_tool_name(name)
        self._groups[name] = group = Group(name, inspect.cleandoc(doc))
        return group

    def op[F: Callable[..., Any]](self, group: Group) -> Callable[[F], F]:
        """Register a function: `issue_get` becomes `IssueGet` in `group`, or a tool in `ROOT`."""

        def register(fn: F) -> F:
            self.add(from_function(fn, group))
            return fn

        return register

    def add(self, operation: Operation) -> None:
        """Register an operation built from any other source."""
        name, group = operation.name, operation.group
        self._check_open(name)
        if not operation.doc:
            raise RuntimeError(f"operation {name} has no description")
        params_schema(operation.params)  # refuses a model that a caller could not rely on
        if group is ROOT:
            self._check_tool_name(name)
            self._root[name] = operation
            return
        if self._groups.get(group.name) is not group:
            raise RuntimeError(f"operation {name}: {group.name} is not a group of this server")
        if name in self._operations or name in ("help", "schema"):
            raise RuntimeError(f"operation name {name} is already taken")
        self._operations[name] = operation

    def add_waits(self, group: Group) -> None:
        """Register WaitPoll, WaitCancel and WaitsList, which serve every wait of this server."""
        for operation in wait_operations(lambda: self.waits, group):
            self.add(operation)

    def build(self) -> MCPServer[Any]:
        """Close the registry and return the SDK server; a wrong group description raises here."""
        if self._mcp is None:
            tools = [_root_tool(operation) for operation in self._root.values()]
            tools += [
                _group_tool(group, Catalog(group, self._operations))
                for group in self._groups.values()
            ]
            self._mcp = _MCP(self.name, {tool.spec.name: tool for tool in tools})
        return self._mcp

    def parser(self) -> argparse.ArgumentParser:
        """Command line options common to all servers; add your own before parsing."""
        parser = argparse.ArgumentParser(
            prog=f"{self.name}-mcp",
            description=f"MCP server for {self.name}. Serves stdio unless --http is given.",
        )
        parser.add_argument(
            "--http",
            action="store_true",
            help="serve streamable HTTP at /mcp instead of stdio, for a gateway in front",
        )
        parser.add_argument("--host", default="127.0.0.1", help="bind address for --http")
        parser.add_argument("--port", type=int, default=8000, help="port for --http")
        return parser

    def run(self, args: argparse.Namespace) -> None:
        """Check the client, then serve. A bad credential raises before anything is served."""
        mcp = self.build()
        self.get_client().check()
        if not args.http:
            mcp.run("stdio")
            return
        # A gateway opens a session per call and forwards a Host the rebinding guard would refuse.
        mcp.run(
            "streamable-http",
            host=args.host,
            port=args.port,
            stateless_http=True,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )

    def main(self) -> None:
        """Entry point of a server without options of its own."""
        self.run(self.parser().parse_args())

    def _check_open(self, name: str) -> None:
        if self._mcp is not None:
            raise RuntimeError(f"{name} is added after build()")

    def _check_tool_name(self, name: str) -> None:
        if name in self._groups or name in self._root:
            raise RuntimeError(f"tool name {name} is already taken")


@dataclass(frozen=True, slots=True)
class _Tool:
    spec: Tool
    call: Callable[[dict[str, Any]], Awaitable[Any]]


class _GroupCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: str
    # Some MCP clients send a nested object as a JSON string.
    params: Annotated[
        dict[str, Any] | None,
        BeforeValidator(lambda v: pydantic_core.from_json(v) if isinstance(v, str) else v),
    ] = Field(None, description="Parameters of the operation.")


def _group_tool(group: Group, catalog: Catalog) -> _Tool:
    async def call(arguments: dict[str, Any]) -> Any:
        hint = "Parameters of the operation go inside 'params'."
        request = bind(group.name, _GroupCall, arguments, hint)
        operation = catalog.find(request["operation"])
        name, params = operation.name, request["params"] or {}
        return await invoke(
            operation.run, **bind(name, operation.params, params, SCHEMA_HINT.format(name))
        )

    schema = params_schema(_GroupCall)
    return _Tool(Tool(name=group.name, description=catalog.doc, input_schema=schema), call)


def _root_tool(operation: Operation) -> _Tool:
    async def call(arguments: dict[str, Any]) -> Any:
        hint = "The tool's input schema lists its parameters."
        return await invoke(
            operation.run, **bind(operation.name, operation.params, arguments, hint)
        )

    schema = params_schema(operation.params)
    return _Tool(Tool(name=operation.name, description=operation.doc, input_schema=schema), call)


class _MCP(MCPServer[Any]):
    """The SDK server, answering for the registry's tools itself.

    A tool registered through the SDK gets an argument model that ignores unknown arguments.
    """

    def __init__(self, name: str, tools: Mapping[str, _Tool]) -> None:
        super().__init__(name)
        self._registry = tools

    async def list_tools(self) -> list[Tool]:
        return [tool.spec for tool in self._registry.values()] + await super().list_tools()

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> Any:
        tool = self._registry.get(name)
        if tool is None:
            return await super().call_tool(name, arguments, context)
        try:
            return CallToolResult(content=[_content(await tool.call(arguments))])
        except EXPECTED as exc:
            raise ToolError(error_text(exc)) from exc
        except Exception as exc:
            raise UnexpectedToolError(f"Error executing tool {name}") from exc


def _content(result: Any) -> ContentBlock:
    """Text and content blocks as they are, data as one-line JSON."""
    if isinstance(result, ContentBlock):
        return result
    if isinstance(result, Image):
        return result.to_image_content()
    if isinstance(result, str):
        return TextContent(type="text", text=result)
    data = {"status": "ok"} if result is None else result
    return TextContent(type="text", text=pydantic_core.to_json(data).decode())
