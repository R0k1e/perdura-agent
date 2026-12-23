"""Plugin release and disable retain distinct recursive declaration meanings."""

import pytest
from helpers.context_definitions import context_commands
from helpers.declared_waker_fixtures import state_with_active_step
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.im_profile import IMPluginConfig
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.definitions import (
    context_message_definitions,
)
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextDefinitionPin,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.plugin_commands import (
    ConfigureContextPlugin,
    ContextBuiltinPluginUpgrade,
    DisableContextPlugin,
    InferenceBuiltinPluginUpgrade,
    ReleaseContextPlugin,
    ReleaseContextPluginConfiguration,
    RunBuiltinReplacement,
    UpgradeContextBuiltinPlugins,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.security_commands import ContextSecretChanged
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.kernel.run.configuration_storage import configuration_ref
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RunId,
    RuntimeComponentId,
    SecretName,
    SecretRevision,
)


def _builtin_upgrade_case():
    old = PluginBinding(
        name=PluginName("im"),
        version=PluginVersion("0.1.0"),
        content_digest=PluginContentDigest("a" * 64),
        binding_message_id=MessageId("old-binding"),
    )
    new = old.model_copy(
        update={
            "content_digest": PluginContentDigest("b" * 64),
            "binding_message_id": MessageId("upgrade"),
        }
    )
    config = ContextPluginConfiguration(
        name=old.name,
        config=ValidatedPluginConfig(
            content_digest=old.content_digest, values={"region": "eu"}
        ),
        configuration_message_id=MessageId("old-config"),
    )
    upgraded_config = config.model_copy(
        update={
            "config": config.config.model_copy(
                update={"content_digest": new.content_digest}
            ),
            "configuration_message_id": MessageId("upgrade"),
        }
    )
    record = ContextRecord(
        context_id=ContextId("upgrade-context"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Existing context",
        instructions="Preserve this goal",
        opened_message_id=MessageId("opened"),
        declarations=ContextDeclarations(
            plugin_bindings=(old,), plugin_configurations=(config,)
        ),
    )
    state = ContextState(
        record=record,
        definition_pins=(ContextDefinitionPin.from_binding(old),),
    )
    request = UpgradeContextBuiltinPlugins(
        context_id=record.context_id,
        expected_revision=0,
        expected_log_position=int(state.log_position),
        upgrades=(
            ContextBuiltinPluginUpgrade(
                old_binding=old, new_binding=new, configuration=upgraded_config
            ),
        ),
        message_id=MessageId("upgrade"),
        occurred_at=OccurredAt(10),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("operator"),
        ),
    )
    return state, request


