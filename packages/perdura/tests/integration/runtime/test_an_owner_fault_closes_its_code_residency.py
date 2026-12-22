"""An owner that fails in a command outside its execution stops that execution.

A Workspace runs code while its store starts refusing commits. A command
submitted from outside the Context's execution loop faults the owner. The
loop learns it: the Context's code residency closes, the Context reads
unavailable with its cause, and the Personal Context still answers.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from time import time

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.bootstrap.context_code_residency import ContextCodeRuntimeFactory
from perdura.infra.persistence.context.layout import (
    context_store_path,
    context_workspace_root,
)
from perdura.infra.runtime.context_execution import ExecuteCodeRun
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.context.code_run_definitions import (
    CANCEL_CODE_RUN,
    CancelCodeRun,
    CodeRunCancelRequested,
)
from perdura.kernel.context.code_run_state import CodeRunSubmission
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_WAIT_FOR_RELEASE = (
    "import asyncio\n"
    "from pathlib import Path\n"
    "while not Path('release').exists():\n"
    "    await asyncio.sleep(0.05)\n"
    "'released'"
)


async def _row(host: LaneHost, context_id: str) -> dict[str, object]:
    directory = await host.http.get("/ui-api/v1/workspaces")
    assert directory.status_code == 200, directory.text
    (row,) = (
        item for item in directory.json()["items"] if item["context_id"] == context_id
    )
    return row


async def test_an_owner_fault_outside_the_loop_closes_its_code_residency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    opened: list[ContextId] = []
    entered = anyio.Event()
    closed = anyio.Event()
    open_residency = ContextCodeRuntimeFactory.__call__

    @asynccontextmanager
    async def observed_residency(
        self: ContextCodeRuntimeFactory,
        submission: CodeRunSubmission,
        file_policy: CurrentFilePolicy,
    ) -> AsyncIterator[ExecuteCodeRun]:
        opened.append(submission.context_id)
        try:
            async with open_residency(
                self, submission, file_policy=file_policy
            ) as execute:
                entered.set()
                yield execute
        finally:
            closed.set()

    monkeypatch.setattr(ContextCodeRuntimeFactory, "__call__", observed_residency)
    turns = [code_tool_turn("Wait.", _WAIT_FOR_RELEASE), *(["Noted."] * 4)]
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            personal = await personal_context_id(host)
            owner = ContextId(workspace)
            runtime = host_server_state(host.app).services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            await post_directed_message(host, workspace, "Wait for the release")
            running = await wait_for_context_state(
                host_server_state(host.app),
                context_id=workspace,
                predicate=lambda state: bool(state.code_runs.running),
                what="the code to run",
            )
            (claim,) = running.code_runs.running
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await entered.wait()
            with sqlite_transaction(context_store_path(root, owner)) as connection:
                connection.execute(
                    "CREATE TRIGGER reject_actor_state_root BEFORE UPDATE ON "
                    "actor_state_root BEGIN SELECT RAISE(ABORT, "
                    "'injected owner commit failure'); END"
                )
            # A command from outside the Context's execution faults its owner.
            with pytest.raises(ActorFaultedError):
                await runtime.commands.submit(
                    owner,
                    Command(
                        command_id=CommandId("cancel-from-outside"),
                        name=CANCEL_CODE_RUN,
                        data=CancelCodeRun(
                            cancellation=CodeRunCancelRequested(
                                code_run_id=claim.code_run_id,
                                context_id=owner,
                                reason="The owner faults before this commits.",
                            ),
                            message_id=MessageId("cancel-from-outside"),
                            occurred_at=OccurredAt(time()),
                            source=RuntimeMessageSource(
                                kind=MessageSourceKind.RUNTIME,
                                content_authority=MessageAuthority.RUNTIME,
                                component_id=RuntimeComponentId("test:owner-fault"),
                            ),
                        ),
                    ),
                    deadline=actor_test_deadline(),
                )
            # The execution closes the Context's code residency.
            (context_workspace_root(root, owner) / "release").touch()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await closed.wait()
            assert opened == [owner]
            assert host.liveness.alive, host.liveness.failure

            await converse(host, personal, "Still there?")
            row = await _row(host, workspace)
            assert row["availability"] == "unavailable"
            assert row["unavailable_cause"] == "owner_failed"
            refused = await host.http.get(f"/ui-api/v1/contexts/{workspace}")
            assert refused.status_code == 503, refused.text
            assert refused.json()["detail"]["detail"]["cause"] == "owner_failed"
            assert host.liveness.alive, host.liveness.failure
