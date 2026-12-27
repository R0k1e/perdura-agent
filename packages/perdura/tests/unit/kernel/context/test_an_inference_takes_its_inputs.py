"""An admission freezes its authority and takes each input exactly once."""

from pathlib import Path

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from helpers.inbox_entries import instructions_input
from perdura.abi.context import ContextControlAction
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.execution.run_name import RunNameSource
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, RequestFlags
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.plugin.provider import UsageMetrics
from perdura.kernel.communication.channel_records import EndpointProjection
from perdura.kernel.communication.models import CommunicationEndpoint
from perdura.kernel.context.admission_commands import (
    admission_commands,
    resolve_inference_configuration,
)
from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
    InferencePhase,
    InferenceTurnRecord,
    ReleasedRunState,
)
from perdura.kernel.context.commands import (
    ADMIT_INFERENCE,
    AdmitInference,
    ContextCommandRefused,
)
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.context_sections import ContextEntry
from perdura.kernel.context.control import CONTROL_CONTEXT, ControlContext
from perdura.kernel.context.control_commands import CONTROL_COMMANDS
from perdura.kernel.context.conversation import InferenceInvocation
from perdura.kernel.context.inference_admission import (
    TERMINATE_INFERENCE,
    TerminateInference,
)
from perdura.kernel.context.inference_commands import INFERENCE_COMMANDS
from perdura.kernel.context.initial_skill import InitialRunSkill
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.rows import (
    CONFIGURATION,
    INFERENCE,
    INPUT,
    PERMISSION_RULE,
    SETTINGS,
    context_of,
    context_record,
)
from perdura.kernel.context.section_rows import append_to_tail, sections_head
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.execution.skill_pin import ExecutionSkillPin
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import ResolvedSettings
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.maintenance_round import idle_maintenance_inference_id
from perdura.kernel.run.name_record import RunNameRecord
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
)

RESPONSIBLE = responsible_descriptor(CONTEXT)
COMMANDS = admission_commands(lambda _configuration, _plugin, name: name != "missing")
_UNSET = ResolvedSettings(values=ExecutionSettings(), origin={})
_INSTANCE = ResolvedSettings(
    values=ExecutionSettings(
        default_model_id="model-of-the-instance",
        user_timezone="UTC",
        sandbox=SandboxMode.WORKSPACE_WRITE,
        approval=ApprovalPolicy.ON_REQUEST,
    ),
    origin={
        "default_model_id": OwnerScopeKind.INSTANCE,
        "user_timezone": OwnerScopeKind.INSTANCE,
    },
)


async def _store(tmp_path: Path, *waiting: str) -> ContextStore:
    """An open Context whose named inputs wait in the order given."""

    store = await open_context_store(
        tmp_path / "context.db",
        EndpointProjection(
            endpoint=CommunicationEndpoint(
                endpoint_id=context_endpoint_id(CONTEXT), descriptor=RESPONSIBLE
            ),
            registered_at=OccurredAt(1.0),
        ),
        *(
            instructions_input(
                MessageId(name),
                context_id=CONTEXT,
                position=LogPosition(position),
            )
            for position, name in enumerate(waiting, start=2)
        ),
    )

    def responsible(tx):
        tx.put(
            tx.context.model_copy(
                update={
                    "responsible_endpoint_id": context_endpoint_id(CONTEXT),
                    "creation_skills": (
                        InitialRunSkill(plugin_name=PluginName("tools"), name="kept"),
                        InitialRunSkill(
                            plugin_name=PluginName("tools"), name="missing"
                        ),
                    ),
                }
            )
        )

    await store.step(responsible)
    return store


async def _admission(
    store: ContextStore,
    wake: str,
    *beside: str,
    maintenance: bool = False,
    defaults: ResolvedSettings = _UNSET,
) -> AdmitInference:
    """What the Host sends to answer `wake`, as it reads the store now."""

    lineage = ContextLineage(nodes=(await store.read(context_record),))
    configuration = await store.read(
        lambda rows: resolve_inference_configuration(
            rows, lineage, defaults=defaults, input_message_id=MessageId(wake)
        )
    )
    return AdmitInference(
        invocation=InferenceInvocation(
            context_id=CONTEXT,
            operation_id=idle_maintenance_inference_id(CONTEXT, MessageId(wake))
            if maintenance
            else OperationId(f"answers-{wake}"),
            wake_message_id=MessageId(wake),
            maintenance=maintenance,
        ),
        lineage=lineage,
        configuration=configuration,
        responsible=RESPONSIBLE,
        additional_input_ids=tuple(MessageId(item) for item in beside),
        message_id=MessageId(f"admitted-{wake}"),
        occurred_at=OccurredAt(5.0),
        source=SOURCE,
    )


