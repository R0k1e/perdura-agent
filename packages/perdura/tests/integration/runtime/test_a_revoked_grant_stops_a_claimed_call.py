"""A grant revoked between claim and commit refuses the call and writes nothing.

Each test drives a real Host with a real CodeRun. A gate on the public
``PreparedEffect.invoke`` boundary pauses after the call has been claimed and
before its commit enters, while the test revokes the grant through the public
HTTP or SDK API.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.inference_phases import SETTLED_PHASES
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    allow_instance_leavings,
    patch_context_permission_rules,
)
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.events import EventSubscriptionOrigin
from perdura.abi.plugin.host_ports import PreparedEffect
from perdura.abi.plugin.permission import (
    ChannelPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import IdempotencyKey, PublicContextControlRequest
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio


@dataclass
class _ClaimGate:
    """Pauses once after claim (EXECUTING) and before commit enters."""

    operation_name: str
    claimed: anyio.Event = field(default_factory=anyio.Event)
    release: anyio.Event = field(default_factory=anyio.Event)
    fired: bool = False


@asynccontextmanager
async def _pause_before_commit(
    monkeypatch: pytest.MonkeyPatch, operation_name: str
) -> AsyncIterator[_ClaimGate]:
    gate = _ClaimGate(operation_name=operation_name)
    original_invoke = PreparedEffect.invoke

    async def gated_invoke(self: PreparedEffect, ctx: StepKernelCtx) -> object:
        if not gate.fired and str(ctx.request.name) == gate.operation_name:
            gate.fired = True
            gate.claimed.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await gate.release.wait()
        return await original_invoke(self, ctx)

    monkeypatch.setattr(PreparedEffect, "invoke", gated_invoke)
    try:
        yield gate
    finally:
        gate.release.set()


async def _create_workspace(
    host: LaneHost,
    instructions: str,
    key: str,
    *,
    approval: ApprovalPolicy | None = None,
) -> str:
    spec: dict[str, object] = {
        "model_id": SCRIPTED_MODEL_ID,
        "mcp_servers": [],
    }
    if approval is not None:
        spec["approval"] = approval.value
    created = await host.http.post(
        "/api/v1/contexts",
        headers=headers(key, key),
        json={"instructions": instructions, "spec": spec},
    )
    assert created.status_code == 200, created.text
    return str(created.json()["context_id"])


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


async def _revoke_operator_channel(
    host: LaneHost, context_id: str, *, key: str
) -> None:
    channel_id = operator_channel_id(ContextId(context_id))
    await patch_context_permission_rules(
        host.http,
        context_id,
        PermissionRulesDraft(
            rules=(
                ObjectPermissionRuleDraft(
                    object=ChannelPermissionObject(
                        instance_id=LOCAL_INSTANCE_ID,
                        context_id=ContextId(context_id),
                        channel_id=channel_id,
                    ),
                    level=PermissionLevel.NONE,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                ),
            )
        ),
        idempotency_key=key,
    )


def _stopped_without_a_card(state: ContextView, excerpt: str) -> None:
    """The Agent is told, and nobody is asked for a call that has ended."""

    assert "was taken back" in excerpt, excerpt
    assert not [
        message
        for message in state.messages
        if isinstance(message.content, InteractionRequestContent)
        and message.content.request.intent.value == "approval"
    ]


def _catch_call(call_expression: str) -> str:
    return (
        "try:\n"
        f"    await {call_expression}\n"
        "    outcome = ('ok', '')\n"
        "except BaseException as exc:\n"
        "    outcome = (type(exc).__name__, str(exc))\n"
        "outcome"
    )


async def test_revoked_channel_grant_between_claim_and_commit_posts_no_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "channel-revoke"
    code = _catch_call("me.dashboard.send('must-not-be-posted')")
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (code_tool_turn("Send a message.", code), "Done."),
        ),
        open_lane_host(root) as host,
        _pause_before_commit(monkeypatch, "communication.channel.send") as gate,
    ):
        context_id = await _create_workspace(
            host, "Post a message to the channel.", "channel-ws"
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await gate.claimed.wait()
        await _revoke_operator_channel(host, context_id, key="revoke-channel-send")
        gate.release.set()

        state, settled = await _wait_settled(host, context_id, 1)
        assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
        excerpt = settled.value_excerpt or ""
        assert "PermissionError" in excerpt or "OperationFailed" in excerpt, excerpt
        texts = [
            msg.content.text
            for msg in state.messages
            if isinstance(msg.content, TextMessageContent)
        ]
        assert "must-not-be-posted" not in texts
        _stopped_without_a_card(state, excerpt)
        failed = [
            op
            for op in state.operations
            if str(op.request.name) == "communication.channel.send"
            and op.outcome is OperationOutcome.FAILED
        ]
        assert failed


async def test_revoked_channel_grant_between_claim_and_commit_posts_no_interaction_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "interaction-revoke"
    code = _catch_call("me.dashboard.request_confirmation('Proceed with release?')")
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (code_tool_turn("Ask for confirmation.", code), "Done."),
        ),
        open_lane_host(root) as host,
        _pause_before_commit(monkeypatch, "communication.request_confirmation") as gate,
    ):
        context_id = await _create_workspace(
            host, "Ask for a confirmation card.", "interaction-ws"
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await gate.claimed.wait()
        await _revoke_operator_channel(host, context_id, key="revoke-channel-card")
        gate.release.set()

        state, settled = await _wait_settled(host, context_id, 1)
        assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
        excerpt = settled.value_excerpt or ""
        assert "PermissionError" in excerpt or "OperationFailed" in excerpt, excerpt
        confirmation_cards = [
            msg
            for msg in state.messages
            if isinstance(msg.content, InteractionRequestContent)
            and msg.content.request.intent.value == "confirmation"
        ]
        assert confirmation_cards == []
        _stopped_without_a_card(state, excerpt)
        failed = [
            op
            for op in state.operations
            if str(op.request.name) == "communication.request_confirmation"
            and op.outcome is OperationOutcome.FAILED
        ]
        assert failed


async def test_paused_context_between_claim_and_commit_registers_no_subscription(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "event-revoke"
    code = _catch_call("events.subscribe(source=events.source.timer.every(seconds=60))")
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (code_tool_turn("Register a timer subscription.", code), "Done."),
        ),
        open_lane_host(root) as host,
        _pause_before_commit(monkeypatch, "event.register_subscription") as gate,
    ):
        context_id = await _create_workspace(
            host, "Register a timer subscription.", "event-ws"
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await gate.claimed.wait()
        current = await _wait_state(
            host, context_id, lambda _: True, "current control revision"
        )
        paused = await host.sdk.contexts.pause(
            SdkContextId(context_id),
            PublicContextControlRequest(
                expected_revision=current.record.control_revision
            ),
            idempotency_key=IdempotencyKey("pause-before-event-commit"),
        )
        assert isinstance(paused, Success), paused
        gate.release.set()

        state = await _wait_state(
            host,
            context_id,
            lambda view: len(view.code_run_ends) >= 1 and not view.open_code_runs,
            "CodeRun to settle after pause",
        )
        settled = state.code_run_ends[0]
        assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
        excerpt = settled.value_excerpt or ""
        assert "PermissionError" in excerpt or "OperationFailed" in excerpt, excerpt
        assert state.agent_subscriptions == ()
        (watch,) = state.subscriptions
        assert watch.subscription.origin is EventSubscriptionOrigin.RUNTIME
        assert state.subscriptions == current.subscriptions
        failed = [
            op
            for op in state.operations
            if str(op.request.name) == "event.register_subscription"
            and op.outcome is OperationOutcome.FAILED
        ]
        assert failed


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Uses the prepared sandbox to scaffold a dependency-free local plugin and attempt install; no installer or network runs.",
)
async def test_revoked_plugin_grant_between_claim_and_commit_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "plugin-revoke"
    plugin_name = "pinprobe"
    code = (
        f"draft = await workspace.plugins.dev.new({plugin_name!r}, '0.1.0')\n"
        + _catch_call("workspace.plugins.install(draft['path'])")
    )
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (code_tool_turn("Scaffold and install plugin.", code), "Done."),
        ),
        open_lane_host(root) as host,
        _pause_before_commit(monkeypatch, "plugin_install") as gate,
    ):
        await allow_instance_leavings(
            host.http,
            (("plugin-change", plugin_name),),
            idempotency_key="allow-plugin-install",
        )
        context_id = await _create_workspace(
            host,
            "Install a local plugin.",
            "plugin-ws",
            approval=ApprovalPolicy.NEVER,
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await gate.claimed.wait()
        await allow_instance_leavings(
            host.http,
            (),
            idempotency_key="revoke-plugin-install",
        )
        gate.release.set()

        state, settled = await _wait_settled(host, context_id, 1)
        assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
        excerpt = settled.value_excerpt or ""
        assert "PermissionError" in excerpt or "OperationFailed" in excerpt, excerpt
        bound_names = {
            str(binding.name) for binding in state.record.declarations.plugin_bindings
        }
        assert plugin_name not in bound_names
        listed = await host.http.get("/ui-api/v1/plugins/catalog")
        assert listed.status_code == 200, listed.text
        catalog_names = {item["name"] for item in listed.json().get("packages", [])}
        assert plugin_name not in catalog_names
        failed = [
            op
            for op in state.operations
            if str(op.request.name) == "plugin_install"
            and op.outcome is OperationOutcome.FAILED
        ]
        assert failed


async def test_paused_context_between_claim_and_commit_writes_no_work_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "work-create-revoke"
    code = _catch_call("work.create('Must not be created', done_when='never')")
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (code_tool_turn("Create a work item.", code), "Done."),
        ),
        open_lane_host(root) as host,
        _pause_before_commit(monkeypatch, "work.create") as gate,
    ):
        context_id = await _create_workspace(host, "Create one work item.", "work-ws")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await gate.claimed.wait()
        current = await _wait_state(
            host, context_id, lambda _: True, "current control revision"
        )
        paused = await host.sdk.contexts.pause(
            SdkContextId(context_id),
            PublicContextControlRequest(
                expected_revision=current.record.control_revision
            ),
            idempotency_key=IdempotencyKey("pause-before-work-commit"),
        )
        assert isinstance(paused, Success), paused
        gate.release.set()

        state = await _wait_state(
            host,
            context_id,
            lambda view: len(view.code_run_ends) >= 1 and not view.open_code_runs,
            "CodeRun to settle after pause",
        )
        settled = state.code_run_ends[0]
        assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
        excerpt = settled.value_excerpt or ""
        assert "PermissionError" in excerpt or "OperationFailed" in excerpt, excerpt
        assert state.work_items == ()
        failed = [
            op
            for op in state.operations
            if str(op.request.name) == "work.create"
            and op.outcome is OperationOutcome.FAILED
        ]
        assert failed
