"""Personal goes on when a Workspace it delegated to is lost.

A real Host runs Personal and two Workspaces; the model's turns are scripted.
Both Workspaces keep their delegated WorkItem open. One is then closed, closed
and deleted, or quarantined by a failed load in the next Host lifetime.
Personal still routes and admits the person's next message, still receives the
other Workspace's result, reads one input stating that the owner is lost, and
an `await` on the lost WorkItem raises instead of waiting. The WorkItem itself
is left to its owner.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    answered,
    personal_context_id,
    post_directed_message,
)
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import configure_local_provider, execute_python_turn
from perdura.abi.context import ContextLifecycle
from perdura.abi.json import JsonObject
from perdura.abi.notice.message_name import parse_message_name
from perdura.infra.plugin.message_definition_package import (
    PinnedPluginMessageDefinitionPublicationLoader,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.kernel.inbox.entries import inbox_entries_named
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import (
    IdempotencyKey,
    PublicWorkspaceArchiveRequest,
    PublicWorkspaceDeleteRequest,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_OPEN = (
    "alpha_ws = await workspace.open('Keep alpha')\n"
    "beta_ws = await workspace.open('Keep beta')\n"
    "'opened'"
)
_DELEGATE = (
    "alpha = await alpha_ws.delegate('alpha-' + 'task')\n"
    "beta = await beta_ws.delegate('beta-' + 'task')\n"
    "'delegated'"
)
_AWAIT_ALPHA = _DELEGATE.replace("'delegated'", "await alpha")
_TASKS = {
    "alpha-task": "await item.update(progress='alpha ' + 'halfway')",
    "beta-task": "await item.update(progress='beta ' + 'started')",
}


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a canonical WorkItem id is quoted into a fixed program; no process or installer is generated.",
)
def _finish(work_item_id: str) -> str:
    return f"item = me.get({work_item_id!r})\nawait item.complete(result='beta done')"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a canonical WorkItem id is quoted into a fixed read program; no process or installer is generated.",
)
def _await_item(work_item_id: str) -> str:
    return f"await me.get({work_item_id!r})"


def _idle(state: ContextState) -> bool:
    return not state.code_runs.pending and all(
        run.phase in SETTLED_RUN_PHASES for run in state.runs
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Both delegating programs are literals of this module; they launch no process or dependency installation.",
)
async def _delegate(
    host: LaneHost, inference: DelegatedWorkInference, program: str
) -> tuple[str, ContextState]:
    """Open both Workspaces, delegate to each and wait until each has started."""

    server = host_server_state(host.app)
    personal = await personal_context_id(host)
    await post_directed_message(host, personal, "Open my ledgers")
    await wait_for_context_state(
        server,
        context_id=personal,
        predicate=lambda state: bool(state.code_runs.settled),
        what="Personal to open both Workspaces",
    )
    inference.answer_when(
        "delegate-now", execute_python_turn("Delegate both.", program)
    )
    await post_directed_message(host, personal, "delegate-now")
    state = await wait_for_context_state(
        server,
        context_id=personal,
        predicate=lambda state: len(state.delegations) == 2,
        what="Personal to delegate to both Workspaces",
    )
    for delegation in state.delegations:
        await wait_for_context_state(
            server,
            context_id=str(delegation.receiver_context_id),
            predicate=lambda state: _idle(state)
            and any(item.progress for item in state.work.items),
            what="the Workspace to start its task and go idle",
        )
    return personal, state


def _resident(host: LaneHost, context_id: str) -> ContextState:
    runtime = host_server_state(host.app).services.runtime
    return runtime.resident_state(ContextId(context_id))


async def _archive(host: LaneHost, workspace: str) -> None:
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=workspace,
        predicate=_idle,
        what="the Workspace to be idle",
    )
    archived = await host.sdk.workspaces.archive(
        SdkContextId(workspace),
        PublicWorkspaceArchiveRequest(expected_revision=state.record.revision),
        wait_for_archived=True,
        idempotency_key=IdempotencyKey("lost-archive"),
    )
    assert isinstance(archived, Success), archived


async def _delete(host: LaneHost, workspace: str) -> None:
    deleted = await host.sdk.workspaces.delete(
        SdkContextId(workspace),
        PublicWorkspaceDeleteRequest(),
        idempotency_key=IdempotencyKey("lost-delete"),
    )
    assert isinstance(deleted, Success), deleted


def _quarantine(monkeypatch: pytest.MonkeyPatch, workspace: str) -> None:
    original = PinnedPluginMessageDefinitionPublicationLoader.load_current

    async def load_current(loader, state):
        if isinstance(state, ContextState) and str(state.record.context_id) == (
            workspace
        ):
            raise RuntimeError("injected Plugin definition loading failure")
        return await original(loader, state)

    monkeypatch.setattr(
        PinnedPluginMessageDefinitionPublicationLoader, "load_current", load_current
    )


def _notices(state: ContextState) -> list[JsonObject]:
    """The inputs that told this Context an owner of its delegated work is lost."""

    name = parse_message_name("work.delegation_owner_lost")
    return [dict(frame.body) for frame in inbox_entries_named(state, name)]


async def _continue_past_the_loss(
    host: LaneHost,
    inference: DelegatedWorkInference,
    personal: str,
    state: ContextState,
) -> ContextState:
    """A new message is admitted, beta's result arrives and alpha cannot be awaited."""

    server = host_server_state(host.app)
    alpha, beta = state.delegations
    inference.answer_when("status-after-loss", "Still here.")
    message = await post_directed_message(host, personal, "status-after-loss")
    await wait_for_context_state(
        server,
        context_id=personal,
        predicate=lambda state: answered(state, message),
        what="Personal to answer the message posted after the loss",
    )
    workspace = str(beta.receiver_context_id)
    inference.answer_when(
        "finish-beta",
        execute_python_turn("Finish.", _finish(str(beta.work_item_id))),
    )
    await post_directed_message(host, workspace, "finish-beta")
    await wait_for_context_state(
        server,
        context_id=personal,
        predicate=lambda state: state.delegations[1].outcome is not None,
        what="beta's result to reach Personal",
    )
    inference.answer_when(
        "await-alpha",
        execute_python_turn("Await alpha.", _await_item(str(alpha.work_item_id))),
    )
    settled = len((_resident(host, personal)).code_runs.settled)
    await post_directed_message(host, personal, "await-alpha")
    return await wait_for_context_state(
        server,
        context_id=personal,
        predicate=lambda state: len(state.code_runs.settled) > settled,
        what="the await on the lost WorkItem to end",
    )


