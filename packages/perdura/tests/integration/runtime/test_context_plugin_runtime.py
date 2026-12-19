"""Real package loading publishes a Context UI through the existing registry."""

import json
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Protocol, runtime_checkable
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile, ZipInfo

import anyio
import pytest
from helpers.context_execution import bind_responsible, read_responsible
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.plugin_classes import resolve_tool_class
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.plugin.hooks import HookPhase, ToolPreUseHookInput
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import PluginBinding, PluginInstanceKey
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    PluginBindingPermissionObject,
)
from perdura.abi.plugin.security import ContextSecretResolverFactory
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_applications import project_context_applications
from perdura.app.context_capabilities import ContextCapabilitiesQuery
from perdura.app.context_permission_rules import materialize_permission_rules
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.context_secrets import ConfiguredContextSecretResolvers
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.context_package_materialization import ContextPluginRuntime
from perdura.infra.plugin.package_archive import (
    CanonicalPluginPackage,
    build_canonical_source_package,
    read_plugin_package_contents,
)
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.agent.plugin_driver_registry import PluginDriverRegistry
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextDefinitionPin,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RunId,
    SecretName,
    StepId,
)

pytestmark = pytest.mark.contract_family("runtime.plugins")

_DASHBOARD_URL = "http://127.0.0.1:8471/dashboard/ui"


def _app_page(link: str) -> tuple[str, str]:
    """The workspace and app a Dashboard link opens on the App page."""
    parts = urlsplit(link)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == _DASHBOARD_URL
    query = parse_qs(parts.query)
    assert query["center"] == ["app"]
    focus = json.loads(query["item"][0])
    assert focus["kind"] == "application"
    return query["context"][0], focus["applicationId"]


def _package(
    registry: PluginRegistry, binding: PluginBinding
) -> PluginPackageRegistration:
    package = registry.plugin_package(binding.name, binding.version)
    if package is None or package.content_digest != binding.content_digest:
        raise ValueError("Fixture Catalog is missing the exact pin")
    return package


@runtime_checkable
class VersionedCallable(Protocol):
    def __call__(self) -> str: ...