async def _admit(
    store: ContextStore,
    wake: str,
    *beside: str,
    defaults: ResolvedSettings = _UNSET,
) -> InferenceAdmission:
    data = await _admission(store, wake, *beside, defaults=defaults)
    await store.run(COMMANDS, ADMIT_INFERENCE, data, command_id=f"admit-{wake}")
    held = await store.read(
        lambda rows: rows.get(INFERENCE, str(data.invocation.operation_id))
    )
    assert held is not None
    return held


async def _fail(
    store: ContextStore, wake: str, *, phase: InferencePhase = InferencePhase.FAILED
) -> None:
    await store.run(
        INFERENCE_COMMANDS,
        TERMINATE_INFERENCE,
        TerminateInference(
            context_id=CONTEXT,
            inference_id=OperationId(f"answers-{wake}"),
            phase=phase,
            failure=RunFailure(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="No answer."),
                exit_code=1,
                agent_sentence="The model did not answer.",
            )
            if phase is InferencePhase.FAILED
            else None,
            message_id=MessageId(f"failed-{wake}"),
            occurred_at=OccurredAt(6.0),
            source=SOURCE,
        ),
        command_id=f"fail-{wake}",
    )


async def _claims(store: ContextStore) -> dict[str, str | None]:
    entries = await store.read(lambda rows: rows.all(INPUT))
    assert all(
        entry.claimed_by is None or entry.claimed_by.kind is InputClaimKind.INFERENCE
        for entry in entries
    )
    return {
        str(entry.message_id): None
        if entry.claimed_by is None
        else entry.claimed_by.consumer_id
        for entry in entries
    }


async def test_an_admission_takes_its_input_and_what_waits_beside_it(tmp_path):
    store = await _store(tmp_path, "first", "second", "third")
    admission = await _admit(store, "first", "second")

    assert await _claims(store) == {
        "first": "answers-first",
        "second": "answers-first",
        "third": None,
    }
    assert [pin.name for pin in admission.execution_skills] == ["kept"]
    assert await store.read(
        lambda rows: rows.get(CONFIGURATION, admission.configuration_ref.sha256)
    )
    await store.log.close()


async def test_one_context_answers_one_input_at_a_time(tmp_path):
    store = await _store(tmp_path, "first", "second")
    first = await _admission(store, "first")
    await store.run(COMMANDS, ADMIT_INFERENCE, first, command_id="admit")
    before = await store.everything()

    replayed = await store.run(COMMANDS, ADMIT_INFERENCE, first, command_id="admit")
    assert replayed.transaction is None
    with pytest.raises(ContextCommandRefused, match="active Inference"):
        await _admit(store, "second")
    assert await store.everything() == before
    await store.log.close()


async def test_an_inference_no_model_answered_is_admitted_again(tmp_path):
    """It takes what arrived beside its input, and its record stays the same.

    The record is one an upgrade wrote, so that it holds what no admission of
    this build could write again.
    """

    store = await _store(tmp_path, "first", "second")
    first = await _admit(store, "first")
    released = first.model_copy(
        update={
            "origin": first.origin.model_copy(update={"run_id": RunId("released")}),
            "at_upgrade": ReleasedRunState.GOES_ON,
            "released_started_at": OccurredAt(4.0),
            "name": RunNameRecord(
                name="Balance the ledger",
                source=RunNameSource.AUTO,
                model_id="namer",
                usage=UsageMetrics(),
            ),
        }
    )
    await store.step(lambda tx: tx.put(released))
    more = (await _admission(store, "first", "second")).model_copy(
        update={"message_id": MessageId("again")}
    )
    await store.run(COMMANDS, ADMIT_INFERENCE, more, command_id="again")

    again = await store.read(lambda rows: rows.get(INFERENCE, "answers-first"))
    assert again == released.model_copy(
        update={"additional_input_ids": (MessageId("second"),)}
    )
    # Its Skill was activated once, by its first admission.
    assert [pin.activation_message_id for pin in again.execution_skills] == [
        first.admission_message_id
    ]
    assert set((await _claims(store)).values()) == {"answers-first"}

    await store.step(
        lambda tx: tx.put(
            InferenceTurnRecord(
                seq=1,
                message_id=MessageId("turn"),
                inference_id=OperationId("answers-first"),
                turn=0,
                completed_at=OccurredAt(6.0),
                finish_reason="stop",
                usages=(),
            )
        )
    )
    with pytest.raises(ContextCommandRefused, match="active Inference"):
        await store.run(COMMANDS, ADMIT_INFERENCE, more, command_id="once-more")
    await store.log.close()


