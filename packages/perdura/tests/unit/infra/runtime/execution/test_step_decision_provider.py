from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from helpers.mock_provider import execute_python_completion
from helpers.python_values import python_value_ref
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import SyscallErrorCategory
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneNamespaceObservation,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.message import Message, MessageMeta
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.ownership import (
    INSTANCE_CONFIGURATION_CHAIN,
    ContributionOwnerChain,
)
from perdura.abi.plugin.provider import (
    PROMPT_SESSION_ID_KEY,
    CostBasis,
    ModelCompletion,
    ModelReasoningContinuity,
    ModelToolCall,
    NativeToolChoicePolicy,
    ProviderAttempt,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    UsageMetrics,
    derive_prompt_session_id,
)
from perdura.abi.plugin.upstream_error import UPSTREAM_ERROR_KEY, upstream_error_text
from perdura.abi.tool.availability import AgentRole
from perdura.infra.runtime.execution.step_decision_provider import (
    LiveStepInputProvider,
    RegistryCodeInference,
    RegistryStepLlm,
    is_missing_native_tool_call,
    is_output_limit_stop,
)
from perdura.kernel.context.code_run_definitions import (
    CodeRunSubmitted,
    RecordInferenceReply,
    SubmitCodeRun,
)
from perdura.kernel.context.goal import ContextGoalSignature
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    AgentProviderMessage,
    AgentProviderRole,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistoryCompactionRequest,
    CodeHistorySourceRange,
    CompactablePrefixMode,
)
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.execution.usage import total_usage
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, PositionedMessage
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SchemaVersion,
    StepId,
    StepSeq,
)
from returns.result import Failure, Result, Success


def _native_completion(
    *, summary: str = "", code: str = "result = 1"
) -> ModelCompletion:
    return ModelCompletion(
        content=summary,
        finish_reason="tool_calls",
        usage=UsageMetrics(),
        tool_calls=(
            ModelToolCall(
                call_id="call-test",
                name="execute_python",
                arguments={"code": code},
            ),
        ),
    )


@pytest.mark.anyio
async def test_to_llm_message_threads_required_native_reasoning() -> None:
    continuity = ModelReasoningContinuity(
        model_id="deepseek-reasoner",
        items=[{"reasoning_content": "because"}],
    )
    message = AgentProviderMessage(
        role=AgentProviderRole.ASSISTANT,
        content="reasoning done",
        reasoning_continuity=continuity,
    )

    llm_message = (await _provider_messages((message,)))[0]

    assert llm_message["reasoning_continuity"] == continuity


@pytest.mark.anyio
async def test_to_llm_message_crosses_a_replayed_call_and_its_result() -> None:
    """RTC-008: the pair crosses in the OpenAI-chat shape every adapter reads."""

    code = "print('déjà')"
    call = AgentProviderMessage(
        role=AgentProviderRole.ASSISTANT,
        content="",
        tool_calls=_native_completion(code=code).tool_calls,
    )
    result = AgentProviderMessage(
        role=AgentProviderRole.TOOL,
        content="[stdout]\ndéjà",
        tool_call_id="call-test",
    )

    assert (await _provider_messages((call, result)))[0] == {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call-test",
                "type": "function",
                "function": {
                    "name": "execute_python",
                    "arguments": '{"code": "print(\'déjà\')"}',
                },
            }
        ],
    }
    assert (await _provider_messages((call, result)))[1] == {
        "role": "tool",
        "content": "[stdout]\ndéjà",
        "tool_call_id": "call-test",
    }


@dataclass
class _Llm:
    calls: list[tuple[str, AgentPromptSnapshot]] = field(default_factory=list)

    async def prepare(self, model_id: str) -> None:
        del model_id

    async def complete(
        self,
        *,
        deadline,
        model_id: str,
        snapshot: AgentPromptSnapshot,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
    ) -> Result[ModelCompletion, ProviderError]:
        del deadline, context_id, run_id, step_id
        self.calls.append((model_id, snapshot))
        return Success(
            ModelCompletion(
                content="Computing the answer.",
                finish_reason="tool_calls",
                tool_calls=(
                    ModelToolCall(
                        call_id="call-answer",
                        name="execute_python",
                        arguments={"code": "answer = 42"},
                    ),
                ),
                usage=UsageMetrics(
                    input_tokens=4,
                    cached_input_tokens=1,
                    output_tokens=3,
                    total_tokens=7,
                    total_cost=0.25,
                    cost_basis=CostBasis.PRICE_TABLE,
                ),
            )
        )