def _upgrade_definition():
    return next(
        item
        for item in context_commands(
            ExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(item.name) == "context.upgrade_builtin_plugins"
    )


def test_builtin_upgrade_rebinds_configuration_and_preserves_history_atomically():
    state, request = _builtin_upgrade_case()
    command = _upgrade_definition()
    assert command.authorizer(request, state)
    (fact,) = command.decision(request, state)
    definition = next(
        item for item in context_message_definitions() if item.name == fact.meta.name
    )
    updated = definition.reducer(state, fact)
    assert isinstance(updated, ContextState)
    assert updated.record.revision == 1
    assert updated.record.declarations.plugin_bindings == (
        request.upgrades[0].new_binding,
    )
    assert updated.record.declarations.plugin_configurations == (
        request.upgrades[0].configuration,
    )
    assert updated.record.instructions == state.record.instructions
    assert (
        updated.record.declarations.permissions == state.record.declarations.permissions
    )
    assert tuple(head for item in updated.work.items for head in item.results) == tuple(
        item.results for item in state.work.items
    )
    assert updated.runs == state.runs
    assert set(state.definition_pins).issubset(updated.definition_pins)
    assert (
        ContextDefinitionPin.from_binding(request.upgrades[0].new_binding)
        in updated.definition_pins
    )


@pytest.mark.parametrize("late_invalid", (False, True))
def test_builtin_upgrade_has_one_atomic_fact_for_multiple_local_bindings(late_invalid):
    state, request = _builtin_upgrade_case()
    first = request.upgrades[0]
    old = first.old_binding.model_copy(update={"name": PluginName("weixin")})
    new = first.new_binding.model_copy(update={"name": old.name})
    declarations = state.record.declarations.model_copy(
        update={"plugin_bindings": (*state.record.declarations.plugin_bindings, old)}
    )
    state = state.model_copy(
        update={
            "record": state.record.model_copy(update={"declarations": declarations}),
            "definition_pins": (
                *state.definition_pins,
                ContextDefinitionPin.from_binding(old),
            ),
        }
    )
    second = ContextBuiltinPluginUpgrade(old_binding=old, new_binding=new)
    if late_invalid:
        second = second.model_copy(
            update={
                "old_binding": old.model_copy(
                    update={"content_digest": PluginContentDigest("c" * 64)}
                )
            }
        )
    request = request.model_copy(update={"upgrades": (first, second)})
    before = state.model_dump(mode="json")
    if late_invalid:
        with pytest.raises(ContextCommandRefused):
            _upgrade_definition().decision(request, state)
        assert state.model_dump(mode="json") == before
        return
    (fact,) = _upgrade_definition().decision(request, state)
    definition = next(
        item for item in context_message_definitions() if item.name == fact.meta.name
    )
    updated = definition.reducer(state, fact)
    assert isinstance(updated, ContextState)
    assert updated.record.revision == state.record.revision + 1
    assert updated.record.declarations.plugin_bindings == (
        first.new_binding,
        second.new_binding,
    )
    assert updated.record.declarations.plugin_configurations == (first.configuration,)
    assert state.model_dump(mode="json") == before


def test_builtin_upgrade_refuses_adding_configuration_or_repeated_selection():
    state, request = _builtin_upgrade_case()
    state = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={
                    "declarations": state.record.declarations.model_copy(
                        update={"plugin_configurations": ()}
                    )
                }
            )
        }
    )
    with pytest.raises(ContextCommandRefused, match="cannot add configuration"):
        _upgrade_definition().decision(request, state)
    request = request.model_copy(
        update={"upgrades": (request.upgrades[0], request.upgrades[0])}
    )
    with pytest.raises(ContextCommandRefused, match="repeats"):
        _upgrade_definition().decision(request, state)


def test_builtin_upgrade_configuration_preserves_json_value_types():
    state, request = _builtin_upgrade_case()
    previous = state.record.declarations.plugin_configurations[0]
    previous = previous.model_copy(
        update={
            "config": previous.config.model_copy(update={"values": {"enabled": True}})
        }
    )
    state = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={
                    "declarations": state.record.declarations.model_copy(
                        update={"plugin_configurations": (previous,)}
                    )
                }
            )
        }
    )
    upgrade = request.upgrades[0]
    assert upgrade.configuration is not None
    replacement = upgrade.configuration.model_copy(
        update={
            "config": upgrade.configuration.config.model_copy(
                update={"values": {"enabled": 1}}
            )
        }
    )
    request = request.model_copy(
        update={
            "upgrades": (upgrade.model_copy(update={"configuration": replacement}),)
        }
    )
    with pytest.raises(ContextCommandRefused, match="preserve"):
        _upgrade_definition().decision(request, state)


def test_builtin_upgrade_keeps_a_refused_configuration_for_its_old_content():
    state, request = _builtin_upgrade_case()
    upgrade = request.upgrades[0]
    saved = state.record.declarations.plugin_configurations
    request = request.model_copy(
        update={
            "upgrades": (
                upgrade.model_copy(
                    update={"configuration": None, "refusal": "region is reserved"}
                ),
            )
        }
    )

    (fact,) = _upgrade_definition().decision(request, state)
    definition = next(
        item for item in context_message_definitions() if item.name == fact.meta.name
    )
    declarations = definition.reducer(state, fact).record.declarations

    assert declarations.plugin_bindings == (upgrade.new_binding,)
    assert declarations.plugin_configurations == saved


