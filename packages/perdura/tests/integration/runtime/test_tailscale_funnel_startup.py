from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest
from helpers.http_app import create_test_http_app


def _install_tailscale_status_fixture(bin_dir: Path) -> None:
    bin_dir.mkdir()
    executable = bin_dir / "tailscale"
    executable.write_text(
        """#!/bin/sh
if [ "$1" = "funnel" ] && [ "$2" = "status" ]; then
  printf '%s\\n' '{"Web": {}}'
  exit 0
fi
exit 1
""",
        encoding="utf-8",
    )
    executable.chmod(0o755)


@pytest.mark.anyio
async def test_host_lifespan_survives_disabled_tailscale_funnel_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    _install_tailscale_status_fixture(bin_dir)
    current_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", os.pathsep.join((str(bin_dir), current_path)))

    app = create_test_http_app(tmp_path / "instance")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            base_url="http://perdura.test",
            transport=transport,
        ) as client:
            response = await client.get("/health")

    assert response.status_code == 200


pytestmark = pytest.mark.contract_family("runtime.host")