def _invoke_versioned_tool(registry: PluginRegistry) -> str:
    tool = resolve_tool_class(registry.discover_modules()["versioned"][0])()
    if not isinstance(tool, VersionedCallable):
        raise TypeError("Package did not provide its callable Tool")
    return tool()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "defect",
    (
        "substitution",
        "manifest-disagreement",
        "manifest-json",
        "mixed-markers",
        "unsafe-path",
        "missing-entrypoint",
        "invalid-manifest",
    ),
)
async def test_runtime_refuses_invalid_pinned_bytes_before_registration(
    tmp_path: Path, defect: str
) -> None:
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "refusal-tool",
            "version": "1.0.0",
            "description": "Refusal fixture",
            "extensions": {
                "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
            },
        }
    )
    (tmp_path / "plugin.json").write_text(
        json.dumps(manifest.model_dump(mode="json", by_alias=True, exclude_none=True))
    )
    (tmp_path / "dev.perdura").mkdir()
    (tmp_path / "dev.perdura/plugin.py").write_text("def register(ctx):\n    pass\n")
    package = build_canonical_source_package(tmp_path)
    read_plugin_package_contents(
        package.content, expected_digest=package.content_digest
    )
    content = package.content
    if defect not in {"substitution", "manifest-disagreement"}:
        output = BytesIO()
        with ZipFile(BytesIO(content)) as original, ZipFile(output, "w") as changed:
            entries = {}
            for info in original.infolist():
                if (
                    defect == "missing-entrypoint"
                    and info.filename == "dev.perdura/plugin.py"
                ):
                    continue
                member = original.read(info)
                if info.filename == "plugin.json":
                    if defect == "manifest-json":
                        member = json.dumps(json.loads(member)).encode("utf-8")
                    elif defect == "invalid-manifest":
                        member = b"{}"
                entries[info.filename] = (info, member)
            if defect in {"mixed-markers", "unsafe-path"}:
                name = (
                    ".codex-plugin/plugin.json"
                    if defect == "mixed-markers"
                    else "../escaped"
                )
                extra = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                extra.compress_type = original.infolist()[0].compress_type
                extra.create_system = 3
                extra.external_attr = (0o100644) << 16
                entries[name] = (extra, b"{}")
            for _, (info, member) in sorted(entries.items()):
                changed.writestr(info, member, compresslevel=9)
        content = output.getvalue()
    if defect == "substitution":
        content += b"substituted"
    digest = (
        package.content_digest
        if defect == "substitution"
        else PluginContentDigest(sha256(content).hexdigest())
    )
    claimed_manifest = (
        manifest.model_copy(update={"description": "Different Catalog"})
        if defect == "manifest-disagreement"
        else manifest
    )
    registration = CanonicalPluginPackage(
        manifest=claimed_manifest, content=content, content_digest=digest
    )
    record = ContextRecord(
        context_id=ContextId("refusal"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Refuse invalid package",
        instructions="Refuse",
        declarations=ContextDeclarations(
            plugin_bindings=(
                PluginBinding(
                    name=PluginName(manifest.name),
                    version=PluginVersion(manifest.version),
                    content_digest=digest,
                    binding_message_id=MessageId("bind"),
                ),
            )
        ),
    )
    configuration = resolve_context(ContextLineage(nodes=(record,)))
    registrations = []

    def factory(
        key: PluginInstanceKey,
        *,
        registry: PluginRegistry,
        driver_registry: PluginDriverRegistry,
        context_secret_resolver_factory: ContextSecretResolverFactory,
    ) -> PluginContext:
        registrations.append(key)
        return PluginContext(
            plugin_name="runtime",
            instance_key=key,
            registry=registry,
            driver_registry=driver_registry,
            context_secret_resolver_factory=context_secret_resolver_factory,
        )

    async with ContextPluginRuntime(
        package_roots=plugin_package_root_store_for_tests(),
        dispatcher_factory=VFSDispatcher,
        cleanup_timeout_seconds=5,
        secret_resolvers=lambda resolved: ConfiguredContextSecretResolvers(
            resolved,
            SecretOperationBackend(
                tmp_path / "operations.json",
                LocalSecretBackend(tmp_path / "secrets.json"),
            ),
        ),
        resolve_package=lambda binding: registration,
        registry=PluginRegistry(),
        context_factory=factory,
    ) as runtime:
        for _ in range(2):
            with pytest.raises(ValueError):
                await runtime.ensure(configuration)
        with pytest.raises(ValueError):
            runtime.runtime_for(configuration)
    assert registrations == []


@pytest.mark.anyio
async def test_shared_package_keeps_factory_state_private_to_each_context(
    tmp_path: Path,
) -> None:
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "stateful-tool",
            "version": "1.0.0",
            "description": "Stateful tool",
            "extensions": {
                "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
            },
        }
    )
    (tmp_path / "plugin.json").write_text(
        json.dumps(manifest.model_dump(mode="json", by_alias=True, exclude_none=True))
    )
    (tmp_path / "dev.perdura").mkdir()
    (tmp_path / "dev.perdura" / "plugin.py").write_text("""
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.specification import ToolTier, ToolCallKind, ToolReturnKind, ToolGist
from perdura.abi.plugin.declarations import PluginToolSurfaceDeclaration
from perdura.abi.plugin.declaration_document import PluginCallableReference, PluginHookDocument, PluginHookSurfaceDocument
from perdura.abi.plugin.hooks import HookPhase, HookRefusal, HookResult
from perdura.abi.execution.syscall import SyscallErrorCode
class Inspect(Tool):
    contract = tool_contract(name="inspect", description="Inspect shared code", signature="versioned.inspect() -> str", tier=ToolTier.SIGNED, call_kind=ToolCallKind.LOCAL, return_kind=ToolReturnKind.VALUE, gist=ToolGist.VALUE, result_authority=MessageAuthority.RUNTIME)
    def __call__(self):
        return "shared"
class CountingHook:
    name = "count"
    def __init__(self):
        self.counter = 0
    async def run(self, hook_input):
        self.counter += 1
        return HookResult(refusal=HookRefusal(code=SyscallErrorCode("fixture_count"), summary="Count calls", details={"count": self.counter}))
def build_hook(ctx):
    return CountingHook()
def register(ctx):
    ctx.declare_tool_surface(PluginToolSurfaceDeclaration(module="versioned", tools=(Inspect,)))
    ctx.declare_hook_surface(PluginHookSurfaceDocument(hooks=(PluginHookDocument(name="count", phase=HookPhase.TOOL_PRE_USE, factory=PluginCallableReference(module="dev.perdura/plugin.py", attribute="build_hook")),)))
""")
    package = build_canonical_source_package(tmp_path)
    catalog = PluginRegistry()
    catalog.record_plugin_package(
        PluginPackageRegistration(
            manifest=manifest,
            root=tmp_path,
            content=package.content,
            content_digest=package.content_digest,
            provided_surfaces=frozenset(),
        )
    )

    def factory(
        key: PluginInstanceKey,
        *,
        registry: PluginRegistry,
        driver_registry: PluginDriverRegistry,
        context_secret_resolver_factory: ContextSecretResolverFactory,
    ) -> PluginContext:
        return PluginContext(
            plugin_name="runtime",
            instance_key=key,
            registry=registry,
            driver_registry=driver_registry,
            context_secret_resolver_factory=context_secret_resolver_factory,
        )

    async with ContextPluginRuntime(
        package_roots=plugin_package_root_store_for_tests(),
        dispatcher_factory=VFSDispatcher,
        cleanup_timeout_seconds=5,
        secret_resolvers=lambda configuration: ConfiguredContextSecretResolvers(
            configuration,
            SecretOperationBackend(
                tmp_path / "secret-operations.json",
                LocalSecretBackend(tmp_path / "secrets.json"),
            ),
        ),
        resolve_package=lambda binding: _package(catalog, binding),
        registry=catalog,
        context_factory=factory,
    ) as runtime:
        views = []
        for name in ("first", "second"):
            record = ContextRecord(
                context_id=ContextId(name),
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title=name,
                instructions="Count",
                declarations=ContextDeclarations(
                    plugin_bindings=(
                        PluginBinding(
                            name=PluginName(manifest.name),
                            version=PluginVersion(manifest.version),
                            content_digest=package.content_digest,
                            binding_message_id=MessageId(name),
                        ),
                    )
                ),
            )
            configuration = resolve_context(ContextLineage(nodes=(record,)))
            await runtime.ensure(configuration)
            views.append(runtime.runtime_for(configuration))
        tool_classes = [
            resolve_tool_class(view.registry.discover_modules()["versioned"][0])
            for view in views
        ]
        assert tool_classes[0] is tool_classes[1]

        async def count(registry: PluginRegistry, context_id: str) -> int:
            (selected,) = registry.hook_registry.hooks_for(
                HookPhase.TOOL_PRE_USE, "versioned.inspect"
            )
            result = await selected.hook.run(
                ToolPreUseHookInput(
                    phase=HookPhase.TOOL_PRE_USE,
                    context_id=ContextId(context_id),
                    run_id=RunId("count"),
                    step_id=StepId("count"),
                    step_seq=0,
                    tool_name="versioned.inspect",
                )
            )
            assert result.refusal is not None
            assert isinstance(result.refusal.details, dict)
            value = result.refusal.details["count"]
            assert isinstance(value, int)
            return value

        assert await count(views[0].registry, "first") == 1
        assert await count(views[1].registry, "second") == 1
        assert await count(views[0].registry, "first") == 2
        assert await count(views[1].registry, "second") == 2
        changed_record = record.model_copy(update={"revision": 1})
        changed_configuration = resolve_context(ContextLineage(nodes=(changed_record,)))
        await runtime.ensure(changed_configuration)
        replacement = runtime.runtime_for(changed_configuration)
        assert (
            resolve_tool_class(replacement.registry.discover_modules()["versioned"][0])
            is tool_classes[0]
        )
        assert replacement.driver_registry is views[-1].driver_registry
        assert await count(replacement.registry, "second") == 3
        assert await count(views[1].registry, "second") == 4
        assert await count(views[0].registry, "first") == 3
        roots = {view.package_roots[0][1] for view in (*views, replacement)}
        # One verified Instance cache entry serves every view of the digest;
        # each view owns its factory instances while sharing imported code.
        assert roots == {
            plugin_package_root_store_for_tests().root / str(package.content_digest)
        }
    # Releasing the views releases their holds; the entry stays a cache entry.
    assert all(root.is_dir() for root in roots)


