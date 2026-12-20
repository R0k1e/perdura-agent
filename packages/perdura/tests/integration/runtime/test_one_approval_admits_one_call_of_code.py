"""An approval given once admits exactly the call whose card was answered.

Two CodeRuns of one Context ask for the same network endpoint on a real Host
with its network switch off. The origin counts what really arrived.
"""

from pathlib import Path

import pytest
from anyio import fail_after, sleep
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.streaming_origin import StreamingOrigin
from perdura.abi.execution.syscall import OperationPhase, OperationRecord
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, MessageId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program interpolates a repr-quoted local fixture URL.",
)
def _fetch(url: str) -> str:
    return f"path = await web.download({url!r})\nlen(open(path, 'rb').read())"


def _calls(state: ContextState) -> tuple[OperationRecord, ...]:
    """The downloads code asked for, without the transfers they started."""

    return tuple(
        operation
        for operation in state.current_operations.operations
        if operation.request.name == "web.download"
        and operation.authorization is not None
    )


def _waiting(state: ContextState) -> tuple[OperationRecord, ...]:
    return tuple(
        call for call in _calls(state) if call.phase is OperationPhase.REQUEST_COMMITTED
    )


async def _close_the_network(host: LaneHost) -> None:
    closed = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={"execution": {"network": False}},
        headers={"Idempotency-Key": "close-the-network"},
    )
    assert closed.status_code == 200, closed.text


async def _answer(host: LaneHost, context: str, card: MessageId, decision: str) -> None:
    answered = await host.http.post(
        f"/ui-api/v1/contexts/{context}/channels/messages/respond",
        json={
            "channel_id": str(operator_channel_id(ContextId(context))),
            "reply_to_message_id": str(card),
            "response": {"intent": "approval", "decision": decision},
        },
        headers=headers(f"answer-{card}", f"answer-{card}"),
    )
    assert answered.status_code == 200, answered.text


def _card(call: OperationRecord) -> MessageId:
    assert call.authorization is not None
    (card,) = call.authorization.request_message_ids
    return card


async def _transfers(
    host: LaneHost, context: str, call: OperationRecord
) -> tuple[OperationRecord, ...]:
    """The ended transfers of one call. Ended code leaves them in history."""

    state = await host_server_state(host.app).services.runtime.snapshot(
        ContextId(context)
    )
    return tuple(
        operation
        for operation in state.operations.operations
        if getattr(operation, "host_handle_source_operation_id", None)
        == call.operation_id
        and operation.outcome is not None
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program interpolates a repr-quoted local fixture URL.",
)
async def test_one_approval_lets_one_of_two_code_runs_proceed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with StreamingOrigin() as origin:
        async with scripted_inference(
            tmp_path,
            monkeypatch,
            (
                code_tool_turn(
                    "Fetch the sheet.", _fetch(origin.url("/hello")), background=True
                ),
                "The first fetch asks.",
                code_tool_turn(
                    "Fetch it again.", _fetch(origin.url("/hello")), background=True
                ),
                "The second fetch asks.",
                "One fetch ended.",
                "The other fetch ended.",
            ),
        ):
            async with open_lane_host(tmp_path) as host:
                await _close_the_network(host)
                context = await personal_context_id(host)
                server = host_server_state(host.app)

                async def wait(predicate, what: str) -> ContextState:
                    return await wait_for_context_state(
                        server, context_id=context, predicate=predicate, what=what
                    )

                await post_directed_message(host, context, "Fetch the sheet")
                await wait(lambda state: len(_waiting(state)) == 1, "the first card")
                await post_directed_message(host, context, "Fetch it again")
                asked = await wait(
                    lambda state: len(_waiting(state)) == 2, "the second card"
                )
                first, second = _waiting(asked)
                assert _card(first) != _card(second)

                # The later call is answered first: the earlier one still waits.
                await _answer(host, context, _card(second), "approve")
                one = await wait(
                    lambda state: bool(state.code_runs.settled),
                    "the approved fetch to end its code",
                )
                (proceeded,) = one.code_runs.settled
                assert proceeded.outcome is CodeRunOutcome.SUCCEEDED, (
                    proceeded.traceback
                )
                assert proceeded.value_excerpt == "5"
                assert [call.operation_id for call in _waiting(one)] == [
                    first.operation_id
                ]

                await _answer(host, context, _card(first), "deny")
                both = await wait(
                    lambda state: len(state.code_runs.settled) == 2,
                    "the denied fetch to end its code",
                )
                denied = both.code_runs.settled[-1]
                assert denied.outcome is CodeRunOutcome.FAILED
                assert not _waiting(both)


async def test_an_approved_download_starts_after_a_restart_ended_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with StreamingOrigin() as origin:
        async with scripted_inference(
            tmp_path,
            monkeypatch,
            (
                code_tool_turn(
                    "Fetch the sheet.", _fetch(origin.url("/hello")), background=True
                ),
                "The fetch asks.",
                "It still waits for your answer.",
                "The fetch started.",
                "The sheet is here.",
            ),
        ):
            async with open_lane_host(tmp_path) as host:
                await _close_the_network(host)
                context = await personal_context_id(host)
                await post_directed_message(host, context, "Fetch the sheet")
                asked = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context,
                    predicate=lambda state: len(_waiting(state)) == 1,
                    what="the card",
                )
                (call,) = _waiting(asked)
            async with open_lane_host(tmp_path) as host:
                assert await personal_context_id(host) == context
                server = host_server_state(host.app)
                await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state: bool(state.code_runs.settled),
                    what="the interrupted code to be recorded",
                )
                await _answer(host, context, _card(call), "approve")
                with fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not (transfers := await _transfers(host, context, call)):
                        await sleep(0.05)
                (transfer,) = transfers
                assert transfer.error is None, transfer.error
