"""Public configuration metadata does not materialize referenced secret values."""

from pathlib import Path

import pytest
from helpers.builtin_plugins import builtin_registry
from helpers.config_service import build_test_config_service
from helpers.context_plugin_services import _call, _harness
from helpers.setup_service import FakeInstanceActorRef
from perdura.abi.plugin.ownership import (
    IMProfileOwner,
    OwnerScopeKind,
    PluginBinding,
    PluginInstanceKey,
)
from perdura.abi.plugin.provider_search import WebSearchProvider
from perdura.abi.plugin.security import SecretLocalDecision, SecretNotBoundError
from perdura.abi.plugin.web_search_configuration import web_search_endpoint
from perdura.abi.tool.availability import AgentRole
from perdura.app.configured_search_service import select_configured_search_service
from perdura.app.context_settings_use_cases import (
    ContextSecretDecisionRequest,
    ContextSettingsUseCases,
)
from perdura.app.plugin.configuration import InstancePluginConfigCommands
from perdura.app.plugin_host.runtime_config_binding import (
    project_context_runtime_config,
)
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.dashboard.context_plugins import (
    ContextPluginBindingDecision,
    ContextPluginBindingRequest,
    ContextPluginConfigPatchRequest,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.instance.settings import instance_execution_settings_with_origin
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    PluginName,
    PluginVersion,
    SecretName,
    SecretRevision,
)
from perdura.primitive.setup_phase import SetupPhase
from pydantic import SecretStr
from returns.result import Success


class RecordingSecretBackend(SecretOperationBackend):
    def __init__(self, root: Path) -> None:
        super().__init__(
            root / "receipts.json", LocalSecretBackend(root / "secrets.json")
        )
        self.value_reads: list[SecretBindingKey] = []

    def resolve(
        self, binding: SecretBindingKey, revision: SecretRevision
    ) -> str | None:
        self.value_reads.append(binding)
        return super().resolve(binding, revision)


