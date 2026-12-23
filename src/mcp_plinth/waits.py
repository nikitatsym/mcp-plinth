"""Waiting for something that takes minutes, within one call.

Nothing is remembered between calls: the service knows the state of what is awaited, so a call
that ran out of time is repeated, and a restart of this server loses nothing.
"""

import logging
from collections.abc import Callable
from typing import Any

import anyio
import httpx2

from .errors import EXPECTED, APIError, error_text
from .operation import invoke

_log = logging.getLogger(__name__)

# Seconds. Enough for a restart of the service; the caller should hear of a longer outage.
_MAX_OUTAGE = 60.0

_NETWORK = (
    httpx2.TimeoutException,
    httpx2.NetworkError,
    httpx2.RemoteProtocolError,
    httpx2.ProxyError,
)


async def wait_until_done(
    poll: Callable[[], Any],
    done: Callable[[Any], bool],
    enrich: Callable[[Any, dict[str, Any]], Any] | None = None,
    *,
    interval: float = 5.0,
    limit: float = 540.0,
) -> dict[str, Any]:
    """Hold the call until `done` accepts what `poll` returned, for `limit` seconds at most.

    `poll` fetches the awaited thing and `enrich` what is worth adding once it is done, such as
    logs: it gets the last result and a dict to fill. Both may be blocking or async. A blocking
    one is left behind in its thread when the time runs out, so its client needs a timeout; an
    async one must let itself be cancelled. `done` runs on the event loop and must not block.

    The answer is `{"finished": true, "result": ...}` or, when the time ran out,
    `{"finished": false, "hint": ..., "result": ...}` with the last result seen. `poll_error`
    says why that result may be out of date. `enrichment` has what `enrich` filled in before it
    ended, `enrichment_error` why some or all of it is missing.

    A network failure, a 5xx and a 429 of `poll` are retried until they have lasted a minute, then
    the next one is raised. Any other failure is raised at once.

    The default limit suits a gateway that drops a call after 10 minutes.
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
    except Exception as exc:  # noqa: BLE001 - the awaited result is already known
        # no-report: the result must not be lost over its extras; the failure is logged and returned as enrichment_error
        answer["enrichment_error"] = error_text(exc)
        crash = None if isinstance(exc, EXPECTED) else exc
        _log.warning("enrichment failed: %s", answer["enrichment_error"], exc_info=crash)
    else:
        del answer["enrichment_error"]
    # Not before: a thread left behind when the time ran out still writes to it.
    answer["enrichment"] = extras


def _is_transient(exc: APIError | httpx2.HTTPError) -> bool:
    if isinstance(exc, APIError):
        status = exc.status
    elif isinstance(exc, httpx2.HTTPStatusError):
        status = exc.response.status_code
    else:
        return isinstance(exc, _NETWORK)
    return status == 429 or 500 <= status < 600
