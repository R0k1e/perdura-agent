"""A Run ended by a system failure reads failed, with its cause.

A child whose provider refuses its request fails for a system reason: its
latest Run reads failed with a system-terminal origin, and the workspace that
started it is not reclaimed with that failed helper in it. A sandbox lost
under a CodeRun is not such an end: the next CodeRun runs in a new sandbox
and the work goes on to its outcome.
"""

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, wait_for_store_outcome
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.provider_usage import ProviderErrorCode
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_PROVIDER_REJECTS_THE_REQUEST = 401


async def _create(host: LaneHost, key: str) -> ContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Finish the task once",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    return ContextId(str(created.unwrap().context_id))


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider programs create one child Agent and return; none launches a process nor acquires dependencies.",
)
@pytest.mark.anyio
async def test_a_child_failed_by_its_provider_reads_failed_with_its_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "system-failed-child"
    async with scripted_inference(
        root,
        monkeypatch,
        (
            execute_python_turn(
                "Start a helper and finish.",
                'await agents.create("Answer once.")\n' + return_expression("True"),
            ),
            _PROVIDER_REJECTS_THE_REQUEST,
        ),
    ):
        async with open_lane_host(root) as host:
            workspace_id = await _create(host, "system-failed-child")
            parent = await wait_for_store_outcome(host.store_root, workspace_id)
            assert parent.status is RunOutcomeStatus.RETURNED, parent.error
            server = host_server_state(host.app)
            (helper_id,) = [
                entry.intent.context_id
                for entry in server.services.runtime.state.contexts.entries
                if entry.intent.parent_context_id == workspace_id
            ]
            child = await wait_for_store_outcome(host.store_root, helper_id)
            assert child.status is RunOutcomeStatus.FAILED, child
            assert child.error, child
            failure = inference_read_facts(child.state)[-1].error
            assert failure is not None and failure.model_failure is not None, failure
            assert failure.model_failure.code is ProviderErrorCode.AUTHENTICATION_FAILED
            # Failed work stays: the returned workspace is not reclaimed with its
            # failed helper in it.
            for context_id in (workspace_id, helper_id):
                current = server.services.runtime.resident_state(context_id)
                assert current.record.lifecycle is ContextLifecycle.OPEN, current.record


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider programs kill their own sandbox once and then return a literal; none launches a process nor acquires dependencies.",
)
@pytest.mark.anyio
async def test_a_recoverable_sandbox_failure_does_not_end_the_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "recovered-sandbox"
    death = execute_python_turn(
        "Lose the sandbox.",
        "import os\nimport signal\nos.kill(os.getpid(), signal.SIGKILL)",
    )
    async with scripted_inference(
        root,
        monkeypatch,
        (
            death,
            execute_python_turn(
                "Answer after recovery.",
                return_expression('{"answer": 42}'),
            ),
        ),
    ):
        async with open_lane_host(root) as host:
            context_id = await _create(host, "recovered-sandbox")
            outcome = await wait_for_store_outcome(host.store_root, context_id)
            assert outcome.status is RunOutcomeStatus.RETURNED, outcome.error
            assert outcome.output == {"answer": 42}, outcome
            lost, recovered = outcome.state.code_runs.settled
            assert lost.outcome is CodeRunOutcome.INTERRUPTED, lost
            assert recovered.outcome is CodeRunOutcome.SUCCEEDED, recovered
