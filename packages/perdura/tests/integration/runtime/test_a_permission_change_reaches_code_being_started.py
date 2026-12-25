"""Code whose Context's permissions change while it starts runs under the new ones.

The person's change commits while the Host reads what the code may do, or after
that and before its process opens. Each test holds the Host at that point, so
the order does not depend on how fast either one runs.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import (
    permitted_personal_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.marked_process import IS_THE_MARKED_PROCESS, MARK_THIS_PROCESS
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.infra.coderun.code_residency import ContextCodeRuntimeFactory
from perdura.infra.inbox.scheduler import ExecuteCodeRun
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSubmission
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.now import ContextNow

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


async def test_code_starts_under_permissions_changed_while_its_process_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_process = ContextCodeRuntimeFactory.__call__
    opened: list[CurrentFilePolicy] = []

    async with scripted_inference(
        tmp_path, monkeypatch, (code_tool_turn("Add.", "1 + 1"), "Two.")
    ):
        async with open_lane_host(tmp_path) as host:

            @asynccontextmanager
            async def change_then_open(
                self: ContextCodeRuntimeFactory,
                first_submission: CodeRunSubmission,
                *,
                file_policy: CurrentFilePolicy,
            ) -> AsyncIterator[ExecuteCodeRun]:
                opened.append(file_policy)
                if len(opened) == 1:
                    await permitted_personal_context(host)
                async with open_process(
                    self, first_submission, file_policy=file_policy
                ) as execute:
                    yield execute

            monkeypatch.setattr(ContextCodeRuntimeFactory, "__call__", change_then_open)
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Add one and one")
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: bool(state.code_run_ends),
                what="the code to end",
            )
    (code_run,) = settled.code_run_ends
    assert code_run.outcome is CodeRunOutcome.SUCCEEDED, code_run.detail
    assert code_run.value_excerpt == "2"
    before, after = opened
    assert before != after


async def test_code_keeps_its_process_when_permissions_change_while_they_are_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_policy = ContextRuntimeQueries.runtime_file_policy
    changed: list[str] = []

    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn("Keep a process.", MARK_THIS_PROCESS),
            "Kept.",
            code_tool_turn("Compare.", IS_THE_MARKED_PROCESS),
            "Compared.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:

            async def change_then_read(
                self: ContextRuntimeQueries, now: ContextNow
            ) -> CurrentFilePolicy:
                here = now.record.context_id
                if (
                    not changed
                    and (await view_context(server.services.runtime, here)).running_code
                ):
                    changed.append(str(here))
                    await permitted_personal_context(host)
                return await read_policy(self, now)

            server = host_server_state(host.app)
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Keep a process")
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(state.code_run_ends) and parked(state),
                what="the first code to leave its process idle",
            )
            monkeypatch.setattr(
                ContextRuntimeQueries, "runtime_file_policy", change_then_read
            )
            await post_directed_message(host, context, "Compare the process")
            settled = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.code_run_ends) == 2,
                what="the second code to end",
            )
    assert changed == [context]
    code_run = settled.code_run_ends[-1]
    assert code_run.outcome is CodeRunOutcome.SUCCEEDED, code_run.detail
    assert code_run.value_excerpt == "True"