@pytest.mark.parametrize(
    "fault",
    (
        "revision",
        "log_position",
        "old_binding",
        "name",
        "message",
        "configuration_missing",
        "configuration_values",
        "configuration_digest",
        "configuration_message",
        "same_digest",
    ),
)
def test_builtin_upgrade_refuses_changed_preview_or_configuration(fault):
    state, request = _builtin_upgrade_case()
    upgrade = request.upgrades[0]
    assert upgrade.configuration is not None
    if fault == "revision":
        request = request.model_copy(update={"expected_revision": 1})
    elif fault == "log_position":
        request = request.model_copy(update={"expected_log_position": 1})
    elif fault == "old_binding":
        upgrade = upgrade.model_copy(
            update={
                "old_binding": upgrade.old_binding.model_copy(
                    update={"binding_message_id": MessageId("other")}
                )
            }
        )
    elif fault == "name":
        upgrade = upgrade.model_copy(
            update={
                "new_binding": upgrade.new_binding.model_copy(
                    update={"name": PluginName("other")}
                )
            }
        )
    elif fault == "message":
        upgrade = upgrade.model_copy(
            update={
                "new_binding": upgrade.new_binding.model_copy(
                    update={"binding_message_id": MessageId("other")}
                )
            }
        )
    elif fault == "configuration_missing":
        upgrade = upgrade.model_copy(update={"configuration": None})
    elif fault == "configuration_values":
        upgrade = upgrade.model_copy(
            update={
                "configuration": upgrade.configuration.model_copy(
                    update={
                        "config": upgrade.configuration.config.model_copy(
                            update={"values": {"region": "us"}}
                        )
                    }
                )
            }
        )
    elif fault == "configuration_digest":
        upgrade = upgrade.model_copy(
            update={
                "configuration": upgrade.configuration.model_copy(
                    update={
                        "config": upgrade.configuration.config.model_copy(
                            update={
                                "content_digest": upgrade.old_binding.content_digest
                            }
                        )
                    }
                )
            }
        )
    elif fault == "configuration_message":
        upgrade = upgrade.model_copy(
            update={
                "configuration": upgrade.configuration.model_copy(
                    update={"configuration_message_id": MessageId("other")}
                )
            }
        )
    elif fault == "same_digest":
        upgrade = upgrade.model_copy(
            update={
                "new_binding": upgrade.new_binding.model_copy(
                    update={"content_digest": upgrade.old_binding.content_digest}
                )
            }
        )
    request = request.model_copy(update={"upgrades": (upgrade,)})
    with pytest.raises(ContextCommandRefused):
        _upgrade_definition().decision(request, state)


