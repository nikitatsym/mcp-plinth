import inspect
import re
import string
from collections.abc import Iterable, Mapping
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field

from .files import NAME_RULE, TakesUploads, current_files
from .operation import Group, Operation, params_schema, shown_schema, takes_files

SCHEMA_HINT = "Call operation='schema', params={{'op': {0!r}}} for the full JSON Schema."
_SEARCH_HINT = "Call operation='help', params={'search': '<OpName>'} for the parameters."

# Examples use "$Name" for a checked reference or "<...>" for a placeholder.
_LITERAL_NAME = re.compile(r"""\boperation["']?\s*[=:]\s*["'](?![$<])""")


class HelpParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    search: str | None = Field(
        None,
        description="Substring of a name or a description; what it finds is shown with parameters.",
    )


class SchemaParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: str | None = Field(None, description="Operation to describe; omit to list the names.")


class UploadParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(description=NAME_RULE)


class Catalog:
    def __init__(self, group: Group, everything: Mapping[str, Operation]) -> None:
        self._group = group
        self._everything = everything
        self._own = {name: op for name, op in everything.items() if op.group is group}
        if not self._own:
            raise RuntimeError(f"group {group.name} has no operations")
        self._meta = {
            "help": Operation("help", group, "List operations.", HelpParams, self._help),
            "schema": Operation("schema", group, "Describe one.", SchemaParams, self._schema),
        }
        self._file_groups = {op.group for op in everything.values() if takes_files(op.params)}
        if group in self._file_groups and "upload" in self._own:
            raise RuntimeError(f"{group.name} takes files, so the operation name upload is taken")
        self.doc = self._render_doc()
        self._check_type_names()

    def find(self, name: str) -> Operation:
        operation = self._listed().get(name) or self._meta.get(name)
        if operation is not None:
            return operation
        if name in self._everything:
            home = self._everything[name].group.name
            raise ToolError(
                f"{name!r} belongs to {home!r}, not {self._group.name!r}. "
                f"Call {home}(operation={name!r}, ...) instead."
            )
        raise ToolError(
            f"Unknown operation {name!r} in {self._group.name}. "
            "Use operation='help' to list or operation='schema' for details."
        )

    def _uploads(self) -> list[Operation]:
        """The `upload` of each group that takes files, if the caller must send them first."""
        files = current_files()
        if not isinstance(files, TakesUploads):
            return []
        doc = inspect.getdoc(files.upload) or ""
        return [
            Operation("upload", group, doc, UploadParams, files.upload)
            for group in self._file_groups
        ]

    def _listed(self) -> dict[str, Operation]:
        return self._own | {op.name: op for op in self._uploads() if op.group is self._group}

    def _render_doc(self) -> str:
        group = self._group
        own = "|".join(re.escape(name) for name in self._own)
        if _LITERAL_NAME.search(group.doc) or re.search(rf"(?<![$\w{{])({own})\b", group.doc):
            raise RuntimeError(f"{group.name} doc hardcodes an operation name; use the $OpName form")
        names = {name: name for name in (*self._own, *self._meta)}
        try:
            return string.Template(group.doc).substitute(names)
        except (KeyError, ValueError) as exc:
            raise RuntimeError(f"{group.name} doc has an unknown placeholder: {exc}") from exc

    def _check_type_names(self) -> None:
        """Help describes each type once, so a name must not stand for two of them."""
        seen: dict[str, Any] = {}
        for operation in self._own.values():
            for name, schema in _types(operation).items():
                if seen.setdefault(name, schema) != schema:
                    raise RuntimeError(
                        f"{self._group.name} has two different types named {name}; rename one"
                    )

    def _help(self, search: str | None) -> str:
        listed = self._listed()
        if not search:
            lines = [f"  {op.name} - {_summary(op)}" for op in listed.values()]
            return "\n".join([f"{len(listed)} operations available. {_SEARCH_HINT}", *lines])
        everything = (*self._everything.values(), *self._uploads())
        found = [op for op in everything if _matches(op, search.lower())]
        own = [op for op in found if op.group is self._group]
        elsewhere: dict[str, list[str]] = {}
        for op in found:
            if op.group is not self._group:
                elsewhere.setdefault(op.group.name, []).append(op.name)
        others = "; ".join(f"{group}: {', '.join(names)}" for group, names in elsewhere.items())
        if own:
            hint = SCHEMA_HINT.format(own[0].name if len(own) == 1 else "<OpName>")
            text = (
                f"{len(own)} of {len(listed)} operations in {self._group.name} "
                f"matching {search!r}. {hint}\n{_render(own)}"
            )
            return f"{text}\n\nAlso matching in other groups: {others}" if others else text
        text = f"No operations in {self._group.name} matching {search!r}."
        if others:
            return f"{text} Found in other groups: {others}"
        return f"{text} Call operation='help' without params to list all."

    def _schema(self, op: str | None) -> dict[str, Any]:
        if op is None:
            return {
                "operations": list(self._listed()),
                "hint": SCHEMA_HINT.format("<OpName>"),
            }
        operation = self.find(op)
        schema = shown_schema(operation.params)
        of_model = "description"
        return {"description": operation.doc} | {k: v for k, v in schema.items() if k != of_model}