@pytest.mark.parametrize("deleted", (False, True), ids=("closed", "deleted"))
async def test_a_closed_workspace_is_reported_once_to_its_delegator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deleted: bool
) -> None:
    with DelegatedWorkInference(
        execute_python_turn("Open both.", _OPEN), *("Noted.",) * 30, tasks=_TASKS
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            personal, state = await _delegate(host, inference, _AWAIT_ALPHA)
            alpha = state.delegations[0]
            waiting = len((_resident(host, personal)).code_runs.settled)
            await _archive(host, str(alpha.receiver_context_id))
            # The `await alpha` that was already waiting raises.
            raised = await wait_for_context_state(
                server,
                context_id=personal,
                predicate=lambda state: len(state.code_runs.settled) > waiting
                and bool(_notices(state)),
                what="the waiting code to end and Personal to read the loss",
            )
            ended = raised.code_runs.settled[-1]
            assert ended.outcome is CodeRunOutcome.FAILED, ended
            assert "closed" in (ended.traceback or ""), ended.traceback
            (notice,) = _notices(raised)
            assert notice["work_item_id"] == alpha.work_item_id
            assert notice["last_progress"] == "alpha halfway"
            owner = _resident(host, str(alpha.receiver_context_id))
            assert owner.record.lifecycle is ContextLifecycle.CLOSED
            assert not owner.work.require(alpha.work_item_id).phase.is_terminal
            if deleted:
                await _delete(host, str(alpha.receiver_context_id))
            read = await _continue_past_the_loss(host, inference, personal, state)
            ended = read.code_runs.settled[-1]
            assert ended.outcome is CodeRunOutcome.FAILED, ended
            assert ("deleted" if deleted else "closed") in (ended.traceback or "")
            assert read.delegations[0].outcome is None
            assert len(_notices(read)) == 1


async def test_a_quarantined_workspace_does_not_stop_its_delegator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with DelegatedWorkInference(
        execute_python_turn("Open both.", _OPEN), *("Noted.",) * 30, tasks=_TASKS
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            personal, state = await _delegate(host, inference, _DELEGATE)
        alpha = state.delegations[0]
        _quarantine(monkeypatch, str(alpha.receiver_context_id))
        async with open_lane_host(tmp_path) as host:
            read = await _continue_past_the_loss(host, inference, personal, state)
            ended = read.code_runs.settled[-1]
            assert ended.outcome is CodeRunOutcome.FAILED, ended
            assert "unavailable" in (ended.traceback or ""), ended.traceback
            assert read.delegations[0].outcome is None
            (notice,) = _notices(read)
            assert notice["work_item_id"] == alpha.work_item_id
            assert notice.get("last_progress") is None
