from collections.abc import Iterator

import pytest
from support import CI, serving


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def ci() -> Iterator[CI]:
    service = CI()
    with serving(service.app()) as service.url:
        yield service
