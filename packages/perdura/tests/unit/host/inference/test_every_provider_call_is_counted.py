"""Every provider call an inference request made reaches its recorded outcome.

The provider bills each call, so a call the retry wrapper retried, a call it
stopped after, and a completion a Step rejected all keep what the provider
measured; a failure raised without calling the provider says so
(FAILED-USAGE-002/003/004).
"""

from __future__ import annotations

from collections.abc import Sequence

import pytest
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneNamespaceObservation,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.provider import (
    LLMMessage,
    ModelCompletion,
    ModelToolCall,
    ProviderAttempt,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    UsageMetrics,
)
from perdura.abi.plugin.provider_stream_liveness import (
    ProviderRequestStopped,
    ProviderStop,
    bind_provider_stop,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.config.experiment import RetryConfig
from perdura.infra.runtime.execution.step_decision_provider import (
    LiveStepInputProvider,
)
from perdura.infra.runtime.inference.retry import RetryWrappedLLMService
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)
from returns.result import Failure, Result, Success

_MEASURED = UsageMetrics(input_tokens=10, output_tokens=5, total_tokens=15)


def _transport_failure() -> ProviderError:
    return ProviderError(
        category=ProviderErrorCategory.TRANSPORT,
        code=ProviderErrorCode.TRANSPORT_FAILED,
        summary="provider transport failed",
        location="test.provider.complete",
        usage=_MEASURED,
    )


def _completion() -> ModelCompletion:
    return ModelCompletion(
        content="Returning one.",
        usage=_MEASURED,
        finish_reason="tool_calls",
        tool_calls=(
            ModelToolCall(
                call_id="call-1",
                name="execute_python",
                arguments={"code": "return 1"},
            ),
        ),
    )


class _ScriptedProvider:
    def __init__(
        self,
        results: list[Result[ModelCompletion, ProviderError]],
        *,
        stops_at_the_end: ProviderStop | None = None,
    ) -> None:
        self._results = results
        self._stops_at_the_end = stops_at_the_end

    async def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
        model_name: str,
        temperature: float = 0.0,
        request_kwargs: dict[str, object] | None = None,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
    ) -> Result[ModelCompletion, ProviderError]:
        del messages, deadline, stream_idle_timeout_seconds, model_name
        del temperature, request_kwargs
        del context_id, run_id, step_id
        if len(self._results) == 1 and self._stops_at_the_end is not None:
            self._stops_at_the_end.set()
        return self._results.pop(0)


def _retrying(
    results: list[Result[ModelCompletion, ProviderError]],
    *,
    max_attempts: int = 3,
    wait_seconds: float = 0.0,
) -> RetryWrappedLLMService:
    return RetryWrappedLLMService(
        _ScriptedProvider(results),
        RetryConfig(
            max_attempts=max_attempts,
            wait_min=wait_seconds,
            wait_max=wait_seconds,
        ),
    )


_RETRIED_TRANSPORT = ProviderAttempt(
    code=ProviderErrorCode.TRANSPORT_FAILED,
    cause=ProviderErrorCode.TRANSPORT_FAILED.value,
    usage=_MEASURED,
)


@pytest.mark.asyncio
async def test_a_retried_call_rides_on_the_completion_that_followed_it() -> None:
    result = await _retrying(
        [Failure(_transport_failure()), Success(_completion())]
    ).complete((), deadline=create_local_deadline(60.0))

    assert isinstance(result, Success)
    completion = result.unwrap()
    assert completion.usage == _MEASURED
    assert completion.prior_attempts == (_RETRIED_TRANSPORT,)


@pytest.mark.asyncio
async def test_an_exhausted_request_keeps_every_call_it_made() -> None:
    result = await _retrying(
        [Failure(_transport_failure()), Failure(_transport_failure())],
        max_attempts=2,
    ).complete((), deadline=create_local_deadline(60.0))

    assert isinstance(result, Failure)
    error = result.failure()
    assert error.usage == _MEASURED
    assert error.prior_attempts == (_RETRIED_TRANSPORT,)
    assert error.calls() == (_RETRIED_TRANSPORT, _RETRIED_TRANSPORT)


