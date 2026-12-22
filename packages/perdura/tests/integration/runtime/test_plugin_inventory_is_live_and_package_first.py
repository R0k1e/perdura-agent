"""Installed Plugins are read from the live catalog, one package at a time.

Three facts hold together and are easy to break one at a time:

- `workspace.plugins.list` — and the Dashboard catalog reading the same view — is the live
  inventory. The static first hop routes an intent to a surface and then points
  here; it never carries a snapshot of what happens to be installed.
- Every capability a package declares is presented under that package. There is
  no catalog of UIs, hooks, or ports assembled across packages.
- Files that merely sit on disk are not installed. Admission happens through the
  explicit pack/approval/install path, and every admitted package lives in one of
  the two artifact locations the catalog knows about.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest
from helpers.builtin_plugins import register_standard_plugins
from helpers.host_context_observation import wait_for_personal_context
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, open_test_http_sync_client
from perdura.abi.plugin.catalog import PluginArtifactLocation
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.bootstrap import application_host
from perdura.contracts.dashboard.contexts import DashboardContextApplicationListView
from perdura.contracts.dashboard.plugins import (
    DashboardPluginCatalogView,
    DashboardPluginDetailView,
)
from perdura.infra.plugin.package_archive import (
    CanonicalPluginPackage,
    build_canonical_plugin_package,
)
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
    open_builtin_plugin_package_snapshot,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.execution.agent_projection import project_agent_definition
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.plugin.docs import (
    get_module_docs as get_plugin_module_docs,
)

_CATALOG_PATH = "/ui-api/v1/plugins/catalog"
_TOOL_PACKAGE = "tool-web"
_TOOL_PACKAGE_VERSION = "0.1.0"
_UI_PACKAGE = "review-panel"
_FIRST_HOP_PREFIX = "plugin: "

# Every surface is presented under one package. `{name}` and `{version}` mark the
# package coordinates each presenting route is keyed by; none of them is a route
# that lists one surface across packages.
_SURFACE_PRESENTATION: dict[PluginSurface, str] = {
    PluginSurface.TOOL: "/ui-api/v1/plugins/{name}/{version}/detail",
    PluginSurface.SKILL: "/ui-api/v1/plugins/{name}/{version}/detail",
    PluginSurface.MEMORY: "/ui-api/v1/plugins/{name}/{version}/detail",
    PluginSurface.DATA_PLANE: "/ui-api/v1/plugins/{name}/{version}/detail",
    PluginSurface.MESSAGE_GUIDE: "/ui-api/v1/plugins/{name}/{version}/detail",
    PluginSurface.HOOK: "/ui-api/v1/plugins/{name}/{version}/detail",
    PluginSurface.PROVIDER: "/ui-api/v1/plugins/{name}/{version}/detail",
    PluginSurface.IM: "/ui-api/v1/plugins/{name}/{version}/config",
    PluginSurface.UI: "/ui-api/v1/plugins/{name}/{version}/detail",
    PluginSurface.PORT: "/ui-api/v1/plugins/{name}/ports",
    PluginSurface.CONFIG: "/ui-api/v1/plugins/{name}/{version}/config",
    PluginSurface.FILESYSTEM_PLANE: "/ui-api/v1/plugins/{name}/{version}/detail",
}

# Routes a per-UI (or any per-surface) catalog would need. Each stays absent.
_FORBIDDEN_CROSS_PACKAGE_SURFACE_ROUTES: tuple[str, ...] = (
    "/ui-api/v1/plugins/ui/catalog",
    "/ui-api/v1/plugins/uis",
    "/ui-api/v1/plugins/surfaces",
    "/ui-api/v1/plugins/hooks",
    "/ui-api/v1/plugins/ports",
    "/ui-api/v1/ui-catalog",
    "/ui-api/v1/plugins/rescan",
)

_DETAIL_SECTION_FIELDS: tuple[str, ...] = (
    "tools",
    "skills",
    "memory",
    "data_plane",
    "message_guides",
    "hooks",
    "providers",
    "ui",
    "filesystem",
)


def _plugin_first_hop() -> str:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        )
    )
    definition = project_agent_definition(
        base_instructions=("Act.",),
        tool_docs_snapshot=registry.build_tool_docs_snapshot(),
    )
    plugin_capability = next(
        item
        for item in definition.capabilities
        if item.kind == "module" and item.name == "workspace.plugins"
    )
    return f"{_FIRST_HOP_PREFIX}{plugin_capability.description}"


def _write_plugin_source(root: Path, *, name: str, version: str) -> Path:
    """A complete, valid Plugin source tree — the kind `workspace.plugins.dev.pack` accepts."""

    source = root / name
    source.mkdir(parents=True, exist_ok=True)
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": name,
                "version": version,
                "description": "A repository-local Plugin that was never installed.",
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
    entrypoint_root = source / "dev.perdura"
    entrypoint_root.mkdir()
    (entrypoint_root / "plugin.py").write_text(
        "def register(ctx):\n    return None\n", encoding="utf-8"
    )
    return source


def test_catalog_is_the_live_package_inventory_the_first_hop_points_to(
    tmp_path: Path,
) -> None:
    first_hop_before = _plugin_first_hop()
    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        before = DashboardPluginCatalogView.model_validate(
            client.get(_CATALOG_PATH).json()
        )

        source = tmp_path / "sources" / "live-probe"
        source.mkdir(parents=True)
        (source / "plugin.json").write_text(
            json.dumps(
                {
                    "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                    "name": "live-probe",
                    "version": "1.0.0",
                    "description": "A package admitted while the Host runs.",
                    "extensions": {
                        "dev.perdura": {
                            "abi": 1,
                            "entrypoint": "dev.perdura/plugin.py:register",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        (source / "dev.perdura").mkdir()
        (source / "dev.perdura" / "plugin.py").write_text(
            "def register(ctx):\n    return None\n", encoding="utf-8"
        )
        admitted = client.post(
            "/ui-api/v1/plugins/package",
            files={
                "file": (
                    "package.zip",
                    build_canonical_plugin_package(source).content,
                    "application/zip",
                )
            },
            headers={"Idempotency-Key": "admit-live-probe"},
        )
        assert admitted.status_code == 200, admitted.text
        listed = DashboardPluginCatalogView.model_validate(
            client.get(_CATALOG_PATH).json()
        )
        activated = client.post(
            "/ui-api/v1/plugins/live-probe/1.0.0/activate",
            params={"scope": "instance"},
            headers={"Idempotency-Key": "activate-live-probe"},
        )
        assert activated.status_code == 200, activated.text
        active = DashboardPluginCatalogView.model_validate(
            client.get(_CATALOG_PATH).json()
        )
        deactivated = client.post(
            "/ui-api/v1/plugins/live-probe/deactivate",
            params={"scope": "instance"},
            headers={"Idempotency-Key": "deactivate-live-probe"},
        )
        assert deactivated.status_code == 200, deactivated.text
        after = DashboardPluginCatalogView.model_validate(
            client.get(_CATALOG_PATH).json()
        )

    families = {family.name: family for family in before.packages}
    assert _TOOL_PACKAGE in families
    declared = {
        version.version: version.surfaces
        for version in families[_TOOL_PACKAGE].versions
    }
    assert declared[_TOOL_PACKAGE_VERSION], (
        f"the catalog must report what {_TOOL_PACKAGE} declares: {declared}"
    )

    bound = {binding.name: binding for binding in before.bindings.instance}
    assert _TOOL_PACKAGE in bound
    assert bound[_TOOL_PACKAGE].enabled_surfaces, (
        f"an owner binding reports the surfaces it enables: {bound[_TOOL_PACKAGE]}"
    )
    assert set(bound[_TOOL_PACKAGE].enabled_surfaces) <= set(
        declared[_TOOL_PACKAGE_VERSION]
    )

    assert "live-probe" in {family.name for family in listed.packages}
    assert "live-probe" not in {binding.name for binding in listed.bindings.instance}
    assert "live-probe" in {binding.name for binding in active.bindings.instance}, (
        "the catalog is live; adding a binding must change what it reports"
    )
    assert "live-probe" not in {binding.name for binding in after.bindings.instance}, (
        "the catalog is live; removing a binding must change what it reports"
    )
    assert {family.name for family in after.packages} >= {
        family.name for family in before.packages
    }, "a binding change is not a package change; the package family stays listed"
    assert _plugin_first_hop() == first_hop_before
    # The description is the module's prompt_summary rendered whole, with no
    # character bound (SUMMARY-LIMIT-001). Stated against the declared summary
    # itself rather than a sentence quoted from it: quoting made the assertion
    # rot the moment the prose was rewritten, while what this protects -- that
    # the first hop carries the whole declaration, truncated nowhere -- is a
    # property of the two strings and holds whatever the prose says.
    declared_summary = get_plugin_module_docs().prompt_summary
    assert declared_summary
    assert declared_summary in first_hop_before, (
        "the first hop renders the module's prompt_summary whole; "
        f"declared={declared_summary!r} first_hop={first_hop_before!r}"
    )


def test_every_surface_is_presented_under_its_own_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_plugin_source(
        tmp_path / "authored-ui", name=_UI_PACKAGE, version="1.0.0"
    )
    manifest_path = source / "plugin.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["extensions"]["dev.perdura"]["ui"] = {
        "icon": "gauge",
        "path": "dashboard/index.html",
    }
    manifest_path.write_text(json.dumps(manifest))
    (source / "dashboard").mkdir()
    (source / "dashboard" / "index.html").write_text(
        "<!doctype html><title>Review panel</title>"
    )

    @contextmanager
    def fixture_snapshot(
        package_roots: PluginPackageRootStore,
        packages: tuple[CanonicalPluginPackage, ...],
    ):
        with open_builtin_plugin_package_snapshot(package_roots, packages) as current:
            with open_builtin_plugin_package_snapshot(
                package_roots, packages=canonical_builtin_plugin_packages(source.parent)
            ) as extra:
                yield (*current, *extra)

    monkeypatch.setattr(
        application_host, "open_builtin_plugin_package_snapshot", fixture_snapshot
    )
    app = create_test_http_app(tmp_path / "instance")

    for surface, route in _SURFACE_PRESENTATION.items():
        assert "{name}" in route, (
            f"surface {surface.value} must be presented per package, not globally: "
            f"{route}"
        )

    assert set(_SURFACE_PRESENTATION) == set(PluginSurface)

    with open_test_http_sync_client(app) as client:
        detail_response = client.get(
            f"/ui-api/v1/plugins/{_TOOL_PACKAGE}/{_TOOL_PACKAGE_VERSION}/detail"
        )
        assert detail_response.status_code == 200, detail_response.text
        detail = DashboardPluginDetailView.model_validate(detail_response.json())

        ports_response = client.get(f"/ui-api/v1/plugins/{_TOOL_PACKAGE}/ports")
        assert ports_response.status_code == 200, ports_response.text
        config_response = client.get(
            f"/ui-api/v1/plugins/{_TOOL_PACKAGE}/{_TOOL_PACKAGE_VERSION}/config"
        )
        assert config_response.status_code == 200, config_response.text

        portal = client.portal
        if portal is None:
            raise RuntimeError("The HTTP client has no active Host lifespan portal")
        owner = portal.call(wait_for_personal_context, host_server_state(app).services)
        applications_response = client.get(f"/ui-api/v1/contexts/{owner}/applications")
        assert applications_response.status_code == 200, applications_response.text
        applications = DashboardContextApplicationListView.model_validate(
            applications_response.json()
        )

        unavailable = {
            route: client.get(route).status_code
            for route in _FORBIDDEN_CROSS_PACKAGE_SURFACE_ROUTES
        }

    assert detail.name == _TOOL_PACKAGE
    assert detail.version == _TOOL_PACKAGE_VERSION
    for field in _DETAIL_SECTION_FIELDS:
        assert hasattr(detail, field), (
            f"one package detail carries every surface section; missing {field!r}"
        )
    assert detail.tools, "tool_web declares Tools, so its detail must show them"

    assert ports_response.json()["plugin_name"] == _TOOL_PACKAGE
    assert config_response.json()["name"] == _TOOL_PACKAGE

    assert applications.context_id == owner
    assert all(application.context_id == owner for application in applications.items)
    assert all(application.inference_id is None for application in applications.items)
    assert all(application.plugin_name for application in applications.items), (
        "a mounted UI is attributed to the package that ships it, never listed on "
        f"its own: {applications.items}"
    )
    assert _UI_PACKAGE in {
        application.plugin_name for application in applications.items
    }

    assert {
        route for route, status in unavailable.items() if status not in {404, 405}
    } == set(), f"no cross-package surface catalog may exist: {unavailable}"


def test_plugin_source_on_disk_is_not_an_installed_package(tmp_path: Path) -> None:
    instance_root = tmp_path / "instance"
    repository = tmp_path / "repository"
    app = create_test_http_app(instance_root)

    with open_test_http_sync_client(app) as client:
        before = DashboardPluginCatalogView.model_validate(
            client.get(_CATALOG_PATH).json()
        )

        _write_plugin_source(repository, name="review-panel", version="1.0.0")
        _write_plugin_source(instance_root, name="shadow-panel", version="1.0.0")

        after = DashboardPluginCatalogView.model_validate(
            client.get(_CATALOG_PATH).json()
        )

    {family.name for family in after.packages}
    assert after.packages == before.packages

    locations = {
        version.artifact_location
        for family in after.packages
        for version in family.versions
    }
    assert locations <= {
        PluginArtifactLocation.BUILTIN,
        PluginArtifactLocation.CATALOG,
    }, f"an admitted package lives in the Catalog or is host-owned: {locations}"


pytestmark = pytest.mark.contract_family("runtime.plugins")
