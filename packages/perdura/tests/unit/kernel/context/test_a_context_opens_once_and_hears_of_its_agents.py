"""A new Context opens once, is activated once, and hears of the Agents it made."""

from pathlib import Path

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.context_store import CONTEXT, SOURCE
from helpers.lived_context import PROVISIONED, LivedContext, open_lived_context
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.commands import (
    OPEN_CONTEXT,
    ContextCommandRefused,
    OpenContext,
)
from perdura.kernel.context.creation import (
    ACTIVATE_CONTEXT_CREATION,
    ActivateContextCreation,
)
from perdura.kernel.context.initial_skill import InitialRunSkill
from perdura.kernel.context.result_delivered import (
    CONTEXT_RESULT_DELIVERED,
    RECORD_CONTEXT_RESULT_DELIVERED,
    ContextResultDelivered,
    DeliveredResultFile,
    RecordContextResultDelivered,
)
from perdura.kernel.context.routing import (
    ROUTE_INPUT,
    DeliveryBasis,
    InputRouted,
    RouteInput,
)
from perdura.kernel.context.rows import (
    CHANNEL,
    INPUT,
    context_record,
)
from perdura.kernel.messaging.command_refusal import CommandDecisionRefused
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_CHILD = ContextId("child")


async def test_a_new_context_has_its_conversations_and_opens_once(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db", parent=_CHILD)
    record = await context.read(context_record)
    channels = await context.read(lambda rows: rows.all(CHANNEL))

    assert record.opened_message_id == "opened"
    assert operator_channel_id(CONTEXT) in {
        item.definition.channel_id for item in channels
    }
    assert len(channels) == 2
    assert await context.read(lambda rows: rows.all(INPUT)) == ()

    with pytest.raises(CommandDecisionRefused, match="already opened"):
        await context.happens(
            OPEN_CONTEXT,
            OpenContext(
                context_id=CONTEXT,
                provisioning_message_id=PROVISIONED,
                initial_responsible=responsible_descriptor(CONTEXT),
                parent_endpoint=responsible_descriptor(_CHILD),
                message_id=MessageId("opened-again"),
                occurred_at=OccurredAt(context.time),
                source=SOURCE,
            ),
        )
    await context.close()


async def test_a_prepared_creation_is_activated_once(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    skill = InitialRunSkill(plugin_name=PluginName("notes"), name="summary")

    async def activate(message_id: str, provisioned_by: MessageId) -> None:
        await context.happens(
            ACTIVATE_CONTEXT_CREATION,
            ActivateContextCreation(
                context_id=CONTEXT,
                provisioning_message_id=provisioned_by,
                initial_skills=(skill,),
                message_id=MessageId(message_id),
                occurred_at=OccurredAt(context.time),
                source=SOURCE,
            ),
        )

    with pytest.raises(CommandDecisionRefused, match="it provisioned"):
        await activate("foreign", MessageId("another-provisioning"))
    await activate("activated", PROVISIONED)
    record = await context.read(context_record)

    assert record.creation_message_id == "activated"
    assert record.creation_skills == (skill,)
    # The instructions are what the first Inference answers, not an input.
    assert await context.read(lambda rows: rows.all(INPUT)) == ()
    with pytest.raises(ContextCommandRefused, match="already activated"):
        await activate("activated-again", PROVISIONED)
    await context.close()


async def _route(
    context: LivedContext, heard: MessageId, name: str, refused: str | None = None
) -> None:
    await context.happens(
        ROUTE_INPUT,
        RouteInput(
            routed=InputRouted(
                input_message_id=heard,
                target_context_id=_CHILD,
                basis=DeliveryBasis.REPLY_CHAIN,
                refused=refused,
            ),
            message_id=MessageId(name),
            occurred_at=OccurredAt(context.time),
            source=SOURCE,
        ),
    )


async def test_an_input_is_routed_to_one_agent(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    heard = await context.hears("For the child")

    await _route(context, heard, "not-reached", refused="The Agent is closed")
    held = await context.read(lambda rows: rows.get(INPUT, str(heard)))
    assert held is not None
    assert held.claimed_by is None

    await _route(context, heard, "routed")
    held = await context.read(lambda rows: rows.get(INPUT, str(heard)))
    assert held is not None
    assert held.claimed_by == InputClaim(
        kind=InputClaimKind.ROUTED, consumer_id=str(_CHILD)
    )
    with pytest.raises(ContextCommandRefused, match="already been taken"):
        await _route(context, heard, "routed-again")
    await context.close()


async def test_a_delivered_result_is_an_input_of_its_creator(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    inference = await context.answers(await context.hears("Make a child"))
    call = await context.calls(
        await context.runs("creator", inference), "agent.create", {}
    )

    async def deliver(message_id: str, run_id: str) -> None:
        await context.happens(
            RECORD_CONTEXT_RESULT_DELIVERED,
            RecordContextResultDelivered(
                context_id=CONTEXT,
                delivered=ContextResultDelivered(
                    context_id=_CHILD,
                    operation_id=OperationId(str(call.operation_id)),
                    owner_run_id=RunId(run_id),
                    title="Report",
                    files=(DeliveredResultFile(id="file-1", name="report.md"),),
                ),
                message_id=MessageId(message_id),
                occurred_at=OccurredAt(context.time),
            ),
        )

    with pytest.raises(CommandDecisionRefused, match="execution that created"):
        await deliver("foreign", "another-run")
    await _came_from(context, inference, "released-run")
    await deliver("told", "released-run")

    held = await context.read(lambda rows: rows.get(INPUT, "told"))
    assert held is not None
    assert held.name == CONTEXT_RESULT_DELIVERED
    assert held.claimed_by is None
    await context.close()


async def _came_from(
    context: LivedContext, inference: InferenceAdmission, run_id: str
) -> None:
    """Make the Inference one that the upgrade converted from a released Run."""

    origin = inference.origin.model_copy(update={"run_id": RunId(run_id)})
    await context.store.step(
        lambda tx: tx.put(inference.model_copy(update={"origin": origin}))
    )
