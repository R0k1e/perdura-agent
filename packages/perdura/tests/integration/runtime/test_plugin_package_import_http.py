"""Dashboard Catalog admission of an operator-supplied Plugin package.

Every observation goes through the Dashboard HTTP plane: the export route
produces the bytes, the import route admits them, and the catalog route states
what the Backend holds afterwards. No Application object is reached directly.
"""

from __future__ import annotations

import json
import os
import shlex
import socket
import zipfile
from collections.abc import Callable
from functools import partial
from hashlib import sha256
from pathlib import Path

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient
from helpers.codex_marketplace import codex_marketplace_transport
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    open_test_http_sync_client,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.catalog import PluginAdmissionStatus, PluginArtifactLocation
from perdura.app.plugin.external import ExternalPluginCatalogSnapshot
from perdura.infra.plugin.external_catalog.github_marketplace_source import (
    open_github_marketplace_source,
)
from perdura.infra.plugin.external_catalog.installed_cli_source import (
    InstalledCliCatalogSource,
)
from perdura.infra.plugin.package_archive import build_canonical_plugin_package

_IMPORT_PATH = "/ui-api/v1/plugins/package"
_EXPORT_PATH = "/ui-api/v1/plugins/tool-web/0.1.0/package"


@pytest.mark.anyio
@pytest.mark.parametrize("replacement", [False, True])
async def test_a_marketplace_response_cannot_publish_after_observed_instance_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: bool
) -> None:
    manifest_requested = anyio.Event()
    release_manifest = anyio.Event()
    manifest_delivered = anyio.Event()
    search_finished = anyio.Event()
    installed_source_finished = anyio.Event()
    search_responses: list[httpx.Response] = []
    transport = codex_marketplace_transport()
    installed_search = InstalledCliCatalogSource.search

    async def search_installed(
        self: InstalledCliCatalogSource, *, query: str | None, deadline: LocalDeadline
    ) -> ExternalPluginCatalogSnapshot:
        try:
            return await installed_search(self, query=query, deadline=deadline)
        finally:
            installed_source_finished.set()

    monkeypatch.setattr(InstalledCliCatalogSource, "search", search_installed)

    async def respond(request: httpx.Request) -> httpx.Response:
        if (
            request.url.host == "raw.githubusercontent.com"
            and "/openai/" in request.url.path
        ):
            manifest_requested.set()
            with anyio.CancelScope(shield=True):
                await release_manifest.wait()
            manifest_delivered.set()
        return await transport.handle_async_request(request)

    monkeypatch.setattr(
        "perdura.bootstrap.host_runtime_services.open_github_marketplace_source",
        partial(open_github_marketplace_source, transport=httpx.MockTransport(respond)),
    )
    store_root = tmp_path / "instance"
    app = create_test_http_app(store_root)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://perdura.test",
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as client:

            async def search() -> None:
                try:
                    search_responses.append(
                        await client.get("/ui-api/v1/plugins/import/candidates")
                    )
                finally:
                    search_finished.set()

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(search)
                try:
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await manifest_requested.wait()
                        await installed_source_finished.wait()
                    # In one step: the Host still writes what other catalogs
                    # answered, and would refill a folder emptied file by file.
                    store_root.rename(tmp_path / "lost")
                    if replacement:
                        store_root.mkdir()
                        (store_root / "replacement.txt").write_text("separate owner")
                    unavailable = await client.get("/api/v1/workspaces")
                    assert unavailable.status_code == 503
                finally:
                    release_manifest.set()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await search_finished.wait()
                assert manifest_delivered.is_set()
                assert [response.status_code for response in search_responses] == [503]
    if replacement:
        assert tuple(path.name for path in store_root.iterdir()) == ("replacement.txt",)
        assert (store_root / "replacement.txt").read_text() == "separate owner"
    else:
        assert not store_root.exists(), tuple(store_root.rglob("*"))


@pytest.fixture(autouse=True)
def _deny_outbound_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    original_connect = socket.socket.connect

    def connect(sock: socket.socket, address: object) -> None:
        if sock.family in {socket.AF_INET, socket.AF_INET6}:
            raise OSError("Outbound network is denied in candidate-route tests")
        original_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)


