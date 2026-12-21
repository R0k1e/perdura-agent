"""An input that arrives while the model answers another one gets its own answer."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.streaming_origin import StreamingOrigin
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.delegation import DELEGATION_SETTLED
from perdura.kernel.context.state import ContextState
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


def _idle(state: ContextState) -> bool:
    return bool(state.code_runs.admissions) and all(
        admission.lifecycle is not None
        and admission.lifecycle.phase is not InferencePhase.QUEUED
        for admission in state.code_runs.admissions
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The programs quote the streaming fixture URL and the recorded Workspace identity as literal data.",
)
async def test_a_delegated_result_is_answered_when_it_arrives_during_an_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with (
        StreamingOrigin() as origin,
        DelegatedWorkInference(
            "Workspace ready.",
            tasks={
                "Check invoice 42": f"await web.download({origin.url('/gated?count=2')!r})\n"
                "await item.complete()"
            },
        ) as inference,
    ):
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            personal = await personal_context_id(host)
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Review invoices",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("invoice-workspace"),
            )
            workspace = str(created.unwrap().context_id)
            await wait_for_context_state(
                server,
                context_id=workspace,
                predicate=_idle,
                what="the workspace to finish opening",
            )
            inference.load(
                (
                    execute_python_turn(
                        "Delegate the check.",
                        "from perdura.abi.tool.agent_handle import AgentHandle\n"
                        f"workspace = AgentHandle(context_id={workspace!r})\n"
                        "child = await workspace.delegate('Check ' + 'invoice 42')",
                    ),
                    "I delegated the check.",
                )
            )
            await post_directed_message(host, personal, "Have the invoice checked")
            await wait_for_context_state(
                server,
                context_id=workspace,
                predicate=lambda state: bool(state.code_runs.running),
                what="the workspace to work on the delegated item",
            )
            await wait_for_context_state(
                server,
                context_id=personal,
                predicate=lambda state: bool(state.delegations) and _idle(state),
                what="Personal to be idle after delegating",
            )

            inference.load(["Noted."] * 6)
            inference.hold_first_response()
            await post_directed_message(host, personal, "An unrelated question")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await anyio.to_thread.run_sync(inference.first_response_requested.wait)
            origin.release.set()
            during = await wait_for_context_state(
                server,
                context_id=personal,
                predicate=lambda state: state.delegations[0].outcome is not None,
                what="the delegated result to arrive",
            )
            assert not _idle(during)
            inference.release_first_response()

            def result_answers(state: ContextState) -> int:
                return sum(
                    admission.lifecycle is not None
                    and admission.lifecycle.phase is not InferencePhase.QUEUED
                    and state.inbox.has_frame(
                        state.inbox_id(admission.request_message_id)
                    )
                    and state.inbox.frame(
                        state.inbox_id(admission.request_message_id)
                    ).meta.name
                    == DELEGATION_SETTLED
                    for admission in state.code_runs.admissions
                )

            ended = await wait_for_context_state(
                server,
                context_id=personal,
                predicate=lambda state: _idle(state) and result_answers(state) > 0,
                what="an answer to the delegated result",
            )
            assert result_answers(ended) == 1
            assert (
                sum(
                    str(DELEGATION_SETTLED) in str(payload)
                    for payload in inference.received_payloads
                )
                >= 1
            )