@pytest.mark.parametrize(
    "input_model,command_name,enabled",
    (
        (ReleaseContextPlugin, "context.release_plugin", True),
        (DisableContextPlugin, "context.disable_plugin", False),
    ),
)
def test_release_inherits_parent_while_disable_explicitly_masks(
    input_model, command_name, enabled
):
    name = PluginName("browser")
    binding = PluginBinding(
        name=name,
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("a" * 64),
        binding_message_id=MessageId("bound"),
    )
    root = ContextRecord(
        context_id=ContextId("root"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Parent",
        instructions="",
        declarations=ContextDeclarations(plugin_bindings=(binding,)),
    )
    child = ContextRecord(
        context_id=ContextId("child"),
        parent_context_id=root.context_id,
        layer=AgentRole.WORKSPACE,
        title="Child",
        instructions="",
        opened_message_id=MessageId("opened"),
        declarations=ContextDeclarations(plugin_bindings=(binding,)),
    )
    state = ContextState(
        record=child,
        definition_pins=(ContextDefinitionPin.from_binding(binding),),
    )
    command = input_model(
        context_id=child.context_id,
        expected_revision=0,
        name=name,
        message_id=MessageId("edited"),
        occurred_at=OccurredAt(1),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("operator"),
        ),
    )
    definition = next(
        item
        for item in context_commands(
            ExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(item.name) == command_name
    )
    assert definition.authorizer(command, state)
    (fact,) = definition.decision(command, state)
    reducer = next(
        item.reducer
        for item in context_message_definitions()
        if item.name == fact.meta.name
    )
    updated = reducer(state, fact)
    assert isinstance(updated, ContextState)
    resolved = resolve_context(ContextLineage(nodes=(root, updated.record)))
    assert (resolved.plugins[0].binding is not None) == enabled
    assert updated.record.revision == 1
    assert updated.definition_pins == state.definition_pins


def test_configure_and_release_preserve_canonical_message_identity():
    record = ContextRecord(
        context_id=ContextId("config"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Config",
        instructions="",
        opened_message_id=MessageId("opened"),
    )
    state = ContextState(
        record=record,
    )
    declaration = ContextPluginConfiguration(
        name=PluginName("mail"),
        config=ValidatedPluginConfig(
            content_digest=PluginContentDigest("a" * 64), values={"region": "eu"}
        ),
        configuration_message_id=MessageId("configured"),
    )
    request = ConfigureContextPlugin(
        context_id=record.context_id,
        expected_revision=0,
        configuration=declaration,
        message_id=declaration.configuration_message_id,
        occurred_at=OccurredAt(1),
        source=RuntimeMessageSource(
            component_id=RuntimeComponentId("test"),
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
        ),
    )
    commands = {
        str(item.name): item
        for item in context_commands(
            ExecutionConfig(runtime_operation_timeout_seconds=5)
        )
    }
    messages = {str(item.name): item for item in context_message_definitions()}
    (fact,) = commands["context.configure_plugin"].decision(request, state)
    configured = messages[str(fact.meta.name)].reducer(state, fact)
    assert configured.record.declarations.plugin_configurations == (declaration,)
    released = ReleaseContextPluginConfiguration(
        context_id=record.context_id,
        expected_revision=1,
        name=declaration.name,
        message_id=MessageId("released"),
        occurred_at=OccurredAt(2),
        source=request.source,
    )
    (fact,) = commands["context.release_plugin_configuration"].decision(
        released, configured
    )
    reset = messages[str(fact.meta.name)].reducer(configured, fact)
    assert reset.record.declarations.plugin_configurations == ()
    assert reset.record.revision == 2


def _secret_configuration(*, changes: tuple[ContextSecretChanged, ...] = ()):
    owner = ContextId("secret-owner")
    declarations = ContextDeclarations(
        disabled_secrets=(SecretName("api-token"),),
        secret_bindings=(
            InstanceSecretBinding(
                binding_identity=derive_secret_binding_id(
                    CommandId("snapshot-fixture:test_plugin_commands.py"),
                    SecretName("retained"),
                ),
                name=SecretName("retained"),
                revision=SecretRevision("old"),
            ),
        ),
    )
    state = ContextState(
        record=ContextRecord(
            context_id=owner,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Secrets",
            instructions="",
            opened_message_id=MessageId("opened"),
            declarations=declarations,
        ),
    )
    request = ConfigureContextPlugin(
        context_id=owner,
        expected_revision=0,
        configuration=ContextPluginConfiguration(
            name=PluginName("transport"),
            configuration_message_id=MessageId("configured-with-secrets"),
            config=ValidatedPluginConfig(
                content_digest=PluginContentDigest("a" * 64),
                values={
                    "profiles": [
                        {
                            "name": "main",
                            "secret_refs": {
                                "token": {
                                    "kind": "opaque_secret_ref",
                                    "name": "api-token",
                                }
                            },
                        }
                    ],
                    "authorization": "Bearer ${perdura.secret:second-token}",
                    "existing": {
                        "kind": "opaque_secret_ref",
                        "name": "inherited-token",
                    },
                },
            ),
        ),
        secret_changes=changes,
        message_id=MessageId("configured-with-secrets"),
        occurred_at=OccurredAt(1),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("operator"),
        ),
    )
    command = next(
        item
        for item in context_commands(
            ExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(item.name) == "context.configure_plugin"
    )
    return state, request, command


def _prepared_secret(name: str) -> ContextSecretChanged:
    return ContextSecretChanged(
        context_id=ContextId("secret-owner"),
        expected_revision=0,
        name=SecretName(name),
        decision=SecretLocalDecision.BIND,
        binding=InstanceSecretBinding(
            binding_identity=derive_secret_binding_id(
                CommandId("snapshot-fixture:test_plugin_commands.py"), SecretName(name)
            ),
            name=SecretName(name),
            revision=SecretRevision(f"prepared-{name}"),
        ),
    )


def _configure_plugin(state, request):
    command = next(
        item
        for item in context_commands(
            ExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if item.input_model is ConfigureContextPlugin
    )
    return command.decision(request, state)


def _im_setup_continuation(profile_name: str, lifecycle_name: str):
    state = state_with_active_step()
    binding = PluginBinding(
        name=PluginName("comms.example"),
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("a" * 64),
        binding_message_id=MessageId("im-bound"),
    )
    state = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={
                    "opened_message_id": MessageId("opened"),
                    "declarations": state.record.declarations.model_copy(
                        update={"plugin_bindings": (binding,)}
                    ),
                }
            ),
            "definition_pins": (ContextDefinitionPin.from_binding(binding),),
        }
    )
    run_id = state.runs[-1].invocation.run_id
    step_id = state.steps[-1].step_id
    source_id = OperationId("im-setup-source")
    lifecycle_id = OperationId("im-setup-lifecycle")
    tool_name = "comms.example.setup.begin"
    source = OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=source_id,
        context_id=state.record.context_id,
        run_id=run_id,
        origin=StepOperationOrigin(step_id=step_id),
        request=SyscallRequest(
            name=SyscallName("im.setup.begin"),
            result_authority=MessageAuthority.RUNTIME,
            tool_name=tool_name,
            arguments={"scope": "context", "name": "main"},
        ),
        request_message_id=MessageId("im-setup-source-requested"),
        requested_at=OccurredAt(3),
        deadline_at=OccurredAt(30),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId("im-setup-source-settled"),
        terminal_at=OccurredAt(4),
        result=SyscallResult(value={}),
    )
    lifecycle = OperationRecord(
        host_handle_source_operation_id=source_id,
        operation_id=lifecycle_id,
        context_id=state.record.context_id,
        run_id=run_id,
        origin=StepOperationOrigin(step_id=step_id),
        request=SyscallRequest(
            name=SyscallName("im.setup.lifecycle"),
            result_authority=MessageAuthority.RUNTIME,
            tool_name=tool_name,
            arguments={
                "kind": "im_setup_lifecycle",
                "session_id": "setup-session",
                "name": lifecycle_name,
                "source_operation_id": str(source_id),
                "provider_binding": {
                    "name": "comms.example",
                    "content_digest": "a" * 64,
                },
            },
        ),
        request_message_id=MessageId("im-setup-lifecycle-requested"),
        requested_at=OccurredAt(3),
        deadline_at=OccurredAt(30),
        phase=OperationPhase.EXECUTING,
    )
    state = state.model_copy(
        update={"operations": OperationState(operations=(source, lifecycle))}
    )
    request = ConfigureContextPlugin(
        context_id=state.record.context_id,
        expected_revision=state.record.revision,
        configuration=ContextPluginConfiguration(
            name=PluginName("comms.example"),
            config=ValidatedPluginConfig(
                content_digest=PluginContentDigest("a" * 64),
                values=IMPluginConfig(
                    profiles=({"name": profile_name, "enabled": True},)
                ).model_dump(mode="json"),
            ),
            configuration_message_id=MessageId("im-profile-configured"),
        ),
        message_id=MessageId("im-profile-configured"),
        occurred_at=OccurredAt(5),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test"),
        ),
        lifecycle_operation_id=lifecycle_id,
        lifecycle_session_id="setup-session",
    )
    return state, request


