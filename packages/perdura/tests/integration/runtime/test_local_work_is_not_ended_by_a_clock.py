"""Work the Host does itself ends when it is done, and the Agent reads its result.

One moment of each call is held on a real Host: the message on its way to an
Agent, the task handed to it, and the store that takes a secret. The store
stands in for a keychain that asks a person first. At each moment the call must
have no clock running, because one that fires tells the Agent that finished work
may or may not have happened. Code that will not wait for a stuck store goes on by
its own timeout, and a cancel ends it.
"""

import math
from pathlib import Path
from threading import Event

import anyio
import pytest
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.syscall import OperationOutcome
from perdura.app import context_conversation_dispatch
from perdura.app.secret_operations import SecretBindingKey
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import CommandId, SecretRevision
from perdura.sdk import (
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    PublicContextControlRequest,
    RemoteFailure,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Result, Success

pytestmark = pytest.mark.anyio

_PROGRAM = """child = await agents.create('Read messages')
sent = await child.send('hello')
task = await child.delegate('take ' + 'this')
await workspace.secrets.store('slow-key', 'value')
(sent is not None, task is not None, [row['name'] for row in await workspace.secrets.list()])
"""

_IMPATIENT = """import asyncio
try:
    async with asyncio.timeout(1):
        await workspace.secrets.store('slow-key', 'value')
    heard = None
except Exception as error:
    heard = type(error).__name__
(heard, [row['name'] for row in await workspace.secrets.list()])
"""


def _slow_store(monkeypatch: pytest.MonkeyPatch) -> tuple[Event, Event]:
    """The store takes `slow-key` only once released; the first event tells it is asked."""

    entered, release = Event(), Event()
    write = SecretOperationBackend.set

    def written(
        self: SecretOperationBackend,
        command_id: CommandId,
        binding: SecretBindingKey,
        plaintext: str,
    ) -> SecretRevision:
        if binding.name == "slow-key":
            entered.set()
            release.wait()
        return write(self, command_id, binding, plaintext)

    monkeypatch.setattr(SecretOperationBackend, "set", written)
    return entered, release


def _note_the_end(
    monkeypatch: pytest.MonkeyPatch,
    ends_at: list[tuple[str, float]],
    owner: object,
    name: str,
) -> None:
    """Note when a clock would end the call that enters this work."""

    work = getattr(owner, name)

    async def noted(*arguments: object, **named: object) -> object:
        ends_at.append((name, anyio.current_effective_deadline()))
        return await work(*arguments, **named)

    monkeypatch.setattr(owner, name, noted)


async def test_the_agent_reads_the_result_of_slow_local_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ends_at: list[tuple[str, float]] = []
    entered, release = _slow_store(monkeypatch)
    _note_the_end(
        monkeypatch, ends_at, context_conversation_dispatch, "deliver_to_workspace"
    )
    _note_the_end(
        monkeypatch, ends_at, SettingsUseCases, "prepare_context_secret_batch"
    )
    with DelegatedWorkInference(
        execute_python_turn("Work.", _PROGRAM), *("Noted.",) * 12, tasks={}
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            state = host_server_state(host.app)
            try:
                created = (await _create(host, "slow")).unwrap()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not entered.is_set():
                        await anyio.sleep(0.01)
                    # Creating an Agent needs the admission the store must not keep.
                    other = await _create(host, "other")
                assert isinstance(other, Success), other
            finally:
                release.set()
            done = await wait_for_context_state(
                state,
                context_id=str(created.context_id),
                predicate=lambda view: bool(view.code_run_ends),
                what="the code to end",
            )
    (run,) = done.code_run_ends
    assert run.value_excerpt == repr((True, True, ["slow-key"])), run.traceback
    assert ends_at == [
        ("deliver_to_workspace", math.inf),
        ("deliver_to_workspace", math.inf),
        ("prepare_context_secret_batch", math.inf),
    ]


@pytest.mark.parametrize("cancelled", [False, True], ids=["answers", "cancelled"])
async def test_a_stuck_store_holds_code_no_longer_than_someone_wants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancelled: bool
) -> None:
    _entered, release = _slow_store(monkeypatch)
    with DelegatedWorkInference(
        execute_python_turn("Work.", _IMPATIENT), *("Noted.",) * 12, tasks={}
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            state = host_server_state(host.app)
            try:
                created = (await _create(host, "impatient")).unwrap()
                context_id = str(created.context_id)
                going_on = await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=lambda view: any(
                        operation.request.name == "workspace.secrets.list"
                        and operation.outcome is OperationOutcome.SUCCEEDED
                        for operation in view.operations
                    ),
                    what="the code to go on while the store is stuck",
                )
                if cancelled:
                    answer = await host.sdk.contexts.cancel(
                        SdkContextId(context_id),
                        PublicContextControlRequest(
                            expected_revision=going_on.record.control_revision
                        ),
                        idempotency_key=IdempotencyKey("stop"),
                    )
                    assert isinstance(answer, Success), answer
                else:
                    release.set()
                ended = await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=lambda view: bool(view.code_run_ends),
                    what="the code to end",
                )
            finally:
                release.set()
    (run,) = ended.code_run_ends
    names = [item.name for item in ended.record.declarations.secret_bindings]
    if cancelled:
        assert (run.outcome, names) == (CodeRunOutcome.CANCELLED, [])
    else:
        assert run.value_excerpt == repr(("TimeoutError", [])), run.traceback
        assert names == ["slow-key"]


async def _create(host: LaneHost, key: str) -> Result[ContextCreated, RemoteFailure]:
    return await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Do slow work",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
        ),
        idempotency_key=IdempotencyKey(key),
    )
