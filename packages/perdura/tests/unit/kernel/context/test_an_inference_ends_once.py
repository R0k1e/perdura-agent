"""An Inference ends once, and leaves its inputs, requests and revision settled."""

import pytest
from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from helpers.inbox_entries import instructions_input
from perdura.abi.context import ContextControlAction
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.kernel.context.code_run_definitions import (
    END_FULL_INFERENCE,
    END_INFERENCE,
    EndFullInference,
    EndInference,
    InferenceEnded,
)
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.context_sections import ContextEntry
from perdura.kernel.context.control import CONTROL_CONTEXT, ControlContext
from perdura.kernel.context.control_commands import CONTROL_COMMANDS
from perdura.kernel.context.inference_admission import (
    TERMINATE_INFERENCE,
    TerminateInference,
)
from perdura.kernel.context.inference_commands import (
    INFERENCE_COMMANDS,
    record_open_request,
    work_input,
)
from perdura.kernel.context.interrupted_request import OpenModelRequest
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.rows import CONTEXT as CONTEXT_KIND
from perdura.kernel.context.rows import INFERENCE, INPUT, TURN, ContextTransaction
from perdura.kernel.context.section_rows import (
    append_to_tail,
    open_maintenance,
    read_sections,
    sections_head,
)
from perdura.kernel.execution.provider_calls import InterruptedCall
from perdura.kernel.inbox.models import InboxEntry
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
)


def _origin(name: str) -> ContextInferenceOrigin:
    return ContextInferenceOrigin(
        operation_id=OperationId(name), input_message_id=MessageId(f"{name}-input")
    )


def _admitted(name: str, *, maintenance: bool = False) -> InferenceAdmission:
    return InferenceAdmission(
        context_id=CONTEXT,
        origin=_origin(name),
        admission_message_id=MessageId(f"{name}-admitted"),
        admitted_at=OccurredAt(1.0),
        request_message_id=MessageId(f"{name}-input"),
        configuration_ref=RunConfigurationRef(sha256="0" * 64, size=1),
        request_flags=RequestFlags(),
        permission_goal_epoch=0,
        goal_revision=0,
        responsible_endpoint_id=context_endpoint_id(CONTEXT),
        maintenance=maintenance,
        lifecycle=InferenceLifecycle(),
    )


def _held_input(name: str) -> InboxEntry:
    return instructions_input(
        MessageId(f"{name}-input"),
        context_id=CONTEXT,
        claimed_by=InputClaim(kind=InputClaimKind.INFERENCE, consumer_id=name),
    )


def _ends(name: str, text: str = "Done.") -> EndInference:
    return EndInference(
        ended=InferenceEnded(
            context_id=CONTEXT,
            inference_id=OperationId(name),
            goal_revision=0,
            inference_origin=_origin(name),
            provider_completion=ModelCompletion(
                content=text,
                usage=UsageMetrics(input_tokens=3, output_tokens=1, total_tokens=4),
                finish_reason="stop",
            ).model_dump(mode="json"),
            inference_turn=0,
            requested_at=OccurredAt(1.5),
        ),
        message_id=MessageId(f"{name}-ended"),
        occurred_at=OccurredAt(2.0),
        source=SOURCE,
    )


def _stops(name: str, phase: InferencePhase) -> TerminateInference:
    return TerminateInference(
        context_id=CONTEXT,
        inference_id=OperationId(name),
        phase=phase,
        message_id=MessageId(f"{name}-stopped"),
        occurred_at=OccurredAt(2.0),
        source=SOURCE,
    )


def _control(action: ContextControlAction, number: int) -> ControlContext:
    return ControlContext(
        context_id=CONTEXT,
        action=action,
        message_id=MessageId(f"control-{number}"),
        occurred_at=OccurredAt(2.0 + number),
        source=SOURCE,
    )


async def _phase(store: ContextStore, name: str) -> InferencePhase | None:
    held = await store.read(lambda rows: rows.get(INFERENCE, name))
    assert held is not None and held.lifecycle is not None
    return held.lifecycle.phase


async def _input_ended(store: ContextStore, name: str) -> bool:
    held = await store.read(lambda rows: rows.get(INPUT, f"{name}-input"))
    assert held is not None
    return held.ended


