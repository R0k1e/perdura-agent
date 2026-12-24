"""A returned workspace is read by its opener and answers the person after a restart.

Personal opens a workspace and keeps its handle. The workspace keeps an hourly
timer, and its inference ends. After a Host restart the workspace reopens with
its current state only. Personal's next inference reads the kept handle, which
states the workspace is still open, and a message the person sends the
workspace starts its next inference.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    post_directed_message,
)
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_INSTRUCTIONS = "Keep the reading list checked every hour"

_OPEN_AND_KEEP_THE_HANDLE = execute_python_turn(
    "Handing it off and keeping its handle.",
    f"reading_list = await workspace.open({_INSTRUCTIONS!r})\n" + return_expression(),
)

_KEEP_A_TIMER_AND_RETURN = execute_python_turn(
    "Keeping an hourly check and returning.",
    """await events.subscribe(
    source=events.source.timer.every(3600.0, max_fires=24),
)
"""
    + return_expression(),
)

_READ_THE_HANDLE = execute_python_turn(
    "Reading the kept workspace.",
    """assert reading_list.lifecycle.value == "open", reading_list.lifecycle
"""
    + return_expression(),
)

_ANSWER_THE_PERSON = execute_python_turn("Answering the person.", return_expression())


def _children(host: LaneHost, parent_id: str) -> set[str]:
    directory = host_server_state(host.app).services.runtime.state.contexts
    return {
        str(entry.intent.context_id)
        for entry in directory.entries
        if entry.intent.parent_context_id == ContextId(parent_id)
    }


def _settled(state: ContextState) -> bool:
    facts = inference_read_facts(state)
    return (
        bool(facts)
        and all(fact.phase in SETTLED_RUN_PHASES for fact in facts)
        and state.code_runs.active_inference() is None
        and not state.code_runs.pending
    )


def _inference(state: ContextState, inference_id: str):
    (fact,) = [
        item
        for item in inference_read_facts(state)
        if str(item.inference_id) == str(inference_id)
    ]
    return fact


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Fixed Agent scripts open a workspace, register one timer, read an existing handle and finish; they launch no external command or dependency installation.",
)
async def test_a_returned_workspace_is_read_and_answers_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(
        root,
        monkeypatch,
        (_OPEN_AND_KEEP_THE_HANDLE, _KEEP_A_TIMER_AND_RETURN),
    ) as inference:
        async with open_lane_host(root) as host:
            personal_id = await permitted_personal_context(host)
            await converse(host, personal_id, _INSTRUCTIONS)
            (workspace_id,) = _children(host, personal_id)
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=workspace_id,
                predicate=lambda state: inference.unserved_turns == 0
                and run_outcome(state).status is RunOutcomeStatus.RETURNED
                and _settled(state),
                what="the workspace's inference to end",
            )
            subscriptions = tuple(
                record.subscription.subscription_id
                for record in settled.events.subscriptions
                if str(record.subscription.origin) == "agent" and not record.cancelled
            )
            assert len(subscriptions) == 1

    async with scripted_inference(
        root, monkeypatch, (_READ_THE_HANDLE, _ANSWER_THE_PERSON)
    ) as inference:
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            # The scenario: the kept workspace opens with current state only.
            opened = await runtime.current(ContextId(workspace_id))
            assert isinstance(opened, CurrentContextState)
            assert opened.record.lifecycle.value == "open"
            assert (
                tuple(
                    record.subscription.subscription_id
                    for record in opened.events.subscriptions
                    if str(record.subscription.origin) == "agent"
                    and not record.cancelled
                )
                == subscriptions
            )

            asked = await converse(host, personal_id, "Is the reading list kept?")
            personal = await runtime.current(ContextId(personal_id))
            asked_fact = _inference(personal, asked)
            assert asked_fact.phase is RunPhase.SUCCEEDED, asked_fact

            before = len(opened.code_runs.admissions)
            await post_directed_message(host, workspace_id, "Is it still kept?")
            answered = await wait_for_context_state(
                host_server_state(host.app),
                context_id=workspace_id,
                predicate=lambda state: inference.unserved_turns == 0
                and _settled(state)
                and len(state.code_runs.admissions) > before,
                what="the workspace to answer the person",
            )
            latest = inference_read_facts(answered)[-1]
            assert latest.phase is RunPhase.SUCCEEDED, latest
        assert inference.request_count == 2 + 2 * int(native_execution())