@pytest.mark.asyncio
async def test_a_call_after_a_retry_that_fails_otherwise_keeps_the_retried_one() -> (
    None
):
    rejected = ProviderError(
        category=ProviderErrorCategory.AUTHENTICATION,
        code=ProviderErrorCode.AUTHENTICATION_FAILED,
        summary="credential rejected",
        location="test.provider.complete",
    )

    result = await _retrying(
        [Failure(_transport_failure()), Failure(rejected)]
    ).complete((), deadline=create_local_deadline(60.0))

    assert isinstance(result, Failure)
    error = result.failure()
    assert error.code is ProviderErrorCode.AUTHENTICATION_FAILED
    assert error.usage is None
    assert error.provider_called
    assert error.prior_attempts == (_RETRIED_TRANSPORT,)


@pytest.mark.asyncio
async def test_a_deadline_during_backoff_is_not_a_provider_call() -> None:
    result = await _retrying(
        [Failure(_transport_failure())],
        wait_seconds=30.0,
    ).complete((), deadline=create_local_deadline(1.0))

    assert isinstance(result, Failure)
    error = result.failure()
    assert error.code is ProviderErrorCode.TIMEOUT
    assert not error.provider_called
    assert error.usage is None
    assert error.calls() == (_RETRIED_TRANSPORT,)


def test_a_failure_without_a_provider_call_cannot_carry_usage() -> None:
    with pytest.raises(ValueError, match="requires a provider call"):
        ProviderError(
            category=ProviderErrorCategory.TRANSPORT,
            code=ProviderErrorCode.TIMEOUT,
            summary="deadline expired",
            location="test",
            usage=_MEASURED,
            provider_called=False,
        )


def _execution(mode: StepMode = StepMode.NORMAL) -> CommittedStepExecution:
    return CommittedStepExecution(
        layer=AgentRole.WORKSPACE,
        run=RunRecord(
            permission_goal_epoch=0,
            invocation=RunInvocation(
                context_id=ContextId("context-1"),
                run_id=RunId("run-1"),
                operation_id=OperationId("admit"),
            ),
            responsible_endpoint_id=context_endpoint_id(ContextId("context-1")),
            driver=LlmDriverSpec(model_id="provider/selected", description="Do it."),
            configuration=resolve_context(
                ContextLineage(
                    nodes=(
                        ContextRecord(
                            context_id=ContextId("context-1"),
                            parent_context_id=None,
                            layer=AgentRole.PERSONAL,
                            title="Context",
                            instructions="Run",
                        ),
                    )
                )
            ),
            attempt=AttemptOrdinal(1),
            started_at=OccurredAt(9.5),
            phase=RunPhase.RUNNING,
            system_recovery_ceiling=3,
        ),
        attempt=AttemptOrdinal(1),
        step_id=StepId("step-1"),
        step_index=StepSeq(0),
        step_started_message_id=MessageId("step-started-1"),
        agent_context=AgentContext(
            definition=AgentDefinition(base_instructions=("Do it.",)),
            data_plane=AgentDataPlane(
                context=AgentDataPlaneContext(
                    context_id="context-1", instructions="Run"
                ),
                skills=(),
                timezone_policy=TimezonePolicy(),
            ),
            visible_messages=(),
        ),
        settings=ExecutionSettings(default_model_id="provider/default"),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=8,
            code_context_keep_steps=8,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        mode=mode,
        occurred_at=OccurredAt(1.0),
    )


def _snapshot() -> AgentPromptSnapshot:
    return AgentPromptSnapshot(
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        definition_change_pending=False,
        observation_is_call_result=False,
        current_step_index=None,
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_visible_messages=(),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        dashboard_assembly=None,
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content="system",
        context_prefix=ContextPrefix(
            sections=(
                {
                    "kind": "task",
                    "title": "Task",
                    "body": "{}",
                    "placement": "definition",
                },
            ),
        ),
        retained_turns=(),
        current_mailbox_content="do it",
        current_inbox_message_ids=(),
        timezone_policy=TimezonePolicy(),
    )


