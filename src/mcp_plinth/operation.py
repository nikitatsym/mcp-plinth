import asyncio
import functools
import inspect
import operator
import typing
from collections.abc import Callable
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
"""Use as a default to tell an omitted parameter from an explicit null."""


@dataclass(frozen=True, slots=True, eq=False)
class Group:
    """An MCP tool, created by `Server.group()`."""

    name: str
    doc: str


ROOT: Final = Group("root", "")
"""Each operation in this group is a separate MCP tool under its own name."""


@dataclass(frozen=True, slots=True)
class Operation:
    """`run` gets the validated parameters as keyword arguments, defaults included except `UNSET`.

    A blocking `run` is called in a worker thread, an async one on the event loop.
    """

    name: str
    group: Group
    doc: str
    params: type[BaseModel]
    run: Callable[..., Any]


def from_function(fn: Callable[..., Any], group: Group) -> Operation:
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

    The model reads JSON, because only then does strict Pydantic take a date or an enum in its
    JSON form.
    """
    try:
        validated = model.model_validate_json(to_json(raw), strict=True)
    except ValidationError as exc:
        lines = [f"Invalid params for {owner}:"]
        for error in exc.errors():
            where = ".".join(str(part) for part in error["loc"]) or "params"
            got = repr(error["input"])
            got = got if len(got) <= 80 else f"{got[:77]}..."
            lines.append(f"  - {where} - {error['msg']} (got {got})")
        raise ValueError("\n".join([*lines, hint])) from exc
    return {name: value for name, value in validated if value is not UNSET}


async def invoke(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Call `fn` off the event loop if it blocks; the thread inherits the request's client."""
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


@functools.cache
def params_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The JSON Schema of `model`, shared by all callers: do not change it."""
    schema = model.model_json_schema(schema_generator=_ParamsSchema)
    schema.pop("title", None)
    if schema["properties"].keys() != model.model_fields.keys():
        raise RuntimeError(f"{model.__name__}: a parameter with an alias would have two names")
    return schema
