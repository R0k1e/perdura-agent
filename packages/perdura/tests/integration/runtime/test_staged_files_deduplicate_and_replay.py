"""All four file-staging callers deduplicate distinct paths and stay idempotent on replay.

Each test drives a real Host and real sandbox CodeRuns for one of the four
file-staging paths in the design:
1. Same-Context channel send (``me.dashboard.send(..., files=...)``)
2. Work completion (``item.complete(files=...)``, plus refusing ``result:`` names)
3. Cross-Context channel send (parent sending on child's Channel via ``ChannelHandle.send``)
4. Agent send (parent ``child.send(..., files=...)``)

Each call passes three distinct spellings of the same file (direct name,
``sub/../`` traversal, and a symlink), and replays the call once after its
first resource registration to verify that a repeated Command registers
nothing twice.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from helpers.context_view import ContextView
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.inference_phases import SETTLED_PHASES
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    code_tool_turn,
    configure_local_provider,
    scripted_inference,
)
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.syscall import SyscallRequest
from perdura.abi.plugin.host_ports import PreparedEffect
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.infra.runtime.effects.driver_call import DriverCall
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.work.records import WorkPhase
from perdura.primitive.identities import ContextId, OperationId, ResourceId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_SETUP_TWO_PATHS = (
    "from pathlib import Path\n"
    "report = Path('report.txt')\n"
    "report.write_text('pinned staged payload\\n', encoding='utf-8')\n"
    "Path('sub').mkdir(exist_ok=True)\n"
    "alias = Path('alias.txt')\n"
    "if not alias.exists():\n"
    "    alias.symlink_to(report)\n"
    "paths = ['report.txt', 'sub/../report.txt', 'alias.txt']\n"
)


class _SimulatedCrashAfterRegister(BaseException):
    """Test-only fault injected right after the first resource registration."""


@dataclass
class _ReplayProbe:
    registered_ids: list[ResourceId] = field(default_factory=list)
    replayed: bool = False


@asynccontextmanager
async def _replay_after_first_register(
    monkeypatch: pytest.MonkeyPatch,
    operation_name: str,
    *,
    at_prepare: bool = False,
) -> AsyncIterator[_ReplayProbe]:
    probe = _ReplayProbe()
    original_register = ResourceApplicationService.register
    in_target = False
    should_crash = False

    async def tracked_register(
        self: ResourceApplicationService, **kwargs: object
    ) -> ResourceId:
        nonlocal should_crash
        resource_id = await original_register(self, **kwargs)
        if in_target:
            probe.registered_ids.append(resource_id)
            if should_crash:
                should_crash = False
                raise _SimulatedCrashAfterRegister("retry after resource register")
        return resource_id

    monkeypatch.setattr(ResourceApplicationService, "register", tracked_register)

    if at_prepare:
        original_run = DriverCall.run

        async def replaying_run(
            self: DriverCall,
            request: SyscallRequest,
            *,
            operation_id: OperationId,
            entry: object,
        ) -> object:
            nonlocal in_target, should_crash
            if in_target or probe.replayed or str(request.name) != operation_name:
                return await original_run(
                    self, request, operation_id=operation_id, entry=entry
                )
            in_target = True
            should_crash = True
            try:
                try:
                    return await original_run(
                        self, request, operation_id=operation_id, entry=entry
                    )
                except _SimulatedCrashAfterRegister:
                    probe.replayed = True
                    return await original_run(
                        self, request, operation_id=operation_id, entry=entry
                    )
            finally:
                in_target = False
                should_crash = False

        monkeypatch.setattr(DriverCall, "run", replaying_run)
    else:
        original_invoke = PreparedEffect.invoke

        async def replaying_invoke(self: PreparedEffect, ctx: StepKernelCtx) -> object:
            nonlocal in_target, should_crash
            if in_target or probe.replayed or str(ctx.request.name) != operation_name:
                return await original_invoke(self, ctx)
            in_target = True
            should_crash = True
            try:
                try:
                    return await original_invoke(self, ctx)
                except _SimulatedCrashAfterRegister:
                    probe.replayed = True
                    return await original_invoke(self, ctx)
            finally:
                in_target = False
                should_crash = False

        monkeypatch.setattr(PreparedEffect, "invoke", replaying_invoke)

    yield probe


async def _wait_state(
    host: LaneHost,
    context_id: str,
    predicate: Callable[[ContextView], bool],
    what: str,
) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=predicate,
        what=what,
    )


async def _wait_settled(
    host: LaneHost, context_id: str, count: int
) -> tuple[ContextView, CodeRunSettlement]:
    state = await _wait_state(
        host,
        context_id,
        lambda current: len(current.code_run_ends) >= count
        and not current.open_code_runs
        and all(fact.phase in SETTLED_PHASES for fact in current.inference_facts),
        f"CodeRun {count} to settle",
    )
    return state, state.code_run_ends[count - 1]


async def _create_workspace(host: LaneHost, instructions: str, key: str) -> str:
    created = await host.http.post(
        "/api/v1/contexts",
        headers=headers(key, key),
        json={
            "instructions": instructions,
            "spec": {"model_id": SCRIPTED_MODEL_ID, "mcp_servers": []},
        },
    )
    assert created.status_code == 200, created.text
    return str(created.json()["context_id"])


async def _send_operator_message(
    host: LaneHost, context_id: str, text: str, key: str
) -> None:
    response = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/{operator_channel_id(ContextId(context_id))}/messages",
        headers=headers(key, key),
        json={"message": text},
    )
    assert response.status_code == 200, response.text


def _child_ids(host: LaneHost, parent_id: str) -> list[str]:
    directory = host_server_state(host.app).services.runtime.state.contexts
    return [
        str(entry.intent.context_id)
        for entry in directory.entries
        if entry.intent.parent_context_id == ContextId(parent_id)
    ]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Interpolates the scenario child ChannelId into a fixed ChannelHandle.send call.",
)
def _cross_context_channel_send_code(channel_id: str) -> str:
    return (
        _SETUP_TWO_PATHS
        + f"canonical = type(me.dashboard)(channel_id={channel_id!r}, owner_context_id=me.context_id)\n"
        + "await canonical.send('Cross-context channel file', files=paths)\n"
        + "'sent'"
    )


async def test_channel_send_stages_same_file_by_two_paths_and_replay_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "stage-channel"
    code = (
        _SETUP_TWO_PATHS
        + "await me.dashboard.send('Channel report', files=paths)\n'sent'"
    )
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (code_tool_turn("Send file by multiple paths.", code), "Done."),
        ),
        open_lane_host(root) as host,
        _replay_after_first_register(
            monkeypatch, "communication.channel.send", at_prepare=True
        ) as probe,
    ):
        context_id = await _create_workspace(host, "Send one file.", "stage-ch-ws")
        state, settled = await _wait_settled(host, context_id, 1)
        assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
        assert probe.replayed
        assert len(probe.registered_ids) == 2, probe.registered_ids
        assert probe.registered_ids[0] == probe.registered_ids[1]
        assert len(state.resources) == 1
        posted = [
            msg
            for msg in state.messages
            if isinstance(msg.content, TextMessageContent)
            and msg.content.text == "Channel report"
        ]
        assert len(posted) == 1
        assert [att.resource_id for att in posted[0].attachments] == [
            probe.registered_ids[0]
        ]


async def test_work_complete_stages_same_file_by_two_paths_and_replay_once_and_refuses_result_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "stage-work"
    code = (
        _SETUP_TWO_PATHS
        + "item = await work.create('Deliver report', done_when='delivered')\n"
        + "try:\n"
        + "    await item.complete(files=['result:not-a-workdir-file'])\n"
        + "    refused = ('ok', '')\n"
        + "except BaseException as exc:\n"
        + "    refused = (type(exc).__name__, str(exc))\n"
        + "await item.complete(files=paths)\n"
        + "refused"
    )
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (code_tool_turn("Complete work with file paths.", code), "Done."),
        ),
        open_lane_host(root) as host,
        _replay_after_first_register(monkeypatch, "work.complete") as probe,
    ):
        context_id = await _create_workspace(host, "Complete work.", "stage-work-ws")
        state, settled = await _wait_settled(host, context_id, 1)
        assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
        excerpt = settled.value_excerpt or ""
        assert "('ok'" not in excerpt, excerpt
        assert "FileNotFoundError" in excerpt or "OperationFailed" in excerpt, excerpt
        assert probe.replayed
        assert len(probe.registered_ids) == 2, probe.registered_ids
        assert probe.registered_ids[0] == probe.registered_ids[1]
        assert len(state.resources) == 1
        (item,) = state.work_items
        assert item.phase is WorkPhase.COMPLETED
        assert [res.file.resource.resource_id for res in state.results] == [
            probe.registered_ids[0]
        ]


async def test_cross_context_channel_send_stages_same_file_by_two_paths_and_replay_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "stage-cross-channel"
    child_goal = "Greet parent once so the shared channel mirrors."
    parent_create = (
        f"child = await agents.create({child_goal!r})\n"
        "await child.send('Say ready on parent channel')\n"
        "str(child.context_id)"
    )
    with QueuedInferenceServer(["Noted."] * 12) as inference:
        inference.answer_when(
            "Create child for channel send",
            code_tool_turn("Create and wake child.", parent_create),
        )
        inference.answer_when(
            "Say ready on parent channel",
            code_tool_turn(
                "Reply once to mirror the channel.",
                "await me.parent.send('Child ready')\n'ready'",
            ),
        )
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            parent_id = await _create_workspace(
                host, "Create child for channel send", "stage-xch-ws"
            )
            await _wait_state(
                host,
                parent_id,
                lambda view: any(
                    isinstance(msg.content, TextMessageContent)
                    and msg.content.text == "Child ready"
                    for msg in view.messages
                )
                and not view.open_code_runs
                and all(fact.phase in SETTLED_PHASES for fact in view.inference_facts),
                "child greeting to mirror into parent Context",
            )
            (child_id,) = _child_ids(host, parent_id)
            channel_id = str(
                parent_context_channel_id(ContextId(child_id), ContextId(parent_id))
            )
            before_parent_runs = len(
                (
                    await _wait_state(host, parent_id, lambda _: True, "parent state")
                ).code_run_ends
            )
            inference.answer_when(
                "Send on child channel now",
                code_tool_turn(
                    "Send file on child channel.",
                    _cross_context_channel_send_code(channel_id),
                ),
            )
            async with _replay_after_first_register(
                monkeypatch, "communication.channel.send"
            ) as probe:
                await _send_operator_message(
                    host, parent_id, "Send on child channel now", "xch-send"
                )
                _, sent_run = await _wait_settled(
                    host, parent_id, before_parent_runs + 1
                )
                assert sent_run.outcome is CodeRunOutcome.SUCCEEDED, sent_run.traceback
                child_state = await _wait_state(
                    host,
                    child_id,
                    lambda view: any(
                        isinstance(msg.content, TextMessageContent)
                        and msg.content.text == "Cross-context channel file"
                        for msg in view.messages
                    ),
                    "cross-context channel message to reach child",
                )
                assert probe.replayed
                assert len(probe.registered_ids) >= 2, probe.registered_ids
                assert probe.registered_ids[0] == probe.registered_ids[1]
                assert len(child_state.resources) == 1
                delivered = [
                    msg
                    for msg in child_state.messages
                    if isinstance(msg.content, TextMessageContent)
                    and msg.content.text == "Cross-context channel file"
                ]
                assert len(delivered) == 1
                assert [att.resource_id for att in delivered[0].attachments] == [
                    probe.registered_ids[0]
                ]


async def test_agent_send_stages_same_file_by_two_paths_and_replay_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "stage-agent-send"
    child_goal = "Wait for parent file delivery."
    parent_code = (
        _SETUP_TWO_PATHS
        + f"child = await agents.create({child_goal!r})\n"
        + "await child.send('Parent briefing', files=paths)\n"
        + "str(child.context_id)"
    )
    with QueuedInferenceServer(["Noted."] * 10) as inference:
        inference.answer_when(
            "Send a file to child agent",
            code_tool_turn("Create child and send file.", parent_code),
        )
        await configure_local_provider(root, inference.port, monkeypatch)
        async with (
            open_lane_host(root) as host,
            _replay_after_first_register(monkeypatch, "agents.send") as probe,
        ):
            parent_id = await _create_workspace(
                host, "Send a file to child agent", "stage-ag-ws"
            )
            _, parent_settled = await _wait_settled(host, parent_id, 1)
            assert parent_settled.outcome is CodeRunOutcome.SUCCEEDED, (
                parent_settled.traceback
            )
            (child_id,) = _child_ids(host, parent_id)
            child_state = await _wait_state(
                host,
                child_id,
                lambda view: any(
                    isinstance(msg.content, TextMessageContent)
                    and msg.content.text == "Parent briefing"
                    for msg in view.messages
                ),
                "parent's file message to land in child Context",
            )
            assert probe.replayed
            assert len(probe.registered_ids) >= 2, probe.registered_ids
            assert probe.registered_ids[0] == probe.registered_ids[1]
            assert len(child_state.resources) == 1
            delivered = [
                msg
                for msg in child_state.messages
                if isinstance(msg.content, TextMessageContent)
                and msg.content.text == "Parent briefing"
            ]
            assert len(delivered) == 1
            assert [att.resource_id for att in delivered[0].attachments] == [
                probe.registered_ids[0]
            ]
