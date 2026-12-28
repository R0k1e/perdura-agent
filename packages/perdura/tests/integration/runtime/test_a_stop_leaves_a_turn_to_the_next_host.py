"""A message is answered by the next Host when an ordinary stop cut its turn."""

from __future__ import annotations

import math
from pathlib import Path

import anyio
import pytest
from helpers.authorized_memory_store import context_memory_resource
from helpers.conversation_runs import (
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.provider_stream_liveness import wait_for_provider_stop
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.infra.runtime import context_execution
from perdura.infra.runtime.execution.live_step_execution import LiveAgentStepExecution
from perdura.infra.runtime.execution.memory_runtimes import AuthorizedMemoryRuntime
from perdura.infra.runtime.execution.production_factories import (
    ContextAgentProjectionResolver,
)
from perdura.infra.runtime.execution.sandbox_step_adapter import SandboxStepAdapter
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.execution.sandbox_errors import SandboxCrashError
from perdura.kernel.execution.step_interruption import (
    StepFailureOrigin,
    StepInterruptedByHostStop,
)
from perdura.kernel.run.final_failure import awaits_system_recovery
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.execution"),
]

_REPLY = (
    'question = [item for item in me.mailbox[me.step] if item.meta["authority"] == "user"][-1]\n'
    'await question.reply("I am here.")\n'
)
_ANSWER = execute_python_turn("Answering.", _REPLY + "return")
_WRITE_AND_REPLY = (
    "from pathlib import Path\n"
    'with (Path(me.agentdir) / "sent").open("a") as sent:\n'
    '    sent.write("1")\n' + _REPLY
)
_ANSWER_WITH_SEARCH = execute_python_turn(
    "Answering.", _WRITE_AND_REPLY + 'await wiki.search("ledger", limit=5)\nreturn'
)


@pytest.mark.parametrize(
    ("count", "nested", "mixed"),
    [(1, False, False), (2, False, False), (2, True, False), (2, True, True)],
)
async def test_shutdown_during_message_recall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    nested: bool,
    mixed: bool,
) -> None:
    root = tmp_path / "instance"
    entered = anyio.Event()
    calls = 0
    recall = ContextAgentProjectionResolver.recall_message_memory

    async def search(runtime, query, **options):
        nonlocal calls
        calls += 1
        number = calls
        if number == count:
            entered.set()
        with anyio.CancelScope(shield=True):
            await wait_for_provider_stop(math.inf)
            if mixed and number == 1:
                raise ValueError("The search index is invalid")
            runtime.resource.close()
            runtime.resource.require_current()

    async def recall_together(resolver, *, state, step, messages):
        inbound = next(
            item
            for item in messages
            if item.meta.name == "communication.message_posted"
        )

        async def run():
            return await recall(
                resolver, state=state, step=step, messages=(inbound,) * count
            )

        if nested:
            async with anyio.create_task_group() as group:
                group.start_soon(run)
            raise AssertionError("The nested recall should have failed")
        return await run()

    async with scripted_inference(root, monkeypatch, (_ANSWER,)):
        with monkeypatch.context() as patched:
            patched.setattr(AuthorizedMemoryRuntime, "search", search)
            patched.setattr(
                ContextAgentProjectionResolver, "recall_message_memory", recall_together
            )
            async with open_lane_host(root) as host:
                context = await personal_context_id(host)
                await post_directed_message(host, context, "Recall the ledger")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await entered.wait()
        assert calls == count
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            await server.services.runtime.snapshot(ContextId(context))
            after = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: state.runs[-1].phase in SETTLED_RUN_PHASES,
                what="the turn to settle after recall",
            )
        assert [run.phase for run in after.runs] == [
            RunPhase.FAILED if mixed else RunPhase.SUCCEEDED
        ]
        terminal = after.step(after.runs[0].step_ids[0]).terminal
        assert terminal is not None
        if mixed:
            failure = after.runs[0].error
            assert failure is not None
            assert "ExceptionGroup" in failure.developer.summary
        else:
            assert terminal.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED


@pytest.mark.parametrize(
    "stopping,closed", [(True, True), (False, True), (True, False)]
)
async def test_only_a_resource_lost_to_shutdown_leaves_the_turn_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopping: bool, closed: bool
) -> None:
    root = tmp_path / "instance"
    preparing = anyio.Event()

    async with scripted_inference(root, monkeypatch, (_ANSWER,)):
        with monkeypatch.context() as patched:
            async with open_lane_host(root) as host:
                context_id = await personal_context_id(host)
                directories = host_server_state(
                    host.app
                ).services.runtime.contexts.directories
                owner = ContextId(context_id)
                resource = context_memory_resource(
                    directories, owner, directories.memory(owner)
                )

                async def refuse(*_args: object, **_options: object) -> None:
                    preparing.set()
                    if stopping:
                        await wait_for_provider_stop(math.inf)
                    resource.close()
                    if closed:
                        resource.require_current()
                    raise PermissionError("This context cannot read the file")

                patched.setattr(context_execution, "prepare_step", refuse)
                await post_directed_message(host, context_id, "Are you there?")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await preparing.wait()
                if not stopping:
                    await wait_for_context_state(
                        host_server_state(host.app),
                        context_id=context_id,
                        predicate=lambda state: state.runs[-1].phase
                        in SETTLED_RUN_PHASES,
                        what="the turn to fail",
                    )
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            await runtime.snapshot(ContextId(context_id))
            after = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: state.runs[-1].phase in SETTLED_RUN_PHASES,
                what="the turn to end",
            )
    assert [run.phase for run in after.runs] == [
        RunPhase.SUCCEEDED if stopping and closed else RunPhase.FAILED
    ]


@pytest.mark.parametrize(
    ("owner", "boundary"),
    [
        (LiveAgentStepExecution, "run"),
        (LiveAgentStepExecution, "restore_namespace"),
        (SandboxStepAdapter, "start"),
        (SandboxStepAdapter, "execute"),
        (AuthorizedMemoryRuntime, "search"),
    ],
)
async def test_a_stop_during_sandbox_work_leaves_the_step_for_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: type, boundary: str
) -> None:
    root = tmp_path / "instance"
    reached = anyio.Event()
    original = getattr(owner, boundary)
    code_began = boundary in {"execute", "search"}

    async def stop_here(*args, **kwargs):
        if boundary == "search":
            runtime, query = args
            if query != "ledger":
                return await original(*args, **kwargs)

            async def recall():
                reached.set()
                await wait_for_provider_stop(math.inf)
                runtime.resource.close()
                runtime.resource.require_current()

            async with anyio.create_task_group() as group:
                group.start_soon(recall)
        if boundary == "execute":
            await original(*args, **kwargs)
        reached.set()
        await wait_for_provider_stop(math.inf)
        if boundary == "execute":
            raise StepInterruptedByHostStop("Host stopped the sandbox after the reply")
        return await original(*args, **kwargs)

    answer = execute_python_turn("Answering.", _WRITE_AND_REPLY + "return")
    if boundary == "search":
        answer = _ANSWER_WITH_SEARCH
    async with scripted_inference(root, monkeypatch, (_ANSWER,)) as provider:
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            if boundary == "restore_namespace":
                await converse(host, context_id, "First question")
            if code_began:
                provider.load((answer,))
            with monkeypatch.context() as patched:
                patched.setattr(owner, boundary, stop_here)
                message = await post_directed_message(
                    host, context_id, "Are you there?"
                )
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await reached.wait()
                state = await host_server_state(host.app).services.runtime.snapshot(
                    ContextId(context_id)
                )
                run_id = state.runs[-1].invocation.run_id
                step = state.active_step(run_id)
                assert step is not None
        next_turn = execute_python_turn("Done.", "return") if code_began else _ANSWER
        provider.load((next_turn, next_turn))
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            await server.services.runtime.snapshot(ContextId(context_id))
            after = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: state.runs[-1].phase in SETTLED_RUN_PHASES
                and not awaits_system_recovery(state.runs[-1]),
                what="the interrupted turn and any replacement to settle",
            )
            channel = operator_channel_id(ContextId(context_id))
            page = await host.http.get(
                f"/api/v1/contexts/{context_id}/channels/{channel}/messages"
            )
            page.raise_for_status()
            replies = [
                item
                for item in page.json()["messages"]
                if (item["meta"]["reply_parent"] or {}).get("message_id") == message
            ]
    terminal = after.step(step.step_id).terminal
    assert terminal is not None
    assert terminal.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED, terminal
    assert terminal.interruption is not None
    assert terminal.interruption.execution.code_began is code_began
    assert len(replies) == 1
    assert after.runs[-1].phase is RunPhase.SUCCEEDED
    if code_began:
        assert (
            context_shared_root(root, ContextId(context_id)) / "sent"
        ).read_text() == "1"
        assert after.run(run_id).phase is RunPhase.FAILED
        assert after.runs[-1].invocation.recovery_of == run_id
    else:
        assert after.runs[-1].invocation.run_id == run_id


