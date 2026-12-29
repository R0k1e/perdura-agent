"""A Plugin's hooks see each call of native code, as they see a Step's.

A pre-use hook can refuse the call before anything happens. A post-use hook
reads the recorded outcome and can change nothing: refusing there fails the
code that made the call, and no other code of the Agent.
"""

from collections.abc import Callable
from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.inference_phases import SETTLED_PHASES
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.execution.syscall import SyscallErrorCode
from perdura.abi.plugin.events import EventSubscriptionOrigin
from perdura.abi.plugin.hooks import (
    HookInput,
    HookPhase,
    HookRefusal,
    HookResult,
    ToolPostUseHookInput,
    ToolPreUseHookInput,
)
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
    ContextRuntimeView,
)
from perdura.contracts.public.context_creation import (
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.resolution import ResolvedContext
from perdura.sdk import IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_TOOL = "events.subscribe"
_OWNER = "policy"


class _Hook:
    def __init__(self, name: str, refuses: Callable[[HookInput], bool]) -> None:
        self.name = name
        self.seen: list[HookInput] = []
        self._refuses = refuses

    async def run(self, hook_input: HookInput, /) -> HookResult:
        self.seen.append(hook_input)
        if not self._refuses(hook_input):
            return HookResult()
        return HookResult(
            refusal=HookRefusal(
                code=SyscallErrorCode("policy_refused"),
                summary="The policy refuses this timer.",
            )
        )


def _install(monkeypatch: pytest.MonkeyPatch, *hooks: tuple[HookPhase, _Hook]) -> None:
    """Register the hooks in each Context's own registry, as a package does."""

    runtime_for = ContextRuntimeQueries.runtime_for

    def with_hooks(
        self: ContextRuntimeQueries, configuration: ResolvedContext
    ) -> ContextRuntimeView:
        view = runtime_for(self, configuration)
        registry = view.registry.hook_registry
        known = {item.hook_name for item in registry.bindings_for_owner(_OWNER)}
        for phase, hook in hooks:
            if hook.name not in known:
                registry.register_hook(
                    phase, hook, tool_names=frozenset({_TOOL}), owner=_OWNER
                )
        return view

    monkeypatch.setattr(ContextRuntimeQueries, "runtime_for", with_hooks)


async def _open(host: LaneHost) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Set timers",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey("hooked"),
    )
    assert isinstance(created, Success), created
    return str(created.unwrap().context_id)


async def _settled(
    host: LaneHost, context_id: str, count: int
) -> tuple[CodeRunSettlement, ...]:
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda current: len(current.code_run_ends) >= count
        and all(fact.phase in SETTLED_PHASES for fact in current.inference_facts),
        what=f"CodeRun {count} and its request to end",
    )
    return state.code_run_ends


async def _timers(host: LaneHost, context_id: str) -> list[str | None]:
    state = await view_context(host_server_state(host.app).services.runtime, context_id)
    (watch,) = (
        item
        for item in state.subscriptions
        if item.subscription.origin is EventSubscriptionOrigin.RUNTIME
    )
    assert not watch.cancelled
    return [item.subscription.name for item in state.agent_subscriptions]


async def test_a_hook_refuses_a_call_of_code_before_its_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _Hook("gate", lambda item: "Secret" in str(item.args))
    after = _Hook("ledger", lambda _item: False)
    _install(
        monkeypatch, (HookPhase.TOOL_PRE_USE, before), (HookPhase.TOOL_POST_USE, after)
    )
    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (
                execute_python_turn(
                    "Set it.",
                    """try:
    await events.subscribe(events.source.timer.after(3600), name="Secret")
    refused = None
except OperationFailed as error:
    refused = str(error)
await events.subscribe(events.source.timer.after(3600), name="Plan")
refused""",
                ),
                "It is set.",
            ),
        ),
        open_lane_host(root) as host,
    ):
        context_id = await _open(host)
        (ended,) = await _settled(host, context_id, 1)
        assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
        assert "The policy refuses this timer." in str(ended.value_excerpt)
        assert await _timers(host, context_id) == ["Plan"]
    assert len(before.seen) == 2
    (observed,) = after.seen
    assert isinstance(observed, ToolPostUseHookInput)
    assert observed.ok
    for item in (*before.seen, observed):
        assert isinstance(item, ToolPreUseHookInput | ToolPostUseHookInput)
        assert (str(item.context_id), str(item.step_id)) == (
            context_id,
            str(ended.claim.code_run_id),
        )
        assert item.run_id
        assert item.run_id != item.step_id
        assert item.step_seq >= 0


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program waits for a repr-quoted path of this test.",
)
async def test_a_late_refusal_fails_only_the_code_that_made_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    late = _Hook("late", lambda _item: True)
    _install(monkeypatch, (HookPhase.TOOL_POST_USE, late))
    root = tmp_path / "instance"
    release = tmp_path / "release"
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (
                code_tool_turn(
                    "Count.",
                    f"""import asyncio
from pathlib import Path
while not Path({str(release)!r}).exists():
    await asyncio.sleep(0.05)
"counted\"""",
                    background=True,
                ),
                "It runs.",
                execute_python_turn(
                    "Set it.",
                    """import asyncio
await events.subscribe(events.source.timer.after(3600), name="Plan")
await asyncio.sleep(3600)""",
                ),
                "The policy ended it.",
                "Counted.",
            ),
        ),
        open_lane_host(root) as host,
    ):
        context_id = await _open(host)
        await wait_for_context_state(
            host_server_state(host.app),
            context_id=context_id,
            predicate=lambda current: len(current.inference_facts) == 1
            and current.inference_facts[0].phase in SETTLED_PHASES,
            what="the background code to be left running",
        )
        await post_directed_message(host, context_id, "Set a timer")
        (failed,) = await _settled(host, context_id, 1)
        assert failed.outcome is CodeRunOutcome.FAILED
        assert _OWNER in failed.detail
        assert "late" in failed.detail
        assert await _timers(host, context_id) == ["Plan"]
        release.touch()
        counted = (await _settled(host, context_id, 2))[1]
        assert counted.outcome is CodeRunOutcome.SUCCEEDED, counted.detail
        assert "counted" in str(counted.value_excerpt)
