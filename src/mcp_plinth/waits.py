"""Stateless waits: the service owns the state, so a call can be repeated after a restart."""

import logging
from collections.abc import Callable
from typing import Any

import anyio
import httpx2
from tackbox_report import report_panic

from .errors import NO_ANSWER, APIError, error_status, error_text, is_refusal
from .operation import invoke

_log = logging.getLogger(__name__)

# Seconds: outlasts a restart of the service, but surfaces a longer outage.
_MAX_OUTAGE = 60.0


async def wait_until_done(
    poll: Callable[[], Any],
    done: Callable[[Any], bool],
    enrich: Callable[[Any, dict[str, Any]], Any] | None = None,
    *,
    hint: Callable[[Any], str | None] | None = None,
    interval: float = 5.0,
    limit: float = 540.0,
) -> dict[str, Any]:
    """Poll until `done(result)` or the `limit` in seconds, enrichment included.

    On completion, `enrich(result, extras)` may fill `extras` with more data, such as logs.
    `poll` and `enrich` may be blocking or async. Blocking calls need their own timeout: their
    threads may outlive the wait. Async calls must allow cancellation. `done` runs on the event
    loop and must not block.

    `finished` says whether `done` succeeded; if not, `hint` tells the caller to call again.
    `hint(result)` may return another text for that, or one to go with a finished answer; None
    changes nothing. Like `done`, it must not block.
    `result` is the last successful poll or null, `poll_error` explains a stale or missing one.
    If `enrich` fails, `enrichment_error` comes with any partial `enrichment`; if it runs out of
    time, without.

    `poll` is retried after a network error, an HTTP 5xx or 429. A successful poll ends the
    outage; the first failure after a minute of it is raised, and any other failure at once.
    """
    answer: dict[str, Any] = {
        "finished": False,
        "hint": f"Not finished in {limit:g} s. Call again with the same parameters to go on.",
        "result": None,
    }
    with anyio.move_on_after(limit):
        await _poll(answer, poll, done, interval)
        if enrich is not None:
            await _enrich(answer, enrich)
    if hint is not None and (text := hint(answer["result"])) is not None:
        answer["hint"] = text
    return answer


async def _poll(
    answer: dict[str, Any], poll: Callable[[], Any], done: Callable[[Any], bool], interval: float
) -> None:
    failing_since: float | None = None
    while True:
        answer["poll_error"] = "no answer before the time ran out"
        try:
            result = await invoke(poll)
        except (APIError, httpx2.HTTPError) as exc:
            # no-report: only a network failure, a 5xx or a 429 is retried, it is logged and shown as poll_error; an outage longer than a minute and anything else is raised
            now = anyio.current_time()
            if failing_since is None:
                failing_since = now
            if now - failing_since > _MAX_OUTAGE or not _is_transient(exc):
                raise
            answer["poll_error"] = error_text(exc)
            _log.warning("poll failed, retrying: %s", answer["poll_error"])
        else:
            failing_since = None
            del answer["poll_error"]
            answer["result"] = result
            if done(result):
                answer["finished"] = True
                del answer["hint"]
                return
        await anyio.sleep(interval)


async def _enrich(answer: dict[str, Any], enrich: Callable[[Any, dict[str, Any]], Any]) -> None:
    extras: dict[str, Any] = {}
    answer["enrichment_error"] = "the time ran out; call again with the same parameters"
    try:
        await invoke(enrich, answer["result"], extras)
    # check-skip: the awaited result is already known and must reach the caller
    except Exception as exc:  # noqa: BLE001
        # no-report: the result must not be lost over its extras; the failure is logged and returned as enrichment_error
        answer["enrichment_error"] = error_text(exc)
        if is_refusal(exc):
            _log.warning("enrichment failed: %s", answer["enrichment_error"])
        else:
            # A partial has no name of its own, and a method of a built-in type has no module.
            kind = type(enrich)
            name = getattr(enrich, "__qualname__", kind.__qualname__)
            module = getattr(enrich, "__module__", None) or kind.__module__
            report_panic(f"{module}.{name} {type(exc).__name__}", exc)
    else:
        del answer["enrichment_error"]
    # Not earlier: after a timeout the thread may still be writing to extras.
    answer["enrichment"] = extras


def _is_transient(exc: APIError | httpx2.HTTPError) -> bool:
    status = error_status(exc)
    if status is None:
        return isinstance(exc, NO_ANSWER)
    return status == 429 or 500 <= status < 600
