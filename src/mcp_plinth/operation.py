import asyncio
import functools
import inspect
import operator
import typing
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import ExitStack
from dataclasses import dataclass
from enum import Enum
from typing import Annotated, Any, Final, Never

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, ValidationError, create_model
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaValue, NoDefault
from pydantic_core import InitErrorDetails, PydanticCustomError, core_schema, to_json

from .files import FILE_SCHEMA, file_schema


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


def _inner(got: Any, name: str) -> Any:
    """What the object `got` has for `name` in the input, which may be the alias of a field."""
    if isinstance(got, dict):
        return got.get(name)
    fields = getattr(type(got), "__pydantic_fields__", {})
    field = next((f for f, info in fields.items() if info.validation_alias == name), name)
    return getattr(got, field, None)


def _plain(got: Any) -> Any:
    return got.value if isinstance(got, Enum) else got


def _confused(sent: Any, got: Any, path: tuple[str | int, ...] = ()) -> Iterator[InitErrorDetails]:
    """Errors for each true that was taken for 1, or 0 for false, and the other way round.

    Pydantic finds the value of a `Literal` or an enum with `==`, in strict mode too.
    """
    if isinstance(sent, dict):
        for name, value in sent.items():
            yield from _confused(value, _inner(got, name), (*path, name))
    elif isinstance(sent, list) and isinstance(got, list | tuple):
        for index, (value, inner) in enumerate(zip(sent, got, strict=False)):
            yield from _confused(value, inner, (*path, index))
    elif isinstance(sent, list) and isinstance(got, set | frozenset):
        # A set has no order, so its items are found by value. Only 0 and 1 can be confused.
        doubtful = {value: value for item in got if (value := _plain(item)) in (0, 1)}
        for index, value in enumerate(sent):
            if value in (0, 1):
                yield from _confused(value, doubtful.get(value), (*path, index))
    else:
        taken = _plain(got)
        if sent == taken and isinstance(sent, bool) is not isinstance(taken, bool):
            is_bool = isinstance(sent, bool)
            wanted = "a number, not true or false" if is_bool else "true or false, not a number"
            error = PydanticCustomError("bool_or_number", f"Input should be {wanted}")
            yield InitErrorDetails(type=error, loc=path, input=sent)


def bind(
    owner: str,
    model: type[BaseModel],
    raw: dict[str, Any],
    hint: str,
    opened: ExitStack | None = None,
) -> dict[str, Any]:
    """Validate `raw` against `model` and return the keyword arguments for the call.

    The model reads JSON, because only then does strict Pydantic take a date or an enum in its
    JSON form. The files among the values are left to `opened` to close, also if validation fails.
    """
    try:
        validated = model.model_validate_json(to_json(raw), strict=True, context=opened)
        if errors := list(_confused(raw, validated)):
            raise ValidationError.from_exception_data(model.__name__, errors)
    except ValidationError as exc:
        lines = [f"Invalid params for {owner}:"]
        for error in exc.errors():
            where = ".".join(str(part) for part in error["loc"]) or "params"
            line = f"  - {where} - {error['msg']}"
            # For a missing field the input is the object around it, and a sibling may be a secret.
            if not isinstance(error["input"], dict):
                got = repr(error["input"])
                line += f" (got {got if len(got) <= 80 else f'{got[:77]}...'})"
            lines.append(line)
        raise ToolError("\n".join([*lines, hint])) from exc
    return {name: value for name, value in validated if value is not UNSET}


async def call(operation: Operation, raw: dict[str, Any], hint: str) -> Any:
    if not takes_files(operation.params):
        return await invoke(operation.run, **bind(operation.name, operation.params, raw, hint))
    for_the_loop: Future[ExitStack] = Future()
    try:
        result = await asyncio.to_thread(_call_with_files, operation, raw, hint, for_the_loop)
        return await result if inspect.isawaitable(result) else result
    finally:
        if for_the_loop.done():
            for_the_loop.result().close()
        else:
            # A cancelled call may get here before the thread has opened the files: it closes them
            # then. Not the way for the others: an error in a callback is only logged.
            for_the_loop.add_done_callback(lambda opened: opened.result().close())


def _call_with_files(
    operation: Operation, raw: dict[str, Any], hint: str, for_the_loop: Future[ExitStack]
) -> Any:
    """Open the files, call the operation and close them, all in one worker thread.

    Cancelling the call does not stop the thread, so only the thread knows when it is done with
    the files. Those of an async operation go to `for_the_loop`.
    """
    with ExitStack() as opened:
        result = operation.run(**bind(operation.name, operation.params, raw, hint, opened))
        if inspect.iscoroutine(result):
            opened.callback(result.close)
        if inspect.isawaitable(result):
            for_the_loop.set_result(opened.pop_all())
        return result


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


def takes_files(model: type[BaseModel]) -> bool:
    return FILE_SCHEMA in params_schema(model).get("$defs", {}).values()


def shown_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The schema for the caller: what a file parameter takes depends on how the server runs."""
    schema = params_schema(model)
    if not takes_files(model):
        return schema
    defs = {name: file_schema() if d == FILE_SCHEMA else d for name, d in schema["$defs"].items()}
    return schema | {"$defs": defs}