def _matches(operation: Operation, needle: str) -> bool:
    name = operation.name.lower().replace("_", "")
    return needle.replace("_", "") in name or needle in operation.doc.lower()


def _summary(operation: Operation) -> str:
    return " ".join(operation.doc.partition("\n\n")[0].split())


def _types(operation: Operation) -> dict[str, Any]:
    """The named types inside the parameters, except lists of values: those are shown in place."""
    named = shown_schema(operation.params).get("$defs", {})
    return {name: schema for name, schema in named.items() if _values(schema) is None}


def _render(operations: Iterable[Operation]) -> str:
    lines: list[str] = []
    types: list[str] = []
    described: set[str] = set()
    for operation in operations:
        schema = params_schema(operation.params)
        lines.append(f"  {operation.name}({_fields(schema, schema)}) - {_summary(operation)}")
        body = operation.doc.partition("\n\n")[2]
        lines += [f"    {line}" if line else "" for line in body.rstrip().splitlines()]
        lines += _field_docs(schema)
        for name, nested in _types(operation).items():
            if name in described:
                continue
            described.add(name)
            is_object = "properties" in nested
            text = f"{{{_fields(nested, schema)}}}" if is_object else _type(nested, schema)
            about = " ".join(nested.get("description", "").split())
            types.append(f"  {name}: {text}{f' - {about}' if about else ''}")
            types += _field_docs(nested)
    if types:
        lines += ["", "Types:", *types]
    return "\n".join(lines)


def _field_docs(schema: Mapping[str, Any]) -> list[str]:
    fields = schema.get("properties", {}).items()
    return [f"    {name}: {f['description']}" for name, f in fields if "description" in f]


def _fields(schema: Mapping[str, Any], root: Mapping[str, Any]) -> str:
    """`name: T` is required, `name?: T` may be omitted, `T|None` takes a null."""
    required = schema.get("required", ())
    shown = []
    for name, field in schema["properties"].items():
        default = field.get("default")
        shown.append(
            f"{name}{'' if name in required else '?'}: {_type(field, root)}"
            f"{'' if default is None else f'={default!r}'}"
        )
    return ", ".join(shown)


_SCALARS = {"string": "str", "integer": "int", "number": "float", "boolean": "bool", "null": "None"}


def _values(schema: Mapping[str, Any]) -> list[Any] | None:
    return [schema["const"]] if "const" in schema else schema.get("enum")


def _type(schema: Mapping[str, Any], root: Mapping[str, Any]) -> str:
    """The short form of a JSON Schema; `root` holds the types that it refers to."""
    if "$ref" in schema:
        name = schema["$ref"].rpartition("/")[2]
        target = root["$defs"][name]
        return name if _values(target) is None else _type(target, root)
    if (values := _values(schema)) is not None:
        return "|".join(repr(value) for value in values)
    if options := schema.get("anyOf") or schema.get("oneOf"):
        return "|".join(_type(option, root) for option in options)
    kind = schema.get("type")
    if kind == "array":
        if "prefixItems" in schema:
            return f"tuple[{', '.join(_type(item, root) for item in schema['prefixItems'])}]"
        item = _type(schema.get("items", {}), root)
        return "list" if item == "any" else f"list[{item}]"
    if kind == "object":
        value = schema.get("additionalProperties")
        return f"dict[str, {_type(value, root)}]" if isinstance(value, dict) else "dict"
    if kind == "string" and "format" in schema:
        return "datetime" if schema["format"] == "date-time" else str(schema["format"])
    return _SCALARS.get(str(kind), "any")
