"""A failed model request states its category and the provider's own words.

The scripted provider refuses a request with a status and a JSON error body,
as a provider's API does. The failed inference states that body to the Agent
as the masked full text, and the completion report keeps the failure class
sentence. A context overflow fails nothing: Maintenance runs, naming the
refusal as its cause, and the refused input goes on.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    SCRIPTED_PROVIDER_API_KEY,
    ProviderRefusal,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    written_report_return,
)
from helpers.recorded_run import RecordedRun, run_and_record
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.provider import ProviderErrorCategory, ProviderErrorCode
from perdura.abi.plugin.upstream_error import CREDENTIAL_MASK
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [
    pytest.mark.xdist_group("provider-failure-states-its-cause"),
    pytest.mark.contract_family("runtime.provider"),
]

_REFUSED_MESSAGE = (
    f"Unsupported parameter: 'reasoning' for key {SCRIPTED_PROVIDER_API_KEY}. "
    + "x" * 5_000
)
_REFUSAL = ProviderRefusal(
    status=400,
    body={
        "error": {
            "message": _REFUSED_MESSAGE,
            "type": "invalid_request_error",
            "param": "reasoning",
            "code": "unsupported_parameter",
        }
    },
)
_OVERFLOW_MESSAGE = (
    "This model's maximum context length is 200000 tokens. However, your "
    "messages resulted in 231456 tokens."
)
_OVERFLOW = ProviderRefusal(
    status=400,
    body={
        "error": {
            "message": _OVERFLOW_MESSAGE,
            "type": "invalid_request_error",
            "code": "context_length_exceeded",
        }
    },
)
_MAINTENANCE = "This inference is Maintenance"
_REFUSED_FOR_SIZE = "the model provider refused the request for its size"
_CONTINUED = "You were working on this input when your context became full."


def _failed_inference(run: RecordedRun, code: ProviderErrorCode) -> RunFailure:
    (failure,) = (
        fact.error
        for fact in inference_read_facts(run.state)
        if fact.phase is RunPhase.FAILED
        and fact.error is not None
        and fact.error.model_failure is not None
        and fact.error.model_failure.code is code
    )
    assert failure is not None
    return failure


@pytest.mark.anyio
async def test_a_refused_request_states_the_providers_error_and_keeps_the_run_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (_REFUSAL,),
        task="ask a provider that refuses the request",
    )

    assert run.result.status is RunOutcomeStatus.FAILED
    failure = _failed_inference(run, ProviderErrorCode.INVALID_CONFIGURATION)
    model_failure = failure.model_failure
    assert model_failure is not None
    assert model_failure.category is ProviderErrorCategory.CONFIGURATION
    assert model_failure.status == _REFUSAL.status
    expected_message = _REFUSED_MESSAGE.replace(
        SCRIPTED_PROVIDER_API_KEY, CREDENTIAL_MASK
    )
    assert len(expected_message) > 2_000
    assert model_failure.upstream is not None
    assert expected_message in str(model_failure.upstream)
    assert SCRIPTED_PROVIDER_API_KEY not in str(model_failure.upstream)
    assert expected_message in failure.agent_sentence
    assert ProviderErrorCode.INVALID_CONFIGURATION.value in failure.agent_sentence
    # The completion holds the class sentence; the provider's words are stated
    # beside it, to the Agent and a parent only.
    assert run.result.error is not None
    assert run.result.error == failure.developer.summary
    assert failure.agent_sentence != failure.developer.summary
    # The refused request ran no code.
    assert run.state.code_runs.records == ()


class _MaintainingServer(QueuedInferenceServer):
    """A scripted model that ends every Maintenance inference at once."""

    def __init__(self, responses: tuple[ScriptedTurn, ...]) -> None:
        super().__init__(responses)
        self.maintenance_inputs: list[str] = []

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if _MAINTENANCE in _input(request.payload):
            self.maintenance_inputs.append(_input(request.payload))
            return "Maintained."
        return super()._answer_outside_the_script(request)


def _input(payload: object) -> str:
    """The input section of the request's volatile message."""

    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    texts = [str(message.get("content")) for message in messages]
    volatile = next((text for text in reversed(texts) if "[Input]" in text), "")
    return volatile[volatile.rfind("[Input]") :] if volatile else ""


_PRINT = execute_python_turn("Printing one line.", 'print("a line of progress")')

_CONTINUE_AFTER_OVERFLOW = execute_python_turn(
    "Continue after the refused request.",
    'report = {"continued": True}\n' + written_report_return(),
)


def _continued(state: ContextState, inference: _MaintainingServer) -> bool:
    """Whether the work's last turn was sent and every inference since ended."""
    facts = inference_read_facts(state)
    return (
        inference.all_scripted_responses_sent.is_set()
        and bool(facts)
        and facts[-1].phase is RunPhase.SUCCEEDED
        and state.code_runs.active_inference() is None
        and not state.code_runs.pending
    )


@pytest.mark.anyio
async def test_an_overflow_states_its_cause_and_lets_the_context_continue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A context overflow enters Maintenance and the work goes on."""

    root = tmp_path / "instance"
    task = "continue after a provider context overflow"
    with _MaintainingServer((_PRINT, _OVERFLOW, _CONTINUE_AFTER_OVERFLOW)) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions=task,
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("overflow-continues"),
            )
            assert isinstance(created, Success), created
            context_id = ContextId(created.unwrap().context_id)
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context_id),
                predicate=lambda current: _continued(current, inference),
                what="the work to continue after Maintenance",
            )
            report = await host.read(
                read_written_json_object, context_id, context="overflow report"
            )

    assert report == {"continued": True}
    # The refusal is no failure: Maintenance runs and names its cause, and the
    # refused input goes on from what its code already did.
    facts = inference_read_facts(state)
    assert {fact.phase for fact in facts} == {RunPhase.SUCCEEDED}, facts
    (maintenance,) = inference.maintenance_inputs
    assert _REFUSED_FOR_SIZE in maintenance, maintenance
    continued = [
        text
        for text in map(_input, inference.received_payloads)
        if _CONTINUED in text and _MAINTENANCE not in text
    ]
    assert continued, inference.received_payloads