@pytest.mark.parametrize(
    ("profile_name", "lifecycle_name", "accepted"),
    (("main", "main", True), ("other", "main", False), ("other", "other", False)),
)
def test_im_setup_continuation_only_writes_its_admitted_profile(
    profile_name: str, lifecycle_name: str, accepted: bool
):
    state, request = _im_setup_continuation(profile_name, lifecycle_name)
    if accepted:
        _configure_plugin(state, request)
    else:
        with pytest.raises(ContextCommandRefused):
            _configure_plugin(state, request)


def _replace_im_setup_operation(state: ContextState, changed: OperationRecord):
    operations = tuple(
        changed if item.operation_id == changed.operation_id else item
        for item in state.operations.operations
    )
    return state.model_copy(
        update={"operations": OperationState(operations=operations)}
    )


@pytest.mark.parametrize(
    "identity_mismatch",
    (
        "lifecycle-operation",
        "context",
        "run",
        "attempt",
        "source-operation",
        "session",
        "provider-tool",
    ),
)
def test_im_setup_continuation_rejects_identity_mismatch(identity_mismatch: str):
    state, request = _im_setup_continuation("main", "main")
    lifecycle_id = request.lifecycle_operation_id
    assert lifecycle_id is not None
    lifecycle = state.operations.get(lifecycle_id)
    assert lifecycle is not None
    source_id = OperationId(lifecycle.request.arguments["source_operation_id"])
    source = state.operations.get(source_id)
    assert source is not None

    if identity_mismatch == "lifecycle-operation":
        request = request.model_copy(
            update={"lifecycle_operation_id": OperationId("another-lifecycle")}
        )
    elif identity_mismatch == "context":
        state = _replace_im_setup_operation(
            state, lifecycle.model_copy(update={"context_id": ContextId("another")})
        )
    elif identity_mismatch == "run":
        state = _replace_im_setup_operation(
            state, source.model_copy(update={"run_id": RunId("another-run")})
        )
    elif identity_mismatch == "attempt":
        run = state.runs[-1]
        state = state.model_copy(
            update={
                "runs": (
                    *state.runs[:-1],
                    run.model_copy(update={"attempt": AttemptOrdinal(2)}),
                )
            }
        )
    elif identity_mismatch == "source-operation":
        arguments = dict(lifecycle.request.arguments)
        arguments["source_operation_id"] = "another-source"
        changed_request = lifecycle.request.model_copy(update={"arguments": arguments})
        state = _replace_im_setup_operation(
            state, lifecycle.model_copy(update={"request": changed_request})
        )
    elif identity_mismatch == "session":
        request = request.model_copy(update={"lifecycle_session_id": "another-session"})
    else:
        changed_request = lifecycle.request.model_copy(
            update={"tool_name": "comms.another.setup.begin"}
        )
        state = _replace_im_setup_operation(
            state, lifecycle.model_copy(update={"request": changed_request})
        )

    with pytest.raises(ContextCommandRefused):
        _configure_plugin(state, request)


