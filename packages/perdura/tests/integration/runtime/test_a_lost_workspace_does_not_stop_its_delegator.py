"""Personal goes on when a Workspace it delegated to is lost.

A real Host runs Personal and two Workspaces; the model's turns are scripted.
Both Workspaces keep their delegated WorkItem open. One is then closed, closed
and deleted, or quarantined by a failed load in the next Host lifetime.
Personal still routes and admits the person's next message, still receives the
other Workspace's result, reads one input stating that the owner is lost, and
an `await` on the lost WorkItem raises instead of waiting. The WorkItem itself
is left to its owner. A loss is still told once, and holds nothing up, when
Personal is idle and has dropped its history or opens again without it.
"""

from __future__ import annotations

from pathlib import Path

import anyio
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
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.json import JsonObject
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
)
from perdura.infra.plugin.message_definition_package import (
    PinnedPluginMessageDefinitionPublicationLoader,
)
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.context import actor
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.inbox.entries import inbox_entries_named
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, MessageId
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
_START_SECONDS = 3.0
_OWNER_LOST = parse_message_name("work.delegation_owner_lost")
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
        idempotency_key=IdempotencyKey(f"lost-archive:{workspace}"),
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

    return [dict(frame.body) for frame in inbox_entries_named(state, _OWNER_LOST)]


@pytest.fixture
def observer_failures(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the Host said of each Context whose observers stopped."""

    failures: list[str] = []
    original = BindableRuntimeDiagnosticSink.publish

    def publish(
        self: BindableRuntimeDiagnosticSink, diagnostic: RuntimeDiagnosticDraft
    ) -> None:
        if diagnostic.code is RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED:
            failures.append(f"{diagnostic.context_id}: {diagnostic.summary}")
        original(self, diagnostic)

    monkeypatch.setattr(BindableRuntimeDiagnosticSink, "publish", publish)
    return failures


async def _told_and_idle(host: LaneHost, personal: str, losses: int = 1) -> None:
    """Wait until Personal has read the losses and nothing of it runs."""

    await _opened(host, personal)
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=personal,
        predicate=lambda state: _idle(state)
        and [key[3] for key in state.inbox.settled_key_set()].count(_OWNER_LOST)
        == losses,
        what="Personal to have read each loss",
    )


async def _opened(host: LaneHost, context_id: str) -> None:
    """Wait until a Host that just started serves this Context."""

    await host_server_state(host.app).services.runtime.current(ContextId(context_id))


async def _history_dropped(host: LaneHost, context_id: str) -> None:
    runtime = host_server_state(host.app).services.runtime
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not isinstance(
            await runtime.current(ContextId(context_id)), CurrentContextState
        ):
            await anyio.sleep(0.05)


async def _told_once(
    host: LaneHost, inference: DelegatedWorkInference, personal: str, *lost: MessageId
) -> None:
    """The next message is answered and each loss is one input."""

    inference.answer_when("status-after-loss", "Still here.")
    message = await post_directed_message(host, personal, "status-after-loss")
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=personal,
        predicate=lambda state: answered(state, message),
        what="Personal to answer the message posted after the loss",
    )
    runtime = host_server_state(host.app).services.runtime
    told = _notices(await runtime.snapshot(ContextId(personal)))
    assert [notice["delegation_id"] for notice in told] == list(lost)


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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, observer_failures: list[str]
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
        assert not [said for said in observer_failures if personal in said]


@pytest.mark.parametrize("loss", ("closed", "deleted", "quarantined"))
async def test_a_loss_told_before_a_restart_is_not_told_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    observer_failures: list[str],
    loss: str,
) -> None:
    with DelegatedWorkInference(
        execute_python_turn("Open both.", _OPEN), *("Noted.",) * 30, tasks=_TASKS
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            personal, state = await _delegate(host, inference, _DELEGATE)
            delegation = state.delegations[0]
            alpha = str(delegation.receiver_context_id)
            if loss != "quarantined":
                await _archive(host, alpha)
                await _told_and_idle(host, personal)
            if loss == "deleted":
                await _delete(host, alpha)
        if loss == "quarantined":
            _quarantine(monkeypatch, alpha)
            async with open_lane_host(tmp_path) as host:
                await _told_and_idle(host, personal)
        observer_failures.clear()
        async with open_lane_host(tmp_path) as host:
            await _opened(host, personal)
            # The message below loads the history. What Personal does at the
            # Host's start runs without it, and is over well within this time.
            await anyio.sleep(_START_SECONDS)
            await _told_once(host, inference, personal, delegation.delegation_id)
        assert not [said for said in observer_failures if personal in said]


async def test_an_idle_delegator_hears_of_the_next_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, observer_failures: list[str]
) -> None:
    with DelegatedWorkInference(
        execute_python_turn("Open both.", _OPEN), *("Noted.",) * 30, tasks=_TASKS
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            personal, state = await _delegate(host, inference, _DELEGATE)
            alpha, beta = state.delegations
        monkeypatch.setattr(actor, "HISTORY_IDLE_SECONDS", 0.5)
        async with open_lane_host(tmp_path) as host:
            for losses, lost in enumerate((alpha, beta), start=1):
                await _history_dropped(host, personal)
                workspace = str(lost.receiver_context_id)
                await _opened(host, workspace)
                await _archive(host, workspace)
                await _told_and_idle(host, personal, losses)
            await _told_once(
                host, inference, personal, alpha.delegation_id, beta.delegation_id
            )
        assert not [said for said in observer_failures if personal in said]
