"""A failure raised while the host lifespan is open must reach its caller.

`open_host_server_state` cancels its task group in a `finally`. If that
cancellation runs while an exception is unwinding, the exception can be
absorbed and the caller sees a clean exit — which in a test means a green
result with no assertion ever executed.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.http_app import create_test_http_app, open_test_http_client


class _ProbeError(RuntimeError):
    """Raised by the body of a lifespan block to prove it propagates."""


@pytest.mark.anyio
async def test_a_failure_inside_the_test_client_block_reaches_the_caller(
    tmp_path: Path,
) -> None:
    with pytest.raises(_ProbeError, match="client body"):
        async with open_test_http_client(tmp_path / "client-instance"):
            raise _ProbeError("client body")


@pytest.mark.anyio
async def test_a_failure_inside_the_lifespan_block_reaches_the_caller(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "lifespan-instance")

    with pytest.raises(_ProbeError, match="lifespan body"):
        async with app.router.lifespan_context(app):
            raise _ProbeError("lifespan body")


pytestmark = pytest.mark.contract_family("runtime.host")
