import logging
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import tackbox_report
from support import CI, GlitchTip, serving

from mcp_plinth import files, report_crashes


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def files_mode_is_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test may call `use_files`, which is for the whole process."""
    monkeypatch.setattr(files, "_files", files.current_files())


@pytest.fixture(autouse=True)
def reports_are_off(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A test may call `report_crashes`, which is for the whole process."""
    for variable in ("SENTRY_DSN", "GLITCHTIP_DSN"):
        monkeypatch.delenv(variable, raising=False)
    # Otherwise a report of one test holds back the same report of the next one for a minute.
    monkeypatch.setattr(tackbox_report, "_last_sent", {})
    yield
    tackbox_report.init(silent_missing=True)


@pytest.fixture
def report_log(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    """`caplog` with the log of the reports, which does not propagate."""
    logger = logging.getLogger("tackbox.report")
    logger.addHandler(caplog.handler)
    yield caplog
    logger.removeHandler(caplog.handler)


@pytest.fixture
def glitchtip() -> Iterator[GlitchTip]:
    service = GlitchTip()
    with serving(service.app()) as url:
        service.dsn = url.replace("://", "://key@") + "/1"
        yield service


@pytest.fixture
def reported(
    glitchtip: GlitchTip, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], list[dict[str, Any]]]:
    """Turns the reports on; returns what has been sent so far."""
    monkeypatch.setenv("SENTRY_DSN", glitchtip.dsn)
    report_crashes()

    def events() -> list[dict[str, Any]]:
        tackbox_report.flush()
        return glitchtip.events

    return events


@pytest.fixture
def ci(tmp_path_factory: pytest.TempPathFactory) -> Iterator[CI]:
    service = CI(tmp_path_factory.mktemp("ci"))
    with serving(service.app()) as service.url:
        yield service