class _StepLlm:
    def __init__(self, result: Result[ModelCompletion, ProviderError]) -> None:
        self._result = result

    async def prepare(self, model_id: str) -> None:
        del model_id

    async def complete(
        self,
        *,
        deadline: LocalDeadline,
        model_id: str,
        snapshot: AgentPromptSnapshot,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
    ) -> Result[ModelCompletion, ProviderError]:
        del deadline, model_id, snapshot, context_id, run_id, step_id
        return self._result


@pytest.mark.anyio
async def test_a_recorded_provider_failure_keeps_its_calls_as_typed_fields() -> None:
    provider_failure = _transport_failure().model_copy(
        update={
            "context": {"provider": "openai", "retry_exhausted": True},
            "prior_attempts": (_RETRIED_TRANSPORT,),
        }
    )
    unmeasured_failure = provider_failure.model_copy(
        update={"usage": None, "prior_attempts": ()}
    )

    recorded = await LiveStepInputProvider(
        llm=_StepLlm(Failure(provider_failure))
    ).produce(_execution(), _snapshot(), create_local_deadline(60.0))
    unmeasured = await LiveStepInputProvider(
        llm=_StepLlm(Failure(unmeasured_failure))
    ).produce(_execution(), _snapshot(), create_local_deadline(60.0))

    assert isinstance(recorded, Failure)
    assert isinstance(unmeasured, Failure)
    error = recorded.failure()
    assert error.usage == _MEASURED
    assert error.prior_attempts == (_RETRIED_TRANSPORT,)
    assert error.provider_called
    # Usage is a typed fact, never part of the diagnostic details.
    assert error.details == unmeasured.failure().details


@pytest.mark.anyio
async def test_a_rejected_completion_keeps_what_the_provider_billed_for_it() -> None:
    prose = ModelCompletion(
        content="Summarised without a call.",
        usage=_MEASURED,
        finish_reason="content_filter",
        prior_attempts=(_RETRIED_TRANSPORT,),
    )

    result = await LiveStepInputProvider(llm=_StepLlm(Success(prose))).produce(
        _execution(mode=StepMode.MAINTENANCE),
        _snapshot(),
        create_local_deadline(60.0),
    )

    assert isinstance(result, Failure)
    error = result.failure()
    assert error.usage == _MEASURED
    assert error.prior_attempts == (_RETRIED_TRANSPORT,)
    assert error.provider_called


@pytest.mark.anyio
async def test_a_step_that_selected_no_model_made_no_provider_call() -> None:
    execution = _execution()
    unselected = execution.model_copy(
        update={
            "run": execution.run.model_copy(
                update={"driver": LlmDriverSpec(description="Do it.")}
            ),
            "settings": ExecutionSettings(),
        }
    )

    result = await LiveStepInputProvider(llm=_StepLlm(Success(_completion()))).produce(
        unselected, _snapshot(), create_local_deadline(60.0)
    )

    assert isinstance(result, Failure)
    assert not result.failure().provider_called
    assert result.failure().usage is None


@pytest.mark.asyncio
async def test_a_stopped_request_keeps_the_calls_it_made() -> None:
    stop = ProviderStop()

    service = RetryWrappedLLMService(
        _ScriptedProvider(
            [Failure(_transport_failure()), Failure(_transport_failure())],
            stops_at_the_end=stop,
        ),
        RetryConfig(max_attempts=3, wait_min=0.0, wait_max=0.0),
    )

    with bind_provider_stop(stop), pytest.raises(ProviderRequestStopped) as stopped:
        await service.complete((), deadline=create_local_deadline(60.0))

    assert stopped.value.calls == (_RETRIED_TRANSPORT, _RETRIED_TRANSPORT)