def test_plugin_configuration_and_prepared_credentials_share_one_fact_and_revision():
    changes = (_prepared_secret("api-token"), _prepared_secret("second-token"))
    state, request, command = _secret_configuration(changes=changes)
    assert command.authorizer(request, state)
    (fact,) = command.decision(request, state)
    definition = next(
        item for item in context_message_definitions() if item.name == fact.meta.name
    )
    persisted_payload = type(fact.data).model_validate_json(fact.data.model_dump_json())
    restored_fact = fact.model_copy(update={"data": persisted_payload})
    updated = definition.reducer(state, restored_fact)
    assert isinstance(updated, ContextState)
    assert updated.record.revision == 1
    assert updated.record.declarations.plugin_configurations == (request.configuration,)
    assert updated.record.declarations.secret_bindings == (
        *state.record.declarations.secret_bindings,
        *(change.binding for change in changes),
    )
    assert updated.record.declarations.disabled_secrets == ()
    assert fact.meta.id == request.message_id
    assert fact.meta.source == request.source
    assert ContextState.model_validate_json(updated.model_dump_json()) == updated
    assert state.record.revision == 0
    assert state.record.declarations.plugin_configurations == ()


@pytest.mark.parametrize(
    "failure",
    ("duplicate", "foreign-owner", "stale-secret-revision", "non-bind", "unreferenced"),
)
def test_invalid_prepared_secret_refuses_the_whole_plugin_configuration(failure: str):
    prepared = _prepared_secret("api-token")
    if failure == "duplicate":
        changes = (prepared, prepared)
    elif failure == "foreign-owner":
        changes = (
            prepared.model_copy(update={"context_id": ContextId("another-context")}),
        )
    elif failure == "stale-secret-revision":
        changes = (prepared.model_copy(update={"expected_revision": 1}),)
    elif failure == "non-bind":
        changes = (
            ContextSecretChanged(
                context_id=prepared.context_id,
                expected_revision=0,
                name=prepared.name,
                decision=SecretLocalDecision.DISABLE,
                binding=None,
            ),
        )
    else:
        changes = (_prepared_secret("unused-token"),)
    state, request, command = _secret_configuration(changes=changes)
    with pytest.raises(ValueError, match="prepared secret"):
        command.decision(request, state)
    assert state.record.declarations.plugin_configurations == ()
    assert state.record.declarations.secret_bindings[0].name == "retained"
    assert state.record.revision == 0


@pytest.mark.parametrize(
    "binding",
    (
        None,
        InstanceSecretBinding(
            binding_identity=derive_secret_binding_id(
                CommandId("snapshot-fixture:test_plugin_commands.py"),
                SecretName("different-name"),
            ),
            name=SecretName("different-name"),
            revision=SecretRevision("prepared"),
        ),
    ),
)
def test_prepared_secret_requires_the_existing_exact_named_binding_contract(binding):
    with pytest.raises(ValueError, match="exact named opaque revision"):
        ContextSecretChanged(
            context_id=ContextId("secret-owner"),
            expected_revision=0,
            name=SecretName("api-token"),
            decision=SecretLocalDecision.BIND,
            binding=binding,
        )


