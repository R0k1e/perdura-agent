"""A Message another Context is still owed survives a restart, however old.

A helper posts a long log to its parent, and the Host stops before any of it
is handed over. After the restart the helper is finished, yet its parent
receives every Message of it, and while the hand-over cannot happen the helper
stays open.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import permitted_workspace_context, post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import configure_local_provider, execute_python_turn
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.received_message import ReceiveContextMessage
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import ContextId, MessageId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]

_LOGGED = 30
_DELEGATES = (
    "helper = await agents.create('Keep the log')\n"
    "await helper.delegate('log-' + 'the-entries')"
)
_LOGS = (
    f"for index in range({_LOGGED}):\n"
    "    await me.parent.send(f'log entry {index}')\n"
    "await item.complete(result='logged')"
)


def _logged(state: ContextView) -> tuple[MessageId, ...]:
    return tuple(
        message.message_id
        for message in state.messages
        if isinstance(message.content, TextMessageContent)
        and message.content.text.startswith("log entry ")
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent programs post a numbered log to the helper's parent.",
)
@pytest.mark.parametrize("forward_fails", [False, True])
async def test_every_owed_message_reaches_its_receiver_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, forward_fails: bool
) -> None:
    root = tmp_path / "instance"
    submit = ContextCommandAdmission.submit_held
    held_back: set[ContextId] = set()

    async def withheld(
        self: ContextCommandAdmission,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        # The Host stops before it hands the helper's Messages over.
        if context_id in held_back and isinstance(command.data, ReceiveContextMessage):
            return AppendReceipt.model_construct(message_ids=())
        return await submit(self, context_id, command, deadline=deadline)

    with DelegatedWorkInference(
        *("Noted.",) * 12, tasks={"log-the-entries": _LOGS}
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        inference.answer_when(
            "Log the entries", execute_python_turn("Hand it over.", _DELEGATES)
        )
        monkeypatch.setattr(ContextCommandAdmission, "submit_held", withheld)
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            workspace_id = await permitted_workspace_context(host)
            held_back.add(ContextId(workspace_id))
            await post_directed_message(host, workspace_id, "Log the entries")

            def posted_its_log(state: ContextView) -> bool:
                return len(_logged(state)) == _LOGGED and state.active_inference is None

            runtime = server.services.runtime
            helper_id = None
            while helper_id is None:
                children = runtime.state.contexts.descendant_context_ids(
                    ContextId(workspace_id)
                )
                helper_id = children[0] if children else None
                if helper_id is None:
                    await wait_for_context_state(
                        server,
                        context_id=workspace_id,
                        predicate=lambda state: bool(state.delegations),
                        what="the workspace to delegate to its helper",
                    )
            helper = await wait_for_context_state(
                server,
                context_id=str(helper_id),
                predicate=posted_its_log,
                what="the helper to post its whole log",
            )
            logged = _logged(helper)
            workspace = await view_context(runtime.contexts, workspace_id)
            assert not any(workspace.has_message(identity) for identity in logged)

        if forward_fails:
            # The hand-over still cannot happen: the finished helper stays open.
            async with open_lane_host(root) as host:
                runtime = host_server_state(host.app).services.runtime
                await runtime.now(ContextId(workspace_id))
                helper_now = await view_context(runtime.contexts, helper_id)
                assert helper_now.record.lifecycle is ContextLifecycle.OPEN
                workspace = await view_context(runtime.contexts, workspace_id)
                assert not any(workspace.has_message(identity) for identity in logged)

        monkeypatch.setattr(ContextCommandAdmission, "submit_held", submit)
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            received = await wait_for_context_state(
                server,
                context_id=workspace_id,
                predicate=lambda state: all(
                    state.has_message(identity) for identity in logged
                ),
                what="the workspace to receive the helper's whole log",
            )
    assert all(received.has_message(identity) for identity in logged)
