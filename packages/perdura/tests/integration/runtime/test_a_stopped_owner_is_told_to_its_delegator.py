"""An Agent that stops with delegated work open is told to its delegator, once.

A Workspace delegates a task to its helper. The helper does a part of it, ends
its turn and is reminded of the open WorkItem. When it ends that turn as well,
and nothing it started is left, the Workspace reads that the work is open, that
its owner stopped, and what the owner said last. The WorkItem stays open.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    post_directed_message,
)
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    ExecutePythonTurn,
    ProviderRefusal,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedModel,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
    execute_python_turn,
    instructed_with,
    write_scripted_models,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_limit import RunLimit
from perdura.abi.plugin.provider_usage import ProviderErrorCode
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.app.context_delegation import owner_failed_reason
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.delegation import (
    DELEGATION_OWNER_STOPPED,
    WORK_IDLE_REMINDED,
    DelegationOwnerStopped,
    ReportOwnerStopped,
)
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_TASK = "log-the-entries"
_HANDS_OVER = (
    "helper = await agents.create('Keep the log')\n"
    "await helper.delegate('log-' + 'the-entries')\n"
    "'delegated'"
)
_LOGS_A_PART = "await item.update(progress='one of ' + 'three')"
_REMINDED = '"work.idle_reminded'
_LAST_WORDS = "One entry is logged; I do not know the others."


class _HelperInference(DelegatedWorkInference):
    """Gives the task's program to the helper alone.

    The Workspace reads its own delegation too, with the task in it; only the
    Workspace's requests show the code that created the helper.
    """

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if "helper = await agents.create(" in json.dumps(request.payload):
            return QueuedInferenceServer._answer_outside_the_script(self, request)
        return super()._answer_outside_the_script(request)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a canonical WorkItem id is quoted into a fixed program; no process or installer is generated.",
)
def _finishes(work_item_id: str) -> str:
    return f"await me.get({work_item_id!r}).complete(result='all logged')"


def _told(state: ContextView) -> list[DelegationOwnerStopped]:
    return [
        DelegationOwnerStopped.model_validate(entry.body)
        for entry in state.inputs_named(DELEGATION_OWNER_STOPPED)
    ]


def _rests(state: ContextView) -> bool:
    return state.active_inference is None and not state.open_code_runs


async def _until(
    host: LaneHost,
    context_id: ContextId,
    reached: Callable[[ContextView], bool],
    what: str,
) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=str(context_id),
        predicate=reached,
        what=what,
    )


def _helper_of(host: LaneHost, workspace_id: ContextId) -> ContextId:
    runtime = host_server_state(host.app).services.runtime
    (helper_id,) = runtime.state.contexts.descendant_context_ids(workspace_id)
    return helper_id


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent programs create a helper and delegate one task to it.",
)
async def _hands_over(host: LaneHost, inference: _HelperInference) -> ContextId:
    inference.answer_when(
        "Log the entries", execute_python_turn("Hand it over.", _HANDS_OVER)
    )
    workspace_id = await permitted_workspace_context(host)
    await post_directed_message(host, workspace_id, "Log the entries")
    return ContextId(workspace_id)


class _RefusedHelperInference(_HelperInference):
    """The provider refuses every request of the helper."""

    reason = "refused"

    def input_tokens(self, request_payload: object) -> int:
        if self.reason == "measured" and instructed_with(
            request_payload, "Keep the log"
        ):
            return 10_000_000
        return 0

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if instructed_with(request.payload, "Keep the log"):
            if self.reason == "malformed":
                return ExecutePythonTurn("Log.", "1", raw_arguments='{"code": "tot')
            if self.reason == "measured":
                return code_tool_turn("Log.", "print(1)")
            return ProviderRefusal(400, {"error": {"message": self.reason}})
        return super()._answer_outside_the_script(request)


@pytest.mark.parametrize(
    "reason", ["refused", "prompt is too long", "malformed", "measured"]
)
async def test_code_that_awaits_an_owner_that_failed_reads_its_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """The WorkItem stays open; only the wait for it ends."""

    with _RefusedHelperInference(*["Noted."] * 12, tasks={}) as inference:
        inference.reason = reason
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            inference.answer_when(
                "Log the entries",
                execute_python_turn(
                    "Hand it over and wait.",
                    _HANDS_OVER.replace("await helper", "given = await helper").replace(
                        "'delegated'", "await given"
                    ),
                ),
            )
            workspace_id = ContextId(await permitted_workspace_context(host))
            await post_directed_message(host, str(workspace_id), "Log the entries")
            workspace = await _until(
                host,
                workspace_id,
                lambda state: bool(state.code_run_ends),
                "the wait to end",
            )
            (ended,) = workspace.code_run_ends
            assert ended.outcome is CodeRunOutcome.FAILED
            assert "failed and left it open" in str(ended.traceback), ended.traceback
            helper = await _until(
                host, _helper_of(host, workspace_id), _rests, "the helper to rest"
            )
            assert not helper.work_items[0].phase.is_terminal
            failed = helper.inference_needing_attention
            assert failed is not None and failed.lifecycle is not None
            assert failed.lifecycle.failure is not None
            if reason == "measured":
                assert failed.lifecycle.failure.limit is RunLimit.CONTEXT_WINDOW
            if reason == "malformed":
                assert failed.lifecycle.failure.model_failure is not None
                assert (
                    failed.lifecycle.failure.model_failure.code
                    is ProviderErrorCode.INVALID_RESPONSE
                )
            assert owner_failed_reason(failed.lifecycle.failure) in str(ended.traceback)
            assert not any(m.reply_to for m in helper.messages)
            await converse(host, str(workspace_id), "Continue the log")


async def test_each_stop_with_open_work_is_told_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _HelperInference(*("Noted.",) * 30, tasks={_TASK: _LOGS_A_PART}) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            inference.answer_when(_REMINDED, _LAST_WORDS)
            workspace_id = await _hands_over(host, inference)
            workspace = await _until(
                host,
                workspace_id,
                lambda state: bool(_told(state)) and _rests(state),
                "the Workspace to read that its helper stopped",
            )
            helper_id = _helper_of(host, workspace_id)
            helper = await _until(host, helper_id, _rests, "the helper to rest")
            (item,) = helper.work_items
            assert item.phase is WorkPhase.ACTIVE
            (delegation,) = workspace.delegations
            assert delegation.outcome is None
            (first,) = _told(workspace)
            assert first == DelegationOwnerStopped(
                delegation_id=delegation.delegation_id,
                receiver_context_id=helper_id,
                work_item_id=item.work_item_id,
                phase=WorkPhase.ACTIVE,
                after_inference_id=helper.inferences[-1].origin.operation_id,
                last_reply=_LAST_WORDS,
            )
            assert len(helper.inputs_named(WORK_IDLE_REMINDED)) == 1

            # A new input starts afresh, and the next stop is told as well.
            inference.answer_when("Any news?", "Still the same.")
            await post_directed_message(host, str(helper_id), "Any news?")
            workspace = await _until(
                host,
                workspace_id,
                lambda state: len(_told(state)) == 2 and _rests(state),
                "the Workspace to read of the second stop",
            )
            assert _told(workspace)[1].last_reply == "Still the same."
            # It knew of the open work, so it was not reminded once more.
            helper = await _until(host, helper_id, _rests, "the helper to rest")
            assert len(helper.inputs_named(WORK_IDLE_REMINDED)) == 1

            # The work can still end, and that end is told as any other.
            inference.answer_when(
                "finish-it",
                execute_python_turn("Finish.", _finishes(str(item.work_item_id))),
            )
            await post_directed_message(host, str(helper_id), "finish-it")
            workspace = await _until(
                host,
                workspace_id,
                lambda state: state.delegations[0].outcome is not None
                and _rests(state),
                "the result to reach the Workspace",
            )
            await _until(host, helper_id, _rests, "the helper to rest again")
            assert len(_told(workspace)) == 2


def _killed_telling(root: Path, connection: Connection, cut: str) -> None:
    """Hold the Host before or after the commit that tells of the stop."""

    submit = ContextSupervisor.submit

    async def submit_at_cut(
        self: ContextSupervisor, context_id: ContextId, command: Command, **options
    ) -> AppendReceipt:
        reached = isinstance(command.data, ReportOwnerStopped)
        if reached and cut == "before":
            hold_host_at_cut(connection, b"")
        receipt = await submit(self, context_id, command, **options)
        if reached:
            hold_host_at_cut(connection, b"")
        return receipt

    async def run() -> None:
        with (
            pytest.MonkeyPatch.context() as monkeypatch,
            _HelperInference(
                *("Noted.",) * 12, tasks={_TASK: _LOGS_A_PART}
            ) as inference,
        ):
            await configure_local_provider(root, inference.port, monkeypatch)
            inference.answer_when(_REMINDED, _LAST_WORDS)
            monkeypatch.setattr(ContextSupervisor, "submit", submit_at_cut)
            async with open_lane_host(root) as host:
                workspace_id = await _hands_over(host, inference)
                (root.parent / "workspace").write_text(str(workspace_id))
                await anyio.sleep_forever()

    asyncio.run(run())


@pytest.mark.parametrize("cut", ["before", "after"])
async def test_a_stop_is_told_once_when_the_host_dies_around_the_telling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    root = tmp_path / "instance"
    await kill_host_at_cut(_killed_telling, root, cut)
    workspace_id = ContextId((tmp_path / "workspace").read_text())

    with _HelperInference(*("Noted.",) * 12, tasks={}) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        for _ in range(2):
            async with open_lane_host(root) as host:

                def has_read(state: ContextView) -> bool:
                    return any(
                        name == DELEGATION_OWNER_STOPPED
                        for name, _ in state.ended_input_ids
                    ) and _rests(state)

                workspace = await _until(
                    host, workspace_id, has_read, "the Workspace to read of the stop"
                )
                (told,) = _told(workspace)
                assert told.last_reply == _LAST_WORDS
                runtime = host_server_state(host.app).services.runtime
                helper = await view_context(runtime, _helper_of(host, workspace_id))
                assert len(helper.inputs_named(WORK_IDLE_REMINDED)) == 1
                assert helper.work_items[0].phase is WorkPhase.ACTIVE


class _Exchange(QueuedInferenceServer):
    def __init__(self) -> None:
        super().__init__(("Noted.",) * 10)
        self.waiting = threading.Event()
        self.release = threading.Event()

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if (
            instructed_with(request.payload, "Keep the log")
            and not self.waiting.is_set()
        ):
            self.waiting.set()
            assert self.release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
            return code_tool_turn("Return.", "await me.parent.send('Second note')")
        return super()._answer_outside_the_script(request)


def _hold_messages(root: Path, connection: Connection, cut: str) -> None:
    async def run() -> None:
        with pytest.MonkeyPatch.context() as patch, _Exchange() as model:
            await configure_local_provider(root, model.port, patch)
            await write_scripted_models(
                root, model.port, (ScriptedModel(context_window=32000),)
            )
            async with open_lane_host(root) as host:
                parent = ContextId(await permitted_workspace_context(host))
                conversations = host_server_state(
                    host.app
                ).services.runtime.conversations
                release = ContextConversationDispatcher.release_admission

                def keep_held(
                    self: ContextConversationDispatcher, context_id: ContextId
                ) -> None:
                    if context_id == parent:
                        release(self, context_id)

                if cut == "both":
                    model.answer_when(
                        "Start the exchange",
                        code_tool_turn(
                            "Send.",
                            "child = await agents.create('Keep the log')\nawait child.send('Start')",
                        ),
                    )
                    await post_directed_message(host, str(parent), "Start the exchange")
                    await _until(
                        host,
                        parent,
                        lambda state: bool(state.code_run_ends),
                        "the child to be created",
                    )
                    child = _helper_of(host, parent)
                    await _until(
                        host,
                        child,
                        lambda state: state.active_inference is not None
                        or bool(state.code_run_ends),
                        "child to start",
                    )
                    assert await anyio.to_thread.run_sync(
                        model.waiting.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                    )
                else:
                    model.answer_when(
                        "Start the exchange",
                        code_tool_turn(
                            "Send.",
                            "child = await agents.create('Keep the log')\nawait child.send('First note')",
                        ),
                    )
                patch.setattr(
                    ContextConversationDispatcher,
                    "release_admission",
                    keep_held,
                )
                if cut == "both":
                    model.answer_when(
                        "Send another",
                        code_tool_turn("Send.", "await child.send('First note')"),
                    )
                    await post_directed_message(host, str(parent), "Send another")
                    await _until(
                        host,
                        parent,
                        lambda state: len(state.code_run_ends) >= 2,
                        "the second message to be sent",
                    )
                    child_view = await view_context(
                        host_server_state(host.app).services.runtime, child
                    )
                    assert any(
                        i.channel_id and not i.claimed_by for i in child_view.inputs
                    ), child_view.inputs
                    conversations.hold_admission(child)
                    conversations.hold_admission(parent)
                    model.release.set()
                else:
                    await post_directed_message(host, str(parent), "Start the exchange")
                await _until(
                    host,
                    parent,
                    lambda state: bool(state.code_run_ends),
                    "the child to be created",
                )
                child = _helper_of(host, parent)
                if cut == "child":
                    state = await view_context(
                        host_server_state(host.app).services.runtime, child
                    )
                    assert not state.inferences
                    assert not model.waiting.is_set()
                for target in (child, parent) if cut == "both" else (child,):
                    await _until(
                        host,
                        target,
                        lambda view: _rests(view)
                        and any(i.channel_id and not i.claimed_by for i in view.inputs),
                        "the sender to finish",
                    )
                hold_host_at_cut(connection, json.dumps([parent, child]).encode())

    asyncio.run(run())


@pytest.mark.parametrize("cut", ["child", "both"])
async def test_a_message_from_an_agent_survives_a_window_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    root = tmp_path / "instance"
    parent, child = map(
        ContextId, json.loads(await kill_host_at_cut(_hold_messages, root, cut))
    )
    targets = (child, parent) if cut == "both" else (child,)
    with QueuedInferenceServer(()) as model:
        await configure_local_provider(root, model.port, monkeypatch)
        await write_scripted_models(
            root, model.port, (ScriptedModel(context_window=3000),)
        )
        counts = {}
        async with open_lane_host(root) as host:
            for target in targets:
                state = await _until(
                    host,
                    target,
                    lambda view: view.inference_needing_attention is not None
                    and not view.inference_needing_attention.maintenance,
                    "the receiver to report the failure",
                )
                assert not any(m.reply_to for m in state.messages)
                counts[target] = len(state.inferences)
                response = await host.http.get(f"/api/v1/contexts/{target}/completion")
                assert response.status_code == 200, response.text
                assert (
                    response.json()["error"]["message"]
                    == state.inference_needing_attention.lifecycle.failure.agent_sentence
                )
        await write_scripted_models(
            root, model.port, (ScriptedModel(context_window=64000),)
        )
        model.load(("Ready.",) * 4)
        async with open_lane_host(root) as host:
            for target in targets:
                state = await view_context(
                    host_server_state(host.app).services.runtime, target
                )
                assert len(state.inferences) == counts[target]
            await converse(host, str(parent), "Next question")
            assert any(
                "Next question" in json.dumps(p) for p in model.received_payloads
            )