async def test_an_immediate_exception_after_the_stop_is_a_step_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    ready = anyio.Event()
    execute = SandboxStepAdapter.execute

    async def after_stop(*args, **kwargs):
        ready.set()
        await wait_for_provider_stop(math.inf)
        return await execute(*args, **kwargs)

    failure = execute_python_turn("Check.", "raise ValueError('bad balance')")
    finish = execute_python_turn("Done.", "return")
    async with scripted_inference(root, monkeypatch, (failure, finish)):
        with monkeypatch.context() as patched:
            patched.setattr(SandboxStepAdapter, "execute", after_stop)
            async with open_lane_host(root) as host:
                context = await personal_context_id(host)
                await post_directed_message(host, context, "Check the balance")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await ready.wait()
        async with open_lane_host(root) as host:
            await host_server_state(host.app).services.runtime.snapshot(
                ContextId(context)
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.runs[-1].phase in SETTLED_RUN_PHASES
                and not awaits_system_recovery(state.runs[-1]),
                what="the answer after the exception",
            )
        first = state.step(state.runs[0].step_ids[0]).terminal
        assert first is not None and first.error is not None
        assert "bad balance" in first.error.developer.summary
        assert state.runs[0].phase is RunPhase.SUCCEEDED


async def test_an_independent_sandbox_failure_during_shutdown_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    ready = anyio.Event()

    async def fail_boot(*args, **kwargs):
        ready.set()
        await wait_for_provider_stop(math.inf)
        raise SandboxCrashError("The child exited", returncode=7)

    finish = execute_python_turn("Done.", "return")
    async with scripted_inference(root, monkeypatch, (finish,)):
        with monkeypatch.context() as patched:
            patched.setattr(SandboxStepAdapter, "start", fail_boot)
            async with open_lane_host(root) as host:
                context = await personal_context_id(host)
                await post_directed_message(host, context, "Are you there?")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await ready.wait()
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            await runtime.snapshot(ContextId(context))
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.runs[0].phase in SETTLED_RUN_PHASES,
                what="the turn after the failed boot",
            )
            terminal = state.step(state.runs[0].step_ids[0]).terminal
            assert terminal is not None
            assert terminal.failure_origin is StepFailureOrigin.LIVE
            assert state.runs[0].phase is RunPhase.SUCCEEDED


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed echo command waits for approval and is never admitted.",
)
async def test_stopping_an_approval_wait_interrupts_the_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    work = execute_python_turn(
        "Request approval.",
        'await shell.external(["/bin/echo", "one"], justification="Print one.", cwd=me.workspace)',
    )
    async with scripted_inference(root, monkeypatch, (work,)):
        async with open_lane_host(root) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Print one")
            waiting = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    isinstance(item.content, InteractionRequestContent)
                    and isinstance(item.content.request, ApprovalRequest)
                    for item in state.communication.messages
                ),
                what="the approval card",
            )
            step = waiting.runs[-1].step_ids[-1]
        async with open_lane_host(root) as host:
            await host_server_state(host.app).services.runtime.snapshot(
                ContextId(context)
            )
            recovered = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.step(step).terminal is not None,
                what="recovery of the interrupted call",
            )
        terminal = recovered.step(step).terminal
        assert terminal is not None and terminal.interruption is not None
        assert terminal.interruption.execution.code_began