class _Service:
    request_kwargs: dict[str, object] | None = None

    def __init__(self, response: ModelCompletion | None = None) -> None:
        self.response = response

    async def complete(
        self,
        messages: object,
        **kwargs: object,
    ):
        request_kwargs = kwargs.get("request_kwargs")
        if isinstance(request_kwargs, dict):
            self.request_kwargs = {
                str(key): value for key, value in request_kwargs.items()
            }
        else:
            self.request_kwargs = None
        assert isinstance(messages, list)
        assert len(messages) == 2
        assert messages[0] == {"role": "system", "content": "system"}
        assert messages[1]["role"] == "user"
        content = messages[1]["content"]
        assert isinstance(content, str)
        assert content.endswith("\n\ndo it")
        if self.response is not None:
            return Success(self.response)
        return Success(
            execute_python_completion(
                "Computing the answer.",
                "answer = 42",
                usage=UsageMetrics(),
            )
        )


@dataclass
class _Registry:
    requested: list[str | None] = field(default_factory=list)
    service: _Service | None = None
    response: ModelCompletion | None = None

    async def prepare(
        self, model_name: str | None, *, chain: ContributionOwnerChain
    ) -> _Service:
        return self.get(model_name, chain=chain)

    def get(
        self,
        model_name: str | None,
        *,
        chain: ContributionOwnerChain,
    ) -> _Service:
        del chain
        self.requested.append(model_name)
        self.service = _Service(self.response)
        return self.service

    def invalidate(self) -> None:
        return None