def test_context_payload_and_mcp_catalog_read_only_actual_binding_metadata(
    tmp_path: Path,
) -> None:
    backend = RecordingSecretBackend(tmp_path)
    key = SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.CONTEXT, owner_id="parent", name="api"
    )
    command = CommandId("seed-isolated-secret")
    receipt = backend.set(command, key, "isolated-dummy-value")
    assert receipt.revision is not None
    backend.mark_committed(command)
    registry = builtin_registry()
    package = next(
        item
        for item in registry.list_plugin_packages()
        if item.manifest.name == "tool-mcp"
    )
    name = PluginName("tool-mcp")
    parent = ContextRecord(
        context_id=ContextId("parent"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Parent",
        instructions="",
        declarations=ContextDeclarations(
            plugin_bindings=(
                PluginBinding(
                    name=name,
                    version=PluginVersion(str(package.manifest.version)),
                    content_digest=package.content_digest,
                    binding_message_id=MessageId("bound"),
                ),
            ),
            plugin_configurations=(
                ContextPluginConfiguration(
                    name=name,
                    configuration_message_id=MessageId("configured"),
                    config=ValidatedPluginConfig(
                        content_digest=package.content_digest,
                        values={
                            "servers": [
                                {
                                    "name": "server",
                                    "command": "unused",
                                    "env": {
                                        "TOKEN": {
                                            "kind": "opaque_secret_ref",
                                            "name": "api",
                                        },
                                    },
                                }
                            ],
                        },
                    ),
                ),
            ),
            secret_bindings=(
                InstanceSecretBinding(
                    binding_identity=derive_secret_binding_id(
                        CommandId(
                            "snapshot-fixture:test_runtime_config_secret_metadata.py"
                        ),
                        SecretName("api"),
                    ),
                    name=SecretName("api"),
                    revision=receipt.revision,
                ),
            ),
        ),
    )
    child = ContextRecord(
        context_id=ContextId("child"),
        parent_context_id=parent.context_id,
        layer=AgentRole.WORKSPACE,
        title="Child",
        instructions="",
    )
    service = project_context_runtime_config(
        name,
        configuration=resolve_context(ContextLineage(nodes=(parent, child))),
        registry=registry,
        secret_backend=backend,
    )
    assert service.read_plugin_config_payload()["servers"][0]["name"] == "server"
    bindings = service.read_secret_bindings()
    assert tuple(bindings) == ("api",)
    assert bindings["api"].name == "api"
    assert bindings["api"].owner == IMProfileOwner.context(parent.context_id)
    assert (
        bindings["api"].binding_identity
        == parent.declarations.secret_bindings[0].binding_identity
    )
    assert registry.read_mcp_effective_servers(service, ())[0].can_be_called
    assert backend.value_reads == []
    assert service.read_secret_values() == {"api": "isolated-dummy-value"}
    assert backend.value_reads == [key]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "scenario",
    (
        "parent",
        "leaf",
        "ancestor",
        "instance",
        "empty",
        "missing",
        "replacement",
        "stale-instance",
    ),
)
async def test_configured_search_selects_only_actual_source_binding_metadata(
    tmp_path, monkeypatch, scenario
):
    plugins, runtime, backend, materializer = _harness(tmp_path)
    native = builtin_registry()
    package = next(
        item
        for item in native.list_plugin_packages()
        if item.manifest.name == "tool-web"
    )
    materializer.registry.record_plugin_package(package)
    provider = native.plugin_config_provider_for_owner("tool-web", "tool-web")
    assert provider is not None
    materializer.providers = {PluginName("tool-web"): provider}
    config = build_test_config_service(
        tmp_path,
        secret_backend=backend,
        instance_state=lambda: runtime.state,
        plugin_registry=materializer.registry,
    )
    settings = SettingsUseCases(backend, config)
    operator = ContextSettingsUseCases(runtime, config, settings=settings)
    parent_id, child_id = ContextId("parent"), ContextId("leaf")
    bound = await plugins.binding(
        _call("search-bind-parent"),
        parent_id,
        PluginName("tool-web"),
        ContextPluginBindingRequest(
            expected_revision=runtime.states[parent_id].record.revision,
            decision=ContextPluginBindingDecision.BIND,
            version=PluginVersion(str(package.manifest.version)),
        ),
    )
    assert isinstance(bound, Success), bound

    async def store(context, name, key, decision=SecretLocalDecision.BIND):
        result = await operator.decide_secret(
            _call(key),
            context,
            SecretName(name),
            ContextSecretDecisionRequest(
                expected_revision=runtime.states[context].record.revision,
                decision=decision,
                value=SecretStr("isolated-search-value-" + key)
                if decision is SecretLocalDecision.BIND
                else None,
            ),
        )
        assert isinstance(result, Success), result

    await store(parent_id, "TAVILY_API_KEY", "parent-tavily")
    await store(child_id, "TAVILY_API_KEY", "child-tavily-shadow")
    await store(child_id, "BRAVE_API_KEY", "child-brave")
    instance = FakeInstanceActorRef(
        phase=SetupPhase.COMPLETE,
        plugin_bindings=(
            next(
                item
                for item in runtime.states[
                    parent_id
                ].record.declarations.plugin_bindings
                if item.name == "tool-web"
            ),
        ),
    )
    instance_key = await settings.dashboard_write_instance_secret(
        _call("instance-search-key"),
        instance,
        "TAVILY_API_KEY",
        "isolated-instance-search-value",
    )
    assert isinstance(instance_key, Success), instance_key
    instance_owner = PluginInstanceKey(
        owner_kind=OwnerScopeKind.INSTANCE,
        owner_id="instance",
        name="tool-web",
        plugin_version=str(package.manifest.version),
    ).registry_key
    # Context and Instance runtime views have independent provider-owner slots.
    native.register_plugin_config_provider(
        provider, owner=instance_owner, plugin_name="tool-web"
    )
    native.mark_owner_loaded(instance_owner)
    instance_configs = InstancePluginConfigCommands(native, settings)
    await instance_configs.write(
        instance,
        "tool-web",
        str(package.manifest.version),
        {"providers": ["tavily"]},
        IdempotencyKey("instance-search-provider"),
    )
    runtime.state = instance.read_state()
    if scenario not in {"instance", "stale-instance"}:
        scopes = [(parent_id, [] if scenario == "empty" else ["tavily"])]
        if scenario in {"leaf", "ancestor"}:
            scopes.append((child_id, ["brave" if scenario == "leaf" else "tavily"]))
        if scenario == "ancestor":
            await store(
                child_id,
                "TAVILY_API_KEY",
                "inherit-ancestor-key",
                SecretLocalDecision.INHERIT,
            )
        for context, providers in scopes:
            patched = await plugins.patch(
                _call(f"search-provider-{context}"),
                context,
                PluginName("tool-web"),
                ContextPluginConfigPatchRequest(
                    expected_revision=runtime.states[context].record.revision,
                    values={"providers": providers},
                ),
            )
            assert isinstance(patched, Success), patched
    lineage = ContextLineage(
        nodes=(runtime.states[parent_id].record, runtime.states[child_id].record)
    )

    def current():
        actual_lineage = ContextLineage(
            nodes=(runtime.states[parent_id].record, runtime.states[child_id].record)
        )
        return actual_lineage, resolve_context(
            actual_lineage,
            defaults=instance_execution_settings_with_origin(
                instance.state.settings,
                plugin_configurations=instance.state.plugins.configurations,
            ),
        )

    lineage, configuration = current()
    units = materializer.registry.plugin_config_inheritance_units("tool-web")
    reads = []
    actual_resolve = backend.resolve

    def record_resolve(binding, revision):
        reads.append(binding)
        return actual_resolve(binding, revision)

    monkeypatch.setattr(backend, "resolve", record_resolve)
    selected = select_configured_search_service(
        configuration, lineage=lineage, instance=instance.state, inheritance_units=units
    )
    assert reads == []
    if scenario == "empty":
        assert selected is None
        return
    assert selected is not None
    provider = (
        WebSearchProvider.BRAVE if scenario == "leaf" else WebSearchProvider.TAVILY
    )
    assert selected.provider is provider
    assert selected.target.endpoint_identity == web_search_endpoint(provider)
    assert (
        selected.target.service_identity
        == '["plugin_configuration","tool-web","providers","' + provider.value + '"]'
    )
    if scenario in {"instance", "stale-instance"}:
        owner = IMProfileOwner.instance()
        expected = next(
            item
            for item in instance.state.settings.secret_bindings
            if item.name == "TAVILY_API_KEY"
        )
    else:
        context = child_id if scenario == "leaf" else parent_id
        owner = IMProfileOwner.context(context)
        expected = next(
            item
            for item in runtime.states[context].record.declarations.secret_bindings
            if item.name
            == ("BRAVE_API_KEY" if scenario == "leaf" else "TAVILY_API_KEY")
        )
    assert selected.target.owner == (
        IMProfileOwner.context(child_id) if scenario == "ancestor" else owner
    )
    assert selected.credential.owner == owner
    assert selected.credential.binding_identity == expected.binding_identity
    if scenario in {"missing", "replacement"}:
        await store(
            parent_id,
            "TAVILY_API_KEY",
            "disable-selected-key",
            SecretLocalDecision.DISABLE,
        )
        before = len(reads)
        lineage, missing = current()
        with pytest.raises(SecretNotBoundError):
            select_configured_search_service(
                missing,
                lineage=lineage,
                instance=instance.state,
                inheritance_units=units,
            )
        assert len(reads) == before
        if scenario == "replacement":
            await store(parent_id, "TAVILY_API_KEY", "recreate-selected-key")
            lineage, replacement = current()
            before = len(reads)
            changed = select_configured_search_service(
                replacement,
                lineage=lineage,
                instance=instance.state,
                inheritance_units=units,
            )
            assert changed is not None
            assert (
                changed.credential.binding_identity
                != selected.credential.binding_identity
            )
            assert changed.target == selected.target
            assert len(reads) == before
    elif scenario == "stale-instance":
        await instance_configs.write(
            instance,
            "tool-web",
            str(package.manifest.version),
            {"providers": ["brave"]},
            IdempotencyKey("replace-instance-search-selection"),
        )
        before = len(reads)
        with pytest.raises(PermissionError):
            select_configured_search_service(
                configuration,
                lineage=lineage,
                instance=instance.state,
                inheritance_units=units,
            )
        assert len(reads) == before