async def test_an_admission_decided_on_an_older_context_is_refused(tmp_path):
    store = await _store(tmp_path, "first")
    stale = await _admission(store, "first")
    await store.step(lambda tx: tx.put(tx.context.model_copy(update={"revision": 1})))

    with pytest.raises(ContextCommandRefused, match="stale"):
        await store.run(COMMANDS, ADMIT_INFERENCE, stale, command_id="admit")
    assert await _claims(store) == {"first": None}
    await store.log.close()


async def test_the_next_inference_takes_what_a_failed_one_left(tmp_path):
    store = await _store(tmp_path, "first", "second")
    await _admit(store, "first")
    await _fail(store, "first")
    admission = await _admit(store, "second")

    assert admission.additional_input_ids == (MessageId("first"),)
    assert set((await _claims(store)).values()) == {"answers-second"}
    await store.log.close()


async def test_a_retry_goes_on_with_the_input_of_the_failed_inference(tmp_path):
    store = await _store(tmp_path, "first", "second")
    await _admit(store, "first")
    await _fail(store, "first")
    await store.run(
        CONTROL_COMMANDS,
        CONTROL_CONTEXT,
        ControlContext(
            context_id=CONTEXT,
            action=ContextControlAction.RETRY,
            message_id=MessageId("retry"),
            occurred_at=OccurredAt(7.0),
            source=SOURCE,
        ),
        command_id="retry",
    )
    admission = await _admit(store, "retry")

    assert admission.continued_from == OperationId("answers-first")
    assert admission.origin.input_message_id == MessageId("first")
    claims = await _claims(store)
    assert claims["first"] == "answers-retry"
    assert claims["second"] is None
    await store.log.close()


async def test_maintenance_edits_the_revision_it_was_admitted_on(tmp_path):
    store = await _store(tmp_path, "first")
    await store.step(
        lambda tx: append_to_tail(tx, ContextEntry(id="e", kind="message", text="Hi"))
    )
    data = await _admission(store, "due", maintenance=True)
    await store.run(COMMANDS, ADMIT_INFERENCE, data, command_id="maintain")

    staged = (await store.read(sections_head)).maintenance
    assert staged is not None
    assert staged.inference_id == data.invocation.operation_id
    assert staged.frozen_tail == ("e",)
    assert await _claims(store) == {"first": None}
    await store.log.close()


async def test_a_retried_request_keeps_the_flags_it_was_made_under(tmp_path):
    store = await _store(tmp_path, "first")
    admission = await _admit(store, "first")
    narrow = RequestFlags(sandbox=SandboxMode.READ_ONLY)
    await store.step(
        lambda tx: tx.put(admission.model_copy(update={"request_flags": narrow}))
    )
    await _fail(store, "first")
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(
                update={
                    "control_action": ContextControlAction.RETRY,
                    "control_inference_id": OperationId("answers-first"),
                    "control_message_id": MessageId("retry"),
                }
            )
        )
    )

    assert (await _admit(store, "retry")).request_flags == narrow
    context = await store.read(context_of)
    assert context is not None and context.permission_goal_epoch == 0
    await store.log.close()


async def test_an_unopened_context_answers_nothing(tmp_path):
    store = await _store(tmp_path, "first")
    await store.step(
        lambda tx: tx.put(tx.context.model_copy(update={"opened_message_id": None}))
    )

    with pytest.raises(ContextCommandRefused, match="opened Context"):
        await _admit(store, "first")
    assert await _claims(store) == {"first": None}
    await store.log.close()


async def test_an_identity_that_ended_names_no_second_inference(tmp_path):
    store = await _store(tmp_path, "first", "second")
    ended = await _admit(store, "first")
    await _fail(store, "first")
    again = await _admission(store, "second")
    again = again.model_copy(
        update={
            "invocation": again.invocation.model_copy(
                update={"operation_id": ended.origin.operation_id}
            )
        }
    )

    with pytest.raises(ContextCommandRefused, match="already committed"):
        await store.run(COMMANDS, ADMIT_INFERENCE, again, command_id="again")
    assert (await _claims(store))["second"] is None
    await store.log.close()


