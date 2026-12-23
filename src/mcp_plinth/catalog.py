"""What a group tells its caller: the tool description, `help` and `schema`."""

import re
import string
import typing
from collections.abc import Iterable, Mapping
from typing import Annotated, Any, Literal, TypeAliasType, Union

from pydantic import BaseModel, ConfigDict, Field
from pydantic.fields import FieldInfo

from .operation import UNSET, Group, Operation, params_schema

SCHEMA_HINT = "Call operation='schema', params={{'op': {0!r}}} for the full JSON Schema."

# An example names an operation as "$Name", which is resolved, or as "<...>", which is generic.
_LITERAL_NAME = re.compile(r"""\boperation["']?\s*[=:]\s*["'](?![$<])""")


class HelpParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    search: str | None = Field(None, description="Substring of a name or a description.")


class SchemaParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: str | None = Field(None, description="Operation to describe; omit to list the names.")


class Catalog:
    """The operations of one group, with `help` and `schema` among them."""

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
        self.doc = self._render_doc()

    def find(self, name: str) -> Operation:
        operation = self._own.get(name) or self._meta.get(name)
        if operation is not None:
            return operation
        if name in self._everything:
            home = self._everything[name].group.name
            raise ValueError(
                f"{name!r} belongs to {home!r}, not {self._group.name!r}. "
                f"Call {home}(operation={name!r}, ...) instead."
            )
        raise ValueError(
            f"Unknown operation {name!r} in {self._group.name}. "
            "Use operation='help' to list or operation='schema' for details."
        )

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

    def _help(self, search: str | None) -> str:
        hint = SCHEMA_HINT.format("OpName")
        if not search:
            return f"{len(self._own)} operations available. {hint}\n{_render(self._own.values())}"
        found = [op for op in self._everything.values() if _matches(op, search.lower())]
        own = [op for op in found if op.group is self._group]
        elsewhere: dict[str, list[str]] = {}
        for op in found:
            if op.group is not self._group:
                elsewhere.setdefault(op.group.name, []).append(op.name)
        others = "; ".join(f"{group}: {', '.join(names)}" for group, names in elsewhere.items())
        if own:
            text = (
                f"{len(own)} of {len(self._own)} operations in {self._group.name} "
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
                "operations": list(self._own),
                "hint": "Pass params={'op': '<OpName>'} to get the full JSON Schema.",
            }
        operation = self.find(op)
        schema = params_schema(operation.params)
        schema.pop("description", None)  # of the model, not of the operation
        return {"description": operation.doc} | schema


def _matches(operation: Operation, needle: str) -> bool:
    name = operation.name.lower().replace("_", "")
    return needle.replace("_", "") in name or needle in operation.doc.lower()


def _render(operations: Iterable[Operation]) -> str:
    lines: list[str] = []
    for operation in operations:
        fields = operation.params.model_fields
        params = ", ".join(_param(name, field) for name, field in fields.items())
        head, _, body = operation.doc.partition("\n\n")
        lines.append(f"  {operation.name}({params}) - {' '.join(head.split())}")
        lines += [f"    {line}" if line else "" for line in body.rstrip().splitlines()]
        lines += [f"    {name}: {f.description}" for name, f in fields.items() if f.description]
    return "\n".join(lines)


def _param(name: str, field: FieldInfo) -> str:
    """`name: T` is required, `name?: T` may be omitted, `T|None` takes a null."""
    kind = _type(field.annotation)
    if field.is_required():
        return f"{name}: {kind}"
    if field.default_factory is not None or field.default is UNSET or field.default is None:
        return f"{name}?: {kind}"
    return f"{name}?: {kind}={field.default!r}"


def _type(hint: Any) -> str:
    if isinstance(hint, TypeAliasType) and typing.get_origin(hint.__value__) is Literal:
        hint = hint.__value__
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if hint is type(None):
        return "None"
    if hint is Any:
        return "any"
    if origin is Annotated:
        return _type(args[0])
    if origin is Literal:
        return "|".join(repr(arg) for arg in args)
    if origin is Union:
        return "|".join(_type(arg) for arg in args)
    if args and isinstance(origin, type):
        return f"{origin.__name__}[{', '.join(_type(arg) for arg in args)}]"
    return hint.__name__ if isinstance(hint, type) else str(hint)
