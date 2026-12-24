from __future__ import annotations

from pathlib import Path

import pytest
from helpers.instance_state import build_empty_instance_state
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.ownership import (
    OwnerScopeKind,
    PluginBinding,
    PluginInstanceKey,
)
from perdura.abi.plugin.port import (
    PluginPort,
    PluginPortActivationPolicy,
    PluginPortAuth,
    PluginPortBinding,
    PluginPortContext,
    PluginPortProvider,
    PluginPortScope,
)
from perdura.abi.plugin.ui import PluginUiRegistration, UiView
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    NotFoundBoundaryError,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_port_use_cases import PluginPortUseCases
from perdura.infra.persistence.fs.path_guard import resolve_confined_dashboard_asset
from perdura.infra.plugin.context_package_materialization import (
    ContextPluginRuntimeView,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    CapabilityToken,
    ContextId,
    InferenceAddress,
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RequestId,
)
from pydantic import BaseModel, ConfigDict
from returns.result import Failure


class _AssetGrants:
    def issue(self, *, plugin_name: str) -> CapabilityToken:
        return CapabilityToken(plugin_name)

    def verify(self, *, plugin_name: str, token: CapabilityToken) -> bool:
        return token == plugin_name

    def resolve(self, token: CapabilityToken) -> str | None:
        del token
        return None


