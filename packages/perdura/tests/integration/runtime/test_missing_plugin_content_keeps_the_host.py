"""A Catalog package whose stored content is gone never stops the Host.

The Host starts, the package is listed with the cause, and a binding to it
reports that it cannot load. A Builtin is always run from the content this
Host ships, so a stored package of a Builtin's name that lost its content
leaves the shipped Builtin bound and loaded.
"""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from helpers.http_app import create_test_http_app, open_test_http_sync_client
from perdura.infra.persistence.instance.store_layout import instance_resources_root
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)

pytestmark = pytest.mark.contract_family("runtime.plugins")

_MISSING = "Registered Resource content is missing"


def _package(root: Path, *, name: str, version: str) -> bytes:
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": name,
                "version": version,
                "description": "A package whose stored content is removed",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    (root / "dev.perdura").mkdir()
    (root / "dev.perdura" / "plugin.py").write_text(
        "def register(ctx):\n    return None\n", encoding="utf-8"
    )
    return build_canonical_plugin_package(root).content


def _admit(client: TestClient, content: bytes, key: str) -> None:
    admitted = client.post(
        "/ui-api/v1/plugins/package",
        files={"file": ("package.zip", content, "application/zip")},
        headers={"Idempotency-Key": f"admit-{key}"},
    )
    assert admitted.status_code == 200, admitted.text


def _activate(client: TestClient, name: str, version: str) -> None:
    activated = client.post(
        f"/ui-api/v1/plugins/{name}/{version}/activate",
        params={"scope": "instance"},
        headers={"Idempotency-Key": f"activate-{name}-{version}"},
    )
    assert activated.status_code == 200, activated.text


def _remove_content(instance: Path, content: bytes) -> None:
    digest = sha256(content).hexdigest()
    stored = instance_resources_root(instance) / "sha256" / digest[:2] / digest
    assert stored.is_file(), stored
    stored.unlink()


def _catalog(client: TestClient) -> dict[str, object]:
    catalog = client.get("/ui-api/v1/plugins/catalog")
    assert catalog.status_code == 200, catalog.text
    return catalog.json()


def _version(catalog: dict[str, object], name: str, version: str) -> dict:
    family = next(item for item in catalog["packages"] if item["name"] == name)
    return next(item for item in family["versions"] if item["version"] == version)


def _binding(catalog: dict[str, object], name: str) -> dict:
    return next(
        item for item in catalog["bindings"]["instance"] if item["name"] == name
    )


def test_a_bound_package_without_its_content_is_unavailable_with_the_cause(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"
    content = _package(tmp_path / "ledger", name="ledger", version="1.0.0")
    with open_test_http_sync_client(create_test_http_app(instance)) as client:
        _admit(client, content, "ledger")
        _activate(client, "ledger", "1.0.0")
        assert _binding(_catalog(client), "ledger")["load_state"] == "loaded"
    _remove_content(instance, content)

    with open_test_http_sync_client(create_test_http_app(instance)) as client:
        catalog = _catalog(client)
        listed = _version(catalog, "ledger", "1.0.0")
        assert _MISSING in listed["refusal"], listed
        assert listed["removable"] is False, listed
        binding = _binding(catalog, "ledger")
        assert binding["load_state"] == "failed", binding
        assert binding["load_diagnostic"]["phase"] == "package", binding
        assert _MISSING in json.dumps(binding["load_diagnostic"]), binding
        assert client.get("/api/v1/workspaces").status_code == 200
        unbound = client.post(
            "/ui-api/v1/plugins/ledger/deactivate",
            params={"scope": "instance"},
            headers={"Idempotency-Key": "deactivate-ledger"},
        )
        assert unbound.status_code == 200, unbound.text
        removed = client.delete(
            "/ui-api/v1/plugins/ledger/1.0.0",
            headers={"Idempotency-Key": "remove-ledger"},
        )
        assert removed.status_code == 200, removed.text
        assert "ledger" not in {item["name"] for item in _catalog(client)["packages"]}


def test_a_builtin_stays_shipped_when_a_stored_version_lost_its_content(
    tmp_path: Path,
) -> None:
    shipped = next(
        package
        for package in canonical_builtin_plugin_packages()
        if package.manifest.name == "tool-web"
    )
    instance = tmp_path / "instance"
    content = _package(tmp_path / "tool-web", name="tool-web", version="0.0.1")
    with open_test_http_sync_client(create_test_http_app(instance)) as client:
        _admit(client, content, "older-tool-web")
        before = _binding(_catalog(client), "tool-web")
    _remove_content(instance, content)

    with open_test_http_sync_client(create_test_http_app(instance)) as client:
        catalog = _catalog(client)
        stored = _version(catalog, "tool-web", "0.0.1")
        assert _MISSING in stored["refusal"], stored
        current = _version(catalog, "tool-web", str(shipped.manifest.version))
        assert current["artifact_location"] == "builtin", current
        assert current.get("refusal") is None, current
        assert _binding(catalog, "tool-web") == before
        assert before["version"] == str(shipped.manifest.version), before
        assert before["content_digest"] == shipped.content_digest, before
        assert before["load_state"] != "failed", before
