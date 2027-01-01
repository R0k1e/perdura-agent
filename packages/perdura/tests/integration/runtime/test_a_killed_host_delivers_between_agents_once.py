"""A message between two Agents arrives once, in order, whenever its Host dies.

A Workspace writes to its helper, delegates a task to it and is written to by
it. Each of these is one commit in the store of the Agent that receives. The
Host is killed immediately before and after that commit, and started again.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Callable
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import permitted_workspace_context, post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.power_loss import Drive
from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.syscall import OperationOutcome
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.delegation import ReceiveDelegation, SettleDelegation
from perdura.kernel.context.received_message import ReceiveContextMessage
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import ContextId, MessageId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_LOGGED = 3
_NOTE = "a note for the helper"
_TASK = "log-the-entries"
_INPUTS = {"depth": 2}
_RETURNS = {"type": "string"}
_HANDS_OVER = (
    "helper = await agents.create('Keep the log')\n"
    f"await helper.send({_NOTE!r})\n"
    "plan = me.agentdir / 'plan.txt'\n"
    "plan.write_text('one by one')\n"
    "await helper.delegate('log-' + 'the-entries', files=[plan], "
    f"inputs={_INPUTS!r}, returns={_RETURNS!r})"
)
_LOGS = (
    f"for index in range({_LOGGED}):\n"
    "    await me.parent.send(f'log entry {index}')\n"
    "await item.complete(result='logged')"
)


class _HelperInference(DelegatedWorkInference):
    """Gives the task's program to the helper alone.

    After a restart the Workspace reads its own delegation too, with the task
    in it; only the Workspace's requests show the code that created the helper.
    """

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if "helper = await agents.create(" in json.dumps(request.payload):
            return QueuedInferenceServer._answer_outside_the_script(self, request)
        return super()._answer_outside_the_script(request)


def _texts(state: ContextView, start: str) -> list[tuple[MessageId, str]]:
    return [
        (message.message_id, message.content.text)
        for message in state.messages
        if isinstance(message.content, TextMessageContent)
        and message.content.text.startswith(start)
    ]


def _wakes(state: ContextView) -> Counter[MessageId]:
    """How many inferences were admitted with each Message as an input."""

    given: Counter[MessageId] = Counter()
    for admission in state.inferences:
        inputs = (admission.origin.input_message_id, *admission.additional_input_ids)
        # An input is named by its own id or by the Message it carries.
        given.update(
            {
                item.source_message_id
                if (item := state.find_input(input_id))
                else input_id
                for input_id in inputs
                if input_id is not None
            }
        )
    return given


async def _until(
    runtime: ContextHostRuntime,
    context_id: ContextId,
    reached: Callable[[ContextView], bool],
) -> ContextView:
    """The complete state of a Context, once it is as asked."""

    state = await view_context(runtime, context_id)
    with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not reached(state):
            await anyio.sleep(0.1)
            state = await view_context(runtime, context_id)
    assert reached(state), (_wakes(state), _texts(state, ""), state.delegations)
    return state


def _killed_delivery(root: Path, connection: Connection, cut: str) -> None:
    """Hold the Host around the receiver's commit that `cut` names."""

    side, wanted = cut.split(" ")
    submit = ContextSupervisor.submit
    posted: list[MessageId] = []
    handed: list[MessageId] = []

    def is_cut(command: Command) -> bool:
        data = command.data
        if isinstance(data, ReceiveContextMessage):
            if data.message.message_id not in posted:
                return False
            handed.append(data.message.message_id)
            return wanted == f"entry-{len(handed)}"
        if isinstance(data, PostCommunicationMessage):
            return (
                wanted == "note"
                and isinstance(data.message.content, TextMessageContent)
                and data.message.content.text == _NOTE
            )
        return (wanted == "task" and isinstance(data, ReceiveDelegation)) or (
            wanted == "result" and isinstance(data, SettleDelegation)
        )

    async def submit_at_cut(
        self: ContextSupervisor, context_id: ContextId, command: Command, **options
    ) -> AppendReceipt:
        data = command.data
        if isinstance(data, ReceiveContextMessage) and len(posted) < _LOGGED:
            # All entries are owed at once, so that the kill falls among them.
            return AppendReceipt.model_construct(message_ids=())
        reached = is_cut(command)
        if reached and side == "before":
            hold_host_at_cut(connection, b"")
        receipt = await submit(self, context_id, command, **options)
        if reached:
            hold_host_at_cut(connection, b"")
        if isinstance(data, PostCommunicationMessage) and (
            isinstance(data.message.content, TextMessageContent)
            and data.message.content.text.startswith("log entry ")
        ):
            posted.append(data.message.message_id)
        return receipt

    async def run() -> None:
        with (
            pytest.MonkeyPatch.context() as monkeypatch,
            _HelperInference(*("Noted.",) * 12, tasks={_TASK: _LOGS}) as inference,
        ):
            await configure_local_provider(root, inference.port, monkeypatch)
            inference.answer_when(
                "Log the entries", execute_python_turn("Hand it over.", _HANDS_OVER)
            )
            monkeypatch.setattr(ContextSupervisor, "submit", submit_at_cut)
            async with open_lane_host(root) as host:
                workspace_id = await permitted_workspace_context(host)
                (root.parent / "workspace").write_text(workspace_id)
                await post_directed_message(host, workspace_id, "Log the entries")
                await anyio.sleep_forever()

    asyncio.run(run())


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent programs post notes between a Workspace and its helper.",
)
@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("delivery", ["note", "task", "entry-1", "entry-2", "result"])
async def test_what_one_agent_sent_another_arrives_once_and_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str, delivery: str
) -> None:
    root = tmp_path / "instance"
    await kill_host_at_cut(_killed_delivery, root, f"{side} {delivery}")
    workspace_id = ContextId((tmp_path / "workspace").read_text())
    logged = delivery not in {"note", "task"}

    with _HelperInference(
        *("Noted.",) * 40, tasks={} if logged else {_TASK: _LOGS}
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            (helper_id,) = runtime.state.contexts.descendant_context_ids(workspace_id)

            if delivery == "note":
                # The send belongs to the code that died with the Host: its
                # row says what is known, and nothing sends the note again.
                def told(state: ContextView) -> bool:
                    return any(
                        operation.outcome is OperationOutcome.OUTCOME_UNKNOWN
                        and _NOTE in json.dumps(operation.request.arguments)
                        for operation in state.operations
                    )

                await _until(runtime, workspace_id, told)
                arrived = 1 if side == "after" else 0
                helper = await _until(
                    runtime,
                    helper_id,
                    lambda state: sum(
                        _wakes(state)[identity] for identity, _ in _texts(state, _NOTE)
                    )
                    >= arrived,
                )
                assert len(_texts(helper, _NOTE)) == arrived
                assert all(
                    _wakes(helper)[identity] == 1
                    for identity, _ in _texts(helper, _NOTE)
                )
                return

            def settled(state: ContextView) -> bool:
                entries = _texts(state, "log entry ")
                return (
                    len(entries) >= _LOGGED
                    and all(_wakes(state)[identity] for identity, _ in entries)
                    and state.active_inference is None
                )

            await _until(runtime, workspace_id, settled)
            helper = await view_context(runtime, helper_id)
            workspace = await view_context(runtime, workspace_id)
            sent = _texts(helper, "log entry ")
            assert [text for _, text in sent] == [
                f"log entry {index}" for index in range(_LOGGED)
            ]
            assert _texts(workspace, "log entry ") == sent
            assert {_wakes(workspace)[identity] for identity, _ in sent} == {1}
            (item,) = [
                item for item in helper.work_items if item.delegation is not None
            ]
            (record,) = workspace.delegations
            assert record.work_item_id == item.work_item_id
            # Also what a stopped Host had only recorded arrives whole.
            assert item.delegation == record.asked
            assert (record.inputs, record.returns) == (_INPUTS, _RETURNS)
            (request,) = [
                message
                for message in helper.messages
                if message.message_id == record.request_message_id
            ]
            for handed in (record.attachments, request.attachments):
                assert [file.name for file in handed] == ["plan.txt"]
            if delivery in {"task", "result"}:
                settled_workspace = await _until(
                    runtime,
                    workspace_id,
                    lambda state: (state.delegations[0].outcome is not None),
                )
                assert settled_workspace.delegations[0].outcome is not None


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent programs post notes between a Workspace and its helper.",
)
@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("delivery", ["task", "result"])
async def test_a_power_loss_leaves_both_sides_of_a_delegation_in_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str, delivery: str
) -> None:
    """The store that hands over holds it before the store that receives it."""

    root = tmp_path / "instance"
    drive = Drive(root, tmp_path / "drive")
    failed = asyncio.Event()
    submit = ContextSupervisor.submit
    wanted = ReceiveDelegation if delivery == "task" else SettleDelegation

    async def submit_at_cut(
        self: ContextSupervisor, context_id: ContextId, command: Command, **options
    ) -> AppendReceipt:
        reached = isinstance(command.data, wanted)
        if reached and side == "before":
            drive.fail()
        receipt = await submit(self, context_id, command, **options)
        if reached:
            drive.fail()
            failed.set()
        return receipt

    with _HelperInference(*("Noted.",) * 12, tasks={_TASK: _LOGS}) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        inference.answer_when(
            "Log the entries", execute_python_turn("Hand it over.", _HANDS_OVER)
        )
        async with open_lane_host(root) as host:
            workspace_id = await permitted_workspace_context(host)
            drive.attach(monkeypatch)
            monkeypatch.setattr(ContextSupervisor, "submit", submit_at_cut)
            await post_directed_message(host, workspace_id, "Log the entries")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await failed.wait()
    monkeypatch.setattr(ContextSupervisor, "submit", submit)
    drive.restore()

    tasks = {_TASK: _LOGS} if delivery == "task" else {}
    with _HelperInference(*("Noted.",) * 40, tasks=tasks) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            workspace = await _until(
                runtime,
                workspace_id,
                lambda state: any(
                    record.outcome is not None for record in state.delegations
                ),
            )
            (record,) = workspace.delegations
            (helper_id,) = runtime.state.contexts.descendant_context_ids(workspace_id)
            helper = await view_context(runtime, helper_id)
            (item,) = [
                item for item in helper.work_items if item.delegation is not None
            ]
            assert record.work_item_id == item.work_item_id
            assert item.delegation == record.asked
            entries = _texts(helper, "log entry ")
            assert [text for _, text in entries] == [
                f"log entry {index}" for index in range(_LOGGED)
            ]
            assert _texts(workspace, "log entry ") == entries