def test_existing_and_inherited_references_need_no_new_prepared_binding():
    state, request, command = _secret_configuration()
    (fact,) = command.decision(request, state)
    definition = next(
        item for item in context_message_definitions() if item.name == fact.meta.name
    )
    updated = definition.reducer(state, fact)
    assert (
        updated.record.declarations.secret_bindings
        == state.record.declarations.secret_bindings
    )
    assert updated.record.revision == 1


def test_stale_plugin_revision_cannot_commit_prepared_credentials():
    state, request, command = _secret_configuration(
        changes=(_prepared_secret("api-token"),)
    )
    stale = request.model_copy(update={"expected_revision": 1})
    with pytest.raises(ValueError, match="revision is stale"):
        command.decision(stale, state)
    assert state.record.declarations.disabled_secrets == (SecretName("api-token"),)
    assert state.record.revision == 0


def _with_unfinished_inference(state: ContextState, dropped: PluginBinding):
    root = state.record.model_copy(
        update={
            "declarations": state.record.declarations.model_copy(
                update={
                    "plugin_bindings": (
                        *state.record.declarations.plugin_bindings,
                        dropped,
                    )
                }
            )
        }
    )
    admitted = resolve_context(ContextLineage(nodes=(root,)))
    admission = InferenceAdmission(
        context_id=state.record.context_id,
        origin=ContextInferenceOrigin(
            operation_id=OperationId("unfinished"),
            input_message_id=MessageId("input"),
        ),
        admission_message_id=MessageId("admitted"),
        admitted_at=OccurredAt(5),
        request_message_id=MessageId("input"),
        configuration_ref=configuration_ref(admitted),
        request_flags=RequestFlags(),
        permission_goal_epoch=0,
        goal_revision=0,
        responsible_endpoint_id=context_endpoint_id(state.record.context_id),
        lifecycle=InferenceLifecycle(phase=InferencePhase.QUEUED),
    )
    state = state.with_inference_configuration(admitted)
    return state.model_copy(
        update={"code_runs": state.code_runs.with_inference_admission(admission)}
    ), admitted


def test_builtin_upgrade_moves_the_unfinished_inference_to_the_shipped_builtins():
    state, request = _builtin_upgrade_case()
    dropped = PluginBinding(
        name=PluginName("weixin"),
        version=PluginVersion("0.1.0"),
        content_digest=PluginContentDigest("c" * 64),
        binding_message_id=MessageId("old-binding"),
    )
    state, admitted = _with_unfinished_inference(state, dropped)
    (upgrade,) = request.upgrades
    request = request.model_copy(
        update={
            "inference": InferenceBuiltinPluginUpgrade(
                inference_id=OperationId("unfinished"),
                upgrades=(
                    RunBuiltinReplacement(
                        old_binding=upgrade.old_binding,
                        new_binding=upgrade.new_binding,
                    ),
                ),
                releases=(dropped,),
            )
        }
    )
    command = _upgrade_definition()
    (fact,) = command.decision(request, state)
    definition = next(
        item for item in context_message_definitions() if item.name == fact.meta.name
    )
    updated = definition.reducer(state, fact)
    assert isinstance(updated, ContextState)
    active = updated.code_runs.active_inference()
    assert active is not None
    assert active.admission_message_id == MessageId("admitted")
    configuration = updated.inference_configuration(active.configuration_ref.sha256)
    assert {item.name: item.binding for item in configuration.plugins} == {
        upgrade.new_binding.name: upgrade.new_binding,
        dropped.name: None,
    }
    # History reads the admitted configuration back as it was written.
    assert (
        updated.inference_configuration(configuration_ref(admitted).sha256) == admitted
    )


def test_builtin_upgrade_refuses_an_inference_that_holds_other_bindings():
    state, request = _builtin_upgrade_case()
    dropped = PluginBinding(
        name=PluginName("weixin"),
        version=PluginVersion("0.1.0"),
        content_digest=PluginContentDigest("c" * 64),
        binding_message_id=MessageId("old-binding"),
    )
    state, _ = _with_unfinished_inference(state, dropped)
    request = request.model_copy(
        update={
            "inference": InferenceBuiltinPluginUpgrade(
                inference_id=OperationId("unfinished"),
                releases=(
                    dropped.model_copy(update={"version": PluginVersion("9.0.0")}),
                ),
            )
        }
    )
    with pytest.raises(ContextCommandRefused, match="exact bindings"):
        _upgrade_definition().decision(request, state)