@pytest.mark.anyio
async def test_two_contexts_keep_distinct_contracts_for_the_same_tool(
    tmp_path: Path,
) -> None:
    registry = PluginRegistry()
    configurations = []
    records = []
    shutdowns = []
    for version in ("1.0.0", "2.0.0"):
        source = tmp_path / version
        (source / "dev.perdura").mkdir(parents=True)
        manifest = PluginManifest.model_validate(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "versioned-tool",
                "version": version,
                "description": "Versioned tool",
                "extensions": {
                    "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
                },
            }
        )
        (source / "plugin.json").write_text(
            json.dumps(
                manifest.model_dump(mode="json", by_alias=True, exclude_none=True)
            )
        )
        (source / "dev.perdura" / "plugin.py").write_text(
            """
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.specification import ToolTier, ToolCallKind, ToolReturnKind, ToolGist
from perdura.abi.plugin.declarations import PluginToolSurfaceDeclaration
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.specification import HandleSpec, HandleLifecycleKind, HandleDisclosureTier
from typing import ClassVar
from pydantic import Field
class VersionHandle(BaseHandle):
    key: str = Field(frozen=True)
    contract: ClassVar[HandleSpec] = HandleSpec(handle_type="VersionHandle", description="Version VERSION", resource_type="versioned", identity_fields=("key",), tier=HandleDisclosureTier.CHAIN, visible_prefix="versioned", lifecycle_kind=HandleLifecycleKind.LOGICAL_VIEW)
class Inspect(Tool):
    contract = tool_contract(name="inspect", description="Version VERSION", signature="versioned.inspect() -> str", tier=ToolTier.SIGNED, call_kind=ToolCallKind.LOCAL, return_kind=ToolReturnKind.VALUE, gist=ToolGist.VALUE, result_authority=MessageAuthority.RUNTIME)
    def __call__(self):
        return "VERSION"
def register(ctx):
    ctx.declare_tool_surface(PluginToolSurfaceDeclaration(module="versioned", tools=(Inspect,), handles=(VersionHandle,)))
""".replace("VERSION", version)
        )
        package = build_canonical_source_package(source)
        registry.record_plugin_package(
            PluginPackageRegistration(
                manifest=manifest,
                root=source,
                content=package.content,
                content_digest=package.content_digest,
                provided_surfaces=frozenset(),
            )
        )
        record = ContextRecord(
            context_id=ContextId(f"context-{version}"),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title=version,
            instructions="Inspect",
            declarations=ContextDeclarations(
                plugin_bindings=(
                    PluginBinding(
                        name=PluginName(manifest.name),
                        version=PluginVersion(version),
                        content_digest=package.content_digest,
                        binding_message_id=MessageId(f"bind-{version}"),
                    ),
                )
            ),
        )
        configurations.append(resolve_context(ContextLineage(nodes=(record,))))
        records.append(record)

    def context_factory(
        key: PluginInstanceKey,
        *,
        registry: PluginRegistry,
        driver_registry: PluginDriverRegistry,
        context_secret_resolver_factory: ContextSecretResolverFactory,
    ) -> PluginContext:
        return PluginContext(
            plugin_name="runtime",
            instance_key=key,
            registry=registry,
            driver_registry=driver_registry,
            context_secret_resolver_factory=context_secret_resolver_factory,
            egress=host_configured_egress,
        )

    async with ContextPluginRuntime(
        package_roots=plugin_package_root_store_for_tests(),
        dispatcher_factory=VFSDispatcher,
        cleanup_timeout_seconds=5,
        secret_resolvers=lambda configuration: ConfiguredContextSecretResolvers(
            configuration,
            SecretOperationBackend(
                tmp_path / "secret-operations.json",
                LocalSecretBackend(tmp_path / "secrets.json"),
            ),
        ),
        resolve_package=lambda binding: _package(registry, binding),
        registry=registry,
        context_factory=context_factory,
    ) as runtime:
        for configuration in configurations:
            await runtime.ensure(configuration)
        views = [runtime.runtime_for(item) for item in configurations]
        for version, view in zip(("1.0.0", "2.0.0"), views, strict=True):

            async def shutdown(version: str = version) -> None:
                shutdowns.append(version)

            owner = view.registry.iter_tool_specs()[0].owner
            view.registry.register_shutdown_callback(shutdown, owner=owner)
        assert [_invoke_versioned_tool(view.registry) for view in views] == [
            "1.0.0",
            "2.0.0",
        ]
        assert [
            view.registry.contract_registry.get_tool("versioned.inspect").description
            for view in views
        ] == ["Version 1.0.0", "Version 2.0.0"]
        assert [
            view.registry.handle_classes.resolve("VersionHandle").contract.description
            for view in views
        ] == ["Version 1.0.0", "Version 2.0.0"]
        denied_record = records[0].model_copy(
            update={
                "declarations": records[0].declarations.model_copy(
                    update={
                        "permissions": materialize_permission_rules(
                            PermissionRulesDraft(
                                rules=(
                                    ObjectPermissionRuleDraft(
                                        object=PluginBindingPermissionObject(
                                            instance_id=LOCAL_INSTANCE_ID,
                                            context_id=records[0].context_id,
                                            package_name="versioned",
                                        ),
                                        level=PermissionLevel.NONE,
                                        lifetime=PermissionRuleLifetime.CONTINUING,
                                    ),
                                )
                            ),
                            context_id=records[0].context_id,
                            goal_epoch=records[0].permission_goal_epoch,
                            command_id=CommandId("deny-versioned-binding"),
                        ),
                    }
                )
            }
        )
        denied_configuration = resolve_context(ContextLineage(nodes=(denied_record,)))
        await runtime.ensure(denied_configuration)
        denied_docs = runtime.runtime_for(
            denied_configuration
        ).registry.build_context_tool_docs_snapshot(denied_configuration)
        assert denied_docs == views[0].registry.build_context_tool_docs_snapshot(
            configurations[0]
        )
        original, replacement = records
        invocation = RunInvocation(
            context_id=original.context_id,
            run_id=RunId("frozen"),
            operation_id=OperationId("invoke"),
        )
        initial = bind_responsible(
            ContextState(
                record=original,
                definition_pins=tuple(
                    ContextDefinitionPin.from_binding(item)
                    for item in original.declarations.plugin_bindings
                ),
            )
        )
        original = initial.record
        admitted = admit_run(
            initial,
            invocation,
            ContextLineage(nodes=(original,)),
            configuration=resolve_context(ContextLineage(nodes=(original,))),
            responsible=read_responsible(initial),
            system_recovery_ceiling=3,
        )
        current = admitted.model_copy(
            update={
                "record": original.model_copy(
                    update={"revision": 1, "declarations": replacement.declarations}
                ),
                "definition_pins": (
                    *admitted.definition_pins,
                    *(
                        ContextDefinitionPin.from_binding(item)
                        for item in replacement.declarations.plugin_bindings
                    ),
                ),
            }
        )

        class Snapshots:
            async def current(self, context_id: ContextId) -> ContextState:
                return (await self.snapshot(context_id)).current_view()

            async def snapshot(self, context_id: ContextId) -> ContextState:
                if context_id != current.record.context_id:
                    raise LookupError("Unknown Context")
                return current

        query = ContextCapabilitiesQuery(
            ContextRuntimeQueries(
                Snapshots(),
                coordinator=ContextAdmissionCoordinator(),
                defaults=ExecutionSettings(),
                materializer=runtime,
            ),
            dashboard_url=_DASHBOARD_URL,
        )
        frozen = await query.read(original.context_id, invocation.run_id)
        live = await query.read(original.context_id)
        assert frozen.plugins[0].version == PluginVersion("1.0.0")
        assert live.plugins[0].version == PluginVersion("2.0.0")
        assert frozen.tools.tool_specs == views[0].registry.iter_tool_specs()
        assert (
            live.tools.tool_specs[0].description
            == views[1].registry.iter_tool_specs()[0].description
        )
        current = current.model_copy(
            update={
                "record": current.record.model_copy(
                    update={
                        "revision": 2,
                        "declarations": ContextDeclarations(
                            disabled_plugins=(PluginName("versioned-tool"),)
                        ),
                    }
                )
            }
        )
        disabled = await query.read(original.context_id)
        assert disabled.plugins == ()
        assert disabled.tools.tool_specs == ()
        assert disabled.disabled_plugins[0].name == PluginName("versioned-tool")
        assert disabled.disabled_plugins[0].origin == disabled.lineage[-1]
        assert await query.read(original.context_id, invocation.run_id) == frozen
    assert sorted(shutdowns) == ["1.0.0", "2.0.0"]