def _execution(
    driver: LlmDriverSpec,
    *,
    mode: StepMode = StepMode.NORMAL,
    code_history_compaction: CodeHistoryCompactionRequest | None = None,
) -> CommittedStepExecution:
    return CommittedStepExecution(
        goal_signature=ContextGoalSignature(arguments=python_value_ref("run-fixture")),
        run=RunRecord(
            permission_goal_epoch=0,
            invocation=RunInvocation(
                context_id=ContextId("context-1"),
                run_id=RunId("run-1"),
                operation_id=OperationId("admit"),
            ),
            responsible_endpoint_id=context_endpoint_id(ContextId("context-1")),
            driver=driver,
            configuration=resolve_context(
                ContextLineage(
                    nodes=(
                        ContextRecord(
                            context_id=ContextId("context-1"),
                            parent_context_id=None,
                            layer=AgentRole.PERSONAL,
                            title="Context",
                            goal="Run",
                        ),
                    )
                )
            ),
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
                context=AgentDataPlaneContext(context_id="context-1", goal="Run"),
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
        code_history_compaction=code_history_compaction,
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


@pytest.mark.anyio
async def test_llm_driver_returns_complete_generation_without_parsing() -> None:
    llm = _Llm()
    provider = LiveStepInputProvider(llm=llm)
    snapshot = _snapshot()

    completion = (
        await provider.produce(
            _execution(
                LlmDriverSpec(model_id="provider/selected", description="Do it.")
            ),
            snapshot,
            create_local_deadline(60.0),
        )
    ).unwrap()

    assert isinstance(completion, ModelCompletion)
    assert completion.content == "Computing the answer."
    assert completion.tool_calls[0].name == "execute_python"
    assert completion.usage.cached_input_tokens == 1


@pytest.mark.anyio
async def test_registry_llm_is_the_only_provider_shape_adapter() -> None:
    registry = _Registry()
    llm = RegistryStepLlm(
        registry,
        context_id=ContextId("job-a"),
        run_id=RunId("run-a"),
        chain=INSTANCE_CONFIGURATION_CHAIN,
    )

    completion = (
        await llm.complete(
            deadline=create_local_deadline(60.0),
            model_id="provider/selected",
            snapshot=_snapshot(),
            context_id=ContextId("job-a"),
            run_id=RunId("run-a"),
            step_id=StepId("request-step"),
        )
    ).unwrap()

    assert completion.content == "Computing the answer."
    assert completion.tool_calls[0].name == "execute_python"
    assert completion.finish_reason == "tool_calls"
    assert registry.service is not None
    assert registry.service.request_kwargs is not None
    assert registry.service.request_kwargs["tools"][0]["name"] == "execute_python"  # type: ignore[index]
    assert (
        registry.service.request_kwargs["native_tool_choice_policy"]
        is NativeToolChoicePolicy.REQUIRED_SINGLE
    )


@pytest.mark.anyio
@pytest.mark.parametrize("submits_code", [False, True])
async def test_code_inference_can_answer_or_submit_without_a_step(
    submits_code: bool,
) -> None:
    owner = ContextId("job-a")
    response = ModelCompletion(
        content="Here is the answer",
        finish_reason="tool_calls" if submits_code else "stop",
        usage=UsageMetrics(),
        tool_calls=(
            (
                ModelToolCall(
                    call_id="native-code", name="code", arguments={"code": "return 42"}
                ),
            )
            if submits_code
            else ()
        ),
    )
    registry = _Registry(response=response)
    submitted: list[SubmitCodeRun | RecordInferenceReply] = []

    class Writer:
        async def submit(
            self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
        ) -> AppendReceipt:
            assert context_id == owner
            assert isinstance(command.data, (SubmitCodeRun, RecordInferenceReply))
            submitted.append(command.data)
            return AppendReceipt(
                first_position=LogPosition(1),
                last_position=LogPosition(1),
                message_ids=(command.data.message_id,),
            )

        async def get_message(
            self, context_id: ContextId, message_id: MessageId
        ) -> PositionedMessage | None:
            assert context_id == owner
            if not submitted:
                return None
            (command,) = submitted
            if command.message_id != message_id:
                return None
            if isinstance(command, SubmitCodeRun):
                name = "code_run.submitted"
                fact = CodeRunSubmitted(
                    **command.submission.model_dump(),
                    provider_completion=command.provider_completion,
                )
            else:
                name = "inference.reply_recorded"
                fact = command.reply
            return (
                LogPosition(1),
                SchemaVersion(1),
                Message(
                    meta=MessageMeta(
                        id=message_id,
                        name=parse_message_name(name),
                        at=command.occurred_at,
                        source=command.source,
                    ),
                    data=fact,
                ),
            )

    writer = Writer()
    inference = RegistryCodeInference(
        registry=registry,
        context_id=owner,
        chain=INSTANCE_CONFIGURATION_CHAIN,
        writer=writer,
        reader=writer,
        clock=lambda: OccurredAt(1.0),
    )
    result = (
        await inference.complete(
            model_id="provider/selected",
            snapshot=_snapshot(),
            inference_id=OperationId("inference-a"),
            goal_revision=2,
            deadline=create_local_deadline(60.0),
            admission_deadline=create_local_deadline(60.0),
            code_deadline=OccurredAt(180.0),
        )
    ).unwrap()
    assert registry.service is not None
    kwargs = registry.service.request_kwargs
    assert kwargs is not None
    tools = kwargs["tools"]
    assert isinstance(tools, list) and tools[0]["name"] == "code"
    assert "native_tool_choice_policy" not in kwargs
    assert kwargs[PROMPT_SESSION_ID_KEY] == derive_prompt_session_id(
        context_id=owner, model_id="provider/selected"
    )
    assert result.completion == response
    (recorded,) = submitted
    if submits_code:
        assert isinstance(recorded, SubmitCodeRun)
        assert result.receipt is not None
        assert result.receipt.message_id == recorded.message_id
        assert recorded.submission.goal_revision == 2
    else:
        assert isinstance(recorded, RecordInferenceReply)
        assert recorded.reply.goal_revision == 2
        assert result.receipt is None
    replay = (
        await inference.complete(
            model_id="provider/selected",
            snapshot=_snapshot(),
            inference_id=OperationId("inference-a"),
            goal_revision=2,
            deadline=create_local_deadline(60.0),
            admission_deadline=create_local_deadline(60.0),
            code_deadline=OccurredAt(200.0),
        )
    ).unwrap()
    assert replay == result
    assert registry.requested == ["provider/selected"]
    assert len(submitted) == 1


async def _step_request_kwargs(
    *, context_id: ContextId, run_id: RunId, model_id: str = "provider/selected"
) -> dict[str, object]:
    """One Step's request kwargs as the Step port hands them to a provider."""

    registry = _Registry()
    llm = RegistryStepLlm(
        registry,
        context_id=context_id,
        run_id=run_id,
        chain=INSTANCE_CONFIGURATION_CHAIN,
    )
    await llm.complete(
        deadline=create_local_deadline(60.0),
        model_id=model_id,
        snapshot=_snapshot(),
        context_id=context_id,
        run_id=run_id,
        step_id=StepId("request-step"),
    )
    assert registry.service is not None
    assert registry.service.request_kwargs is not None
    return registry.service.request_kwargs


@pytest.mark.anyio
async def test_a_step_names_the_conversation_of_its_context_and_model() -> None:
    """The Step port derives one opaque conversation identity from the Context
    and the model: every Run of a Context on one model carries the same value,
    while another model of the same Context, and the same model under another
    Context, each carry their own."""

    first_run = await _step_request_kwargs(
        context_id=ContextId("job-a"), run_id=RunId("task:root")
    )
    later_run = await _step_request_kwargs(
        context_id=ContextId("job-a"), run_id=RunId("task:later")
    )
    other_model = await _step_request_kwargs(
        context_id=ContextId("job-a"),
        run_id=RunId("task:later"),
        model_id="provider/other",
    )
    other_context = await _step_request_kwargs(
        context_id=ContextId("job-b"), run_id=RunId("task:root")
    )

    named = first_run[PROMPT_SESSION_ID_KEY]
    assert named == derive_prompt_session_id(
        context_id=ContextId("job-a"), model_id="provider/selected"
    )
    assert later_run[PROMPT_SESSION_ID_KEY] == named
    assert (
        len(
            {
                named,
                other_model[PROMPT_SESSION_ID_KEY],
                other_context[PROMPT_SESSION_ID_KEY],
            }
        )
        == 3
    )


@pytest.mark.anyio
async def test_step_inference_refuses_another_context_with_the_same_run_id() -> None:
    llm = RegistryStepLlm(
        _Registry(),
        context_id=ContextId("bound"),
        run_id=RunId("same"),
        chain=INSTANCE_CONFIGURATION_CHAIN,
    )
    with pytest.raises(ValueError, match="another Context or Run"):
        await llm.complete(
            deadline=create_local_deadline(60.0),
            model_id="provider/selected",
            snapshot=_snapshot(),
            context_id=ContextId("foreign"),
            run_id=RunId("same"),
            step_id=StepId("step"),
        )


@pytest.mark.anyio
async def test_a_provider_failure_states_its_class_and_what_the_provider_said() -> None:
    raw_upstream = "The server had an error while processing your request."
    stated = upstream_error_text(
        body={"message": raw_upstream, "code": "server_error"},
        text="",
        error_type="APIError",
        credentials=(),
        status=500,
    )

    class _FailedLlm:
        async def prepare(self, model_id: str) -> None:
            del model_id

        async def complete(
            self,
            *,
            deadline,
            model_id: str,
            snapshot: AgentPromptSnapshot,
            context_id: ContextId | None = None,
            run_id: RunId | None = None,
            step_id: StepId | None = None,
        ) -> Result[ModelCompletion, ProviderError]:
            del deadline, model_id, snapshot, context_id, run_id, step_id
            return Failure(
                ProviderError(
                    category=ProviderErrorCategory.CAPACITY,
                    code=ProviderErrorCode.UNAVAILABLE,
                    summary=raw_upstream,
                    location="provider.complete",
                    context={
                        "provider": "openai-codex",
                        "upstream_code": "server_error",
                        "upstream_message": raw_upstream,
                        "retry_exhausted": True,
                        "retry_attempts": 3,
                        UPSTREAM_ERROR_KEY: stated.as_details(),
                    },
                )
            )

    result = await LiveStepInputProvider(llm=_FailedLlm()).produce(
        _execution(LlmDriverSpec(model_id="gpt-5.6-sol", description="Do it.")),
        _snapshot(),
        create_local_deadline(60.0),
    )

    assert isinstance(result, Failure)
    error = result.failure()
    assert error.category is SyscallErrorCategory.EXTERNAL
    assert error.code == ProviderErrorCode.UNAVAILABLE.value
    # The class sentence quotes nothing; the statement to the Agent names the
    # classification, the attempts and what the provider said.
    assert error.agent_sentence != error.developer.summary
    assert stated.as_sentence() in error.agent_sentence
    assert ProviderErrorCode.UNAVAILABLE.value in error.agent_sentence
    assert ProviderErrorCategory.CAPACITY.value in error.agent_sentence
    assert "3" in error.agent_sentence
    assert error.details == {
        "provider": "openai-codex",
        "model": "gpt-5.6-sol",
        "upstream_code": "server_error",
        "upstream_message": raw_upstream,
        "retry_exhausted": True,
        "retry_attempts": 3,
        UPSTREAM_ERROR_KEY: stated.as_details(),
        "provider_category": "capacity",
        "provider_code": "unavailable",
        "provider_location": "provider.complete",
    }


@dataclass
class _ProseLlm:
    """Answers every Step with text and no native tool call."""

    content: str = "The requested work is complete."
    finish_reason: str = "stop"
    calls: int = 0

    async def prepare(self, model_id: str) -> None:
        del model_id

    async def complete(
        self,
        *,
        deadline,
        model_id: str,
        snapshot: AgentPromptSnapshot,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
        appended_messages: tuple[AgentProviderMessage, ...] = (),
    ) -> Result[ModelCompletion, ProviderError]:
        del deadline, model_id, snapshot, context_id, run_id, step_id, appended_messages
        self.calls += 1
        return Success(
            ModelCompletion(
                content=self.content,
                finish_reason=self.finish_reason,
                usage=UsageMetrics(input_tokens=3, output_tokens=2),
            )
        )


@pytest.mark.anyio
async def test_a_normal_reply_without_a_call_is_returned_for_recording() -> None:
    """REPLY-PARK-001: the reply is the Step's decision, not a failure."""

    llm = _ProseLlm(content="  Still nothing new. Parking until next wake.\n")
    result = await LiveStepInputProvider(llm=llm).produce(
        _execution(LlmDriverSpec(model_id="provider/selected", description="Do it.")),
        _snapshot(),
        create_local_deadline(60.0),
    )

    assert isinstance(result, Failure)
    assert len(result.failure().prior_attempts) == 2


_MISSING_CALL_CASES = [
    pytest.param(
        StepMode.NORMAL,
        "   \n",
        "content_filter",
        id="normal-with-no-visible-text",
    ),
    pytest.param(
        StepMode.MAINTENANCE,
        "Done tidying.",
        "content_filter",
        id="maintenance-with-text",
    ),
    pytest.param(
        StepMode.MAINTENANCE,
        "Done tidying.",
        "steered",
        id="steered",
    ),
    pytest.param(
        StepMode.MAINTENANCE,
        "Done tidying.",
        "server_error",
        id="server-error",
    ),
]


@pytest.mark.anyio
@pytest.mark.parametrize(("mode", "content", "finish_reason"), _MISSING_CALL_CASES)
async def test_a_missing_call_is_a_non_retryable_protocol_failure(
    mode: StepMode,
    content: str,
    finish_reason: str,
) -> None:
    """REPLY-PARK-007: only a NORMAL reply with text parks.

    These finish reasons are not continued inside the decision, so a missing
    call is still the one protocol failure.
    """

    llm = _ProseLlm(content=content, finish_reason=finish_reason)
    result = await LiveStepInputProvider(llm=llm).produce(
        _execution(
            LlmDriverSpec(model_id="provider/selected", description="Do it."),
            mode=mode,
        ),
        _snapshot(),
        create_local_deadline(60.0),
    )

    assert isinstance(result, Failure)
    error = result.failure()
    assert error.code == ProviderErrorCode.INVALID_RESPONSE.value
    assert is_missing_native_tool_call(error)


_EXCERPT_BOUND = 1024


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("content", "expected_excerpt"),
    [
        pytest.param(
            "a" * _EXCERPT_BOUND + "b" * 476,
            "a" * _EXCERPT_BOUND,
            id="longer-than-the-bound-is-truncated",
        ),
        pytest.param(
            "Only prose, no call.", "Only prose, no call.", id="shorter-is-whole"
        ),
    ],
)
async def test_a_rejected_completion_retains_a_bounded_excerpt(
    content: str,
    expected_excerpt: str,
) -> None:
    """REJECTED-TEXT-IS-RETAINED-BOUNDED."""

    result = await LiveStepInputProvider(
        llm=_ProseLlm(content=content, finish_reason="content_filter")
    ).produce(
        _execution(
            LlmDriverSpec(model_id="provider/selected", description="Do it."),
            mode=StepMode.MAINTENANCE,
        ),
        _snapshot(),
        create_local_deadline(60.0),
    )

    assert isinstance(result, Failure)
    error = result.failure()
    assert is_missing_native_tool_call(error)
    assert error.details["content_excerpt"] == expected_excerpt
    assert error.details["content_characters"] == len(content)


@pytest.mark.anyio
async def test_native_completion_always_missing_a_summary_is_accepted_on_first_attempt() -> (
    None
):
    """A forced tool_choice request never carries accompanying text on the
    Anthropic Messages API (live-verified this session): even an LLM that
    always omits the summary must be accepted immediately, not retried
    toward a shape it can never produce."""

    @dataclass
    class _AlwaysMissingSummaryLlm:
        calls: int = 0

        async def prepare(self, model_id: str) -> None:
            del model_id

        async def complete(
            self,
            *,
            deadline,
            model_id: str,
            snapshot: AgentPromptSnapshot,
            context_id: ContextId | None = None,
            run_id: RunId | None = None,
            step_id: StepId | None = None,
        ) -> Result[ModelCompletion, ProviderError]:
            del deadline, model_id, snapshot, context_id, run_id, step_id
            self.calls += 1
            return Success(_native_completion())

    llm = _AlwaysMissingSummaryLlm()
    provider = LiveStepInputProvider(llm=llm)

    result = await provider.produce(
        _execution(LlmDriverSpec(model_id="provider/selected", description="Do it.")),
        _snapshot(),
        create_local_deadline(60.0),
    )

    completion = result.unwrap()
    assert completion.content == ""


@pytest.mark.anyio
async def test_compression_completion_is_never_retried_for_a_missing_summary() -> None:
    """A COMPRESSION Step's completion legitimately carries no summary; the
    acceptance retry must not fire even once for it."""

    @dataclass
    class _CompressionLlm:
        calls: int = 0

        async def prepare(self, model_id: str) -> None:
            del model_id

        async def complete(
            self,
            *,
            deadline,
            model_id: str,
            snapshot: AgentPromptSnapshot,
            context_id: ContextId | None = None,
            run_id: RunId | None = None,
            step_id: StepId | None = None,
        ) -> Result[ModelCompletion, ProviderError]:
            del deadline, model_id, snapshot, context_id, run_id, step_id
            self.calls += 1
            return Success(
                ModelCompletion(
                    **_native_completion(
                        code="compressed_code_history = 'done'"
                    ).model_dump(),
                )
            )

    llm = _CompressionLlm()
    provider = LiveStepInputProvider(llm=llm)
    execution = _execution(
        LlmDriverSpec(model_id="provider/selected", description="Do it."),
        mode=StepMode.COMPRESSION,
        code_history_compaction=CodeHistoryCompactionRequest(
            plan=CodeHistoryCompactionPlan(
                mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
                source_characters=0,
                source_step_range=CodeHistorySourceRange(
                    start_step_index=StepSeq(0), end_step_index=StepSeq(0)
                ),
                keep_steps=0,
            ),
            source_text="prior code history",
        ),
    )

    result = await provider.produce(execution, _snapshot(), create_local_deadline(60.0))

    completion = result.unwrap()
    assert completion.content == ""


_ITEM_CEILING_TEXT = "goodbye\n\nworld"
_REASONING_ONLY_CEILING = ""


@dataclass
class _ItemCeilingLlm:
    tool_calls: tuple[ModelToolCall, ...] = ()
    calls: int = 0

    async def prepare(self, model_id: str) -> None:
        del model_id

    async def complete(
        self,
        *,
        deadline,
        model_id: str,
        snapshot: AgentPromptSnapshot,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
        appended_messages: tuple[AgentProviderMessage, ...] = (),
    ) -> Result[ModelCompletion, ProviderError]:
        del deadline, model_id, snapshot, context_id, run_id, step_id, appended_messages
        self.calls += 1
        return Success(
            ModelCompletion(
                content=_ITEM_CEILING_TEXT,
                finish_reason="max_messages",
                tool_calls=self.tool_calls,
                usage=UsageMetrics(input_tokens=11, output_tokens=7, total_tokens=18),
            )
        )


@pytest.mark.anyio
@pytest.mark.parametrize("with_call", [False, True])
async def test_an_item_ceiling_stops_at_the_decision_deadline(
    with_call: bool,
) -> None:
    """A function call on the ceiling reply is not the code this Step runs."""

    tool_calls = (
        (
            ModelToolCall(
                call_id="call-ceiling",
                name="execute_python",
                arguments={"code": 'return "should-not-run"\n'},
            ),
        )
        if with_call
        else ()
    )
    llm = _ItemCeilingLlm(tool_calls=tool_calls)
    result = await LiveStepInputProvider(llm=llm).produce(
        _execution(LlmDriverSpec(model_id="provider/selected", description="Do it.")),
        _snapshot(),
        LocalDeadline(0.0),
    )

    assert isinstance(result, Failure)
    error = result.failure()
    assert error.developer.summary == "The model request timed out."
    assert error.code == ProviderErrorCode.TIMEOUT.value
    assert not error.provider_called
    assert len(error.prior_attempts) == 1
    assert error.prior_attempts[0].usage == UsageMetrics(
        input_tokens=11, output_tokens=7, total_tokens=18
    )


def _call(code: str, *, call_id: str = "call-settled") -> ModelToolCall:
    return ModelToolCall(
        call_id=call_id,
        name="execute_python",
        arguments={"code": code},
    )


def _ceiling(
    content: str,
    *,
    usage: UsageMetrics,
    prior_attempts: tuple[ProviderAttempt, ...] = (),
    tool_calls: tuple[ModelToolCall, ...] = (),
) -> ModelCompletion:
    return ModelCompletion(
        content=content,
        finish_reason="max_messages",
        usage=usage,
        prior_attempts=prior_attempts,
        tool_calls=tool_calls,
        reasoning_continuity=ModelReasoningContinuity(
            model_id="gpt-5.4",
            items=[{"type": "reasoning", "id": "rs_1", "encrypted_content": "enc"}],
        ),
    )


@dataclass
class _QueuedLlm:
    results: tuple[ModelCompletion | ProviderError, ...]
    appended: list[tuple[AgentProviderMessage, ...]] = field(default_factory=list)

    async def prepare(self, model_id: str) -> None:
        del model_id

    async def complete(
        self,
        *,
        deadline,
        model_id: str,
        snapshot: AgentPromptSnapshot,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
        appended_messages: tuple[AgentProviderMessage, ...] = (),
    ) -> Result[ModelCompletion, ProviderError]:
        del deadline, model_id, snapshot, context_id, run_id, step_id
        self.appended.append(appended_messages)
        item = self.results[len(self.appended) - 1]
        if isinstance(item, ProviderError):
            return Failure(item)
        return Success(item)


def _produce(llm: _QueuedLlm, *, mode: StepMode = StepMode.NORMAL):
    return LiveStepInputProvider(llm=llm).produce(
        _execution(
            LlmDriverSpec(model_id="provider/selected", description="Do it."),
            mode=mode,
        ),
        _snapshot(),
        create_local_deadline(60.0),
    )


@pytest.mark.anyio
async def test_a_decision_continues_until_the_response_has_execute_python() -> None:
    billed_retry = ProviderAttempt(
        code=ProviderErrorCode.TIMEOUT,
        usage=UsageMetrics(input_tokens=1),
    )
    first_usage = UsageMetrics(input_tokens=4)
    second_usage = UsageMetrics(output_tokens=9)
    settled_usage = UsageMetrics(input_tokens=2, output_tokens=3)
    code = 'return "world"\n'
    llm = _QueuedLlm(
        results=(
            _ceiling(
                _ITEM_CEILING_TEXT,
                usage=first_usage,
                prior_attempts=(billed_retry,),
                tool_calls=(_call('return "should-not-run"\n', call_id="call-1"),),
            ),
            _ceiling("array", usage=second_usage),
            ModelCompletion(
                content="Returning the continued value.",
                finish_reason="tool_calls",
                usage=settled_usage,
                tool_calls=(_call(code),),
            ),
        )
    )

    result = await _produce(llm)

    assert len(llm.appended) == 3
    completion = result.unwrap()
    assert completion.tool_calls[0].arguments["code"] == code
    assert completion.usage == settled_usage
    assert [attempt.usage for attempt in completion.prior_attempts] == [
        billed_retry.usage,
        first_usage,
        second_usage,
    ]
    combined = total_usage((first_usage, second_usage, settled_usage))
    assert combined.input_tokens == 6
    assert combined.output_tokens == 12
    assert combined.total_tokens is None
    assert first_usage.output_tokens is None
    assert second_usage.input_tokens is None
    first_messages = llm.appended[1]
    assert tuple(message.role for message in first_messages) == (
        AgentProviderRole.ASSISTANT,
        AgentProviderRole.USER,
    )
    assert first_messages[0].content == "goodbye\n\nworld"
    assert first_messages[0].reasoning_continuity is None
    assert first_messages[0].tool_calls == ()
    second_messages = llm.appended[2]
    assert tuple(
        message.content
        for message in second_messages
        if message.role is AgentProviderRole.ASSISTANT
    ) == (
        "goodbye\n\nworld",
        "array",
    )
    assert second_messages[0].reasoning_continuity is None


@pytest.mark.anyio
async def test_a_reasoning_only_ceiling_carries_no_count_header() -> None:
    llm = _QueuedLlm(
        results=(
            _ceiling(_REASONING_ONLY_CEILING, usage=UsageMetrics(input_tokens=2)),
            ModelCompletion(
                content="Returning one.",
                finish_reason="stop",
                usage=UsageMetrics(input_tokens=2, output_tokens=1),
                tool_calls=(_call("return 1\n"),),
            ),
        )
    )

    result = await _produce(llm)

    assert result.unwrap().tool_calls[0].arguments["code"] == "return 1\n"
    carried = llm.appended[1]
    assert tuple(message.role for message in carried) == (
        AgentProviderRole.ASSISTANT,
        AgentProviderRole.USER,
    )


@pytest.mark.anyio
async def test_a_length_reply_after_a_ceiling_is_still_the_output_limit() -> None:
    llm = _QueuedLlm(
        results=(
            _ceiling(_ITEM_CEILING_TEXT, usage=UsageMetrics(input_tokens=4)),
            ModelCompletion(
                content="",
                finish_reason="length",
                usage=UsageMetrics(output_tokens=5),
                tool_calls=(_call("kept = 1\n"),),
            ),
        )
    )

    result = await _produce(llm)

    assert len(llm.appended) == 2
    assert isinstance(result, Failure)
    error = result.failure()
    assert is_output_limit_stop(error)
    assert error.prior_attempts[0].usage == UsageMetrics(input_tokens=4)
    assert error.usage == UsageMetrics(output_tokens=5)


@pytest.mark.anyio
async def test_a_content_filter_does_not_continue_the_decision() -> None:
    prose = _ProseLlm(content="Noted and parked.", finish_reason="content_filter")
    parked = await LiveStepInputProvider(llm=prose).produce(
        _execution(LlmDriverSpec(model_id="provider/selected", description="Do it.")),
        _snapshot(),
        create_local_deadline(60.0),
    )
    called = _QueuedLlm(
        results=(
            ModelCompletion(
                content="Filtered.",
                finish_reason="content_filter",
                usage=UsageMetrics(input_tokens=2, output_tokens=2),
                tool_calls=(_call('return "world"\n'),),
            ),
        )
    )

    ran = await _produce(called)

    assert isinstance(parked, Failure)
    assert len(called.appended) == 1
    assert isinstance(ran, Failure)


@pytest.mark.anyio
async def test_a_steered_reply_with_a_call_is_the_decision() -> None:
    """A steered finish is not an output limit: its call is the Step's code."""

    called = _QueuedLlm(
        results=(
            ModelCompletion(
                content="Steered.",
                finish_reason="steered",
                usage=UsageMetrics(input_tokens=2, output_tokens=2),
                tool_calls=(_call('return "steered-ran"\n'),),
            ),
        )
    )

    ran = await _produce(called)

    assert len(called.appended) == 1
    assert ran.unwrap().tool_calls[0].arguments["code"] == 'return "steered-ran"\n'
    assert ran.unwrap().finish_reason == "steered"


@pytest.mark.anyio
async def test_a_maintenance_reply_without_a_call_fails_once() -> None:
    llm = _QueuedLlm(
        results=(
            ModelCompletion(
                content="Done tidying.",
                finish_reason="stop",
                usage=UsageMetrics(input_tokens=3),
            ),
        )
    )

    result = await _produce(llm, mode=StepMode.MAINTENANCE)

    assert len(llm.appended) == 1
    assert isinstance(result, Failure)
    assert is_missing_native_tool_call(result.failure())


@pytest.mark.anyio
async def test_a_compression_reply_without_a_call_fails_once() -> None:
    llm = _QueuedLlm(
        results=(
            ModelCompletion(
                content="I will keep classifying the paper.",
                finish_reason="stop",
                usage=UsageMetrics(input_tokens=3),
            ),
        )
    )

    result = await LiveStepInputProvider(llm=llm).produce(
        _execution(
            LlmDriverSpec(model_id="provider/selected", description="Do it."),
            mode=StepMode.COMPRESSION,
            code_history_compaction=CodeHistoryCompactionRequest(
                plan=CodeHistoryCompactionPlan(
                    mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
                    source_characters=0,
                    source_step_range=CodeHistorySourceRange(
                        start_step_index=StepSeq(0), end_step_index=StepSeq(0)
                    ),
                    keep_steps=0,
                ),
                source_text="fixture-history",
            ),
        ),
        _snapshot(),
        create_local_deadline(60.0),
    )

    assert len(llm.appended) == 1
    assert isinstance(result, Failure)
    error = result.failure()
    assert is_missing_native_tool_call(error)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("code", "category"),
    [
        (ProviderErrorCode.CONTEXT_OVERFLOW, ProviderErrorCategory.RESPONSE),
        (ProviderErrorCode.AUTHENTICATION_FAILED, ProviderErrorCategory.AUTHENTICATION),
    ],
)
async def test_a_provider_failure_ends_the_decision(
    code: ProviderErrorCode,
    category: ProviderErrorCategory,
) -> None:
    llm = _QueuedLlm(
        results=(
            _ceiling(_ITEM_CEILING_TEXT, usage=UsageMetrics(input_tokens=4)),
            ProviderError(
                category=category,
                code=code,
                summary="the provider stopped this request",
                location="test.provider.complete",
                prior_attempts=(
                    ProviderAttempt(
                        code=ProviderErrorCode.TRANSPORT_FAILED,
                        usage=UsageMetrics(output_tokens=2),
                    ),
                ),
            ),
        )
    )

    result = await _produce(llm)

    assert len(llm.appended) == 2
    assert isinstance(result, Failure)
    error = result.failure()
    assert error.code == code.value
    assert [attempt.usage for attempt in error.prior_attempts] == [
        UsageMetrics(input_tokens=4),
        UsageMetrics(output_tokens=2),
    ]


