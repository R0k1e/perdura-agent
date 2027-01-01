"""Who a Context is and whether it works, read from its rows."""

from pathlib import Path

from helpers.context_store import CONTEXT, open_context_store
from helpers.work_rows import queued_inference
from perdura.abi.context import ContextExecutionStatus
from perdura.abi.context_resources import (
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.current_state_records import (
    ContextPluginDisabled,
    ContextReclaimArchive,
    ContextSecretDisabled,
    ContextWorkspaceGrants,
)
from perdura.kernel.context.models import ContextPluginConfiguration
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import INFERENCE, ContextTransaction, context_record
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    SecretBindingId,
    SecretName,
    SecretRevision,
)


def _ended(name: str, phase: InferencePhase) -> InferenceAdmission:
    failure = RunFailure(
        category=ErrorCategory.POLICY_DENIED,
        developer=DeveloperDiagnostic(summary="Stopped"),
        agent_sentence="Stopped",
        exit_code=1,
    )
    lifecycle = InferenceLifecycle(
        phase=phase,
        failure=failure if phase is InferencePhase.FAILED else None,
        terminal_message_id=MessageId(f"{name}:end"),
        settled_at=OccurredAt(3.0),
    )
    return queued_inference(name).model_copy(update={"lifecycle": lifecycle})


async def test_a_context_works_until_its_last_turn_has_ended(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    status = context_execution_status
    assert await store.read(status) is ContextExecutionStatus.IDLE

    await store.step(lambda tx: tx.put(_ended("one", InferencePhase.SUCCEEDED)))
    assert await store.read(status) is ContextExecutionStatus.IDLE
    await store.step(lambda tx: tx.put(queued_inference("two")))
    assert await store.read(status) is ContextExecutionStatus.WORKING
    await store.step(lambda tx: tx.put(_ended("two", InferencePhase.FAILED)))
    assert await store.read(status) is ContextExecutionStatus.FAILED

    # Maintenance is no turn: it neither works for a person nor hides a failure.
    maintenance = queued_inference("three").model_copy(update={"maintenance": True})
    await store.step(lambda tx: tx.put(maintenance))
    assert await store.read(status) is ContextExecutionStatus.FAILED

    def pause(tx: ContextTransaction) -> None:
        tx.put(tx.context.model_copy(update={"paused": True}))

    await store.step(pause)
    assert await store.read(status) is ContextExecutionStatus.PAUSED
    assert len(await store.read(lambda rows: rows.all(INFERENCE))) == 3
    await store.log.close()


async def test_what_a_context_is_now_holds_no_history(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db")

    async def now() -> ContextNow:
        return await store.log.read_rows(
            lambda rows, position: context_now(ContextRows(rows, position))
        )

    before = await now()
    await store.step(lambda tx: tx.put(_ended("one", InferencePhase.SUCCEEDED)))
    after = await now()
    assert after.record == before.record
    assert (after.record.context_id, after.reclaim_archived) == (CONTEXT, False)
    assert after.position > before.position

    await store.step(lambda tx: tx.put(ContextReclaimArchive()))
    assert (await now()).reclaim_archived
    await store.log.close()


async def test_context_now_and_record_read_every_declaration_kind_together(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    settings = ExecutionSettings(default_model_id="test-model")
    digest = PluginContentDigest("a" * 64)
    binding = PluginBinding(
        name=PluginName("demo"),
        version=PluginVersion("1.0.0"),
        content_digest=digest,
        binding_message_id=MessageId("bind-msg-1"),
    )
    plugin_config = ContextPluginConfiguration(
        name=PluginName("demo"),
        config=ValidatedPluginConfig(content_digest=digest, values={"flag": True}),
        configuration_message_id=MessageId("cfg-1"),
    )
    disabled_plugin = ContextPluginDisabled(name=PluginName("off"))
    secret = InstanceSecretBinding(
        name=SecretName("API_KEY"),
        binding_identity=SecretBindingId("bind-1"),
        revision=SecretRevision("1"),
    )
    disabled_secret = ContextSecretDisabled(name=SecretName("OLD_KEY"))
    rule = ObjectPermissionRule(
        id="rule-1",
        object=AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
        level=PermissionLevel.READ_WRITE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    resource_grant = ContextResourceGrant(
        resource=SharedContextResource.MEMORY,
        audience=ResourceAudience.ALL_CONTEXTS,
        grantee_context_id=None,
        export_id=None,
        access=FileAccess.READ_ONLY,
    )
    workspace_grant = AlwaysAllowEntry(
        kind=EscalationKind.NETWORK, target="example.com"
    )

    def write_all(tx: ContextTransaction) -> None:
        tx.put(
            settings,
            binding,
            plugin_config,
            disabled_plugin,
            secret,
            disabled_secret,
            rule,
            resource_grant,
            ContextWorkspaceGrants(entries=(workspace_grant,)),
            ContextReclaimArchive(),
        )
        # Reading inside the same transaction sees pending writes too.
        assert context_record(tx).declarations.settings == settings

    await store.step(write_all)

    seen = read_context_rows(store.log.path, CONTEXT, context_now)
    declarations = seen.record.declarations
    assert declarations.settings == settings
    assert declarations.plugin_bindings == (binding,)
    assert declarations.plugin_configurations == (plugin_config,)
    assert declarations.disabled_plugins == (PluginName("off"),)
    assert declarations.secret_bindings == (secret,)
    assert declarations.disabled_secrets == (SecretName("OLD_KEY"),)
    assert declarations.permissions.rules == (rule,)
    assert declarations.resource_grants == (resource_grant,)
    assert seen.workspace_grants == (workspace_grant,)
    assert seen.reclaim_archived is True
    await store.log.close()