def test_argument_only_binding_metadata_preserves_context_scope_and_rebind_lifetime(
    tmp_path,
):
    backend = RecordingSecretBackend(tmp_path)
    registry = builtin_registry()
    package = next(
        item
        for item in registry.list_plugin_packages()
        if item.manifest.name == "tool-web"
    )
    name = PluginName("tool-web")

    def binding(owner, secret_name, command_name):
        command = CommandId(command_name)
        key = SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.CONTEXT, owner_id=owner, name=secret_name
        )
        receipt = backend.set(command, key, "isolated-metadata-value")
        backend.mark_committed(command)
        assert receipt.revision is not None
        return InstanceSecretBinding(
            name=SecretName(secret_name),
            revision=receipt.revision,
            binding_identity=derive_secret_binding_id(command, SecretName(secret_name)),
        )

    inherited = binding("parent", "parent-visible", "parent-visible-binding")
    hidden = binding("parent", "disabled", "parent-disabled-binding")
    old = binding("child", "visual-token", "child-first-binding")
    parent = ContextRecord(
        context_id=ContextId("parent"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        instructions="",
        declarations=ContextDeclarations(
            plugin_bindings=(
                PluginBinding(
                    name=name,
                    version=PluginVersion(str(package.manifest.version)),
                    content_digest=package.content_digest,
                    binding_message_id=MessageId("web-bound"),
                ),
            ),
            secret_bindings=(inherited, hidden),
        ),
    )
    child = ContextRecord(
        context_id=ContextId("child"),
        parent_context_id=parent.context_id,
        layer=AgentRole.WORKSPACE,
        instructions="",
        declarations=ContextDeclarations(
            secret_bindings=(old,), disabled_secrets=(SecretName("disabled"),)
        ),
    )

    def projected(record):
        return project_context_runtime_config(
            name,
            configuration=resolve_context(ContextLineage(nodes=(parent, record))),
            registry=registry,
            secret_backend=backend,
        )

    binding("sibling", "sibling-private", "sibling-private-binding")
    private_key = SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.INSTANCE,
        owner_id="local",
        name="provider-private",
    )
    private_command = CommandId("instance-private-binding")
    backend.set(private_command, private_key, "isolated-instance-value")
    backend.mark_committed(private_command)
    first = projected(child)
    first_metadata = first.read_secret_bindings()
    assert set(first_metadata) == {"parent-visible", "visual-token"}
    assert first_metadata["parent-visible"].owner == IMProfileOwner.context(
        parent.context_id
    )
    assert first_metadata["visual-token"].owner == IMProfileOwner.context(
        child.context_id
    )
    assert first_metadata["visual-token"].binding_identity == old.binding_identity
    # These names are not Plugin configuration dependencies and must never be
    # added to the legacy value reader merely to expose their public metadata.
    assert first.read_secret_values() == {}
    assert backend.value_reads == []

    rotated_command = CommandId("child-value-rotation")
    rotated_receipt = backend.set(
        rotated_command,
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.CONTEXT,
            owner_id="child",
            name="visual-token",
        ),
        "isolated-rotated-value",
    )
    backend.mark_committed(rotated_command)
    assert rotated_receipt.revision is not None
    rotated = child.model_copy(
        update={
            "revision": 1,
            "declarations": child.declarations.model_copy(
                update={
                    "secret_bindings": (
                        old.model_copy(update={"revision": rotated_receipt.revision}),
                    )
                }
            ),
        }
    )
    assert (
        projected(rotated).read_secret_bindings()["visual-token"]
        == first_metadata["visual-token"]
    )
    assert backend.value_reads == []
    released = child.model_copy(
        update={
            "revision": 2,
            "declarations": child.declarations.model_copy(
                update={"secret_bindings": ()}
            ),
        }
    )
    assert "visual-token" not in projected(released).read_secret_bindings()
    replacement = binding("child", "visual-token", "child-rebound-binding")
    rebound = released.model_copy(
        update={
            "revision": 3,
            "declarations": released.declarations.model_copy(
                update={"secret_bindings": (replacement,)}
            ),
        }
    )
    rebound_metadata = projected(rebound).read_secret_bindings()
    assert (
        rebound_metadata["visual-token"].binding_identity
        == replacement.binding_identity
    )
    assert rebound_metadata["visual-token"] != first_metadata["visual-token"]
    assert first_metadata["visual-token"].binding_identity == old.binding_identity
    assert set(rebound_metadata) == {"parent-visible", "visual-token"}
    assert projected(rebound).read_secret_values() == {}
    assert backend.value_reads == []
