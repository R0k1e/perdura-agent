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
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.models import CommunicationEndpoint
from perdura.kernel.communication.reducer import EndpointProjection
from perdura.kernel.context.admission_commands import (
    admission_commands,
    resolve_inference_configuration,
)
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.commands import (
    ADMIT_INFERENCE,
    AdmitInference,
    ContextCommandRefused,
)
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
    context_record,
)
from perdura.kernel.context.rows import CONTEXT as CONTEXT_KIND
from perdura.kernel.context.section_rows import append_to_tail, sections_head
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.instance.settings_models import ResolvedSettings
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.maintenance_round import idle_maintenance_inference_id
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
)

RESPONSIBLE = responsible_descriptor(CONTEXT)
COMMANDS = admission_commands(lambda _configuration, _plugin, name: name != "missing")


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
    store: ContextStore, wake: str, *beside: str, maintenance: bool = False
) -> AdmitInference:
    """What the Host sends to answer `wake`, as it reads the store now."""

    lineage = ContextLineage(nodes=(await store.read(context_record),))
    defaults = ResolvedSettings(values=ExecutionSettings(), origin={})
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


async def _admit(store: ContextStore, wake: str, *beside: str) -> InferenceAdmission:
    data = await _admission(store, wake, *beside)
    await store.run(COMMANDS, ADMIT_INFERENCE, data, command_id=f"admit-{wake}")
    held = await store.read(
        lambda rows: rows.get(INFERENCE, str(data.invocation.operation_id))
    )
    assert held is not None
    return held


async def _fail(store: ContextStore, wake: str) -> None:
    await store.run(
        INFERENCE_COMMANDS,
        TERMINATE_INFERENCE,
        TerminateInference(
            context_id=CONTEXT,
            inference_id=OperationId(f"answers-{wake}"),
            phase=InferencePhase.FAILED,
            failure=RunFailure(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="No answer."),
                exit_code=1,
                agent_sentence="The model did not answer.",
            ),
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
    context = await store.read(lambda rows: rows.get(CONTEXT_KIND, "singleton"))
    assert context is not None and context.permission_goal_epoch == 0
    await store.log.close()
