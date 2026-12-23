"""Waiting for something that takes minutes: the server polls, the agent stays free.

A server describes one poll and, if it needs one, a last fetch after the terminal status.
The retries, the limits, the background task and the bookkeeping are here.
"""

import asyncio
import logging
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import Field

from .errors import EXPECTED, APIError, error_text
from .operation import Group, Operation, from_function, invoke

_log = logging.getLogger(__name__)

# How long an ended wait stays readable, so that an agent can come back for it.
_KEEP_SECONDS = 3600

type State = Literal["watching", "finished", "failed", "expired", "cancelled"]

# Parameter types for the operation that starts a wait.
Interval = Annotated[float, Field(gt=0, description="Seconds between polls.")]
MaxPollFailures = Annotated[
    int,
    Field(
        ge=1,
        description="How many polls in a row may fail (network, 5xx, 429) before the wait fails. "
        "Any other 4xx fails it at once.",
    ),
]
MaxLifetime = Annotated[
    float,
    Field(ge=0, description="Seconds until a wait without a terminal status expires. 0 = never."),
]
MaxBlock = Annotated[
    float,
    Field(
        ge=0,
        description="Seconds to hold this call open until the wait ends. "
        "0 = return the current snapshot. The wait goes on if the time runs out.",
    ),
]


@dataclass(frozen=True, slots=True)
class Poll:
    """What one poll saw. `done` means the status will not change by itself any more."""

    status: str | None
    done: bool
    payload: Any = None


@dataclass(slots=True, eq=False)
class _Wait:
    """Written only on the event loop, so a reader there never sees it half updated."""

    id: str
    kind: str
    target: Mapping[str, Any]
    state: State = "watching"
    status: str | None = None
    payload: Any = None
    transitions: list[dict[str, Any]] = field(default_factory=list)
    polls: int = 0
    poll_failures: int = 0
    last_poll_error: str | None = None
    enrichment: dict[str, Any] = field(default_factory=dict)
    enrichment_error: str | None = None
    error: str | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started: float = field(default_factory=time.monotonic)
    ended: float | None = None
    task: asyncio.Task[None] | None = None

    @property
    def elapsed(self) -> float:
        return round((self.ended or time.monotonic()) - self.started, 2)

    def saw(self, poll: Poll) -> None:
        self.polls += 1
        self.payload = poll.payload
        if not self.transitions or poll.status != self.status:
            self.transitions.append({"status": poll.status, "elapsed_seconds": self.elapsed})
        self.status = poll.status

    def missed(self, error: str) -> None:
        self.polls += 1
        self.poll_failures += 1
        self.last_poll_error = error

    def end(self, state: State, error: str | None = None) -> None:
        self.state = state
        self.error = error
        self.ended = time.monotonic()

    def summary(self) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "wait_id": self.id,
            "kind": self.kind,
            "target": self.target,
            "state": self.state,
            "status": self.status,
            "started_at": self.started_at.isoformat(timespec="seconds"),
            "elapsed_seconds": self.elapsed,
            "polls": self.polls,
        }
        if self.error is not None:
            summary["error"] = self.error
        return summary

    def snapshot(self) -> dict[str, Any]:
        snapshot = self.summary() | {"transitions": self.transitions, "payload": self.payload}
        if self.poll_failures:
            snapshot["poll_failures"] = self.poll_failures
            snapshot["last_poll_error"] = self.last_poll_error
        if self.enrichment:
            snapshot["enrichment"] = self.enrichment
        if self.enrichment_error is not None:
            snapshot["enrichment_error"] = self.enrichment_error
        return snapshot


