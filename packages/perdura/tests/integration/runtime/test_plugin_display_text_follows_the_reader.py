"""A plugin manifest states its Dashboard text per language (PLUGIN-DISPLAY-TEXT-001)."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from helpers.http_app import create_test_http_app, open_test_http_sync_client
from perdura.infra.plugin.package_archive import build_canonical_plugin_package

pytestmark = pytest.mark.contract_family("public.api")

_NAME = "ledger"
_VERSION = "1.0.0"
_DESCRIPTION = {"zh-CN": "记录家庭开支。"}
_LABEL = {"en": "Currency", "zh-CN": "币种"}
_MANIFEST = {
    "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
    "name": _NAME,
    "version": _VERSION,
    "description": "Keeps a household ledger.",
    "extensions": {
        "dev.perdura": {
            "abi": 1,
            "entrypoint": "dev.perdura/plugin.py:register",
            "description": _DESCRIPTION,
            "config": {
                "optional": [
                    {"name": "currency", "label": _LABEL, "description": "ISO code."}
                ]
            },
        }
    },
}


def _package(root: Path) -> bytes:
    (root / "dev.perdura").mkdir(parents=True)
    (root / "plugin.json").write_text(json.dumps(_MANIFEST), encoding="utf-8")
    (root / "dev.perdura" / "plugin.py").write_text(
        "def register(ctx):\n    return None\n", encoding="utf-8"
    )
    return build_canonical_plugin_package(root).content


def _with_empty_label(content: bytes) -> bytes:
    """The same archive whose configuration label is an empty locale map."""

    output = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(content)) as source,
        zipfile.ZipFile(output, mode="w") as archive,
    ):
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "plugin.json":
                manifest = json.loads(data)
                manifest["extensions"]["dev.perdura"]["config"]["optional"][0][
                    "label"
                ] = {}
                data = json.dumps(manifest).encode("utf-8")
            archive.writestr(info, data)
    return output.getvalue()


def _upload(client: TestClient, content: bytes, key: str):
    return client.post(
        "/ui-api/v1/plugins/package",
        files={"file": ("package.zip", content, "application/zip")},
        headers={"Idempotency-Key": key},
    )


def test_a_manifest_s_localized_text_reaches_the_dashboard_as_declared(
    tmp_path: Path,
) -> None:
    content = _package(tmp_path / "ledger")

    with open_test_http_sync_client(create_test_http_app(tmp_path / "instance")) as (
        client
    ):
        refused = _upload(client, _with_empty_label(content), "empty")
        assert refused.status_code == 400, refused.text

        admitted = _upload(client, content, "ledger")
        assert admitted.status_code == 200, admitted.text

        catalog = client.get("/ui-api/v1/plugins/catalog")
        assert catalog.status_code == 200, catalog.text
        (family,) = [
            item for item in catalog.json()["packages"] if item["name"] == _NAME
        ]
        (version,) = family["versions"]
        assert version["description"] == "Keeps a household ledger."
        assert version["display_description"] == {
            "en": "Keeps a household ledger.",
            **_DESCRIPTION,
        }

        config = client.get(f"/ui-api/v1/plugins/{_NAME}/{_VERSION}/config")
        assert config.status_code == 200, config.text
        (field,) = config.json()["optional"]
        assert (field["label"], field["description"]) == (_LABEL, "ISO code.")
