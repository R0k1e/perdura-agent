"""A call of code ends at its first stated limit; a person's wait is not counted.

Code on a real Host calls a Tool whose work is held. The limit is the
Context's `operation_timeout` when the Agent stated one, else the Tool's own
default. A call stopped before its provider ran raises `TimeoutError` and is
recorded `timed_out`; one stopped while its provider ran raises
`OperationOutcomeUnknown` and is recorded `outcome_unknown`. A call that waits
for a person longer than its limit runs after the approval. The held work, and
the class with a number its two operations are given here, are the test doubles
beside the scripted model.
"""

import json
import math
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event

import anyio
import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.execution.effect_admission import EffectClaim
from perdura.abi.execution.handle_work import PreparedHandleWork
from perdura.abi.execution.syscall import (
    OperationAuthorizationState,
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationPhase,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.verified_route import GrantedObject
from perdura.abi.plugin.host_ports import KernelOperationRegistration
from perdura.abi.plugin.ownership import PluginContributionOwner
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    FilesystemRefusalAliases,
    PermissionDisclosureContext,
    PermissionRequirement,
    RequestDisplay,
)
from perdura.app.secret_operations import SecretBindingKey
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.effects.running import EffectRow
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    SecretRevision,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_HELD = "held_key"
_STORE = "workspace.secrets.store"
_WRITE = "instance.settings.write"
_REQUEST = "web.request"
_SETTLE_DEFAULT = 5.0


@pytest.fixture(autouse=True)
def _two_operations_have_a_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    original = VFSDispatcher.register_kernel_ops

    def limited(
        self: VFSDispatcher,
        ops: tuple[KernelOperationRegistration, ...],
        *,
        owner: PluginContributionOwner,
    ) -> None:
        original(
            self,
            tuple(
                replace(operation, ceiling=SyscallCeiling.SETTLE)
                if operation.name in {_STORE, _WRITE}
                else operation
                for operation in ops
            ),
            owner=owner,
        )

    monkeypatch.setattr(VFSDispatcher, "register_kernel_ops", limited)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="A fixed program around one quoted call and an optional number.",
)
def _program(call: str, *, operation_timeout: float | None = None) -> str:
    """Make one call and write how it ended to told.json."""

    lines = ["import json"]
    if operation_timeout is not None:
        lines += [
            "from perdura.abi.execution.context import ExecutionContextSettingsPatch",
            "await workspace.settings.configure(",
            f"    ExecutionContextSettingsPatch(operation_timeout={operation_timeout!r}),",
            "    reason='Bound each call',",
            ")",
        ]
    lines += [
        "try:",
        f"    told = {{'value': str({call})}}",
        "except Exception as failure:",
        "    told = {",
        "        'raised': type(failure).__name__,",
        "        'timeout': isinstance(failure, TimeoutError),",
        "    }",
        "(me.workspace / 'told.json').write_text(json.dumps(told))",
    ]
    return "\n".join(lines)


def _asking(state: ContextView) -> tuple[MessageId, ...]:
    return tuple(
        card
        for operation in state.operations
        if operation.authorization is not None
        and operation.authorization.state is OperationAuthorizationState.AWAITING
        and operation.phase is OperationPhase.REQUEST_COMMITTED
        for card in operation.authorization.request_message_ids
    )


async def _allow_once(host: LaneHost, context: str, card: MessageId) -> None:
    answered = await host.http.post(
        f"/ui-api/v1/contexts/{context}/channels/messages/respond",
        json={
            "channel_id": str(operator_channel_id(ContextId(context))),
            "reply_to_message_id": str(card),
            "response": {"intent": "approval", "decision": "approve"},
        },
        headers=headers(f"answer-{card}", f"answer-{card}"),
    )
    assert answered.status_code == 200, answered.text


async def _settled(host: LaneHost, context: str, what: str) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda current: bool(current.code_run_ends),
        what=what,
    )


def _call(state: ContextView, name: str) -> NativeOperationRecord:
    (operation,) = (item for item in state.operations if item.request.name == name)
    return operation


def _told(root: Path, context: str) -> dict[str, object]:
    told = context_workspace_root(root, ContextId(context)) / "told.json"
    return json.loads(told.read_text())


@contextmanager
def _held_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[Event]:
    """Hold the secret store while it runs, until the test ends."""

    entered = Event()
    release = Event()
    original = SecretOperationBackend.set

    def held(
        self: SecretOperationBackend,
        command_id: CommandId,
        binding: SecretBindingKey,
        plaintext: str,
    ) -> SecretRevision:
        if binding.name == _HELD:
            entered.set()
            release.wait()
        return original(self, command_id, binding, plaintext)

    monkeypatch.setattr(SecretOperationBackend, "set", held)
    try:
        yield entered
    finally:
        release.set()


def _hold_its_admission(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    *,
    after_its_start: bool = False,
    seconds: float = math.inf,
) -> None:
    """Hold the last check of one operation, which comes before its provider."""

    original = LiveStepKernelContext.admit_prepared_effect

    async def held(
        self: LiveStepKernelContext,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display: RequestDisplay | None = None,
        needs_its_code: bool = False,
        claim: EffectClaim,
    ) -> GrantedObject | None:
        if operation in reason:
            if after_its_start:
                await claim()
            await anyio.sleep(seconds)
        return await original(
            self,
            requirements,
            reason=reason,
            ownership=ownership,
            disclosure=disclosure,
            refusal_aliases=refusal_aliases,
            display=display,
            needs_its_code=needs_its_code,
            claim=claim,
        )

    monkeypatch.setattr(LiveStepKernelContext, "admit_prepared_effect", held)


