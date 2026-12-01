"""Message waits resolve through the canonical Context WorkItem protocol."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest
from helpers.context_completion import (
    wait_for_context_completion,
    wait_for_context_result,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import (
    read_test_context_steps,
    read_test_run_step_detail,
)
from helpers.http_sdk_lane_app import LaneHost, scripted_lane_host_opener
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
)
from perdura.kernel.communication.transform import CommunicationMessagePresentation
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkWaitResolved
from perdura.kernel.context.work.wait import WorkWaitWakeReason
from perdura.kernel.run.messages import StepStarted
from perdura.primitive.identities import (
    ContextId as RuntimeContextId,
)
from perdura.primitive.identities import LogPosition, MessageId
from perdura.sdk import (
    ChannelId,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    ContextId,
    IdempotencyKey,
    MessageRequest,
)
from returns.result import Failure, Success

if TYPE_CHECKING:
    from loguru import Message as LogMessage

pytestmark = pytest.mark.contract_family("runtime.messaging")


@pytest.mark.asyncio
async def test_a_wait_projector_fault_quarantines_its_execution_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with QueuedInferenceServer(()) as inference:
        async with scripted_lane_host_opener(inference)(tmp_path / "instance") as host:
            await _assert_wait_projector_fault(host, inference, monkeypatch)


async def _assert_wait_projector_fault(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane_inference.load(
        (
            _WAIT_FOR_CHANNEL_MESSAGE,
            execute_python_turn(
                "Wait for a channel message through its visible projection.",
                """incoming = next(item for item in me.mailbox[me.step] if item.meta["name"] == "communication.message_posted")
pending = await work.create(goal="observe a reply", refs=[incoming], done_when=["reply observed"])
await pending.start()
await pending.wait(incoming, cel_condition='message.meta.name == "communication.message_posted"', timeout=600)
await suspend()""",
            ),
            _WAIT_FOR_CHANNEL_MESSAGE,
        )
    )
    started_result = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal="exercise a failed wait projector",
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("run:wait-projector-failure"),
    )
    assert isinstance(started_result, Success), started_result
    started = started_result.unwrap()
    state = host_server_state(host.app)
    try:
        await host.on_loop(
            wait_for_context_state,
            state,
            context_id=started.context_id,
            predicate=lambda snapshot: bool(snapshot.runs)
            and snapshot.runs[-1].phase is RunPhase.WAITING,
            what="the initial execution to wait",
        )
    except AssertionError:
        try:
            snapshot = await host.on_loop(
                wait_for_context_state,
                state,
                context_id=started.context_id,
                predicate=lambda _: True,
                what="the failed initial wait observation",
            )
            failed_run = snapshot.runs[-1]
            logger.error(
                "Wait projector test failed before initial WAITING; "
                "context_id={} run_id={} failure={} failure_claim_origin={}",
                started.context_id,
                failed_run.invocation.run_id,
                None
                if failed_run.error is None
                else failed_run.error.model_dump(mode="json"),
                failed_run.failure_claim_origin,
            )
            steps = await host.read(read_test_context_steps, started.context_id)
            for step in steps:
                detail = await host.read(
                    read_test_run_step_detail,
                    started.context_id,
                    failed_run.invocation.run_id,
                    step.step_id,
                )
                logger.error(
                    "Wait projector initial WAITING failure Step detail; "
                    "step_id={} detail={}",
                    step.step_id,
                    detail.model_dump(mode="json"),
                )
        except Exception:
            logger.exception(
                "Could not capture wait projector startup failure evidence"
            )
        raise
    question = await host.sdk.channels.send_message(
        ContextId(started.context_id),
        ChannelId(started.channel_id),
        MessageRequest(message="reply to this question"),
        idempotency_key=IdempotencyKey("message:wait-projector-question"),
    )
    assert isinstance(question, Success), question

    def registered(snapshot: ContextState) -> bool:
        if not snapshot.runs:
            return False
        run_id = snapshot.runs[-1].invocation.run_id
        return (
            any(item.active_wait is not None for item in snapshot.work.items)
            and snapshot.run(run_id).phase is RunPhase.WAITING
            and snapshot.active_step(run_id) is None
        ) or snapshot.run(run_id).phase in (RunPhase.FAILED, RunPhase.SUCCEEDED)

    await host.on_loop(
        wait_for_context_state,
        state,
        context_id=started.context_id,
        predicate=registered,
        what="the conditional message wait",
    )
    original = CommunicationMessagePresentation.__call__

    def broken(
        self: CommunicationMessagePresentation,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        if context.tool_docs_snapshot is None:
            raise RuntimeError("wait projector defect")
        return original(self, message, context)

    monkeypatch.setattr(CommunicationMessagePresentation, "__call__", broken)
    owner_stopped = threading.Event()

    def observe(message: LogMessage) -> None:
        if (
            message.record["name"] == "perdura.infra.runtime.context_execution"
            and message.record["function"] == "_serve"
            and message.record["exception"] is not None
        ):
            owner_stopped.set()

    sink = logger.add(observe)
    try:
        result = await host.sdk.channels.send_message(
            ContextId(started.context_id),
            ChannelId(started.channel_id),
            MessageRequest(
                message="the candidate the projector cannot read",
                reply_to_message_id=str(question.unwrap().message_id),
            ),
            idempotency_key=IdempotencyKey("message:wait-projector-failure"),
        )
        assert isinstance(result, Success), result
        assert await anyio.to_thread.run_sync(
            lambda: owner_stopped.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        )
        lifecycle = await host.sdk.workspaces.lifecycle(ContextId(started.context_id))
        assert isinstance(lifecycle, Failure), lifecycle
    finally:
        logger.remove(sink)


_EXPECTED_REPLY = "the exact matching reply"
_WAIT_FOR_CHANNEL_MESSAGE = execute_python_turn(
    "Waiting for a channel message.",
    """await suspend()""",
)
_REFUSE_UNCONSTRAINED_WAIT = execute_python_turn(
    "Refusing a wait without a target or timeout.",
    """pending = await work.create(
    goal="wait for an explicit condition",
    refs=[],
    done_when=["an explicit condition was observed"],
)
await pending.start()
try:
    await pending.wait()