class Waits:
    """The waits of one client. Belongs to the event loop: use it from async operations."""

    def __init__(self) -> None:
        self._waits: dict[str, _Wait] = {}

    async def start(
        self,
        kind: str,
        target: Mapping[str, Any],
        poll: Callable[[], Any],
        enrich: Callable[[Any, dict[str, Any]], Any] | None = None,
        *,
        interval: float = 5.0,
        max_poll_failures: int = 3,
        max_lifetime: float = 7200.0,
        max_block: float = 0.0,
    ) -> dict[str, Any]:
        """Poll once, go on in the background unless that was enough, and return a snapshot.

        `target` identifies what is awaited, for the snapshot. `poll` returns a `Poll`; `enrich`
        gets the last payload and a dict to fill, and what it filled before failing is kept.
        Both may be blocking or async. A failure of the first poll is raised: a wrong id or a
        missing permission is an error of this call, not of a wait.
        """
        now = time.monotonic()
        for old in [w for w in self._waits.values() if w.ended and now - w.ended > _KEEP_SECONDS]:
            del self._waits[old.id]

        wait = _Wait(f"{kind}-{secrets.token_hex(4)}", kind, target)
        seen: Poll = await invoke(poll)
        wait.saw(seen)
        if seen.done:
            await _finish(wait, enrich)
        else:
            wait.task = asyncio.create_task(
                _watch(wait, poll, enrich, interval, max_poll_failures, max_lifetime)
            )
        self._waits[wait.id] = wait
        return await self.poll(wait.id, max_block)

    async def poll(self, wait_id: str, max_block: float = 0.0) -> dict[str, Any]:
        """The snapshot, now or as soon as the wait ends within `max_block` seconds."""
        wait = self._get(wait_id)
        if max_block and wait.task is not None:
            await asyncio.wait({wait.task}, timeout=max_block)
        return wait.snapshot()

    def cancel(self, wait_id: str) -> dict[str, Any]:
        """Stop polling. The awaited thing itself is not touched, the snapshot stays readable."""
        wait = self._get(wait_id)
        if wait.state == "watching" and wait.task is not None:
            wait.end("cancelled")
            wait.task.cancel()
        return wait.snapshot()

    def summaries(self, kind: str | None = None, state: State | None = None) -> list[dict[str, Any]]:
        return [
            wait.summary()
            for wait in self._waits.values()
            if kind in (None, wait.kind) and state in (None, wait.state)
        ]

    def _get(self, wait_id: str) -> _Wait:
        if wait_id not in self._waits:
            raise ValueError(f"Unknown wait_id {wait_id!r}. WaitsList shows the known ones.")
        return self._waits[wait_id]


async def _watch(
    wait: _Wait,
    poll: Callable[[], Any],
    enrich: Callable[[Any, dict[str, Any]], Any] | None,
    interval: float,
    max_poll_failures: int,
    max_lifetime: float,
) -> None:
    failed_in_a_row = 0
    while True:
        await asyncio.sleep(interval)
        if max_lifetime and wait.elapsed >= max_lifetime:
            wait.end("expired", f"no terminal status in {max_lifetime:g}s")
            return
        try:
            seen: Poll = await invoke(poll)
        except Exception as exc:  # noqa: BLE001 - a detached task has nowhere to raise
            # no-report: retried up to max_poll_failures, then ends the wait as its error; the snapshot has the count and the last failure, the log has all
            failed_in_a_row += 1
            error = _explain(wait, "poll failed", exc)
            wait.missed(error)
            if _is_final(exc) or failed_in_a_row >= max_poll_failures:
                wait.end("failed", f"{failed_in_a_row} failed polls in a row, the last: {error}")
                return
            continue
        failed_in_a_row = 0
        wait.saw(seen)
        if seen.done:
            await _finish(wait, enrich)
            return


async def _finish(wait: _Wait, enrich: Callable[[Any, dict[str, Any]], Any] | None) -> None:
    if enrich is not None:
        extras: dict[str, Any] = {}
        try:
            await invoke(enrich, wait.payload, extras)
        except Exception as exc:  # noqa: BLE001 - the awaited result is already known
            # no-report: a finished wait must not be lost over its extras; the failure is its enrichment_error
            wait.enrichment_error = _explain(wait, "enrichment failed", exc)
        wait.enrichment = extras
    wait.end("finished")


def _is_final(exc: Exception) -> bool:
    """A 4xx does not heal by itself, except for 429."""
    return isinstance(exc, APIError) and 400 <= exc.status < 500 and exc.status != 429


def _explain(wait: _Wait, what: str, exc: Exception) -> str:
    text = error_text(exc)
    crash = None if isinstance(exc, EXPECTED) else exc
    _log.warning("wait %s: %s: %s", wait.id, what, text, exc_info=crash)
    return text


def wait_operations(waits: Callable[[], Waits], group: Group) -> list[Operation]:
    """The operations that are the same for everything one can wait for."""

    async def wait_poll(wait_id: str, max_block: MaxBlock = 0.0) -> dict[str, Any]:
        """Read a wait by its `wait_id`.

        `state` is watching, finished (the target reached a terminal `status`), failed (polling
        gave up, see `error`), expired (no terminal status within max_lifetime) or cancelled.
        `payload` is the target at the last poll, `enrichment` what was fetched after the
        terminal status, `enrichment_error` why some of that is missing.
        """
        return await waits().poll(wait_id, max_block)

    async def wait_cancel(wait_id: str) -> dict[str, Any]:
        """Stop a wait. What it waits for goes on; the snapshot stays readable."""
        return waits().cancel(wait_id)

    async def waits_list(
        kind: str | None = None, state: State | None = None
    ) -> list[dict[str, Any]]:
        """List waits without their payloads, e.g. to find a lost `wait_id`.

        An ended wait is kept for an hour.
        """
        return waits().summaries(kind, state)

    return [from_function(fn, group) for fn in (wait_poll, wait_cancel, waits_list)]