@pytest.fixture(autouse=True)
def _local_marketplaces(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "perdura.bootstrap.host_runtime_services.open_github_marketplace_source",
        partial(
            open_github_marketplace_source, transport=codex_marketplace_transport()
        ),
    )


def _write_source(root: Path, *, name: str, version: str, description: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": name,
                "version": version,
                "description": description,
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
    entrypoint_root = root / "dev.perdura"
    entrypoint_root.mkdir()
    (entrypoint_root / "plugin.py").write_text(
        "def register(ctx):\n    return None\n",
        encoding="utf-8",
    )
    return root


def _canonical_package_bytes(root: Path) -> bytes:
    """Build the exact canonical archive the Backend would itself produce."""

    return build_canonical_plugin_package(root).content


def _foreign_codex_package_bytes(root: Path) -> bytes:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".codex-plugin").mkdir()
    (root / ".codex-plugin" / "plugin.json").write_text(
        json.dumps(
            {
                "name": "sample-codex",
                "version": "1.0.0",
                "description": "A Codex package admitted through the Dashboard",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
                "hooks": {"SessionStart": []},
                "mcpServers": "./.codex-mcp.json",
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    (root / ".codex-mcp.json").write_text(
        json.dumps(
            {"mcpServers": {"cloud": {"url": "https://mcp.example.test/mcp"}}},
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    entrypoint_root = root / "dev.perdura"
    entrypoint_root.mkdir()
    (entrypoint_root / "plugin.py").write_text(
        "def register(ctx):\n    return None\n",
        encoding="utf-8",
    )
    return _archive_directory(root, "sample-codex.zip")


def _foreign_claude_package_bytes(root: Path) -> bytes:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin").mkdir()
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps(
            {
                "name": "sample-claude",
                "version": "1.0.0",
                "description": "A Claude Code package admitted through the Dashboard",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
                "mcpServers": {
                    "cloud": {
                        "type": "streamable-http",
                        "url": "https://mcp.example.test/claude",
                    }
                },
                "channels": ["not-supported-by-perdura"],
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    entrypoint_root = root / "dev.perdura"
    entrypoint_root.mkdir()
    (entrypoint_root / "plugin.py").write_text(
        "def register(ctx):\n    return None\n",
        encoding="utf-8",
    )
    return _archive_directory(root, "sample-claude.zip")


def _archive_directory(root: Path, filename: str) -> bytes:
    archive_path = root.parent / filename
    with zipfile.ZipFile(archive_path, mode="w") as archive:
        for member in sorted(path for path in root.rglob("*") if path.is_file()):
            archive.write(member, arcname=member.relative_to(root))
    return archive_path.read_bytes()


def _upload(
    client: TestClient,
    content: bytes,
    *,
    idempotency_key: str,
) -> httpx.Response:
    return client.post(
        _IMPORT_PATH,
        files={"file": ("package.zip", content, "application/zip")},
        headers={"Idempotency-Key": idempotency_key},
    )


def _write_cli_json(bin_root: Path, command: str, payload: object) -> None:
    bin_root.mkdir(parents=True, exist_ok=True)
    executable = bin_root / command
    executable.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' {shlex.quote(json.dumps(payload, sort_keys=True))}\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)


def _catalog_versions(client: TestClient, name: str) -> tuple[str, ...]:
    catalog = client.get("/ui-api/v1/plugins/catalog").json()
    families = [item for item in catalog["packages"] if item["name"] == name]
    if not families:
        return ()
    return tuple(entry["version"] for entry in families[0]["versions"])


def _bound_package_names(client: TestClient) -> frozenset[str]:
    catalog = client.get("/ui-api/v1/plugins/catalog")
    assert catalog.status_code == 200, catalog.text
    names = {binding["name"] for binding in catalog.json()["bindings"]["instance"]}
    directory = client.get("/ui-api/v1/workspaces")
    assert directory.status_code == 200, directory.text
    for context in directory.json()["items"]:
        bindings = client.get(f"/ui-api/v1/contexts/{context['context_id']}/plugins")
        assert bindings.status_code == 200, bindings.text
        names.update(
            binding["name"]
            for binding in bindings.json()["bindings"]
            if binding["binding"] is not None
        )
    return frozenset(names)


def test_uploaded_package_is_admitted_once_and_repeats_are_not_a_second_admission(
    tmp_path: Path,
) -> None:
    """One Host admits two packages: one uploaded twice, one that stays unbound."""

    app = create_test_http_app(tmp_path / "instance")
    source = _write_source(
        tmp_path / "sources" / "sample-upload",
        name="sample-upload",
        version="1.0.0",
        description="A package admitted through the Dashboard upload route",
    )
    content = _canonical_package_bytes(source)
    digest = sha256(content).hexdigest()
    unbound = _write_source(
        tmp_path / "sources" / "sample-unbound",
        name="sample-unbound",
        version="1.0.0",
        description="An admitted package stays inactive until a scope binds it",
    )

    with open_test_http_sync_client(app) as client:
        assert _catalog_versions(client, "sample-upload") == ()

        first = _upload(client, content, idempotency_key="admit-sample-upload-1")
        assert first.status_code == 200, first.text
        admitted = first.json()
        # Its register() contributes nothing, which admission says.
        (warning,) = admitted.pop("warnings")
        assert "sample-upload" in warning
        assert admitted == {
            "name": "sample-upload",
            "version": "1.0.0",
            "content_digest": digest,
            "artifact_location": PluginArtifactLocation.CATALOG.value,
            "status": PluginAdmissionStatus.INSTALLED.value,
        }
        assert _catalog_versions(client, "sample-upload") == ("1.0.0",)

        second = _upload(client, content, idempotency_key="admit-sample-upload-2")
        assert second.status_code == 200, second.text
        assert second.json()["status"] == PluginAdmissionStatus.ALREADY_INSTALLED.value
        assert second.json()["content_digest"] == digest
        assert _catalog_versions(client, "sample-upload") == ("1.0.0",)

        # Admission creates no binding at any scope: the bound names are the
        # same before and after the package is admitted.
        bound_before = _bound_package_names(client)
        response = _upload(
            client,
            _canonical_package_bytes(unbound),
            idempotency_key="admit-sample-unbound",
        )
        assert response.status_code == 200, ("unbound admission", response.text)
        assert _bound_package_names(client) == bound_before, "no binding at any scope"


def test_same_version_with_a_different_digest_is_refused(tmp_path: Path) -> None:
    app = create_test_http_app(tmp_path / "instance")
    admitted = _canonical_package_bytes(
        _write_source(
            tmp_path / "sources" / "first" / "sample-conflict",
            name="sample-conflict",
            version="1.0.0",
            description="The package this Backend admitted first",
        )
    )
    conflicting = _canonical_package_bytes(
        _write_source(
            tmp_path / "sources" / "second" / "sample-conflict",
            name="sample-conflict",
            version="1.0.0",
            description="A different package claiming the same exact identity",
        )
    )
    assert admitted != conflicting

    with open_test_http_sync_client(app) as client:
        first = _upload(client, admitted, idempotency_key="admit-sample-conflict-1")
        assert first.status_code == 200, first.text

        second = _upload(client, conflicting, idempotency_key="admit-sample-conflict-2")
        assert second.status_code == 409, second.text
        detail = second.json()["detail"]
        assert detail["code"] == "conflict"
        assert sha256(admitted).hexdigest() in detail["message"]
        assert sha256(conflicting).hexdigest() in detail["message"]
        assert first.json()["content_digest"] == sha256(admitted).hexdigest()


def test_exported_builtin_package_is_refused_because_it_would_shadow_a_builtin(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        exported = client.get(_EXPORT_PATH)
        assert exported.status_code == 200, exported.text

        response = _upload(client, exported.content, idempotency_key="admit-tool-web")
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "conflict"
        assert "Built-in" in detail["message"]
        assert "tool-web" in detail["message"]


def test_a_non_canonical_archive_is_refused_before_any_state_is_touched(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "instance")
    source = _write_source(
        tmp_path / "sources" / "sample-recompressed",
        name="sample-recompressed",
        version="1.0.0",
        description="A package re-zipped outside the canonical encoding",
    )
    recompressed = tmp_path / "sample-recompressed.zip"
    with zipfile.ZipFile(recompressed, mode="w") as archive:
        for member in sorted(path for path in source.rglob("*") if path.is_file()):
            archive.write(member, arcname=member.relative_to(source))

    with open_test_http_sync_client(app) as client:
        response = _upload(
            client,
            recompressed.read_bytes(),
            idempotency_key="admit-sample-recompressed",
        )
        assert response.status_code == 400, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "validation"
        assert "canonical" in detail["message"]
        assert _catalog_versions(client, "sample-recompressed") == ()


def test_an_empty_upload_is_refused_without_reaching_the_catalog(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        response = _upload(client, b"", idempotency_key="admit-empty")
        assert response.status_code == 400, response.text
        assert response.json()["detail"]["code"] == "validation"


def test_the_upload_route_requires_an_idempotency_key(tmp_path: Path) -> None:
    app = create_test_http_app(tmp_path / "instance")
    source = _write_source(
        tmp_path / "sources" / "sample-keyless",
        name="sample-keyless",
        version="1.0.0",
        description="A package uploaded without a mutation identity",
    )

    with open_test_http_sync_client(app) as client:
        response = client.post(
            _IMPORT_PATH,
            files={
                "file": (
                    "package.zip",
                    _canonical_package_bytes(source),
                    "application/zip",
                )
            },
        )
        assert response.status_code == 400, response.text
        assert response.json()["detail"]["code"] == "validation"
        assert _catalog_versions(client, "sample-keyless") == ()


def test_foreign_layouts_are_normalized_and_admitted_with_warning_projection(
    tmp_path: Path,
) -> None:
    """A Codex and a Claude Code layout, each admitted on one Host."""

    app = create_test_http_app(tmp_path / "instance")
    codex = _foreign_codex_package_bytes(tmp_path / "sources" / "sample-codex")
    claude = _foreign_claude_package_bytes(tmp_path / "sources" / "sample-claude")

    with open_test_http_sync_client(app) as client:
        response = _upload(client, codex, idempotency_key="admit-sample-codex")

        assert response.status_code == 200, ("codex", response.text)
        payload = response.json()
        assert payload["name"] == "sample-codex"
        assert payload["status"] == PluginAdmissionStatus.INSTALLED.value
        assert payload["warnings"]
        assert any("hooks" in warning for warning in payload["warnings"]), "codex"
        assert _catalog_versions(client, "sample-codex") == ("1.0.0",)
        detail = client.get("/ui-api/v1/plugins/sample-codex/1.0.0/detail")
        assert detail.status_code == 200, detail.text
        assert detail.json()["mcp_servers"] == [
            {
                "connect_id": "sample-codex/cloud",
                "description": "",
                "key": "cloud",
                "transport": "streamable-http",
                "url": "https://mcp.example.test/mcp",
            }
        ]

        response = _upload(client, claude, idempotency_key="admit-sample-claude")

        assert response.status_code == 200, ("claude", response.text)
        payload = response.json()
        assert payload["name"] == "sample-claude"
        assert payload["status"] == PluginAdmissionStatus.INSTALLED.value
        assert payload["warnings"]
        assert any("channels" in warning for warning in payload["warnings"]), "claude"
        assert _catalog_versions(client, "sample-claude") == ("1.0.0",)


def _put_fake_codex_cli_on_path(
    tmp_path: Path, monkeypatch, *, native: dict[str, str] | None = None
) -> None:
    """Fake `claude`/`codex` CLIs: Codex lists one installed `sample-codex`.

    With `native` its directory holds those files instead of a Codex layout.
    """

    source = tmp_path / "sources" / "installed-codex"
    if native is None:
        _foreign_codex_package_bytes(source)
    for relative, content in (native or {}).items():
        target = source / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    bin_root = tmp_path / "bin"
    _write_cli_json(bin_root, "claude", [])
    _write_cli_json(
        bin_root,
        "codex",
        {
            "installed": [
                {
                    "pluginId": "sample-codex@local",
                    "name": "sample-codex",
                    "version": "1.0.0",
                    "installed": True,
                    "enabled": True,
                    "source": {"source": "local", "path": str(source)},
                }
            ],
            "available": [],
        },
    )
    monkeypatch.setenv(
        "PATH",
        f"{bin_root}{os.pathsep}{os.environ.get('PATH', '')}",
    )


def test_installed_external_candidates_can_be_selected_and_imported(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """The fake Codex CLI's one installed candidate is narrowed, then imported.

    `kind` is an independent filter dimension from `source`: the server -- not
    the Dashboard client -- narrows the unified candidate list by `kind`, with
    the same server-side filter authority `source`/`q` use. The same Host then
    selects and imports that candidate.
    """

    _put_fake_codex_cli_on_path(tmp_path, monkeypatch)
    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        matching = client.get(
            "/ui-api/v1/plugins/import/candidates",
            params={"query": "sample-codex", "kind": "installed"},
        )
        assert matching.status_code == 200, matching.text
        matching_candidates = matching.json()["candidates"]
        assert [
            (candidate["name"], candidate["kind"]) for candidate in matching_candidates
        ] == [("sample-codex", "installed")], "kind narrows to installed"

        non_matching = client.get(
            "/ui-api/v1/plugins/import/candidates",
            params={"query": "sample-codex", "kind": "marketplace_package"},
        )
        assert non_matching.status_code == 200, non_matching.text
        assert all(
            candidate["kind"] == "marketplace_package"
            for candidate in non_matching.json()["candidates"]
        ), "kind narrows to marketplace packages"

        discovery = client.get(
            "/ui-api/v1/plugins/import/candidates",
            params={"source": "codex"},
        )
        assert discovery.status_code == 200, discovery.text
        payload = discovery.json()
        # `source=codex` also reaches the always-on configured GitHub Codex
        # marketplace (GithubMarketplaceCatalogSource), which legitimately
        # owns CODEX alongside this installed-CLI adapter; `q` narrows to the
        # one candidate this fixture's fake CLI reports, rather than assuming
        # the installed CLI is CODEX's only candidate source.
        candidates = [
            candidate
            for candidate in payload["candidates"]
            if candidate["name"] == "sample-codex"
        ]
        assert len(candidates) == 1
        assert candidates[0]["source"] == "codex"
        assert candidates[0]["name"] == "sample-codex"
        assert candidates[0]["status"] == "ready"
        assert candidates[0]["kind"] == "installed"

        imported = client.post(
            "/ui-api/v1/plugins/import/selected",
            json={"candidate_ids": [candidates[0]["candidate_id"]]},
            headers={"Idempotency-Key": "import-installed-sample-codex"},
        )
        assert imported.status_code == 200, imported.text
        result = imported.json()["results"]
        assert len(result) == 1
        assert result[0]["receipt"]["name"] == "sample-codex"
        assert result[0]["receipt"]["status"] == PluginAdmissionStatus.INSTALLED.value
        assert _catalog_versions(client, "sample-codex") == ("1.0.0",)


def _native_manifest(**extension: object) -> str:
    return json.dumps(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "sample-codex",
            "version": "1.0.0",
            "description": "A package in the format of this Host.",
            "extensions": {"dev.perdura": {"abi": 1, **extension}},
        }
    )


_SKILL = "---\nname: lint\ndescription: Lint the change.\n---\nRun the linter.\n"


def _previewed_and_imported(
    client: TestClient, after_preview: Callable[[], None] = lambda: None
) -> tuple[httpx.Response, dict[str, object]]:
    found = client.get(
        "/ui-api/v1/plugins/import/candidates",
        params={"query": "sample-codex", "kind": "installed"},
    )
    [candidate] = found.json()["candidates"]
    chosen = candidate["candidate_id"]
    preview = client.get(
        "/ui-api/v1/plugins/import/contents", params={"candidate_id": chosen}
    )
    after_preview()
    assert _catalog_versions(client, "sample-codex") == ()
    imported = client.post(
        "/ui-api/v1/plugins/import/selected",
        json={"candidate_ids": [chosen]},
        headers={"Idempotency-Key": "import-native"},
    )
    assert imported.status_code == 200, imported.text
    [result] = imported.json()["results"]
    return preview, result


@pytest.mark.parametrize(
    "extra", ["dashboard/index.html", "commands/list.md"], ids=["page", "command"]
)
def test_a_preview_states_the_refusal_of_the_import(
    tmp_path: Path, monkeypatch, extra: str
) -> None:
    """A native package names its App; files of one without it are refused."""

    _put_fake_codex_cli_on_path(
        tmp_path,
        monkeypatch,
        native={
            "plugin.json": _native_manifest(),
            "skills/lint/SKILL.md": _SKILL,
            extra: "Extra",
        },
    )
    with open_test_http_sync_client(
        create_test_http_app(tmp_path / "instance")
    ) as client:
        preview, result = _previewed_and_imported(client)
        assert preview.status_code == 400, preview.text
        stated = preview.json()["detail"]["message"]
        assert "App assets require a UI declaration." in stated
        assert result["receipt"] is None
        assert result["error"] == stated
        assert _catalog_versions(client, "sample-codex") == ()


def test_a_preview_of_an_importable_package_runs_none_of_its_code(
    tmp_path: Path, monkeypatch
) -> None:
    ran = tmp_path / "ran"
    _put_fake_codex_cli_on_path(
        tmp_path,
        monkeypatch,
        native={
            "plugin.json": _native_manifest(
                entrypoint="dev.perdura/plugin.py:register"
            ),
            "skills/lint/SKILL.md": _SKILL,
            "dev.perdura/plugin.py": (
                "from pathlib import Path\n\n"
                f"Path({str(ran)!r}).touch()\n\n\n"
                "def register(ctx):\n    return None\n"
            ),
        },
    )
    with open_test_http_sync_client(
        create_test_http_app(tmp_path / "instance")
    ) as client:

        def nothing_ran() -> None:
            assert not ran.exists()

        preview, result = _previewed_and_imported(client, nothing_ran)
        assert preview.status_code == 200, preview.text
        assert preview.json()["kept"] == [{"kind": "skill", "name": "lint"}]
        assert result["error"] is None, result
        assert _catalog_versions(client, "sample-codex") == ("1.0.0",)
        # Only the admission of the import ran the package.
        assert ran.exists()


def test_the_candidate_route_reports_exactly_the_installed_and_marketplace_sources(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        discovery = client.get("/ui-api/v1/plugins/import/candidates")
        assert discovery.status_code == 200, discovery.text
        marketplace = [
            (item["name"], item["status"])
            for item in discovery.json()["candidates"]
            if item["source"] == "codex" and item["kind"] == "marketplace_package"
        ]
        assert ("sample-tool", "checked_at_import") in marketplace
        assert ("remote-hosted-tool", "unsupported") in marketplace
        reported_sources = {item["source"] for item in discovery.json()["sources"]}
        assert reported_sources == {"claude_code", "codex"}
        assert not any(item["pending"] for item in discovery.json()["sources"])

        partial_scan = client.get(
            "/ui-api/v1/plugins/import/candidates", params={"partial": "true"}
        )
        assert partial_scan.status_code == 200, partial_scan.text
        assert {item["source"] for item in partial_scan.json()["sources"]} == (
            reported_sources
        )

        for parameter, removed_value in (
            ("source", "trusted_connector"),
            ("kind", "remote_connector"),
        ):
            refused = client.get(
                "/ui-api/v1/plugins/import/candidates",
                params={parameter: removed_value},
            )
            assert refused.status_code == 400, refused.text
            refusal = refused.json()["detail"]["detail"]
            assert refusal["refusal"] == "request_validation"
            assert refusal["issues"] == [
                {"location": ["query", parameter], "category": "enum"}
            ]


def test_a_forged_candidate_id_is_refused_before_any_admission(tmp_path: Path) -> None:
    """The signed candidate authority verifies every id at import, not just at

    search time; an id the Host never issued must never reach admission.
    """

    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        before = {
            family["name"]
            for family in client.get("/ui-api/v1/plugins/catalog").json()["packages"]
        }
        imported = client.post(
            "/ui-api/v1/plugins/import/selected",
            json={"candidate_ids": ["codex:forged-not-a-signed-token"]},
            headers={"Idempotency-Key": "import-forged-candidate"},
        )

        assert imported.status_code == 404, imported.text
        detail = imported.json()["detail"]
        assert "invalid signature" in detail["message"]
        assert "forged-not-a-signed-token" in detail["message"]

        after = {
            family["name"]
            for family in client.get("/ui-api/v1/plugins/catalog").json()["packages"]
        }
        assert after == before
