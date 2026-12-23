"""Archiving a Workspace whose code process is still resident closes it.

The code of a Workspace has ended, and its execution loop is about to release
the sessions no handle refers to when the Workspace begins closing. The close
releases the Context's sessions itself, so the loop settles and the archive
completes instead of faulting the execution on a closing Context's File
permissions.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import permitted_workspace_context, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle as KernelContextLifecycle
from perdura.bootstrap.context_code_residency import ContextCodeRuntimeFactory
from perdura.infra.runtime.context_execution import (
    ExecuteCodeRun,
    SettleCodeRunCallback,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import (
    ContextLifecycle,
    IdempotencyKey,
    PublicWorkspaceArchiveRequest,
)
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


async def test_archiving_while_idle_sessions_are_reconciled_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    reconciling = anyio.Event()
    closing = anyio.Event()
    reconciled = anyio.Event()
    refused: list[BaseException] = []
    open_residency = ContextCodeRuntimeFactory.__call__

    class _HeldFirstReconcile:
        """The resident process, whose first idle reconcile waits for the close."""

        def __init__(self, execute: ExecuteCodeRun) -> None:
            self._execute = execute

        def __getattr__(self, name: str) -> object:
            return getattr(self._execute, name)

        async def __call__(
            self,
            submission: CodeRunSubmission,
            claim: CodeRunClaim,
            settle: SettleCodeRunCallback,
        ) -> CodeRunSettlement:
            return await self._execute(submission, claim, settle)

        async def reconcile_sessions(self) -> None:
            if reconciling.is_set():
                await self._execute.reconcile_sessions()
                return
            reconciling.set()
            await closing.wait()
            try:
                await self._execute.reconcile_sessions()
            except BaseException as error:
                refused.append(error)
                raise
            finally:
                reconciled.set()

    @asynccontextmanager
    async def held_residency(
        self: ContextCodeRuntimeFactory,
        submission: CodeRunSubmission,
        file_policy: CurrentFilePolicy,
    ) -> AsyncIterator[_HeldFirstReconcile]:
        async with open_residency(self, submission, file_policy=file_policy) as execute:
            yield _HeldFirstReconcile(execute)

    monkeypatch.setattr(ContextCodeRuntimeFactory, "__call__", held_residency)
    turns = [code_tool_turn("Finish.", "'finished'"), "Finished."]
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            state = host_server_state(host.app)
            await post_directed_message(host, workspace, "Finish the work.")
            await wait_for_context_state(
                state,
                context_id=workspace,
                predicate=lambda current: any(
                    code.outcome is CodeRunOutcome.SUCCEEDED
                    for code in current.code_runs.settled
                ),
                what="the code to finish",
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await reconciling.wait()
            lifecycle = await host.sdk.workspaces.lifecycle(SdkContextId(workspace))
            assert isinstance(lifecycle, Success), lifecycle
            archived: list[object] = []

            async def archive() -> None:
                archived.append(
                    await host.sdk.workspaces.archive(
                        SdkContextId(workspace),
                        PublicWorkspaceArchiveRequest(
                            expected_revision=lifecycle.unwrap().revision
                        ),
                        wait_for_archived=True,
                        idempotency_key=IdempotencyKey(f"close:{workspace}"),
                    )
                )

            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                async with anyio.create_task_group() as group:
                    group.start_soon(archive)
                    await wait_for_context_state(
                        state,
                        context_id=workspace,
                        predicate=lambda current: current.record.lifecycle
                        is not KernelContextLifecycle.OPEN,
                        what="the Workspace to begin closing",
                    )
                    closing.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await reconciled.wait()
            # The loop did not fault on the closing Context.
            assert not refused, refused
            (closed,) = archived
            assert isinstance(closed, Success), closed
            assert closed.unwrap().lifecycle is ContextLifecycle.CLOSED
            assert host.liveness.alive, host.liveness.failure
