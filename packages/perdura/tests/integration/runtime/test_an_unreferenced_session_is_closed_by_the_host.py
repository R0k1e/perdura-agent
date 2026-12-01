"""The Host closes a session the Task's namespace no longer references.

A driver holds the sessions a Task opened; the Task's published namespace
names the ones it still references. A Step that dropped its session, and a
Step whose process had to be killed after opening one, both leave a session no
binding names, and the Host closes it. The command running in it ends with it.
An operation the lost Step started is otherwise left alone.
"""

from __future__ import annotations

import threading
from collections import deque
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
)
from helpers.recorded_run import RecordedRun, run_and_record
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.kernel.execution.lost_process import (
    lost_step_operations,
    restored_step_index,
)
from perdura.kernel.execution.models import (
    StepTerminalKind,
)
from perdura.kernel.execution.sandbox_errors import is_dead_residency_error
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
    IdempotencyKey,
    MessageRequest,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()

pytestmark = pytest.mark.contract_family("runtime.handles")

_SHELL_INVOCATION = "ShellInvocationHandle"

_KEEPS_A_SESSION = execute_python_turn(
    "Opening a session to keep.",
    "session = await shell.new_session()",
)
_USES_THE_KEPT_SESSION = execute_python_turn(
    "Using the session an earlier Step kept.",
    'check = await session.spawn(["true"], timeout=30)\nawait check.get()',
)
_ENDS = execute_python_turn("Returning.", 'return "done"')

_OPENS_A_SESSION_AND_DIES = execute_python_turn(
    "Opening a session, starting a command, then losing the process.",
    """import os, signal
lost = await shell.new_session()
job = await lost.spawn(["sleep", "300"], timeout=600)
os.kill(os.getpid(), signal.SIGKILL)""",
)

_DROPS_ITS_SESSION = execute_python_turn(
    "Opening a session, starting a command, then dropping the session.",
    """dropped = await shell.new_session()
job = await dropped.spawn(["sleep", "300"], timeout=600)
del dropped""",
)


def _started_by(
    run: RecordedRun, step: StepProjection
) -> dict[str, OperationOutcome | None]:
    return {
        operation.handle_type: operation.outcome
        for operation in lost_step_operations(run.state.operations, step.step_id)
    }


