from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from helpers.http_app import create_test_http_app, open_test_http_sync_client
from perdura.infra.plugin.package_archive import read_canonical_plugin_package

_EXPORT_PATH = "/ui-api/v1/plugins/tool-web/0.1.0/package"


def _catalog_digest(client: TestClient, name: str, version: str) -> str:
    catalog = client.get("/ui-api/v1/plugins/catalog").json()
    family = next(item for item in catalog["packages"] if item["name"] == name)
    entry = next(item for item in family["versions"] if item["version"] == version)
    digest = entry["content_digest"]
    assert isinstance(digest, str)
    return digest


def test_plugin_package_export_serves_canonical_reinstallable_bytes(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        expected_digest = _catalog_digest(client, "tool-web", "0.1.0")

        first = client.get(_EXPORT_PATH)
        assert first.status_code == 200, first.text
        assert first.headers["content-type"] == "application/zip"
        assert first.headers["content-disposition"] == (
            'attachment; filename="tool-web-0.1.0.zip"'
        )
        assert first.headers["x-plugin-content-digest"] == expected_digest
        assert sha256(first.content).hexdigest() == expected_digest

        second = client.get(_EXPORT_PATH)
        assert second.content == first.content

        archive = tmp_path / "tool-web-0.1.0.zip"
        archive.write_bytes(first.content)
        package = read_canonical_plugin_package(archive)
        assert str(package.content_digest) == expected_digest
        assert str(package.manifest.name) == "tool-web"
        assert str(package.manifest.version) == "0.1.0"


def test_plugin_package_export_reports_not_found_without_a_partial_archive(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        for name, version in (("absent-plugin", "1.0.0"), ("tool-web", "9.9.9")):
            response = client.get(f"/ui-api/v1/plugins/{name}/{version}/package")
            assert response.status_code == 404, response.text
            assert "application/json" in response.headers["content-type"]
            detail = response.json()["detail"]
            assert detail["code"] == "not_found"
            assert name in detail["message"]
            assert version in detail["message"]


pytestmark = pytest.mark.contract_family("runtime.plugins")