class _Result(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    echoed: str


class _Provider:
    async def invoke(self, context: PluginPortContext) -> BaseModel:
        return _Result(echoed=str(context.request["value"]))


def _fixture(
    *,
    run_scoped: bool = False,
    stale: bool = False,
    foreign_owner: bool = False,
    root: Path | None = None,
    revoked: bool = False,
):
    run_id = InferenceAddress("run-1") if run_scoped else None
    key = PluginInstanceKey(
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id="other" if foreign_owner else "research",
        name="weather",
        plugin_version="1.0.0",
    )
    registration = PluginUiRegistration(
        plugin_name="weather",
        instance_key=key,
        plugin_root=root,
        view=UiView(
            path="dashboard/index.html",
            ports=("weather.query",),
        ),
    )
    port = PluginPort(
        name="weather.lookup",
        input_schema_ref="WeatherQuery",
        output_schema_ref="WeatherResult",
        auth_mode=PluginPortAuth.HOST_BRIDGE_TOKEN,
        scope=PluginPortScope.CONTEXT,
        activation_policy=PluginPortActivationPolicy.REQUIRED,
    )
    provider = PluginPortProvider(
        port_name=port.name,
        provider=_Provider(),
        timeout_ms=100,
    )
    activation_message_id = MessageId("activation-weather")
    plugin_binding = PluginBinding(
        name=PluginName("weather"),
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("a" * 64),
        binding_message_id=activation_message_id,
    )
    configuration = resolve_context(
        ContextLineage(
            nodes=(
                ContextRecord(
                    context_id=ContextId("research"),
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    title="Research",
                    instructions="Read",
                    declarations=ContextDeclarations(
                        plugin_bindings=(plugin_binding,),
                    ),
                ),
            )
        )
    )

    class _Runtime:
        def runtime_for(self, configuration):
            return ContextPluginRuntimeView(
                registry,
                drivers,
                VFSDispatcher(),
                ()
                if root is None
                else (
                    (
                        plugin_binding,
                        PluginModulePackage(
                            name=plugin_binding.name,
                            content_digest=plugin_binding.content_digest,
                            root=root,
                        ),
                    ),
                ),
            )

        def __init__(self) -> None:
            self.active = True
            self.snapshot_calls = 0

        @property
        def state(self) -> InstanceRows:
            return build_empty_instance_state()

        async def require_context_access(self, context_id: ContextId) -> None:
            assert context_id == ContextId("research")
            if not self.active:
                raise ValueError("Context is read-only")

        async def plugin_configuration(
            self, context_id: ContextId, requested_run: InferenceAddress | None
        ) -> ResolvedContext:
            assert context_id == ContextId("research")
            assert requested_run in (None, run_id)
            if not self.active:
                raise ValueError("Context is read-only")
            self.snapshot_calls += 1
            if requested_run is None and revoked:
                return configuration.model_copy(
                    update={
                        "plugins": tuple(
                            item.model_copy(update={"binding": None})
                            for item in configuration.plugins
                        )
                    }
                )
            return configuration

    binding = PluginPortBinding.create(
        instance_key=key,
        activation_message_id=MessageId("stale") if stale else activation_message_id,
        context_id=ContextId("research"),
        inference_id=run_id,
    )
    registry = PluginRegistry()
    registry.register_port(port, owner=key.registry_key)
    registry.register_port_provider(provider, owner=key.registry_key)
    registry.register_ui(
        registration.view,
        owner=key.registry_key,
        plugin_name=registration.plugin_name,
        instance_key=key,
        plugin_root=root,
    )
    directory = PluginRegistry()
    directory.register_plugin_port_binding(binding)
    drivers = RuntimeDriverRegistry(None, browser_driver=None)
    runtime = _Runtime()
    return (
        PluginPortUseCases(
            directory,
            _AssetGrants(),
            runtime,
            resolve_confined_dashboard_asset,
            lambda context, name: Path("/instance") / context / "apps" / name,
        ),
        runtime,
        binding.binding_id,
    )


async def test_call_dispatch_resolves_committed_activation_identity() -> None:
    use_cases, runtime, token = _fixture()

    result = await use_cases.dispatch_call(
        bridge_token=CapabilityToken(token),
        port_name="weather.lookup",
        request={"value": "today"},
    )

    assert result == {"echoed": "today"}


async def test_run_call_binding_uses_exact_context_and_run_identity() -> None:
    use_cases, runtime, token = _fixture(run_scoped=True)

    result = await use_cases.dispatch_call(
        bridge_token=CapabilityToken(token),
        port_name="weather.lookup",
        request={"value": "tomorrow"},
    )

    assert result == {"echoed": "tomorrow"}


async def test_closed_context_plugin_binding_is_rejected_before_actor_access() -> None:
    use_cases, runtime, token = _fixture()
    runtime.active = False

    with pytest.raises(ValueError, match="read-only"):
        await use_cases.dispatch_call(
            bridge_token=CapabilityToken(token),
            port_name="weather.lookup",
            request={"value": "archived"},
        )

    assert runtime.snapshot_calls == 0


@pytest.mark.parametrize("foreign_owner", (False, True))
async def test_changed_activation_or_origin_refuses_old_capability(
    foreign_owner: bool,
) -> None:
    use_cases, runtime, token = _fixture(
        stale=not foreign_owner, foreign_owner=foreign_owner
    )
    with pytest.raises(ValueError, match="stale"):
        await use_cases.dispatch_call(
            bridge_token=CapabilityToken(token),
            port_name="weather.lookup",
            request={"value": "today"},
        )


async def test_asset_capability_cannot_name_a_different_context() -> None:
    use_cases, _, token = _fixture()
    result = await use_cases.authenticate_context_asset(
        bridge_token=CapabilityToken(token),
        context_id=ContextId("other"),
        plugin_name="weather",
    )
    assert isinstance(result, Failure)


@pytest.mark.parametrize(
    ("asset_name", "content"),
    (
        ("index.html", "<main>Research</main>"),
        ("app.js", "window.research = true;"),
        ("style.css", "main { color: navy; }"),
    ),
)
@pytest.mark.parametrize("run_scoped", (False, True))
async def test_real_asset_read_is_confined_and_revalidates_committed_grant(
    tmp_path: Path,
    asset_name: str,
    content: str,
    run_scoped: bool,
) -> None:
    dashboard = tmp_path / "dashboard"
    dashboard.mkdir()
    (dashboard / asset_name).write_text(content)
    (tmp_path / "plugin.json").write_text('{"name":"weather"}')
    use_cases, _, token = _fixture(root=tmp_path, run_scoped=run_scoped)
    capability = CapabilityToken(token)
    authorization = (await use_cases.authenticate_bridge(capability)).unwrap()
    call = BoundaryCallContext(
        request_id=RequestId("assets"),
        principal_id=authorization.principal_id,
        capabilities=authorization.capabilities,
        source_plane=BoundarySourcePlane.BRIDGE,
        trace_context=BoundaryTraceContext(),
    )
    result = await use_cases.read_context_asset(
        call,
        bridge_token=capability,
        context_id=ContextId("research"),
        plugin_name="weather",
        file_path=f"dashboard/{asset_name}",
    )
    assert result.unwrap().content == content.encode()
    manifest = await use_cases.read_context_asset(
        call,
        bridge_token=capability,
        context_id=ContextId("research"),
        plugin_name="weather",
        file_path="plugin.json",
    )
    assert isinstance(manifest, Failure)
    assert isinstance(manifest.failure(), NotFoundBoundaryError)
    escaped = await use_cases.read_context_asset(
        call,
        bridge_token=capability,
        context_id=ContextId("research"),
        plugin_name="weather",
        file_path="../outside",
    )
    assert isinstance(escaped, Failure)


async def test_frozen_run_binding_does_not_restore_a_revoked_live_grant() -> None:
    use_cases, _, token = _fixture(run_scoped=True, revoked=True)
    with pytest.raises(ValueError, match="stale"):
        await use_cases.dispatch_call(
            bridge_token=CapabilityToken(token),
            port_name="weather.lookup",
            request={"value": "today"},
        )