def _start_slowly(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Commit each start late, as a loaded Host does."""

    original = EffectRow.start

    async def slow(self: EffectRow, work: PreparedHandleWork | None) -> None:
        # Nothing cuts the commit of a start.
        with anyio.CancelScope(shield=True):
            await anyio.sleep(seconds)
        await original(self, work)

    monkeypatch.setattr(EffectRow, "start", slow)


async def _run_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> tuple[ContextView, dict[str, object]]:
    turns = (code_tool_turn("Store it.", code), *["Stored."] * 4)
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Store the key")
            state = await _settled(host, context, "the held call to end")
    return state, _told(tmp_path, context)


_STORE_HELD = f"(await workspace.secrets.store({_HELD!r}, 'value')).name"


async def test_a_running_call_ends_at_the_tools_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _held_store(monkeypatch) as entered:
        state, told = await _run_held(tmp_path, monkeypatch, _program(_STORE_HELD))
    assert entered.is_set()
    assert told == {"raised": "OperationOutcomeUnknown", "timeout": False}
    call = _call(state, _STORE)
    assert call.outcome is OperationOutcome.OUTCOME_UNKNOWN
    assert call.error is not None
    assert call.error.details["allowed_seconds"] == _SETTLE_DEFAULT
    assert state.code_run_ends[0].outcome is CodeRunOutcome.SUCCEEDED


async def test_a_running_call_ends_at_the_agents_operation_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = _program(_STORE_HELD, operation_timeout=2.0)
    with _held_store(monkeypatch) as entered:
        state, told = await _run_held(tmp_path, monkeypatch, code)
    assert entered.is_set()
    assert told == {"raised": "OperationOutcomeUnknown", "timeout": False}
    call = _call(state, _STORE)
    assert call.outcome is OperationOutcome.OUTCOME_UNKNOWN
    assert call.error is not None
    assert call.error.details["allowed_seconds"] == 2.0


async def test_a_call_stopped_before_it_ran_raises_timeout_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_its_admission(monkeypatch, _STORE)
    code = _program(_STORE_HELD, operation_timeout=2.0)
    state, told = await _run_held(tmp_path, monkeypatch, code)
    assert told == {"raised": "OperationTimedOut", "timeout": True}
    call = _call(state, _STORE)
    assert call.outcome is OperationOutcome.TIMED_OUT
    assert call.certainty is OperationOutcomeCertainty.NOT_STARTED
    assert call.error is not None
    assert call.error.details["allowed_seconds"] == 2.0


async def test_a_call_the_host_admits_late_runs_within_the_tools_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_its_admission(monkeypatch, _STORE, seconds=_SETTLE_DEFAULT * 1.2)
    state, told = await _run_held(tmp_path, monkeypatch, _program(_STORE_HELD))
    assert told == {"value": _HELD}
    assert _call(state, _STORE).outcome is OperationOutcome.SUCCEEDED


async def test_a_request_held_at_its_admission_ends_at_its_own_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_its_admission(monkeypatch, _REQUEST)
    held = "await web.request('GET', 'http://127.0.0.1:9/', timeout=2.0)"
    state, told = await _run_held(tmp_path, monkeypatch, _program(held))
    assert told == {"raised": "OperationTimedOut", "timeout": True}
    call = _call(state, _REQUEST)
    assert call.outcome is OperationOutcome.TIMED_OUT
    assert call.error is not None
    assert call.error.details["allowed_seconds"] == 2.0


async def test_a_call_cut_between_its_start_and_its_provider_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_its_admission(monkeypatch, _STORE, after_its_start=True)
    code = _program(_STORE_HELD, operation_timeout=2.0)
    state, told = await _run_held(tmp_path, monkeypatch, code)
    assert told == {"raised": "OperationOutcomeUnknown", "timeout": False}
    assert _call(state, _STORE).outcome is OperationOutcome.OUTCOME_UNKNOWN


@pytest.mark.parametrize("starts_slowly", [False, True])
async def test_a_wait_for_a_person_does_not_count_against_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, starts_slowly: bool
) -> None:
    limit = 2.0
    if starts_slowly:
        _start_slowly(monkeypatch, 1.2 * limit)
    code = _program(
        "(await instance.settings.write('temperature', 0.5))['value']",
        operation_timeout=limit,
    )
    turns = (code_tool_turn("Change it.", code), *["Changed."] * 4)
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Lower the temperature")
            asked = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda current: bool(_asking(current)),
                what="the call to ask for its approval",
            )
            # The person decides later than the call's own limit.
            await anyio.sleep(2 * limit)
            (card,) = _asking(asked)
            await _allow_once(host, context, card)
            state = await _settled(host, context, "the approved call to end")
    assert _told(tmp_path, context) == {"value": "0.5"}
    call = _call(state, _WRITE)
    assert call.outcome is OperationOutcome.SUCCEEDED