async def test_an_inference_keeps_what_it_was_admitted_with(tmp_path):
    store = await _store(tmp_path, "first")
    refuses = ObjectPermissionRule(
        id="refuses-all",
        object=AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    await store.step(
        lambda tx: tx.put(ExecutionSettings(user_timezone="Asia/Singapore"), refuses)
    )
    admission = await _admit(store, "first", defaults=_INSTANCE)

    def edited(tx):
        tx.put(
            ExecutionSettings(user_timezone="Asia/Tokyo"),
            tx.context.model_copy(update={"revision": 1}),
        )
        tx.delete(refuses)

    await store.step(edited)
    assert not await store.read(lambda rows: rows.all(PERMISSION_RULE))
    kept = await store.read(
        lambda rows: kept_configuration(rows, admission.configuration_ref)
    )
    assert kept.settings.user_timezone == "Asia/Singapore"
    assert kept.settings.default_model_id == "model-of-the-instance"
    assert kept.permission_scopes[0].permissions.rules == (refuses,)
    # Each setting still names who set it.
    assert kept.scope_for("default_model_id") is OwnerScopeKind.INSTANCE
    assert kept.scope_for("user_timezone") is OwnerScopeKind.CONTEXT
    assert kept.setting_origin_for("user_timezone").origin == kept.lineage[-1]
    assert kept.lineage[-1].revision == 0
    await store.log.close()


@pytest.mark.parametrize(
    "ending", [InferencePhase.PAUSED, InferencePhase.FAILED, InferencePhase.CANCELLED]
)
async def test_the_next_inference_goes_on_with_the_skills_that_still_apply(
    tmp_path, ending
):
    store = await _store(tmp_path, "first", "second")
    first = await _admit(store, "first")
    await store.step(
        lambda tx: tx.put(
            first.model_copy(
                update={
                    "execution_skills": tuple(
                        ExecutionSkillPin(
                            plugin_name=PluginName("tools"),
                            name=name,
                            activation_message_id=MessageId("switched-on"),
                        )
                        for name in ("missing", "review")
                    )
                }
            )
        )
    )
    await _fail(store, "first", phase=ending)
    admission = await _admit(store, "second")

    assert [
        (pin.name, pin.activation_message_id) for pin in admission.execution_skills
    ] == [("review", "admitted-second")]
    await store.log.close()


def _created_for_a_request(**change: object):
    """A creation whose request stated narrower flags than the Instance has."""

    def created(tx):
        tx.put(
            tx.context.model_copy(
                update={
                    "creation_requires_activation": True,
                    "creation_message_id": MessageId("creation"),
                    **change,
                }
            ),
            ExecutionSettings(
                sandbox=SandboxMode.READ_ONLY, approval=ApprovalPolicy.NEVER
            ),
        )

    return created


async def test_the_flags_of_a_creation_hold_for_its_first_inference_only(tmp_path):
    store = await _store(tmp_path, "first", "second")
    await store.step(_created_for_a_request())
    first = await _admit(store, "first", defaults=_INSTANCE)
    assert first.request_flags == RequestFlags(
        sandbox=SandboxMode.READ_ONLY, approval=ApprovalPolicy.NEVER
    )
    assert await store.read(lambda rows: rows.get(SETTINGS, "singleton"))

    await _fail(store, "first", phase=InferencePhase.CANCELLED)
    second = await _admission(store, "second", defaults=_INSTANCE)
    assert second.configuration.settings.sandbox is SandboxMode.WORKSPACE_WRITE
    assert second.configuration.settings.approval is ApprovalPolicy.ON_REQUEST
    await store.log.close()


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"creation_requires_activation": False}, id="made-by-an-agent"),
        pytest.param({"creation_message_id": None}, id="not-activated"),
        pytest.param({"permission_goal_epoch": 1}, id="another-goal"),
    ],
)
async def test_settings_that_state_no_request_give_no_flags(tmp_path, change):
    store = await _store(tmp_path, "first")
    await store.step(_created_for_a_request(**change))

    data = await _admission(store, "first", defaults=_INSTANCE)

    assert data.configuration.settings.sandbox is SandboxMode.WORKSPACE_WRITE
    assert data.configuration.settings.approval is ApprovalPolicy.ON_REQUEST
    await store.log.close()


@pytest.mark.parametrize("forged", ["lineage", "sandbox"])
async def test_a_configuration_the_context_does_not_give_is_refused(tmp_path, forged):
    store = await _store(tmp_path, "first")
    await store.step(_created_for_a_request())
    data = await _admission(store, "first", defaults=_INSTANCE)
    given = data.configuration
    wider = given.settings.model_copy(update={"sandbox": SandboxMode.FULL_ACCESS})
    change = {"lineage": ()} if forged == "lineage" else {"settings": wider}

    with pytest.raises(ContextCommandRefused, match="actual lineage"):
        await store.run(
            COMMANDS,
            ADMIT_INFERENCE,
            data.model_copy(update={"configuration": given.model_copy(update=change)}),
            command_id="forged",
        )
    assert await _claims(store) == {"first": None}
    await store.log.close()


async def test_a_skill_a_released_creation_named_twice_is_held_once(tmp_path):
    store = await _store(tmp_path, "first")
    kept = InitialRunSkill(plugin_name=PluginName("tools"), name="kept")
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(update={"creation_skills": (kept, kept)})
        )
    )
    admission = await _admit(store, "first")
    await store.log.close()

    assert [pin.name for pin in admission.execution_skills] == ["kept"]
