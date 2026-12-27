from typing import Any

import tackbox_report

from .errors import redact


def report_crashes() -> None:
    """Send crashes to GlitchTip or Sentry if `SENTRY_DSN` or `GLITCHTIP_DSN` has its address.

    `Server.run()` calls it. A host calls it once, when it starts.
    """
    tackbox_report.init(
        tackbox_report.dsn_from_env(),
        silent_missing=True,
        # In a host, the frames hold the credentials of all its services.
        data_collection={"stack_frame_variables": False},
        before_send=lambda event, _: _redacted(event),
    )


def _redacted(part: Any) -> Any:
    """All texts of an event: a host may send messages and breadcrumbs of its own."""
    if isinstance(part, str):
        return redact(part)
    if isinstance(part, list):
        return [_redacted(item) for item in part]
    if isinstance(part, dict):
        # A stack trace has only lines of code, which `redact` would spoil.
        return {k: v if k == "stacktrace" else _redacted(v) for k, v in part.items()}
    return part