@pytest.mark.anyio
@pytest.mark.parametrize("ui_source", ("register", "manifest", "runtime-root"))
async def test_pinned_builtin_registers_one_ui_and_retains_its_exact_grant(
    tmp_path: Path, ui_source: str
) -> None:
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "reading-desk",
            "version": "1.0.0",
            "description": "A reading desk",
            "extensions": {
                "dev.perdura": {
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "ui": {
                        "path": "dashboard/index.html",
                    }
                    if ui_source == "manifest"
                    else None,
                }
            },
        }
    )
    (tmp_path / "plugin.json").write_text(
        json.dumps(manifest.model_dump(mode="json", by_alias=True, exclude_none=True))
    )
    (tmp_path / "dev.perdura").mkdir()
    (tmp_path / "dashboard").mkdir()
    (tmp_path / "dashboard" / "index.html").write_text("<main>Reading desk</main>")
    (tmp_path / "dev.perdura" / "plugin.py").write_text("""
from pathlib import Path
from perdura.abi.plugin.declarations import PluginUiSurfaceDeclaration
from perdura.abi.plugin.ui import UiView

def register(ctx):
    ctx.declare_ui_surface(PluginUiSurfaceDeclaration(
        view=UiView(path="dashboard/index.html"),))
""")
    if ui_source == "manifest":
        (tmp_path / "dev.perdura" / "plugin.py").write_text(
            "def register(ctx):\n    pass\n"
        )
    elif ui_source == "runtime-root":
        entrypoint = tmp_path / "dev.perdura" / "plugin.py"
        entrypoint.write_text(
            entrypoint.read_text().replace(
                'path="dashboard/index.html"),',
                'path="dashboard/index.html"),\n'
                "        plugin_root=Path(__file__).parent.parent.parent,",
            )
        )
    package = build_canonical_source_package(tmp_path)
    registry = PluginRegistry()
    registry.record_plugin_package(
        PluginPackageRegistration(
            manifest=manifest,
            root=tmp_path,
            content=package.content,
            content_digest=package.content_digest,
            provided_surfaces=frozenset(),
        )
    )

    registry.mark_owner_loaded(str(manifest.name))

    def context_factory(
        key: PluginInstanceKey,
        *,
        registry: PluginRegistry,
        driver_registry: PluginDriverRegistry,
        context_secret_resolver_factory: ContextSecretResolverFactory,
    ) -> PluginContext:
        return PluginContext(
            plugin_name="runtime",
            instance_key=key,
            registry=registry,
            driver_registry=driver_registry,
            context_secret_resolver_factory=context_secret_resolver_factory,
            egress=host_configured_egress,
        )

    runtime = ContextPluginRuntime(
        package_roots=plugin_package_root_store_for_tests(),
        dispatcher_factory=VFSDispatcher,
        cleanup_timeout_seconds=5,
        secret_resolvers=lambda configuration: ConfiguredContextSecretResolvers(
            configuration,
            SecretOperationBackend(
                tmp_path / "secret-operations.json",
                LocalSecretBackend(tmp_path / "secrets.json"),
            ),
        ),
        resolve_package=lambda binding: _package(registry, binding),
        registry=registry,
        context_factory=context_factory,
    )
    binding = PluginBinding(
        name=PluginName(manifest.name),
        version=PluginVersion(manifest.version),
        content_digest=package.content_digest,
        binding_message_id=MessageId("bind"),
    )
    root = ContextRecord(
        context_id=ContextId("research"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Research",
        instructions="Read",
        declarations=ContextDeclarations(
            plugin_bindings=(binding,),
            plugin_configurations=(
                ContextPluginConfiguration(
                    name=binding.name,
                    config=ValidatedPluginConfig(
                        content_digest=binding.content_digest,
                        values={
                            "label": "Research",
                            "credential": {
                                "kind": "opaque_secret_ref",
                                "name": "private",
                            },
                        },
                    ),
                    configuration_message_id=MessageId("configure"),
                ),
            ),
        ),
    )
    configuration = resolve_context(ContextLineage(nodes=(root,)))
    (tmp_path / "dev.perdura" / "plugin.py").write_text(
        "raise RuntimeError('uncommitted edit')"
    )
    if ui_source == "runtime-root":
        async with runtime:
            with pytest.raises(ValueError, match="runtime package roots"):
                await runtime.ensure(configuration)
            assert registry.list_plugin_ui_contributions() == ()
        return
    async with runtime:
        async with anyio.create_task_group() as concurrent:
            for _ in range(8):
                concurrent.start_soon(runtime.ensure, configuration)
        selected_registry = runtime.runtime_for(configuration).registry
        original_view = runtime.runtime_for(configuration)
        granted = root.model_copy(
            update={
                "revision": root.revision + 1,
                "declarations": root.declarations.model_copy(
                    update={
                        "permissions": materialize_permission_rules(
                            PermissionRulesDraft(
                                rules=(
                                    ObjectPermissionRuleDraft(
                                        object=NetworkEndpointPermissionObject(
                                            instance_id=LOCAL_INSTANCE_ID,
                                            namespace=NetworkNamespace.TASK,
                                            host="example.test",
                                            port=443,
                                        ),
                                        level=PermissionLevel.READ_WRITE,
                                        lifetime=PermissionRuleLifetime.CONTINUING,
                                    ),
                                )
                            ),
                            context_id=root.context_id,
                            goal_epoch=root.permission_goal_epoch,
                            command_id=CommandId("grant-example-endpoint"),
                        ),
                    }
                ),
            }
        )
        granted_configuration = resolve_context(ContextLineage(nodes=(granted,)))
        async with anyio.create_task_group() as concurrent:
            for _ in range(8):
                concurrent.start_soon(runtime.ensure, granted_configuration)
        assert (
            runtime.runtime_for(granted_configuration).driver_registry
            is original_view.driver_registry
        )
        declaration = root.declarations.plugin_configurations[0]
        reordered = declaration.model_copy(
            update={
                "config": declaration.config.model_copy(
                    update={
                        "values": dict(
                            reversed(tuple(declaration.config.values.items()))
                        ),
                    }
                ),
            }
        )
        reordered_record = root.model_copy(
            update={
                "declarations": root.declarations.model_copy(
                    update={
                        "plugin_configurations": (reordered,),
                    }
                ),
            }
        )
        reordered_configuration = resolve_context(
            ContextLineage(nodes=(reordered_record,))
        )
        await runtime.ensure(reordered_configuration)
        assert (
            runtime.runtime_for(reordered_configuration).driver_registry
            is original_view.driver_registry
        )
        changed = declaration.model_copy(
            update={
                "config": declaration.config.model_copy(
                    update={
                        "values": {
                            **declaration.config.values,
                            "label": "Changed configuration",
                        },
                    }
                ),
            }
        )
        changed_record = root.model_copy(
            update={
                "declarations": root.declarations.model_copy(
                    update={"plugin_configurations": (changed,)}
                ),
            }
        )
        changed_configuration = resolve_context(ContextLineage(nodes=(changed_record,)))
        await runtime.ensure(changed_configuration)
        assert (
            runtime.runtime_for(changed_configuration).driver_registry
            is not original_view.driver_registry
        )
        backend = SecretOperationBackend(
            tmp_path / "secret-operations.json",
            LocalSecretBackend(tmp_path / "secrets.json"),
        )
        secret_views = []
        for ordinal in range(2):
            command_id = CommandId(f"rotate-view-secret-{ordinal}")
            receipt = backend.set(
                command_id,
                SecretBindingKey(
                    owner_kind=SecretBindingOwnerKind.CONTEXT,
                    owner_id=str(root.context_id),
                    name="private",
                ),
                f"fixture-value-{ordinal}",
            )
            backend.mark_committed(command_id)
            assert receipt.revision is not None
            secret_record = root.model_copy(
                update={
                    "declarations": root.declarations.model_copy(
                        update={
                            "secret_bindings": (
                                InstanceSecretBinding(
                                    binding_identity=derive_secret_binding_id(
                                        CommandId(
                                            "snapshot-fixture:test_context_plugin_runtime.py"
                                        ),
                                        SecretName("private"),
                                    ),
                                    name=SecretName("private"),
                                    revision=receipt.revision,
                                ),
                            ),
                        }
                    ),
                }
            )
            secret_configuration = resolve_context(
                ContextLineage(nodes=(secret_record,))
            )
            await runtime.ensure(secret_configuration)
            secret_views.append(runtime.runtime_for(secret_configuration))
        assert secret_views[0].driver_registry is not original_view.driver_registry
        assert secret_views[0].driver_registry is not secret_views[1].driver_registry
        registrations = selected_registry.list_plugin_ui_contributions()
        assert len(registrations) == 1
        assert registrations[0].plugin_root is not None
        assert registrations[0].plugin_root != tmp_path
        materialized = registrations[0].plugin_root
        assert runtime.runtime_for(configuration).package_root(binding) == materialized
        registered = selected_registry.plugin_package(binding.name, binding.version)
        assert registered is not None
        assert registered.root == materialized
        (application,) = project_context_applications(
            selected_registry,
            bindings=registry,
            context_id=root.context_id,
            configuration=configuration,
        )
        assert application.bridge is not None
        child = ContextRecord(
            context_id=ContextId("child"),
            parent_context_id=root.context_id,
            layer=AgentRole.WORKSPACE,
            title="Child",
            instructions="Read",
            declarations=ContextDeclarations(
                plugin_configurations=(
                    ContextPluginConfiguration(
                        name=binding.name,
                        config=ValidatedPluginConfig(
                            content_digest=binding.content_digest,
                            values={"label": "Child research"},
                        ),
                        configuration_message_id=MessageId("child-configure"),
                    ),
                )
            ),
        )

        class Snapshots:
            async def current(self, context_id: ContextId) -> ContextState:
                return (await self.snapshot(context_id)).current_view()

            async def snapshot(self, context_id: ContextId) -> ContextState:
                if context_id == root.context_id:
                    record = root
                elif context_id == child.context_id:
                    record = child
                else:
                    raise LookupError("Unknown Context")
                return ContextState(
                    record=record,
                    definition_pins=(ContextDefinitionPin.from_binding(binding),),
                )

        queries = ContextRuntimeQueries(
            Snapshots(),
            coordinator=ContextAdmissionCoordinator(),
            defaults=ExecutionSettings(),
            materializer=runtime,
        )
        capabilities = await ContextCapabilitiesQuery(
            queries, dashboard_url=_DASHBOARD_URL
        ).read(root.context_id)
        (capability,) = capabilities.plugins
        assert capability.origin == configuration.lineage[0]
        assert capability.ui is not None
        assert _app_page(capability.ui.app_link) == (root.context_id, application.id)
        assert application.bridge.token not in capability.ui.app_link
        values = {item.field_name: item for item in capability.configuration}
        assert values["label"].value == "Research"
        assert values["label"].origin == configuration.lineage[0]
        assert values["credential"].withheld is True
        assert values["credential"].value is None
        inherited = await ContextCapabilitiesQuery(
            queries, dashboard_url=_DASHBOARD_URL
        ).read(child.context_id)
        assert inherited.plugins[0].ui is not None
        assert _app_page(inherited.plugins[0].ui.app_link) == (
            root.context_id,
            application.id,
        )
        inherited_values = {
            item.field_name: item for item in inherited.plugins[0].configuration
        }
        assert inherited.plugins[0].origin == configuration.lineage[0]
        assert inherited_values["label"].value == "Child research"
        assert inherited_values["label"].origin.context_id == child.context_id
        assert inherited_values["credential"] == values["credential"]
    assert selected_registry.list_plugin_ui_contributions() == ()
    async with ContextPluginRuntime(
        package_roots=plugin_package_root_store_for_tests(),
        dispatcher_factory=VFSDispatcher,
        cleanup_timeout_seconds=5,
        secret_resolvers=lambda configuration: ConfiguredContextSecretResolvers(
            configuration,
            SecretOperationBackend(
                tmp_path / "secret-operations.json",
                LocalSecretBackend(tmp_path / "secrets.json"),
            ),
        ),
        resolve_package=lambda binding: _package(registry, binding),
        registry=registry,
        context_factory=context_factory,
    ) as next_host:
        await next_host.ensure(configuration)
        (restored,) = next_host.runtime_for(
            configuration
        ).registry.list_plugin_ui_contributions()
        assert restored.plugin_root is not None
        # A later Host reuses the same verified store entry of the pinned digest.
        assert restored.plugin_root == materialized
        assert (
            restored.plugin_root / "dashboard" / "index.html"
        ).read_bytes() == b"<main>Reading desk</main>"


def _plugin_source(
    root: Path, name: str
) -> tuple[PluginManifest, CanonicalPluginPackage]:
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": name,
            "version": "1.0.0",
            "description": f"{name} fixture",
            "extensions": {
                "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
            },
        }
    )
    source = root / name
    (source / "dev.perdura").mkdir(parents=True)
    (source / "plugin.json").write_text(
        json.dumps(manifest.model_dump(mode="json", by_alias=True, exclude_none=True))
    )
    (source / "dev.perdura" / "plugin.py").write_text("def register(ctx):\n    pass\n")
    return manifest, build_canonical_source_package(source)