async def test_an_ended_inference_consumes_its_input_and_refuses_a_second_end(
    tmp_path,
) -> None:
    store = await open_context_store(
        tmp_path / "domain.db", _admitted("first"), _held_input("first")
    )

    await store.run(INFERENCE_COMMANDS, END_INFERENCE, _ends("first"), command_id="end")

    assert await _phase(store, "first") is InferencePhase.SUCCEEDED
    assert await _input_ended(store, "first")
    sections = await store.read(read_sections)
    assert [entry.text for entry in sections.tail] == ["Done."]
    turns = await store.read(lambda rows: rows.where(TURN, "inference", "first"))
    assert [turn.finish_reason for turn in turns] == ["stop"]

    with pytest.raises(ContextCommandRefused):
        await store.run(
            INFERENCE_COMMANDS,
            TERMINATE_INFERENCE,
            _stops("first", InferencePhase.CANCELLED),
            command_id="stop",
        )
    await store.log.close()


async def test_a_paused_inference_keeps_its_input_and_the_request_it_had_open(
    tmp_path,
) -> None:
    store = await open_context_store(
        tmp_path / "domain.db", _admitted("first"), _held_input("first")
    )

    await store.run(
        INFERENCE_COMMANDS,
        TERMINATE_INFERENCE,
        _stops("first", InferencePhase.PAUSED),
        command_id="pause",
        open_request=OpenModelRequest(
            origin=_origin("first"),
            turn=0,
            requested_at=OccurredAt(1.5),
            interrupted=InterruptedCall(),
        ),
    )

    assert await _phase(store, "first") is InferencePhase.PAUSED
    assert not await _input_ended(store, "first")
    turns = await store.read(lambda rows: rows.where(TURN, "inference", "first"))
    assert [turn.failure_codes for turn in turns] == [("interrupted",)]

    # The Inference that goes on with it ends, and the input ends with it.
    await store.step(
        lambda tx: tx.put(
            _admitted("second").model_copy(
                update={"continued_from": OperationId("first")}
            )
        )
    )
    await store.run(
        INFERENCE_COMMANDS, END_INFERENCE, _ends("second"), command_id="end"
    )
    assert await _input_ended(store, "first")
    await store.log.close()


async def test_a_full_inference_hands_its_work_on_and_asks_for_maintenance(
    tmp_path,
) -> None:
    store = await open_context_store(
        tmp_path / "domain.db", _admitted("first"), _held_input("first")
    )
    full = EndFullInference(
        context_id=CONTEXT,
        inference_origin=_origin("first"),
        reason="too long",
        message_id=MessageId("first-full"),
        occurred_at=OccurredAt(2.0),
        source=SOURCE,
    )
    with pytest.raises(ContextCommandRefused, match="model request"):
        await store.run(INFERENCE_COMMANDS, END_FULL_INFERENCE, full, command_id="full")

    def requested(tx: ContextTransaction) -> None:
        tx.open_request = OpenModelRequest(
            origin=_origin("first"),
            turn=0,
            requested_at=OccurredAt(1.5),
            interrupted=InterruptedCall(),
        )
        record_open_request(tx, _admitted("first"), at=OccurredAt(1.6), source=SOURCE)

    await store.step(requested)
    await store.run(INFERENCE_COMMANDS, END_FULL_INFERENCE, full, command_id="full")

    assert await store.read(
        lambda rows: [
            (entry.message_id, entry.claimed_by)
            for entry in rows.where(INPUT, "live", "1")
        ]
    ) == [("first-full", None)]
    handed: list[MessageId] = []
    await store.step(lambda tx: handed.append(work_input(tx, MessageId("first-full"))))
    assert handed == ["first-input"]
    head = (await store.read(read_sections)).head
    assert [request.urgent for request in head.requests] == [True]
    await store.log.close()