async def _provider_messages(messages: tuple[AgentProviderMessage, ...]):
    captured = []

    class Service:
        async def complete(self, values, **kwargs):
            captured.extend(values)
            return Success(_native_completion())

    class Registry:
        def get(self, model, *, chain):
            return Service()

    llm = RegistryStepLlm(
        Registry(),
        context_id=ContextId("job-a"),
        run_id=RunId("run-a"),
        chain=INSTANCE_CONFIGURATION_CHAIN,
    )
    baseline = len(_snapshot().provider_messages)
    await llm.complete(
        deadline=create_local_deadline(60),
        model_id="provider/selected",
        snapshot=_snapshot(),
        context_id=ContextId("job-a"),
        run_id=RunId("run-a"),
        step_id=StepId("step"),
        appended_messages=messages,
    )
    return captured[baseline:]


@pytest.mark.anyio
@pytest.mark.parametrize("required", [False, True], ids=["strip", "deepseek-required"])
async def test_correction_request_strips_earlier_reasoning_except_required_native_fields(
    required: bool,
) -> None:
    captured = []
    reasoning = ModelReasoningContinuity(
        model_id="deepseek-reasoner" if required else "gpt-5-codex",
        items=[{"reasoning_content": "because"}]
        if required
        else [{"type": "reasoning", "encrypted_content": "opaque", "id": "rs_1"}],
    )

    class Service:
        async def complete(self, messages, **kwargs):
            captured.append(messages)
            if len(captured) == 1:
                return Success(
                    ModelCompletion(
                        content="A reply without a call.",
                        reasoning_content="because",
                        reasoning_continuity=reasoning,
                        finish_reason="stop",
                        usage=UsageMetrics(),
                    )
                )
            return Success(_native_completion())

    service = Service()

    class Registry:
        def get(self, model, *, chain):
            return service

    llm = RegistryStepLlm(
        Registry(),
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        chain=INSTANCE_CONFIGURATION_CHAIN,
    )
    result = await LiveStepInputProvider(llm=llm).produce(
        _execution(LlmDriverSpec(model_id="provider/selected", description="Do it.")),
        _snapshot(),
        create_local_deadline(60),
    )
    assert result.unwrap().tool_calls
    assert len(captured) == 2
    assistant = captured[1][-2]
    assert assistant["role"] == "assistant"
    assert assistant["content"] == "A reply without a call."
    assert captured[1][-1]["role"] == "user"
    assert assistant.get("reasoning_continuity") == (reasoning if required else None)
    assert assistant.get("reasoning_content") is None
    assert assistant.get("thinking_blocks") is None
