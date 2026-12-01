"""Instance activation refuses an unsupported package before importing it."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from helpers.http_app import create_test_http_app, open_test_http_sync_client
from perdura.abi import __abi__
from perdura.infra.plugin.package_archive import build_canonical_plugin_package

pytestmark = pytest.mark.contract_family("runtime.execution")


def test_an_external_package_is_refused_before_its_entrypoint_runs(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    marker = tmp_path / "imported"
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "future-abi",
                "version": "1.0.0",
                "description": "Unsupported ABI probe.",
                "extensions": {
                    "dev.perdura": {
                        "abi": __abi__ + 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    entrypoint = source / "dev.perdura" / "plugin.py"
    entrypoint.parent.mkdir()
    entrypoint.write_text(
        "import os\nfrom pathlib import Path\n"
        f"if os.getpid() == {os.getpid()}:\n"
        f"    Path({str(marker)!r}).write_text('imported')\n"
        "def register(ctx):\n    return None\n",
        encoding="utf-8",
    )
    package = build_canonical_plugin_package(source)
    with open_test_http_sync_client(
        create_test_http_app(tmp_path / "instance")
    ) as client:
        admitted = client.post(
            "/ui-api/v1/plugins/package",
            files={"file": ("package.zip", package.content, "application/zip")},
            headers={"Idempotency-Key": "admit-future-abi"},
        )
        assert admitted.status_code == 200, admitted.text
        activated = client.post(
            "/ui-api/v1/plugins/future-abi/1.0.0/activate",
            params={"scope": "instance"},
            headers={"Idempotency-Key": "activate-future-abi"},
        )
        assert activated.status_code >= 400, activated.text
        assert not marker.exists()
        catalog = client.get("/ui-api/v1/plugins/catalog").json()
        binding = next(
            entry
            for entry in catalog["bindings"]["instance"]
            if entry["name"] == "future-abi"
        )
        assert binding["load_diagnostic"]["exception_type"] == "PluginAbiError"