@pytest.mark.parametrize("finishes", (True, False))
async def test_a_maintenance_publishes_its_revision_or_drops_it(
    tmp_path, finishes: bool
) -> None:
    store = await open_context_store(
        tmp_path / "domain.db", _admitted("tidy", maintenance=True), _held_input("tidy")
    )

    def freezes(tx: ContextTransaction) -> None:
        for name in ("old", "kept"):
            append_to_tail(tx, ContextEntry(id=name, kind="message", text=name))
        open_maintenance(tx, OperationId("tidy"))
        staged = sections_head(tx).maintenance
        assert staged is not None
        summary = ContextEntry(id="summary", kind="history", text="summary")
        tx.put(
            sections_head(tx).model_copy(
                update={
                    "maintenance": staged.model_copy(
                        update={"history": (summary,), "tail": staged.tail[1:]}
                    )
                }
            )
        )

    await store.step(freezes)
    # A fact that arrives meanwhile stays in the tail either way.
    await store.step(
        lambda tx: append_to_tail(
            tx, ContextEntry(id="new", kind="message", text="new")
        )
    )

    if finishes:
        await store.run(
            INFERENCE_COMMANDS, END_INFERENCE, _ends("tidy", ""), command_id="end"
        )
    else:
        await store.run(
            INFERENCE_COMMANDS,
            TERMINATE_INFERENCE,
            _stops("tidy", InferencePhase.CANCELLED),
            command_id="stop",
        )
    await store.step(
        lambda tx: append_to_tail(
            tx, ContextEntry(id="later", kind="message", text="later")
        )
    )

    sections = await store.read(read_sections)
    assert sections.head.maintenance is None
    assert [entry.id for entry in sections.history] == (["summary"] if finishes else [])
    assert [entry.id for entry in sections.tail] == (
        ["kept", "new", "later"] if finishes else ["old", "kept", "new", "later"]
    )
    await store.log.close()


@pytest.mark.parametrize(
    ("action", "phase"),
    (
        (ContextControlAction.PAUSE, InferencePhase.PAUSED),
        (ContextControlAction.CANCEL, InferencePhase.CANCELLED),
    ),
)
async def test_a_control_ends_the_running_inference_in_its_own_commit(
    tmp_path, action: ContextControlAction, phase: InferencePhase
) -> None:
    store = await open_context_store(
        tmp_path / "domain.db", _admitted("first"), _held_input("first")
    )

    committed = await store.run(
        CONTROL_COMMANDS, CONTROL_CONTEXT, _control(action, 1), command_id="control"
    )

    assert committed.transaction is not None
    assert [str(fact.meta.name) for fact in committed.transaction.facts] == [
        "context.controlled",
        "inference.terminated",
    ]
    assert await _phase(store, "first") is phase
    assert await _input_ended(store, "first") is (phase is InferencePhase.CANCELLED)

    if action is ContextControlAction.PAUSE:
        await store.run(
            CONTROL_COMMANDS,
            CONTROL_CONTEXT,
            _control(ContextControlAction.RESUME, 2),
            command_id="resume",
        )
        context = await store.read(lambda rows: rows.get(CONTEXT_KIND, "singleton"))
        assert context is not None and not context.paused
        assert context.control_inference_id == "first"
    await store.log.close()


async def test_new_instructions_wake_the_agent_and_end_what_followed_the_old(
    tmp_path,
) -> None:
    store = await open_context_store(
        tmp_path / "domain.db", _admitted("first"), _held_input("first")
    )

    await store.run(
        CONTROL_COMMANDS,
        CHANGE_CONTEXT_METADATA,
        ChangeContextMetadata(
            context_id=CONTEXT,
            expected_revision=0,
            title="  Garden ",
            instructions="Keep the garden.",
            message_id=MessageId("instructed"),
            occurred_at=OccurredAt(2.0),
            source=SOURCE,
        ),
        command_id="instruct",
    )

    assert await _phase(store, "first") is InferencePhase.CANCELLED
    context = await store.read(lambda rows: rows.get(CONTEXT_KIND, "singleton"))
    assert context is not None
    assert (context.title, context.instructions) == ("Garden", "Keep the garden.")
    waiting = await store.read(lambda rows: rows.where(INPUT, "unclaimed", "1"))
    assert [entry.message_id for entry in waiting] == ["instructed"]
    # What was submitted under the old instructions can no longer end anything.
    with pytest.raises(ContextCommandRefused):
        await store.run(
            INFERENCE_COMMANDS, END_INFERENCE, _ends("first"), command_id="end"
        )
    await store.log.close()
