"""A silent sandbox is not a dead one, and the runtime must tell them apart.

Every test here drives the real public run API against a real instance, a real
inference peer, a real SQLite Context MessageLog and a real sandbox subprocess. The
defect under reproduction lives at exactly the boundary a double would replace:
the host's command channel to a subprocess that is running but not
answering. A fake sandbox answers instantly or not at all, and the state under
test is neither.

The sandbox dispatches every control command except ``exec`` inline on its
reader loop, so a command whose cost scales with what the Agent accumulated
holds the loop that would answer for it. The two scenarios here are the two
sides of that silence: one sandbox is busy and will answer, the other is stopped
and never will.
"""

from __future__ import annotations

import os
import signal
from collections.abc import Callable, Sequence
from pathlib import Path

import anyio
import httpx
import psutil
import pytest
import yaml
from helpers.computing_step import (
    RELEASE_MARKER_NAME,
    private_marker,
    release_computing_step,
)
from helpers.context_view import ContextView, InferenceReadFacts, view_context
from helpers.execution_path import native_execution
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import Message
from perdura.api.http.deps import SERVER_STATE_KEY, HostServerState
from perdura.app.application_services import ApplicationRuntime
from perdura.infra.config.paths import instance_config_path
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, InferenceAddress, LogPosition
from perdura.sdk import (
    Client,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

# How long a sandbox may be silent, set through the Instance security setting
# production reads (`runtime.security.sandbox_silence_timeout`). The same figure
# bounds the boot handshake, so it stays above what a loaded machine needs to
# launch and connect a sandbox.
_SILENCE_BOUND_SECONDS = 5.0

# How long the Agent's accumulated value takes to serialise inside the sandbox.
# Past the bound with enough margin for timer resolution. Step code can neither
# sleep nor read a real clock, so the serialisation computes until the test
# releases it, and the test releases it only this long after the serialisation
# announced it began.
_SERIALIZATION_SECONDS = 8.0

# Written by the serialisation itself as its first act, so the test measures
# `_SERIALIZATION_SECONDS` from the moment the sandbox is really busy.
_SERIALIZATION_STARTED_MARKER_NAME = "serialization_started.marker"
_CLOSING_THE_CHANNEL_MARKER_NAME = "closing_the_channel.marker"

# No ordinary Step here may run out of budget: the subject is what the host
# concludes from silence, and a Step killed for exceeding its operation budget
# reports the same category a dead sandbox reports.
_UNMISSABLE_OPERATION_BUDGET_SECONDS = 900.0
_HISTORY_LIMIT = 4096

_SANDBOX_BOOTSTRAP_MODULE = "perdura.infra.runtime.sandbox.bootstrap"

# `cloudpickle` reaches this `__reduce__` while the sandbox serialises the
# durable value graph at the Step boundary, so the sandbox is genuinely busy in
# the one place the host cannot see into. The cost is stated rather than grown,
# because a value large enough to take this long is also large enough to make
# the test a memory measurement. The cost is CPU, not a wait: the sandbox spins
# on the release marker, which is what a long computation looks like from the
# host's side of the channel.
_ACCUMULATE_A_VALUE_THAT_IS_SLOW_TO_SERIALIZE = execute_python_turn(
    "Accumulating a value whose serialization outlasts the silence bound.",
    f"""from pathlib import Path


class SlowToSerialize:
    def __reduce__(self):
        private = Path(me.agentdir)
        (private / {_SERIALIZATION_STARTED_MARKER_NAME!r}).write_text(
            "serializing", encoding="utf-8"
        )
        spins = 0
        while not (private / {RELEASE_MARKER_NAME!r}).exists():
            spins += 1
        return (SlowToSerialize, ())


accumulated = SlowToSerialize()
"""
    + return_expression('{"finished": True}'),
)

# The same seam, from the other side: the sandbox stops itself mid-serialisation,
# so the process exists and answers nothing. No wall clock distinguishes this
# from the program above; only the operating system does.
_STOP_THE_SANDBOX_WHILE_IT_SERIALIZES = execute_python_turn(
    "Stopping the sandbox in the middle of serializing its namespace.",
    """import os
import signal


class StopsWhileSerializing:
    def __reduce__(self):
        os.kill(os.getpid(), signal.SIGSTOP)
        return (StopsWhileSerializing, ())


accumulated = StopsWhileSerializing()""",
)

# The process stays alive and unstopped, but nothing it does can reach the Host.
_CLOSE_THE_CHANNEL_AND_STAY = execute_python_turn(
    "Closing the sandbox's channel and staying alive.",
    f"""import os
import stat
import threading
from pathlib import Path

(Path(me.agentdir) / {_CLOSING_THE_CHANNEL_MARKER_NAME!r}).write_text(
    "closing", encoding="utf-8"
)
for descriptor in range(3, 256):
    try:
        if stat.S_ISSOCK(os.fstat(descriptor).st_mode):
            os.close(descriptor)
    except OSError:
        pass
threading.Event().wait()""",
)

_FINISH_THE_RUN = execute_python_turn(
    "Finishing once the accumulated value has been recorded.",
    return_expression('{"finished": True}'),
)


def _write_runtime_overlay(store_root: Path) -> None:
    store_root.mkdir(parents=True, exist_ok=True)
    instance_config_path(store_root).write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    "security": {
                        "sandbox_silence_timeout": _SILENCE_BOUND_SECONDS,
                    },
                    "execution": {
                        "runtime_operation_timeout_seconds": (
                            _UNMISSABLE_OPERATION_BUDGET_SECONDS
                        ),
                        # One attempt, so a repaired failure is one observation
                        # rather than one per replacement.
                        "max_kernel_recovery_attempts": 0,
                    },
                }
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )


def _runtime_of(app: object) -> ApplicationRuntime:
    state = getattr(app, "state", None)
    server_state = getattr(state, SERVER_STATE_KEY, None)
    if not isinstance(server_state, HostServerState):
        raise AssertionError(
            "location=test_sandbox_silence_is_not_death._runtime_of "
            "cause=the test HTTP app carries no host server state "
            f"context=app={app!r} state_key={SERVER_STATE_KEY!r}"
        )
    return server_state.services.runtime


async def _committed(
    runtime: ApplicationRuntime, context_id: ContextId
) -> tuple[Message, ...]:
    page = await runtime.read_after(context_id, LogPosition(0), limit=_HISTORY_LIMIT)
    return tuple(message for _position, _schema_version, message in page)


def _names(messages: Sequence[Message]) -> tuple[str, ...]:
    return tuple(str(message.meta.name) for message in messages)


def _inferences(
    runtime: ApplicationRuntime, context_id: ContextId
) -> tuple[InferenceReadFacts, ...]:
    return runtime.contexts.read_at_once(context_id, ContextView.of).inference_facts


def _inference(
    runtime: ApplicationRuntime, context_id: ContextId, run_id: InferenceAddress
) -> InferenceReadFacts:
    (found,) = (
        fact for fact in _inferences(runtime, context_id) if fact.inference_id == run_id
    )
    return found


def _run_failures(
    runtime: ApplicationRuntime, context_id: ContextId, run_id: InferenceAddress
) -> tuple[RunFailure, ...]:
    error = _inference(runtime, context_id, run_id).error
    return () if error is None else (error,)


def _run_phase(
    runtime: ApplicationRuntime, context_id: ContextId, run_id: InferenceAddress
) -> RunPhase:
    return _inference(runtime, context_id, run_id).phase


async def _await_committed_where(
    runtime: ApplicationRuntime,
    context_id: ContextId,
    *,
    expectation: str,
    reached: Callable[[tuple[Message, ...]], bool],
) -> tuple[Message, ...]:
    """Return the committed log once ``reached`` holds, waiting on the log."""

    subscription = runtime.subscribe(context_id)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                committed = await _committed(runtime, context_id)
                if reached(committed):
                    return committed
                await subscription.receive()
    except TimeoutError as error:
        committed = await _committed(runtime, context_id)
        raise AssertionError(
            "location=test_sandbox_silence_is_not_death._await_committed_where "
            f"cause={expectation} was not reached within {RUNTIME_OBSERVATION_BUDGET_SECONDS}s "
            f"context=context_id={str(context_id)!r} committed={_names(committed)!r}"
        ) from error
    finally:
        await subscription.aclose()


async def _await_run_at_rest(
    runtime: ApplicationRuntime,
    context_id: ContextId,
    run_id: InferenceAddress,
) -> tuple[Message, ...]:
    """Return the committed log once the Run holds a settled phase.

    Waiting for the outcome this scenario expects would report a wait that
    expired; waiting for whichever outcome the Run reached lets the assertion
    below report the failure the Run actually took.
    """

    return await _await_committed_where(
        runtime,
        context_id,
        expectation="the Run reached a settled phase",
        reached=lambda _messages: _run_phase(runtime, context_id, run_id)
        in SETTLED_RUN_PHASES,
    )


def _sandbox_processes() -> tuple[psutil.Process, ...]:
    """Every live sandbox bootstrap subprocess descended from this test."""

    found: list[psutil.Process] = []
    for child in psutil.Process(os.getpid()).children(recursive=True):
        try:
            cmdline = " ".join(child.cmdline())
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if _SANDBOX_BOOTSTRAP_MODULE in cmdline:
            found.append(child)
    return tuple(found)


