"""Public plugin lifecycle behavior contracts.

These tests deliberately observe manifests, load status, registry projections,
and activation/shutdown callbacks. They do not inspect manager internals or
assert callback call order.
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import pytest
from perdura.abi.context import ContextRevision
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.config_provider import PluginConfigProvider
from perdura.abi.plugin.data_plane import (
    DataPlaneContentPath,
    DataPlaneContentRoot,
    DataPlanePathsSource,
)
from perdura.abi.plugin.data_plane_binding import (
    DataPlaneSurfaceBinding,
)
from perdura.abi.plugin.declaration_document import (
    PluginDeclarationDocument,
    PluginGatewaySurfaceDocument,
    gateway_metadata,
)
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import IMProviderSpec
from perdura.abi.plugin.manifest import (
    PluginConfigField,
    PluginConfigSpec,
    PluginDependency,
    PluginManifest,
)
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.port import PluginPort, PluginPortAuth
from perdura.abi.plugin.sandbox_bindings import (
    ToolClassSpec,
)
from perdura.abi.plugin.surfaces import PluginSurface, plugin_surfaces_from_manifest
from perdura.abi.plugin.ui import UiView
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.specification import (
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from perdura.app.plugin_host.activation import PluginActivationRuntimeContext
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadPhase, PluginLoadStatus
from perdura.app.plugin_host.validation.model import ValidationTarget
from perdura.infra.plugin.manager import PluginManager, PluginPackage
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.infra.plugin.validator import validate_plugin_declarations
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.primitive.identities import (
    ContextId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)

_MANIFEST_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
_INERT_REGISTER_MODULE = "def register(ctx):\n    return None\n"


def _manifest(
    name: str,
    *,
    dependencies: tuple[PluginDependency, ...] = (),
    config: PluginConfigSpec | None = None,
) -> PluginManifest:
    perdura_extension: dict[str, object] = {
        "abi": 1,
        "entrypoint": "dev.perdura/plugin.py:register",
        "plugin_dependencies": [
            dependency.model_dump(mode="json") for dependency in dependencies
        ],
    }
    if config is not None:
        perdura_extension["config"] = config.model_dump(mode="json")
    return PluginManifest.model_validate(
        {
            "$schema": _MANIFEST_SCHEMA,
            "name": name,
            "version": "1.0.0",
            "description": f"{name} behavior fixture",
            "extensions": {"dev.perdura": perdura_extension},
        }
    )


def _package(
    tmp_path: Path,
    manifest: PluginManifest,
    *,
    register_module: str = _INERT_REGISTER_MODULE,
) -> PluginPackage:
    root = tmp_path / str(manifest.name)
    root.mkdir()
    (root / "plugin.json").write_text(
        manifest.model_dump_json(by_alias=True, exclude_none=True),
        encoding="utf-8",
    )
    extension_root = root / "dev.perdura"
    extension_root.mkdir()
    (extension_root / "plugin.py").write_text(register_module, encoding="utf-8")
    canonical = build_canonical_plugin_package(root)
    result = validate_plugin_declarations(
        ValidationTarget(
            plugin_dir=root,
            available_plugins=frozenset(
                (dependency.name, dependency.version)
                for dependency in manifest.plugin_dependencies
            ),
        ),
        content_digest=canonical.content_digest,
    )
    assert result.declarations is not None, result.violations
    return PluginPackage(
        manifest=manifest,
        root=root,
        content=canonical.content,
        content_digest=canonical.content_digest,
        declarations=result.declarations,
    )


def _manager(
    packages: tuple[PluginPackage, ...],
    registry: PluginRegistry,
) -> PluginManager:
    return PluginManager(
        PluginContext(
            plugin_name="host",
            egress=host_configured_egress,
            registry=registry,
        ),
        package_loader=lambda: packages,
    )


def test_plugin_dependencies_load_before_dependents(tmp_path: Path) -> None:
    dependency = _manifest("dependency")
    dependent = _manifest(
        "dependent",
        dependencies=(
            PluginDependency(
                name=PluginName("dependency"), version=PluginVersion("1.0.0")
            ),
        ),
    )
    registry = PluginRegistry()

    statuses = _manager(
        (_package(tmp_path, dependent), _package(tmp_path, dependency)), registry
    ).load_plugins()

    assert all(status.status is PluginLoadStatus.LOADED for status in statuses)
    assert tuple(
        package.manifest.name for package in registry.list_plugin_packages()
    ) == (
        PluginName("dependency"),
        PluginName("dependent"),
    )


def test_missing_dependency_is_a_typed_load_failure(tmp_path: Path) -> None:
    missing = _manifest(
        "dependent",
        dependencies=(
            PluginDependency(
                name=PluginName("missing"), version=PluginVersion("1.0.0")
            ),
        ),
    )
    statuses = _manager((_package(tmp_path, missing),), PluginRegistry()).load_plugins()

    assert statuses[0].status is PluginLoadStatus.FAILED
    assert any(
        diagnostic.exception_type == "MissingPluginDependency"
        for diagnostic in statuses[0].diagnostics
    )


class _VisibleTool(Tool):
    contract = tool_contract(
        name="visible",
        description="Returns a stable value.",
        signature="visible() -> int",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def __call__(self) -> int:
        return 7


def test_owner_scope_controls_tool_visibility_and_unload() -> None:
    registry = PluginRegistry()
    context = PluginContext(
        plugin_name="owner-a",
        egress=host_configured_egress,
        registry=registry,
        allowed_surfaces=frozenset({PluginSurface.TOOL}),
    )
    _declare_tools(registry, context.plugin_name, "demo", (_VisibleTool,))

    visible = registry.visible_tool_specs()
    assert tuple(spec.qualified_name for spec in visible) == ("demo.visible",)
    assert visible[0].owner == "owner-a"

    context.rollback_registration()

    assert registry.visible_tool_specs() == ()
    assert registry.iter_tool_specs() == ()


@pytest.mark.anyio
async def test_activation_and_shutdown_are_owner_scoped() -> None:
    registry = PluginRegistry()
    events: list[str] = []
    registry.register_activation_callback(
        lambda ctx: events.append(f"activate:{ctx.owner_id}"),
        owner="owner-a",
    )
    registry.register_shutdown_callback(
        lambda: events.append("shutdown"), owner="owner-a"
    )
    activation = PluginActivationRuntimeContext(
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id="context-1",
        name="owner-a",
        plugin_version="1.0.0",
        context_origin=ContextRevision(context_id=ContextId("context-1"), revision=0),
    )

    await registry.activate_owner("owner-a", activation)
    diagnostics = await registry.shutdown_owner("owner-a")

    assert diagnostics == ()
    assert events == ["activate:context-1", "shutdown"]


class _SecondTool(Tool):
    contract = tool_contract(
        name="second",
        description="Returns another stable value.",
        signature="second() -> int",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def __call__(self) -> int:
        return 11


class _OtherOwnerTool(Tool):
    contract = tool_contract(
        name="other",
        description="Belongs to a different plugin owner.",
        signature="other() -> int",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def __call__(self) -> int:
        return 13


def _gateway_spec(platform: str) -> IMProviderSpec:
    return IMProviderSpec(
        platform=platform,
        connect_tool_name=f"{platform}_connect",
        connect_description=f"Connect the {platform} gateway.",
        connect_signature=f"{platform}.connect()",
        delivery_policy=DeliveryPolicy(
            timeout_seconds=1.0,
            max_attempts=1,
            backoff_seconds=(),
        ),
    )


def _declare_gateway(context: PluginContext, spec: IMProviderSpec) -> None:
    metadata = gateway_metadata(spec)
    digest = PluginContentDigest(
        sha256(metadata.model_dump_json().encode()).hexdigest()
    )
    context.apply_document(
        PluginDeclarationDocument(
            content_digest=digest,
            gateways=(
                PluginGatewaySurfaceDocument(
                    factory=PluginCallableReference(
                        module="runtime", attribute="build"
                    ),
                    metadata=metadata,
                ),
            ),
        ),
        package=PluginModulePackage(
            name=PluginName(context.plugin_name),
            content_digest=digest,
            root=Path(__file__).parent,
        ),
        resolve_reference=PLUGIN_MODULE_LOADER.resolve,
        load_module=PLUGIN_MODULE_LOADER.load_module,
    )


def _port(name: str) -> PluginPort:
    return PluginPort(
        name=name,
        input_schema_ref="#/components/schemas/Request",
        output_schema_ref="#/components/schemas/Result",
        auth_mode=PluginPortAuth.INTERNAL,
    )


def _ui_view(path: str) -> UiView:
    return UiView(path=path)


def _context(registry: PluginRegistry, owner: str) -> PluginContext:
    return PluginContext(
        plugin_name=owner,
        egress=host_configured_egress,
        registry=registry,
    )


def _declare_tools(
    registry: PluginRegistry,
    owner: str,
    module: str,
    tools: tuple[type[Tool], ...],
) -> None:
    for tool in tools:
        registry.register_tool_spec(
            ToolClassSpec(
                module=tool.__module__,
                cls=tool.__name__,
                contract=tool.contract,
                is_async=False,
                pass_context=False,
            ),
            module=module,
            owner=owner,
        )


def _declare_full_surface(registry: PluginRegistry, context: PluginContext) -> None:
    _declare_tools(registry, context.plugin_name, "alpha", (_VisibleTool,))
    _declare_tools(registry, context.plugin_name, "beta", (_SecondTool,))
    for port in (_port("alpha.query"), _port("beta.query")):
        registry.register_port(port, owner=context.plugin_name)
    registry.register_ui(
        _ui_view("dashboard/alpha.html"),
        owner=context.plugin_name,
        plugin_name=context.plugin_name,
    )
    registry.register_data_plane_surface(
        DataPlaneSurfaceBinding(
            section_kind="alpha_guide",
            title="Alpha Guide",
            source=DataPlanePathsSource(
                paths=(
                    DataPlaneContentPath(
                        root=DataPlaneContentRoot.CONTEXT_SHARED,
                        relative_path="alpha/GUIDE.md",
                    ),
                )
            ),
        ),
        owner=context.plugin_name,
    )
    _declare_gateway(context, _gateway_spec("alphagram"))
    registry.register_plugin_config_provider(
        PluginConfigProvider(), owner=context.plugin_name
    )


def test_every_declared_surface_is_discoverable_under_its_plugin_owner() -> None:
    registry = PluginRegistry()
    context = _context(registry, "surface-owner")

    _declare_full_surface(registry, context)

    assert {spec.qualified_name for spec in registry.iter_tool_specs()} == {
        "alpha.visible",
        "beta.second",
    }
    assert all(spec.owner == "surface-owner" for spec in registry.iter_tool_specs())
    assert registry.list_plugin_ports_for_owner("surface-owner") != ()
    assert tuple(
        item.plugin_name for item in registry.list_plugin_ui_contributions()
    ) == ("surface-owner",)
    declared = registry.list_data_plane_surface_declarations(("surface-owner",))
    assert tuple(
        (owned.owner, owned.declaration.section_kind) for owned in declared
    ) == (("surface-owner", "alpha_guide"),)
    assert registry.require_gateway_spec("alphagram").platform == "alphagram"
    assert registry.list_owned_gateway_providers("surface-owner") == ("alphagram",)
    assert (
        registry.plugin_config_provider_for_owner(
            "surface-owner",
            "surface-owner",
        )
        is not None
    )


def test_multiple_contributions_of_one_supported_family_stay_visible() -> None:
    registry = PluginRegistry()
    context = _context(registry, "surface-owner")

    _declare_tools(registry, context.plugin_name, "alpha", (_VisibleTool,))
    _declare_tools(registry, context.plugin_name, "beta", (_SecondTool,))
    registry.register_port(_port("alpha.query"), owner=context.plugin_name)
    registry.register_port(_port("beta.query"), owner=context.plugin_name)
    registry.register_data_plane_surface(
        DataPlaneSurfaceBinding(
            section_kind="alpha_guide",
            title="First Guide",
            source=DataPlanePathsSource(
                paths=(
                    DataPlaneContentPath(
                        root=DataPlaneContentRoot.CONTEXT_SHARED,
                        relative_path="alpha/FIRST.md",
                    ),
                )
            ),
        ),
        owner=context.plugin_name,
    )
    registry.register_data_plane_surface(
        DataPlaneSurfaceBinding(
            section_kind="alpha_guide",
            title="Second Guide",
            source=DataPlanePathsSource(
                paths=(
                    DataPlaneContentPath(
                        root=DataPlaneContentRoot.RUN_WORKDIR,
                        relative_path="alpha/SECOND.md",
                    ),
                )
            ),
        ),
        owner=context.plugin_name,
    )

    assert sorted(registry.discover_modules()) == ["alpha", "beta"]
    assert sorted(spec.qualified_name for spec in registry.iter_tool_specs()) == [
        "alpha.visible",
        "beta.second",
    ]
    assert sorted(
        port.name for port in registry.list_plugin_ports_for_owner("surface-owner")
    ) == ["alpha.query", "beta.query"]
    # Two declarations may share one section kind: a kind states what a
    # section is, not who contributed it. Neither is deduplicated nor refused,
    # and registration order is reading order.
    assert tuple(
        owned.declaration.title
        for owned in registry.list_data_plane_surface_declarations(("surface-owner",))
    ) == ("First Guide", "Second Guide")


def test_duplicate_public_gateway_name_fails_before_second_owner_is_visible() -> None:
    registry = PluginRegistry()
    first = _context(registry, "owner-first")
    second = _context(registry, "owner-second")
    _declare_gateway(first, _gateway_spec("shared"))

    with pytest.raises(ValueError, match="duplicate gateway"):
        _declare_gateway(
            second,
            IMProviderSpec(
                platform="shared",
                connect_tool_name="other_connect",
                connect_description="Another owner claims the same platform.",
                connect_signature="shared.connect()",
                delivery_policy=DeliveryPolicy(
                    timeout_seconds=2.0,
                    max_attempts=1,
                    backoff_seconds=(),
                ),
            ),
        )

    assert registry.list_owned_gateway_providers("owner-second") == ()
    assert registry.require_gateway_spec("shared").connect_tool_name == "shared_connect"


def test_manifest_declared_config_and_probed_surfaces_agree(tmp_path: Path) -> None:
    manifest = _manifest(
        "mixed",
        config=PluginConfigSpec(
            optional=(PluginConfigField(name="MIXED_ENDPOINT"),),
        ),
    )
    registry = PluginRegistry()
    package = _package(
        tmp_path,
        manifest,
        register_module=(
            "from perdura.abi.plugin.data_plane import (\n"
            "    DataPlaneContentPath,\n"
            "    DataPlaneContentRoot,\n"
            "    DataPlanePathsSource,\n"
            ")\n"
            "from perdura.abi.plugin.declaration_document import PluginDataPlaneSurfaceDocument\n"
            "\n"
            "\n"
            "def register(ctx):\n"
            "    ctx.declare_data_plane_surface(\n"
            "        PluginDataPlaneSurfaceDocument(\n"
            "            section_kind='mixed_guide',\n"
            "            title='Mixed Guide',\n"
            "            paths=DataPlanePathsSource(\n"
            "                paths=(\n"
            "                    DataPlaneContentPath(\n"
            "                        root=DataPlaneContentRoot.CONTEXT_SHARED,\n"
            "                        relative_path='MIXED.md',\n"
            "                    ),\n"
            "                )\n"
            "            ),\n"
            "        )\n"
            "    )\n"
        ),
    )
    statuses = _manager((package,), registry).load_plugins()

    assert statuses[0].status is PluginLoadStatus.LOADED
    assert PluginSurface.CONFIG in statuses[0].provided_surfaces
    assert PluginSurface.DATA_PLANE in statuses[0].provided_surfaces
    registration = registry.plugin_package("mixed", "1.0.0")
    assert registration is not None
    assert registration.provided_surfaces == plugin_surfaces_from_manifest(
        manifest,
        frozenset({PluginSurface.DATA_PLANE}),
    )


@pytest.mark.anyio
async def test_cleanup_completes_before_surfaces_become_unavailable() -> None:
    registry = PluginRegistry()
    context = _context(registry, "closing-owner")
    _declare_tools(registry, context.plugin_name, "alpha", (_VisibleTool,))
    observed_during_cleanup: list[int] = []

    def _cleanup() -> None:
        observed_during_cleanup.append(len(registry.iter_tool_specs()))

    registry.register_shutdown_callback(_cleanup, owner="closing-owner")

    diagnostics = await registry.shutdown_owner("closing-owner")
    context.rollback_registration()

    assert diagnostics == ()
    assert observed_during_cleanup == [1]
    assert registry.iter_tool_specs() == ()


@pytest.mark.anyio
async def test_synchronous_and_asynchronous_cleanup_are_both_awaited() -> None:
    registry = PluginRegistry()
    completed: list[str] = []

    async def _async_cleanup() -> None:
        completed.append("async")

    registry.register_shutdown_callback(
        lambda: completed.append("sync"), owner="closing-owner"
    )
    registry.register_shutdown_callback(_async_cleanup, owner="closing-owner")

    diagnostics = await registry.shutdown_owner("closing-owner")

    assert diagnostics == ()
    assert sorted(completed) == ["async", "sync"]


@pytest.mark.anyio
async def test_unload_removes_only_the_closed_owner_contributions() -> None:
    registry = PluginRegistry()
    closing = _context(registry, "closing-owner")
    surviving = _context(registry, "surviving-owner")
    _declare_full_surface(registry, closing)
    _declare_tools(registry, surviving.plugin_name, "gamma", (_OtherOwnerTool,))
    registry.register_port(_port("gamma.query"), owner=surviving.plugin_name)
    _declare_gateway(surviving, _gateway_spec("gammagram"))

    await registry.shutdown_owner("closing-owner")
    closing.rollback_registration()

    assert {spec.qualified_name for spec in registry.iter_tool_specs()} == {
        "gamma.other"
    }
    assert registry.list_plugin_ports_for_owner("closing-owner") == ()
    assert tuple(
        port.name for port in registry.list_plugin_ports_for_owner("surviving-owner")
    ) == ("gamma.query",)
    assert registry.list_plugin_ui_contributions() == ()
    assert registry.list_data_plane_surface_declarations(("closing-owner",)) == ()
    assert registry.list_owned_gateway_providers("closing-owner") == ()
    assert registry.require_gateway_spec("gammagram").platform == "gammagram"


@pytest.mark.anyio
async def test_cleanup_failure_is_reported_as_a_plugin_diagnostic() -> None:
    registry = PluginRegistry()

    def _failing_cleanup() -> None:
        raise RuntimeError("cleanup exploded")

    registry.register_shutdown_callback(_failing_cleanup, owner="closing-owner")

    diagnostics = await registry.shutdown_owner("closing-owner")

    assert len(diagnostics) == 1
    assert diagnostics[0].phase is PluginLoadPhase.SHUTDOWN
    assert diagnostics[0].exception_type == "RuntimeError"
    assert "cleanup exploded" in diagnostics[0].message


@pytest.mark.anyio
async def test_no_closed_owner_surface_remains_callable_after_unload() -> None:
    registry = PluginRegistry()
    closing = _context(registry, "closing-owner")
    _declare_full_surface(registry, closing)

    await registry.shutdown_owner("closing-owner")
    closing.rollback_registration()

    assert (
        registry.plugin_config_provider_for_owner(
            "closing-owner",
            "closing-owner",
        )
        is None
    )
    assert registry.resolve_callable_owner("alpha.visible") is None
    assert registry.list_plugin_port_names() == ()
    with pytest.raises(ValueError, match="unknown platform"):
        registry.require_gateway_spec("alphagram")
