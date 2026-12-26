"""The `<brief>summary</brief>` in a long text, which lists show in the place of the text."""

import functools
import os
from typing import Final

from pydantic import AfterValidator, Field
from pydantic.fields import FieldInfo
from pydantic_core import PydanticCustomError

_VARIABLE: Final = "MCP_BRIEF_MAX"
_DEFAULT: Final = 100


def brief_max() -> int:
    """The most characters of a one-line summary, from `MCP_BRIEF_MAX`; 0 if no text needs one."""
    value = os.environ.get(_VARIABLE, str(_DEFAULT))
    if not value.isdecimal():
        raise RuntimeError(f"{_VARIABLE} must be a whole number, 0 or greater, not {value!r}")
    return int(value)


def brief_of(text: str | None) -> str | None:
    """The summary in `text` as one line, or None if there is none.

    One over the limit is cut to that many characters, or to 100 if the limit is 0, plus `...`.
    """
    summary = _summary(text or "")
    longest = brief_max() or _DEFAULT
    return f"{summary[:longest]}..." if len(summary) > longest else summary or None


def with_brief(description: str) -> FieldInfo:
    """Demand a summary in a text parameter: `Annotated[str, with_brief("The text.")]`.

    It takes the place of `Field(description=...)`, and adds to `description` what the caller has
    to write. Only a text is checked: a default lets the caller omit it, `| None` pass null.
    """
    longest = brief_max()
    told = "Lists show the <brief>summary</brief> in it, if there is one."
    if longest:
        told = (
            f"Include a <brief>summary</brief> of at most {longest} characters, which lists show."
        )
    field: FieldInfo = Field(description=f"{description} {told}")
    if longest:
        field.metadata.append(AfterValidator(functools.partial(_checked, longest)))
    return field


def _summary(text: str) -> str:
    # Not a regular expression: with many opening tags and no closing one it takes minutes.
    inside, closed, _ = text.partition("<brief>")[2].partition("</brief>")
    return " ".join(inside.split()) if closed else ""


def _checked(longest: int, text: str | None) -> str | None:
    if text is None:
        return None
    length = len(_summary(text))
    if not length:
        raise PydanticCustomError(
            "no_brief",
            "must contain a <brief>summary</brief> of at most {longest} characters",
            {"longest": longest},
        )
    if length > longest:
        raise PydanticCustomError(
            "long_brief",
            "the <brief> has {length} characters, at most {longest} are allowed",
            {"length": length, "longest": longest},
        )
    return text