except ValueError:
    refused = True
else:
    refused = False
await pending.cancel()
refusal_report = {"refused": refused}""",
)
_RETURN_REFUSAL_REPORT = execute_python_turn(
    "Returning the refusal observed by the previous Step.",
    """return refusal_report""",
)
_REGISTER_REPLY_WAIT = execute_python_turn(
    "Registering one Message-anchored WorkItem wait.",
    """incoming = next(
    item
    for item in me.mailbox[me.step]
    if item.meta["name"] == "communication.message_posted"
)
reply_work = await work.create(
    goal="receive the exact reply to the Requester's message",
    refs=[incoming],
    done_when=["the Requester sent the exact matching reply"],
)
await reply_work.start()
try:
    await reply_work.wait(
        incoming,
        cel_condition='message.meta.name == "handle.ready" && message.data.operation_id == "op-1"',
        timeout=600,
    )
except ValueError:
    hidden_message_data_refused = True
else:
    hidden_message_data_refused = False
await reply_work.wait(
    incoming,
    cel_condition='message.meta.name == "communication.message_posted"',
    timeout=600,
)
await suspend()""",
)
_COMPLETE_AFTER_REPLY = execute_python_turn(
    "Completing the WorkItem after its matching reply.",
    """reply = next(
    item
    for item in me.mailbox[me.step]
    if item.meta["name"] == "communication.message_posted"
)
completed = await reply_work.complete()
reply_report = {
    "reply_message_id": reply.meta["message_id"],
    "reply_to": reply.meta["reply_to"],
    "reply_text": reply.gist["content"]["text"],
    "work_phase": completed["phase"],
    "hidden_message_data_refused": hidden_message_data_refused,
}""",
)
_RETURN_REPLY_REPORT = execute_python_turn(
    "Returning the reply and WorkItem completion report.",
    """return reply_report""",
)


@pytest.mark.asyncio(loop_scope="session")
async def test_an_unconstrained_wait_is_refused_by_the_work_item_surface(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_REFUSE_UNCONSTRAINED_WAIT, _RETURN_REFUSAL_REPORT))
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal="refuse an unconstrained WorkItem wait",
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("run:unconstrained-work-wait"),
    )
    assert isinstance(created, Success), created
    result = await wait_for_context_completion(
        host.sdk, ContextId(created.unwrap().context_id)
    )

    assert isinstance(result, Success), result
    run = result.unwrap()
    assert run.status is ContextGoalStatus.RETURNED, run.error
    assert run.output == {"refused": True}


@pytest.mark.asyncio(loop_scope="session")
async def test_a_matching_channel_reply_resolves_its_message_anchored_work_wait(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load(
        (
            _WAIT_FOR_CHANNEL_MESSAGE,
            _WAIT_FOR_CHANNEL_MESSAGE,
            _REGISTER_REPLY_WAIT,
            _COMPLETE_AFTER_REPLY,
            _RETURN_REPLY_REPORT,
        )
    )
    state = host_server_state(host.app)
    started_result = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal="wait for one exact reply on the Context Channel",
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("run:message-anchored-work-wait"),
    )
    assert isinstance(started_result, Success), started_result
    started = started_result.unwrap()
    execution_state = await host.on_loop(
        wait_for_context_state,
        state,
        context_id=started.context_id,
        predicate=lambda snapshot: bool(snapshot.runs)
        and (
            snapshot.runs[-1].phase is RunPhase.WAITING
            or snapshot.runs[-1].phase
            in {RunPhase.FAILED, RunPhase.CANCELLED, RunPhase.SUCCEEDED}
            or snapshot.record.goal_outcome is not None
        ),
        what="Context execution to reach WAITING",
    )
    assert execution_state.runs[-1].phase is RunPhase.WAITING, execution_state.runs[-1]

    bystander_result = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal="remain parked in an unrelated Context",
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("run:unrelated-message-wait-bystander"),
    )
    assert isinstance(bystander_result, Success), bystander_result
    bystander = bystander_result.unwrap()
    assert bystander.context_id != started.context_id
    execution_state = await host.on_loop(
        wait_for_context_state,
        state,
        context_id=bystander.context_id,
        predicate=lambda snapshot: bool(snapshot.runs)
        and (
            snapshot.runs[-1].phase is RunPhase.WAITING
            or snapshot.runs[-1].phase
            in {RunPhase.FAILED, RunPhase.CANCELLED, RunPhase.SUCCEEDED}
            or snapshot.record.goal_outcome is not None
        ),
        what="Context execution to reach WAITING",
    )
    assert execution_state.runs[-1].phase is RunPhase.WAITING, execution_state.runs[-1]

    question_result = await host.sdk.channels.send_message(
        ContextId(started.context_id),
        ChannelId(started.channel_id),
        MessageRequest(message="What should I record?"),
        idempotency_key=IdempotencyKey("message-wait-question"),
    )
    assert isinstance(question_result, Success), question_result
    question_id = str(question_result.unwrap().message_id)

    def wait_registered(snapshot: ContextState) -> bool:
        work = snapshot.work
        records = list(work.items)
        return (
            len(records) == 1
            and records[0].active_wait is not None
            and snapshot.runs[-1].phase is RunPhase.WAITING
            and snapshot.active_step(snapshot.runs[-1].invocation.run_id) is None
        )

    await host.on_loop(
        wait_for_context_state,
        state,
        context_id=started.context_id,
        predicate=wait_registered,
        what="a Message-anchored Context WorkItem wait",
    )

    reply_result = await host.sdk.channels.send_message(
        ContextId(started.context_id),
        ChannelId(started.channel_id),
        MessageRequest(
            message=_EXPECTED_REPLY,
            reply_to_message_id=question_id,
        ),
        idempotency_key=IdempotencyKey("message-wait-matching-reply"),
    )
    assert isinstance(reply_result, Success), reply_result
    reply_id = str(reply_result.unwrap().message_id)
    execution_state = await host.on_loop(
        wait_for_context_state,
        state,
        context_id=started.context_id,
        predicate=lambda snapshot: bool(snapshot.runs)
        and (
            snapshot.runs[-1].phase is RunPhase.SUCCEEDED
            or snapshot.runs[-1].phase in {RunPhase.FAILED, RunPhase.CANCELLED}
            or snapshot.record.goal_outcome is not None
        ),
        what="Context execution to reach SUCCEEDED",
    )
    assert execution_state.runs[-1].phase is RunPhase.SUCCEEDED, execution_state.runs[
        -1
    ]
    execution_state = await host.on_loop(
        wait_for_context_state,
        state,
        context_id=bystander.context_id,
        predicate=lambda snapshot: bool(snapshot.runs)
        and (
            snapshot.runs[-1].phase is RunPhase.WAITING
            or snapshot.runs[-1].phase
            in {RunPhase.FAILED, RunPhase.CANCELLED, RunPhase.SUCCEEDED}
            or snapshot.record.goal_outcome is not None
        ),
        what="Context execution to reach WAITING",
    )
    assert execution_state.runs[-1].phase is RunPhase.WAITING, execution_state.runs[-1]
    result = await wait_for_context_result(host.sdk, ContextId(started.context_id))

    assert isinstance(result, Success), result
    run = result.unwrap()
    assert run.status is ContextGoalStatus.RETURNED, run.error
    assert run.output == {
        "reply_message_id": reply_id,
        "reply_to": question_id,
        "reply_text": _EXPECTED_REPLY,
        "work_phase": "completed",
        "hidden_message_data_refused": True,
    }

    context_id = RuntimeContextId(started.context_id)
    runtime = host_server_state(host.app).services.runtime
    after = LogPosition(0)
    resolutions: list[WorkWaitResolved] = []
    while True:
        page = await host.on_loop(runtime.read_after, context_id, after, limit=200)
        if not page:
            break
        resolutions.extend(
            resolution.data
            for _position, _schema, message in page
            if isinstance(message.data, StepStarted)
            for resolution in message.data.wait_resolutions
        )
        after = page[-1][0]
    (resolved,) = resolutions
    assert resolved.resolution_ids == (MessageId(reply_id),)
    assert resolved.wake_reason is WorkWaitWakeReason.MATCHING_MESSAGE