def _resume_any_stopped_sandbox() -> None:
    """Undo a sandbox that stopped itself, so no test leaks a frozen process."""

    for sandbox in _sandbox_processes():
        try:
            sandbox.send_signal(signal.SIGCONT)
        except psutil.Error:
            continue


async def _release_the_serialization_after_the_bound(private_root: Path) -> None:
    """Keep the sandbox serialising for `_SERIALIZATION_SECONDS`, then release it.

    The clock starts at the marker the serialisation writes as its first act,
    so the sandbox is busy and silent for that long by construction.
    """

    started = private_marker(private_root, _SERIALIZATION_STARTED_MARKER_NAME)
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not started.exists():
            await anyio.sleep(0.1)
    await anyio.sleep(_SERIALIZATION_SECONDS)
    release_computing_step(private_root)


async def _start_run(client: Client, task: str, key: str) -> ContextCreated:
    result = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    if not isinstance(result, Success):
        raise AssertionError(
            "location=test_sandbox_silence_is_not_death._start_run "
            f"cause=the run did not start context=task={task!r} result={result!r}"
        )
    return result.unwrap()


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script serializes a local value and waits for the test-owned marker, without process launches or dependency installation.",
)
async def test_a_busy_sandbox_is_not_killed_for_being_slow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A control command that outlasts the silence bound is not a death.

    The Agent accumulates one value whose serialisation takes half again as
    long as the bound. The sandbox is running throughout and answers when it is
    done, so nothing about this Run failed -- unless the host decided from the
    clock alone that the subprocess was dead and killed it.
    """

    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_ACCUMULATE_A_VALUE_THAT_IS_SLOW_TO_SERIALIZE,),
    ):
        _write_runtime_overlay(store_root)

        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            runtime = _runtime_of(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                started = await _start_run(
                    client,
                    "accumulate a value that is slow to serialize",
                    "run:sandbox-silence-busy",
                )
                context_id = ContextId(str(started.context_id))
                await _await_committed_where(
                    runtime,
                    context_id,
                    expectation="Context admitted its first execution",
                    reached=lambda _: bool(_inferences(runtime, context_id)),
                )
                run_id = _inferences(runtime, context_id)[0].inference_id

                await _release_the_serialization_after_the_bound(
                    context_shared_root(store_root, context_id)
                )
                committed = await _await_run_at_rest(runtime, context_id, run_id)
                phase = _run_phase(runtime, context_id, run_id)
                failures = _run_failures(runtime, context_id, run_id)
                if native_execution():
                    (code,) = (await view_context(runtime, context_id)).code_run_ends
                    assert code.outcome is CodeRunOutcome.SUCCEEDED
                    assert code.namespace_commit is not None

    assert failures == (), (
        "location=test_sandbox_silence_is_not_death::busy "
        "cause=a Run whose sandbox was working the whole time failed, so the "
        "host concluded death from elapsed time rather than from the sandbox "
        f"context=run_failures={[failure.developer.summary for failure in failures]!r} "
        f"categories={[failure.category.value for failure in failures]!r} "
        f"silence_bound={_SILENCE_BOUND_SECONDS}s "
        f"serialization={_SERIALIZATION_SECONDS}s "
        f"committed={_names(committed)!r}"
    )
    assert phase is RunPhase.SUCCEEDED, (
        "location=test_sandbox_silence_is_not_death::busy "
        "cause=the Run did not reach a succeeded phase "
        f"context=run_phase={phase.value!r} committed={_names(committed)!r}"
    )


@pytest.mark.anyio
async def test_a_sandbox_that_stops_answering_is_named_unreachable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sandbox the system holds stopped is reported as unreachable, not as slow.

    The sandbox stops itself with ``SIGSTOP`` mid-serialisation, so the process
    still exists -- child liveness alone cannot tell this from the scenario
    above. The failure must name the lost peer, because a report that names a timeout is
    the report that a merely slow sandbox would also have produced.
    """

    store_root = tmp_path / "instance"
    try:
        async with scripted_inference(
            store_root,
            monkeypatch,
            (_STOP_THE_SANDBOX_WHILE_IT_SERIALIZES, _FINISH_THE_RUN),
        ):
            _write_runtime_overlay(store_root)

            app = create_test_http_app(store_root)
            async with app.router.lifespan_context(app):
                runtime = _runtime_of(app)
                async with Client.connect(
                    "http://perdura.test",
                    transport=httpx.ASGITransport(app=app),
                    token=http_app_token(app),
                ) as client:
                    started = await _start_run(
                        client,
                        "stop the sandbox while it serializes its namespace",
                        "run:sandbox-silence-unreachable",
                    )
                    context_id = ContextId(str(started.context_id))
                    await _await_committed_where(
                        runtime,
                        context_id,
                        expectation="Context admitted its first execution",
                        reached=lambda _: bool(_inferences(runtime, context_id)),
                    )
                    run_id = _inferences(runtime, context_id)[0].inference_id

                    if native_execution():
                        await _await_committed_where(
                            runtime,
                            context_id,
                            expectation="the stopped CodeRun's settlement",
                            reached=lambda _: bool(
                                runtime.contexts.read_at_once(
                                    context_id, ContextView.of
                                ).code_run_ends
                            ),
                        )
                        interrupted = (
                            await view_context(runtime, context_id)
                        ).code_run_ends[0]
                        assert interrupted.outcome is CodeRunOutcome.INTERRUPTED
                        assert interrupted.namespace_commit is None
                        assert "unreachable" in interrupted.detail, interrupted
                        await _await_committed_where(
                            runtime,
                            context_id,
                            expectation="the replacement code and inference to settle",
                            reached=lambda _: len(
                                runtime.contexts.read_at_once(
                                    context_id, ContextView.of
                                ).code_run_ends
                            )
                            >= 2
                            and all(
                                fact.phase in SETTLED_RUN_PHASES
                                for fact in _inferences(runtime, context_id)
                            ),
                        )
                        state = await view_context(runtime, context_id)
                        first, recovered = state.code_run_ends
                        assert first == interrupted
                        assert recovered.outcome is CodeRunOutcome.SUCCEEDED
                        assert recovered.namespace_commit is not None
                        assert state.inference_facts[-1].phase is RunPhase.SUCCEEDED
                        return
                    committed = await _await_run_at_rest(runtime, context_id, run_id)
                    phase = _run_phase(runtime, context_id, run_id)
                    failures = _run_failures(runtime, context_id, run_id)
    finally:
        _resume_any_stopped_sandbox()

    assert phase is RunPhase.FAILED, (phase, _names(committed))
    assert len(failures) == 1, (
        "location=test_sandbox_silence_is_not_death::unreachable "
        f"cause=expected exactly one Run failure, observed {len(failures)} "
        f"context=summaries={[failure.developer.summary for failure in failures]!r} "
        f"committed={_names(committed)!r}"
    )
    assert failures[0].category is ErrorCategory.SANDBOX_FAILED, (
        "location=test_sandbox_silence_is_not_death::unreachable "
        "cause=a sandbox that stopped answering was not classified as a sandbox "
        f"failure context=category={failures[0].category.value!r} "
        f"summary={failures[0].developer.summary!r}"
    )
    assert "unreachable" in failures[0].developer.summary, (
        "location=test_sandbox_silence_is_not_death::unreachable "
        "cause=the failure does not name the lost peer, so it reads as the "
        "same report a sandbox that was merely slow would have produced "
        f"context=summary={failures[0].developer.summary!r} "
        f"silence_bound={_SILENCE_BOUND_SECONDS}s "
        f"committed={_names(committed)!r}"
    )