@pytest.mark.anyio
async def test_a_session_no_binding_names_is_closed_and_a_kept_one_still_serves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One Run: a Step drops its session, and a Step that opened one is killed.

    Both sessions end up named by no binding of the namespace in force, and the
    Host closes each; the session an earlier Step kept is referenced and still
    serves the Step after the kill.
    """

    store_root = tmp_path / "instance"
    run = await run_and_record(
        store_root,
        monkeypatch,
        (
            _DROPS_ITS_SESSION,
            _KEEPS_A_SESSION,
            _OPENS_A_SESSION_AND_DIES,
            _USES_THE_KEPT_SESSION,
            _ENDS,
        ),
        task="drop a session, then open one in a Step that has to be killed",
        permissions=_OWNED_CONTEXT_PERMISSIONS,
    )

    assert run.result.execution_status is ContextExecutionStatus.IDLE, (
        run.result.execution_error
    )
    dropped, kept, killed, used, _ended = run.steps()

    # The session a completed Step dropped was closed when that Step's namespace
    # was published: the command running in it ended with it.
    assert dropped.terminal is not None
    assert dropped.terminal.kind is StepTerminalKind.COMPLETED, dropped.terminal.error
    dropped_started = _started_by(run, dropped)
    assert set(dropped_started) == {_SHELL_INVOCATION}, ("dropped", dropped_started)
    assert dropped_started[_SHELL_INVOCATION] is not None, ("dropped", dropped_started)
    assert dropped_started[_SHELL_INVOCATION] is not OperationOutcome.SUCCEEDED, (
        "dropped",
        dropped_started,
    )

    # The killed Step published nothing; the namespace in force is one a Step
    # other than the killed one published.
    assert killed.terminal is not None
    assert killed.terminal.error is not None
    assert is_dead_residency_error(killed.terminal.error), killed.terminal.error
    assert killed.terminal.namespace_manifest_sha256 is None
    assert kept.terminal is not None
    assert kept.terminal.namespace_manifest_sha256 is not None
    restored = restored_step_index(run.state)
    assert restored is not None
    assert restored != int(killed.seq)
    assert run.state.namespace_head is not None
    assert restored == int(run.state.step(run.state.namespace_head.step_id).seq)
    # The command the killed Step started ended with the session it ran in:
    # nothing cancelled it, and it did not run to its own end.
    killed_started = _started_by(run, killed)
    assert set(killed_started) == {_SHELL_INVOCATION}, ("killed", killed_started)
    assert killed_started[_SHELL_INVOCATION] is not None, ("killed", killed_started)
    assert killed_started[_SHELL_INVOCATION] is not OperationOutcome.SUCCEEDED, (
        "killed",
        killed_started,
    )

    # The session an earlier Step bound is referenced, and still serves.
    assert used.terminal is not None
    assert used.terminal.kind is StepTerminalKind.COMPLETED, used.terminal.error
    assert _started_by(run, used) == {_SHELL_INVOCATION: OperationOutcome.SUCCEEDED}


class _SecondExecutionInference(QueuedInferenceServer):
    def __init__(self) -> None:
        super().__init__(
            (
                execute_python_turn("Keep a namespace for later work.", "kept = 42"),
                execute_python_turn("End the first work interval.", "return {}"),
                execute_python_turn("Read the earlier namespace.", "print(kept)"),
                execute_python_turn("End the follow-up work.", "return {}"),
            )
        )
        self._responses = deque(
            (
                execute_python_turn("Keep a namespace for later work.", "kept = 42"),
                execute_python_turn("End the first work interval.", "return {}"),
                execute_python_turn("Read the earlier namespace.", "print(kept)"),
                execute_python_turn("End the follow-up work.", "return {}"),
            )
        )
        self.second_started = threading.Event()
        self.release_second = threading.Event()

    def _select_response(self) -> ScriptedTurn:
        if self.request_count == 3:
            self.second_started.set()
            if not self.release_second.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise RuntimeError(
                    "The second execution's provider gate was not released"
                )
        return self._responses.popleft()


@pytest.mark.anyio
async def test_a_new_execution_resolves_the_context_namespace_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "namespace-between-executions"
    with _SecondExecutionInference() as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with Client.connect(
                "http://perdura.test",
                token=http_app_token(app),
                transport=httpx.ASGITransport(app=app),
            ) as client:
                created = await client.contexts.create(
                    ContextCreateRequest(
                        goal="retain a value for a later message",
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey("namespace:first-execution"),
                )
                assert isinstance(created, Success), created
                context = created.unwrap()
                sdk_context = SdkContextId(context.context_id)
                first = await wait_for_context_completion(client, sdk_context)
                assert isinstance(first, Success), first
                before = state.services.runtime.resident_state(
                    ContextId(context.context_id)
                )
                assert before.namespace_head is not None
                prior = before.step(before.namespace_head.step_id)
                sent = await client.channels.send_message(
                    sdk_context,
                    ChannelId(context.channel_id),
                    MessageRequest(message="read the retained value"),
                    idempotency_key=IdempotencyKey("namespace:second-execution"),
                )
                assert isinstance(sent, Success), sent
                try:
                    reached = await anyio.to_thread.run_sync(
                        inference.second_started.wait,
                        RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                    assert reached
                    during = state.services.runtime.resident_state(
                        ContextId(context.context_id)
                    )
                    assert during.steps[-1].run_id != prior.run_id
                    assert restored_step_index(during) == int(prior.seq)
                finally:
                    inference.release_second.set()
                    settled = await wait_for_context_state(
                        state,
                        context_id=context.context_id,
                        predicate=lambda current: len(current.steps) >= 4
                        and current.steps[-1].terminal is not None,
                        what="the follow-up work to end after reading the retained namespace",
                    )
                assert settled.record.goal_outcome is not None
                assert settled.record.goal_outcome != before.record.goal_outcome
                assert settled.runs[0] == before.runs[0]
                read_step = settled.steps[-2]
                assert read_step.execution is not None
                assert read_step.execution.text_output.display == "42\n"