@pytest.mark.anyio
async def test_a_closed_context_releases_the_package_roots_only_it_held(
    tmp_path: Path,
) -> None:
    catalog = PluginRegistry()
    packages: dict[str, CanonicalPluginPackage] = {}
    for name in ("closing-only", "shared"):
        manifest, package = _plugin_source(tmp_path / "sources", name)
        packages[name] = package
        catalog.record_plugin_package(
            PluginPackageRegistration(
                manifest=manifest,
                root=tmp_path / "sources" / name,
                content=package.content,
                content_digest=package.content_digest,
                provided_surfaces=frozenset(),
            )
        )

    def factory(
        key: PluginInstanceKey,
        *,
        registry: PluginRegistry,
        driver_registry: PluginDriverRegistry,
        context_secret_resolver_factory: ContextSecretResolverFactory,
    ) -> PluginContext:
        return PluginContext(
            plugin_name="runtime",
            instance_key=key,
            registry=registry,
            driver_registry=driver_registry,
            context_secret_resolver_factory=context_secret_resolver_factory,
        )

    def configuration(owner: str, names: tuple[str, ...]):
        return resolve_context(
            ContextLineage(
                nodes=(
                    ContextRecord(
                        context_id=ContextId(owner),
                        parent_context_id=None,
                        layer=AgentRole.PERSONAL,
                        title=owner,
                        instructions="Hold",
                        declarations=ContextDeclarations(
                            plugin_bindings=tuple(
                                PluginBinding(
                                    name=PluginName(name),
                                    version=PluginVersion("1.0.0"),
                                    content_digest=packages[name].content_digest,
                                    binding_message_id=MessageId(f"{owner}-{name}"),
                                )
                                for name in names
                            )
                        ),
                    ),
                )
            )
        )

    with InstanceCache.open(tmp_path / "cache") as cache:
        store = PluginPackageRootStore(cache)
        async with ContextPluginRuntime(
            package_roots=store,
            dispatcher_factory=VFSDispatcher,
            cleanup_timeout_seconds=5,
            secret_resolvers=lambda resolved: ConfiguredContextSecretResolvers(
                resolved,
                SecretOperationBackend(
                    tmp_path / "secret-operations.json",
                    LocalSecretBackend(tmp_path / "secrets.json"),
                ),
            ),
            resolve_package=lambda binding: _package(catalog, binding),
            registry=catalog,
            context_factory=factory,
        ) as runtime:
            await runtime.ensure(configuration("closing", ("closing-only", "shared")))
            await runtime.ensure(configuration("open", ("shared",)))
            entries = {
                name: store.root / str(package.content_digest)
                for name, package in packages.items()
            }
            assert all(entry.is_dir() for entry in entries.values())

            await runtime.release_views(ContextId("closing"))
            store.reclaim()

            assert not entries["closing-only"].exists()
            assert entries["shared"].is_dir()
            open_view = runtime.runtime_for(configuration("open", ("shared",)))
            assert open_view.package_roots[0][1] == entries["shared"]