@pytest.mark.anyio
async def test_a_sandbox_that_closes_its_channel_ends_its_waiting_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live process without a channel ends its request; no clock decides it.

    The process is neither exited nor stopped, so silence alone would read as
    work. This holds only while no launcher keeps a copy of the channel open.
    """

    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_CLOSE_THE_CHANNEL_AND_STAY, _FINISH_THE_RUN),
    ):
        _write_runtime_overlay(store_root)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            runtime = _runtime_of(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                started = await _start_run(
                    client,
                    "close the sandbox channel and stay alive",
                    "run:sandbox-closed-channel",
                )
                context_id = ContextId(str(started.context_id))
                await _await_committed_where(
                    runtime,
                    context_id,
                    expectation="the CodeRun without a channel to settle",
                    reached=lambda _: bool(
                        runtime.contexts.read_at_once(
                            context_id, ContextView.of
                        ).code_run_ends
                    ),
                )
                interrupted = (await view_context(runtime, context_id)).code_run_ends[0]
                # A process that never started is interrupted as well.
                assert private_marker(
                    context_shared_root(store_root, context_id),
                    _CLOSING_THE_CHANNEL_MARKER_NAME,
                ).exists(), interrupted

    assert interrupted.outcome is CodeRunOutcome.INTERRUPTED, interrupted
    assert interrupted.namespace_commit is None


pytestmark = pytest.mark.contract_family("runtime.sandbox")
