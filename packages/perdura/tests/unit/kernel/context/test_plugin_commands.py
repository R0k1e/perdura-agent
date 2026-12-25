"""Plugin release and disable retain distinct recursive declaration meanings."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import code_claim, running_code, state_facts
from helpers.row_commands import commit, refuse
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.im_profile import IMPluginConfig
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.first_rows import write_first_rows
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextMetadata,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.plugin_commands import (
    ConfigureContextPlugin,
    ContextBuiltinPluginUpgrade,
    DisableContextPlugin,
    ReleaseContextPlugin,
    ReleaseContextPluginConfiguration,
    UpgradeContextBuiltinPlugins,
)
from perdura.kernel.context.plugin_rows import (
    CONFIGURE_PLUGIN,
    DISABLE_PLUGIN,
    PLUGIN_COMMANDS,
    RELEASE_PLUGIN,
    RELEASE_PLUGIN_CONFIGURATION,
    UPGRADE_BUILTIN_PLUGINS,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.rows import context_record
from perdura.kernel.context.security_commands import ContextSecretChanged
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
)
from perdura.kernel.syscall.operation_rows import OPERATION_COMMANDS
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RuntimeComponentId,
    SecretName,
    SecretRevision,
)
from pydantic import BaseModel


async def _store(path: Path, record: ContextRecord) -> ContextStore:
    """A new store whose Context declares what this record says."""

    store = await open_context_store(path, context_id=record.context_id)
    metadata = ContextMetadata.model_validate(
        record.model_dump(mode="python", exclude={"declarations"})
    )
    await store.step(lambda tx: write_first_rows(tx, metadata, record.declarations))
    return store


async def _record(store: ContextStore) -> ContextRecord:
    return await store.read(context_record)


async def _committed(store: ContextStore, name, data: BaseModel) -> None:
    await commit(store, PLUGIN_COMMANDS, name, data, command_id=f"run-{name}")


async def _refused(
    store: ContextStore, name, data: BaseModel, *, match: str = "."
) -> None:
    await refuse(
        store,
        PLUGIN_COMMANDS,
        name,
        data,
        error=ContextCommandRefused,
        match=match,
    )


async def _upgrade_case(
    path: Path, record: ContextRecord | None = None
) -> tuple[ContextStore, UpgradeContextBuiltinPlugins]:
    declared, request = _builtin_upgrade_case()
    store = await _store(path, record or declared)
    position = await store.log.read_rows(lambda _rows, at: at)
    return store, request.model_copy(update={"expected_log_position": int(position)})


def _declaring(record: ContextRecord, **declarations: object) -> ContextRecord:
    return record.model_copy(
        update={"declarations": record.declarations.model_copy(update=declarations)}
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
    request = UpgradeContextBuiltinPlugins(
        context_id=record.context_id,
        expected_revision=0,
        expected_log_position=0,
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
    return record, request


async def test_builtin_upgrade_rebinds_configuration_and_preserves_history_atomically(
    tmp_path: Path,
):
    store, request = await _upgrade_case(tmp_path / "domain.db")
    before = await _record(store)
    held = await store.everything()

    await _committed(store, UPGRADE_BUILTIN_PLUGINS, request)

    updated = await _record(store)
    assert updated.revision == 1
    assert updated.declarations.plugin_bindings == (request.upgrades[0].new_binding,)
    assert updated.declarations.plugin_configurations == (
        request.upgrades[0].configuration,
    )
    assert updated.instructions == before.instructions
    assert updated.declarations.permissions == before.declarations.permissions
    # Every other row, results and Runs among them, is as it was.
    changed = {"context", "plugin_binding", "plugin_configuration"}
    after = await store.everything()
    assert {kind: rows for kind, rows in after.items() if kind not in changed} == {
        kind: rows for kind, rows in held.items() if kind not in changed
    }
    await store.log.close()


@pytest.mark.parametrize("late_invalid", (False, True))
async def test_builtin_upgrade_has_one_atomic_fact_for_multiple_local_bindings(
    tmp_path: Path, late_invalid: bool
):
    record, case = _builtin_upgrade_case()
    first = case.upgrades[0]
    old = first.old_binding.model_copy(update={"name": PluginName("weixin")})
    new = first.new_binding.model_copy(update={"name": old.name})
    record = _declaring(
        record, plugin_bindings=(*record.declarations.plugin_bindings, old)
    )
    store, request = await _upgrade_case(tmp_path / "domain.db", record)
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
    if late_invalid:
        await _refused(store, UPGRADE_BUILTIN_PLUGINS, request)
        await store.log.close()
        return
    facts = await commit(
        store,
        PLUGIN_COMMANDS,
        UPGRADE_BUILTIN_PLUGINS,
        request,
        command_id="upgrade",
    )
    assert facts == ("context.builtin_plugins_upgraded",)
    updated = await _record(store)
    assert updated.revision == record.revision + 1
    assert updated.declarations.plugin_bindings == (
        first.new_binding,
        second.new_binding,
    )
    assert updated.declarations.plugin_configurations == (first.configuration,)
    await store.log.close()


async def test_builtin_upgrade_refuses_adding_configuration_or_repeated_selection(
    tmp_path: Path,
):
    record, _ = _builtin_upgrade_case()
    store, request = await _upgrade_case(
        tmp_path / "domain.db", _declaring(record, plugin_configurations=())
    )
    await _refused(
        store, UPGRADE_BUILTIN_PLUGINS, request, match="cannot add configuration"
    )
    request = request.model_copy(
        update={"upgrades": (request.upgrades[0], request.upgrades[0])}
    )
    await _refused(store, UPGRADE_BUILTIN_PLUGINS, request, match="repeats")
    await store.log.close()


async def test_builtin_upgrade_configuration_preserves_json_value_types(
    tmp_path: Path,
):
    record, _ = _builtin_upgrade_case()
    previous = record.declarations.plugin_configurations[0]
    previous = previous.model_copy(
        update={
            "config": previous.config.model_copy(update={"values": {"enabled": True}})
        }
    )
    store, request = await _upgrade_case(
        tmp_path / "domain.db",
        _declaring(record, plugin_configurations=(previous,)),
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
    await _refused(store, UPGRADE_BUILTIN_PLUGINS, request, match="preserve")
    await store.log.close()


async def test_builtin_upgrade_keeps_a_refused_configuration_for_its_old_content(
    tmp_path: Path,
):
    store, request = await _upgrade_case(tmp_path / "domain.db")
    upgrade = request.upgrades[0]
    saved = (await _record(store)).declarations.plugin_configurations
    request = request.model_copy(
        update={
            "upgrades": (
                upgrade.model_copy(
                    update={"configuration": None, "refusal": "region is reserved"}
                ),
            )
        }
    )

    await _committed(store, UPGRADE_BUILTIN_PLUGINS, request)
    declarations = (await _record(store)).declarations

    assert declarations.plugin_bindings == (upgrade.new_binding,)
    assert declarations.plugin_configurations == saved
    await store.log.close()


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
async def test_builtin_upgrade_refuses_changed_preview_or_configuration(
    tmp_path: Path, fault: str
):
    store, request = await _upgrade_case(tmp_path / "domain.db")
    upgrade = request.upgrades[0]
    assert upgrade.configuration is not None
    if fault == "revision":
        request = request.model_copy(update={"expected_revision": 1})
    elif fault == "log_position":
        request = request.model_copy(
            update={"expected_log_position": request.expected_log_position + 1}
        )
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
    await _refused(store, UPGRADE_BUILTIN_PLUGINS, request)
    await store.log.close()


@pytest.mark.parametrize(
    "input_model,command_name,enabled",
    (
        (ReleaseContextPlugin, RELEASE_PLUGIN, True),
        (DisableContextPlugin, DISABLE_PLUGIN, False),
    ),
)
async def test_release_inherits_parent_while_disable_explicitly_masks(
    tmp_path: Path, input_model, command_name, enabled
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
    store = await _store(tmp_path / "domain.db", child)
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
    await _committed(store, command_name, command)
    updated = await _record(store)
    resolved = resolve_context(ContextLineage(nodes=(root, updated)))
    assert (resolved.plugins[0].binding is not None) == enabled
    assert updated.revision == 1
    await store.log.close()


async def test_configure_and_release_preserve_canonical_message_identity(
    tmp_path: Path,
):
    record = ContextRecord(
        context_id=ContextId("config"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Config",
        instructions="",
        opened_message_id=MessageId("opened"),
    )
    store = await _store(tmp_path / "domain.db", record)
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
    await _committed(store, CONFIGURE_PLUGIN, request)
    configured = await _record(store)
    assert configured.declarations.plugin_configurations == (declaration,)
    released = ReleaseContextPluginConfiguration(
        context_id=record.context_id,
        expected_revision=1,
        name=declaration.name,
        message_id=MessageId("released"),
        occurred_at=OccurredAt(2),
        source=request.source,
    )
    await _committed(store, RELEASE_PLUGIN_CONFIGURATION, released)
    reset = await _record(store)
    assert reset.declarations.plugin_configurations == ()
    assert reset.revision == 2
    await store.log.close()


def _secret_configuration(*, changes: tuple[ContextSecretChanged, ...] = ()):
    owner = CONTEXT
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
    record = ContextRecord(
        context_id=owner,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Secrets",
        instructions="",
        opened_message_id=MessageId("opened"),
        declarations=declarations,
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
    return record, request


def _prepared_secret(name: str) -> ContextSecretChanged:
    return ContextSecretChanged(
        context_id=CONTEXT,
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


def _im_setup_continuation(profile_name: str, lifecycle_name: str):
    record = ContextRecord(
        context_id=CONTEXT,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        instructions="",
        opened_message_id=MessageId("opened"),
    )
    binding = PluginBinding(
        name=PluginName("comms.example"),
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("a" * 64),
        binding_message_id=MessageId("im-bound"),
    )
    record = _declaring(record, plugin_bindings=(binding,))
    origin = CodeRunOperationOrigin(claim_message_id=code_claim("code").claim_id)
    source_id = OperationId("im-setup-source")
    lifecycle_id = OperationId("im-setup-lifecycle")
    tool_name = "comms.example.setup.begin"
    source = OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=source_id,
        context_id=CONTEXT,
        run_id=None,
        origin=origin,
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
        context_id=CONTEXT,
        run_id=None,
        origin=origin,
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
    request = ConfigureContextPlugin(
        context_id=CONTEXT,
        expected_revision=0,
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
    return record, (source, lifecycle), request


async def _setup_store(
    path: Path,
    record: ContextRecord,
    operations: tuple[OperationRecord, ...],
    *,
    cancel_reason: str | None = None,
) -> ContextStore:
    """A store in which the setup calls of running code are open."""

    store = await _store(path, record)
    submission, claim, run = running_code("code")
    if cancel_reason is not None:
        submission = submission.model_copy(update={"cancel_reason": cancel_reason})
    await store.step(lambda tx: tx.put(submission, claim, run, *operations))
    await state_facts(store, *(str(item.request_message_id) for item in operations))
    return store


@pytest.mark.parametrize(
    ("profile_name", "lifecycle_name", "accepted"),
    (("main", "main", True), ("other", "main", False), ("other", "other", False)),
)
async def test_im_setup_continuation_only_writes_its_admitted_profile(
    tmp_path: Path, profile_name: str, lifecycle_name: str, accepted: bool
):
    record, operations, request = _im_setup_continuation(profile_name, lifecycle_name)
    store = await _setup_store(tmp_path / "domain.db", record, operations)
    if accepted:
        await _committed(store, CONFIGURE_PLUGIN, request)
    else:
        await _refused(store, CONFIGURE_PLUGIN, request)
    await store.log.close()


@pytest.mark.parametrize(
    "identity_mismatch",
    (
        "lifecycle-operation",
        "context",
        "code",
        "source-operation",
        "session",
        "provider-tool",
    ),
)
async def test_im_setup_continuation_rejects_identity_mismatch(
    tmp_path: Path, identity_mismatch: str
):
    record, (source, lifecycle), request = _im_setup_continuation("main", "main")

    if identity_mismatch == "lifecycle-operation":
        request = request.model_copy(
            update={"lifecycle_operation_id": OperationId("another-lifecycle")}
        )
    elif identity_mismatch == "context":
        lifecycle = lifecycle.model_copy(update={"context_id": ContextId("another")})
    elif identity_mismatch == "code":
        source = source.model_copy(
            update={
                "origin": CodeRunOperationOrigin(
                    claim_message_id=MessageId("another-claim")
                )
            }
        )
    elif identity_mismatch == "source-operation":
        arguments = dict(lifecycle.request.arguments)
        arguments["source_operation_id"] = "another-source"
        changed_request = lifecycle.request.model_copy(update={"arguments": arguments})
        lifecycle = lifecycle.model_copy(update={"request": changed_request})
    elif identity_mismatch == "session":
        request = request.model_copy(update={"lifecycle_session_id": "another-session"})
    else:
        changed_request = lifecycle.request.model_copy(
            update={"tool_name": "comms.another.setup.begin"}
        )
        lifecycle = lifecycle.model_copy(update={"request": changed_request})

    store = await _setup_store(tmp_path / "domain.db", record, (source, lifecycle))
    held = await store.everything()
    with pytest.raises(ContextCommandRefused):
        await store.run(
            PLUGIN_COMMANDS, CONFIGURE_PLUGIN, request, command_id="configure"
        )
    assert await store.everything() == held
    await store.log.close()


async def test_an_account_setup_outlives_its_cancelled_code_until_its_own_cancel(
    tmp_path: Path,
):
    """A setup that gave its Handle goes on; the person stops it by itself."""

    record, operations, request = _im_setup_continuation("main", "main")
    going_on = await _setup_store(
        tmp_path / "going-on.db", record, operations, cancel_reason="Stop it"
    )
    await _committed(going_on, CONFIGURE_PLUGIN, request)
    await going_on.log.close()

    stopped = await _setup_store(
        tmp_path / "stopped.db", record, operations, cancel_reason="Stop it"
    )
    setup_id = operations[1].operation_id
    cancelled_at = OccurredAt(4.5)
    await stopped.run(
        OPERATION_COMMANDS,
        RECORD_OPERATION,
        RecordOperation(
            operation_id=setup_id,
            occurred_at=cancelled_at,
            end=OperationEnd(
                outcome=OperationOutcome.CANCELLED,
                error=SyscallError(
                    category=SyscallErrorCategory.POLICY,
                    code=SyscallErrorCode("setup.cancelled"),
                    developer=DeveloperDiagnostic(summary="setup cancelled"),
                    agent_sentence="The person stopped the setup.",
                    details=None,
                ),
            ),
            end_message_id=MessageId("im-setup-cancelled"),
        ),
        command_id="cancel-setup",
    )
    await _refused(
        stopped, CONFIGURE_PLUGIN, request, match="exact executing setup lifecycle"
    )
    await stopped.log.close()


async def test_plugin_configuration_and_prepared_credentials_share_one_fact_and_revision(
    tmp_path: Path,
):
    changes = (_prepared_secret("api-token"), _prepared_secret("second-token"))
    record, request = _secret_configuration(changes=changes)
    store = await _store(tmp_path / "domain.db", record)
    committed = await store.run(
        PLUGIN_COMMANDS, CONFIGURE_PLUGIN, request, command_id="configure"
    )
    assert committed.transaction is not None
    (fact,) = committed.transaction.facts
    updated = await _record(store)
    assert updated.revision == 1
    assert updated.declarations.plugin_configurations == (request.configuration,)
    assert sorted(updated.declarations.secret_bindings, key=str) == sorted(
        (
            *record.declarations.secret_bindings,
            *(change.binding for change in changes),
        ),
        key=str,
    )
    assert updated.declarations.disabled_secrets == ()
    assert fact.meta.id == request.message_id
    assert fact.meta.source == request.source
    # The committed fact reads back from its wire form.
    assert type(fact.data).model_validate_json(fact.data.model_dump_json()) == (
        fact.data
    )
    await store.log.close()


@pytest.mark.parametrize(
    "failure",
    ("duplicate", "foreign-owner", "stale-secret-revision", "non-bind", "unreferenced"),
)
async def test_invalid_prepared_secret_refuses_the_whole_plugin_configuration(
    tmp_path: Path, failure: str
):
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
    record, request = _secret_configuration(changes=changes)
    store = await _store(tmp_path / "domain.db", record)
    await _refused(store, CONFIGURE_PLUGIN, request, match="prepared secret")
    await store.log.close()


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
            context_id=CONTEXT,
            expected_revision=0,
            name=SecretName("api-token"),
            decision=SecretLocalDecision.BIND,
            binding=binding,
        )


async def test_existing_and_inherited_references_need_no_new_prepared_binding(
    tmp_path: Path,
):
    record, request = _secret_configuration()
    store = await _store(tmp_path / "domain.db", record)
    await _committed(store, CONFIGURE_PLUGIN, request)
    updated = await _record(store)
    assert updated.declarations.secret_bindings == record.declarations.secret_bindings
    assert updated.revision == 1
    await store.log.close()


async def test_stale_plugin_revision_cannot_commit_prepared_credentials(
    tmp_path: Path,
):
    record, request = _secret_configuration(changes=(_prepared_secret("api-token"),))
    store = await _store(tmp_path / "domain.db", record)
    stale = request.model_copy(update={"expected_revision": 1})
    await _refused(store, CONFIGURE_PLUGIN, stale, match="revision is stale")
    await store.log.close()
