"""The operation: a name, a group, a description, a parameter model and a callable."""

import asyncio
import functools
import inspect
import operator
import typing
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import Enum
from typing import Annotated, Any, Final, Never

from pydantic import BaseModel, ConfigDict, ValidationError, create_model
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaValue, NoDefault
from pydantic_core import core_schema, to_json


class Unset(Enum):
    """The type of `UNSET`: an enum, so that `value is not UNSET` narrows the type."""

    UNSET = "UNSET"

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "UNSET"

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Never:
        raise TypeError(
            "UNSET is a default for operation parameters, not a type for model fields; "
            "a nested model tells an omitted field by model_fields_set"
        )


UNSET: Final = Unset.UNSET
"""Default of a parameter the caller may omit: tells an omission from an explicit null."""


@dataclass(frozen=True, slots=True, eq=False)
class Group:
    """One MCP tool that dispatches to its operations. Create it with `Server.group()`."""

    name: str
    doc: str


ROOT: Final = Group("root", "")
"""The group of operations that are MCP tools of their own, under their own names."""


@dataclass(frozen=True, slots=True)
class Operation:
    """What the server needs to know about an operation, wherever it came from.

    `run` gets the validated parameters as keyword arguments. One that the caller omitted is
    passed with its default, or not passed at all if the default is `UNSET`. A blocking `run`
    is called in a worker thread, an async one on the event loop.
    """

    name: str
    group: Group
    doc: str
    params: type[BaseModel]
    run: Callable[..., Any]


def from_function(fn: Callable[..., Any], group: Group) -> Operation:
    """Describe a function by its name, docstring and signature."""
    source = inspect.unwrap(fn).__name__
    hints = typing.get_type_hints(fn, include_extras=True)
    fields: dict[str, Any] = {}
    for name, param in inspect.signature(fn).parameters.items():
        if param.kind not in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY):
            raise RuntimeError(f"{source}: a caller cannot be told what {param} accepts")
        if name not in hints:
            raise RuntimeError(f"{source}: parameter {name!r} has no type")
        fields[name] = (
            _without_unset(hints[name]),
            ... if param.default is param.empty else param.default,
        )
    name = source if group is ROOT else "".join(word.capitalize() for word in source.split("_"))
    params = create_model(f"{name}Params", __config__=ConfigDict(extra="forbid"), **fields)
    return Operation(name, group, inspect.getdoc(fn) or "", params, fn)


def _without_unset(hint: Any) -> Any:
    args = typing.get_args(hint)
    if typing.get_origin(hint) is Annotated:
        return Annotated[(_without_unset(args[0]), *hint.__metadata__)]
    if Unset in args:
        return functools.reduce(operator.or_, (arg for arg in args if arg is not Unset))
    return hint


def bind(owner: str, model: type[BaseModel], raw: dict[str, Any], hint: str) -> dict[str, Any]:
    """Validate `raw` against `model` and return the keyword arguments for the call.

    Types are strict at any depth. The model reads JSON, because only then does strict Pydantic
    take a date or an enum from a string, their one form there.
    """
    try:
        validated = model.model_validate_json(to_json(raw), strict=True)
    except ValidationError as exc:
        errors = [(error["loc"], error["msg"], error["input"]) for error in exc.errors()]
        raise ValueError(_refusal(owner, errors, hint)) from exc
    values = validated.model_dump(by_alias=True, exclude_unset=True, warnings=False)
    if errors := list(_misread_booleans(raw, values)):
        raise ValueError(_refusal(owner, errors, hint))
    return {name: value for name, value in validated if value is not UNSET}


type _Path = tuple[int | str, ...]


def _refusal(owner: str, errors: list[tuple[_Path, str, Any]], hint: str) -> str:
    lines = [f"Invalid params for {owner}:"]
    for path, message, value in errors:
        got = repr(value)
        got = got if len(got) <= 80 else f"{got[:77]}..."
        lines.append(f"  - {'.'.join(map(str, path)) or 'params'} - {message} (got {got})")
    return "\n".join([*lines, hint])


def _misread_booleans(raw: Any, value: Any, path: _Path = ()) -> Iterator[tuple[_Path, str, Any]]:
    """Where Pydantic took true for 1 or 0 for false: it compares a Literal and an enum by `==`."""
    if isinstance(value, Enum):
        value = value.value
    if isinstance(raw, dict) and isinstance(value, dict):
        for key, item in value.items():
            name = str(key.value if isinstance(key, Enum) else key)
            if name in raw:
                yield from _misread_booleans(raw[name], item, (*path, name))
    elif isinstance(raw, list) and isinstance(value, list | tuple):
        for index, (raw_item, item) in enumerate(zip(raw, value, strict=False)):
            yield from _misread_booleans(raw_item, item, (*path, index))
    elif isinstance(raw, list) and isinstance(value, set | frozenset):
        if {isinstance(item, bool) for item in raw} != {isinstance(item, bool) for item in value}:
            yield path, "Input should not mix up numbers with true and false", raw
    elif (
        isinstance(raw, int | float)
        and isinstance(value, int | float)
        and isinstance(raw, bool) != isinstance(value, bool)
    ):
        expected = "true or false" if isinstance(value, bool) else "a number"
        yield path, f"Input should be {expected}", raw


async def invoke(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Call `fn` without holding the event loop; a worker thread inherits the bound client."""
    if inspect.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    result = await asyncio.to_thread(fn, *args, **kwargs)
    return await result if inspect.isawaitable(result) else result


class _ParamsSchema(GenerateJsonSchema):
    """Refuses a model that would silently drop an unknown key, at any depth."""

    def field_title_should_be_set(self, schema: Any) -> bool:
        return False

    def get_default_value(self, schema: core_schema.WithDefaultSchema) -> Any:
        default = super().get_default_value(schema)
        return NoDefault if default is UNSET else default

    def model_schema(self, schema: core_schema.ModelSchema) -> JsonSchemaValue:
        return _closed(super().model_schema(schema), schema["cls"])

    def typed_dict_schema(self, schema: core_schema.TypedDictSchema) -> JsonSchemaValue:
        return _closed(super().typed_dict_schema(schema), schema.get("cls"))

    def dataclass_schema(self, schema: core_schema.DataclassSchema) -> JsonSchemaValue:
        return _closed(super().dataclass_schema(schema), schema["cls"])


def _closed(json_schema: JsonSchemaValue, cls: type[Any] | None) -> JsonSchemaValue:
    if "properties" in json_schema and "additionalProperties" not in json_schema:
        name = cls.__name__ if cls is not None else "a typed dict"
        raise RuntimeError(f"{name} drops unknown fields silently; configure it with extra='forbid'")
    return json_schema


def params_schema(model: type[BaseModel]) -> dict[str, Any]:
    schema = model.model_json_schema(schema_generator=_ParamsSchema)
    schema.pop("title", None)
    if schema["properties"].keys() != model.model_fields.keys():
        raise RuntimeError(f"{model.__name__}: a parameter with an alias would have two names")
    return schema
