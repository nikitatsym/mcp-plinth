import argparse
import inspect
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol

import pydantic_core
from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, ContentBlock, TextContent, Tool
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from tackbox_report import flush, report_panic

from .catalog import SCHEMA_HINT, Catalog
from .errors import error_text, is_refusal
from .files import LocalFiles, current_files, use_files
from .operation import (
    ROOT,
    Group,
    Operation,
    bind,
    call,
    from_function,
    params_schema,
    takes_files,
)
from .reports import report_crashes


class Client(Protocol):
    def check(self) -> Any:
        """Make one cheap authenticated request; raise if the URL or the credential is bad."""


class ClientFactory[S, C](Protocol):
    def __call__(self, *, settings: S) -> C: ...


class Server[C: Client]:
    """Register operations before calling `build()`."""

    def __init__[S](
        self, name: str, *, settings: Callable[[], S], client: ClientFactory[S, C]
    ) -> None:
        self.name = name
        self.client_var: ContextVar[C | None] = ContextVar(f"{name}_client", default=None)
        """A host that serves several instances sets this for each request."""
        self._new_client: Callable[[], C] = lambda: client(settings=settings())
        self._own_client: C | None = None
        self._groups: dict[str, Group] = {}
        self._operations: dict[str, Operation] = {}
        self._root: dict[str, Operation] = {}
        self._mcp: MCPServer[Any] | None = None

    def get_client(self) -> C:
        """Return the request's client, or the server's own one."""
        if (bound := self.client_var.get()) is not None:
            return bound
        if self._own_client is None:
            self._own_client = self._new_client()
        return self._own_client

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
        name, group = operation.name, operation.group
        self._check_open(name)
        if not operation.doc:
            raise RuntimeError(f"operation {name} has no description")
        params_schema(operation.params)  # rejects an unsafe model now, not on the first call
        if group is ROOT:
            if takes_files(operation.params):
                raise RuntimeError(f"operation {name} takes a file, so it must be in a group")
            self._check_tool_name(name)
            self._root[name] = operation
            return
        if self._groups.get(group.name) is not group:
            raise RuntimeError(f"operation {name}: {group.name} is not a group of this server")
        if name in self._operations or name in ("help", "schema"):
            raise RuntimeError(f"operation name {name} is already taken")
        self._operations[name] = operation

    def save_file(self, name: str, chunks: Iterable[bytes]) -> dict[str, Any]:
        """Hand a file to the caller: return the result as the answer of the operation, or in it.

        It blocks while `chunks` are read and written.
        """
        return current_files().save(name, chunks)

    @property
    def operations(self) -> tuple[Operation, ...]:
        """The operations registered so far, those in `ROOT` included."""
        return (*self._root.values(), *self._operations.values())

    def build(self) -> MCPServer[Any]:
        """Freeze the registry, validate group descriptions and return the SDK server."""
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
        """Check the client, then serve. Crashes are reported as `report_crashes` says."""
        report_crashes()
        mcp = self.build()
        self.get_client().check()
        if not args.http:
            use_files(LocalFiles())
            try:
                mcp.run("stdio")
            finally:
                # The process ends now, and a report is sent in the background.
                flush()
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
    resolve: Callable[[dict[str, Any]], tuple[Operation, dict[str, Any], str]]
    """The operation that the arguments ask for, its raw parameters and a hint for wrong ones."""


class _GroupCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: str
    # Not nullable: Claude Desktop hides the type of `X | None`, and the model then sends a string.
    params: dict[str, Any] = Field({}, description="Parameters of the operation.")


def _group_tool(group: Group, catalog: Catalog) -> _Tool:
    def resolve(arguments: dict[str, Any]) -> tuple[Operation, dict[str, Any], str]:
        hint = "Parameters of the operation go inside 'params'."
        request = bind(group.name, _GroupCall, arguments, hint)
        operation = catalog.find(request["operation"])
        return operation, request["params"], SCHEMA_HINT.format(operation.name)

    schema = params_schema(_GroupCall)
    return _Tool(Tool(name=group.name, description=catalog.doc, input_schema=schema), resolve)


def _root_tool(operation: Operation) -> _Tool:
    hint = "The tool's input schema lists its parameters."
    schema = params_schema(operation.params)
    spec = Tool(name=operation.name, description=operation.doc, input_schema=schema)
    return _Tool(spec, lambda arguments: (operation, arguments, hint))


class _MCP(MCPServer[Any]):
    """Dispatches itself, because the SDK's argument models ignore unknown arguments."""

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
        crashed = name
        try:
            operation, params, hint = tool.resolve(arguments)
            crashed = operation.name
            return CallToolResult(content=[_content(await call(operation, params, hint))])
        # check-skip: whatever fails, the caller is told, and what is not a refusal is reported
        except Exception as exc:  # noqa: BLE001
            if is_refusal(exc):
                # From this cause the SDK logs parameter names only: a value may be a token.
                wrong_params = isinstance(exc.__cause__, ValidationError)
                raise ToolError(error_text(exc)) from (exc.__cause__ if wrong_params else exc)
            report_panic(f"{self.name}.{crashed} {type(exc).__name__}", exc)
            text = TextContent(type="text", text=error_text(exc))
            return CallToolResult(content=[text], is_error=True)


def _content(result: Any) -> ContentBlock:
    if isinstance(result, ContentBlock):
        return result
    if isinstance(result, Image):
        return result.to_image_content()
    if isinstance(result, str):
        return TextContent(type="text", text=result)
    data = {"status": "ok"} if result is None else result
    return TextContent(type="text", text=pydantic_core.to_json(data).decode())
