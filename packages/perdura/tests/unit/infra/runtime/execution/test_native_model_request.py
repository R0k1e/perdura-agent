"""The request a native Inference sends and the messages it crosses."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest
from helpers.window_policies import window_policy
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.agent_context import TimezonePolicy
from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.abi.notice.message import Message, MessageMeta
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.ownership import (
    INSTANCE_CONFIGURATION_CHAIN,
    ContributionOwnerChain,
)
from perdura.abi.plugin.provider import (
    NATIVE_TOOL_CHOICE_POLICY_KEY,
    PROMPT_SESSION_ID_KEY,
    ModelCompletion,
    ModelReasoningContinuity,
    ModelToolCall,
    NativeToolChoicePolicy,
    UsageMetrics,
    derive_prompt_session_id,
)
from perdura.infra.runtime.execution.code_inference import RegistryCodeInference
from perdura.infra.runtime.execution.model_request import to_llm_message
from perdura.kernel.context.code_run_definitions import (
    EndInference,
    SubmitCodeRun,
)
from perdura.kernel.context.submitted_code import submitted_fact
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
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, PositionedMessage
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    SchemaVersion,
)
from returns.result import Success


def _code_call(code: str) -> tuple[ModelToolCall, ...]:
    return (ModelToolCall(call_id="call-test", name="code", arguments={"code": code}),)


def test_to_llm_message_threads_required_native_reasoning() -> None:
    continuity = ModelReasoningContinuity(
        model_id="deepseek-reasoner",
        items=[{"reasoning_content": "because"}],
    )
    message = AgentProviderMessage(
        role=AgentProviderRole.ASSISTANT,
        content="reasoning done",
        reasoning_continuity=continuity,
    )

    assert to_llm_message(message)["reasoning_continuity"] == continuity


def test_to_llm_message_crosses_a_replayed_call_and_its_result() -> None:
    """RTC-008: the pair crosses in the OpenAI-chat shape every adapter reads."""

    call = AgentProviderMessage(
        role=AgentProviderRole.ASSISTANT,
        content="",
        tool_calls=_code_call("print('déjà')"),
    )
    result = AgentProviderMessage(
        role=AgentProviderRole.TOOL,
        content="[stdout]\ndéjà",
        tool_call_id="call-test",
    )

    assert to_llm_message(call) == {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call-test",
                "type": "function",
                "function": {
                    "name": "code",
                    "arguments": '{"code": "print(\'déjà\')"}',
                },
            }
        ],
    }
    assert to_llm_message(result) == {
        "role": "tool",
        "content": "[stdout]\ndéjà",
        "tool_call_id": "call-test",
    }


class _Service:
    request_kwargs: dict[str, object] | None = None

    def __init__(self, response: ModelCompletion) -> None:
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
        return Success(self.response)


@dataclass
class _Registry:
    response: ModelCompletion
    requested: list[str | None] = field(default_factory=list)
    service: _Service | None = None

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
        window_policy=window_policy(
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
    registry = _Registry(response)
    submitted: list[SubmitCodeRun | EndInference] = []

    class Writer:
        async def submit(
            self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
        ) -> AppendReceipt:
            assert context_id == owner
            assert isinstance(command.data, (SubmitCodeRun, EndInference))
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
                fact = submitted_fact(
                    command.submission.code_run_id,
                    command.provider_completion,
                    command.submission.canonical_code,
                )
            else:
                name = "inference.reply_recorded"
                fact = command.ended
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

        async def read(self, context_id: ContextId, question: Callable) -> object:
            (command,) = submitted
            assert context_id == owner and isinstance(command, SubmitCodeRun)
            held = {str(command.submission.code_run_id): command.submission}
            return question(
                SimpleNamespace(
                    named=lambda _kind, names: {
                        name: held[name] for name in names if name in held
                    }
                )
            )

    writer = Writer()
    inference = RegistryCodeInference(
        registry=registry,
        context_id=owner,
        chain=INSTANCE_CONFIGURATION_CHAIN,
        writer=writer,
        reader=writer,
        clock=lambda: OccurredAt(1.0),
        secret_values=dict,
    )
    result = (
        await inference.complete(
            model_id="provider/selected",
            snapshot=_snapshot(),
            inference_id=OperationId("inference-a"),
            goal_revision=2,
            deadline=lambda: create_local_deadline(60.0),
            admission_deadline=lambda: create_local_deadline(60.0),
        )
    ).unwrap()
    assert registry.service is not None
    kwargs = registry.service.request_kwargs
    assert kwargs is not None
    tools = kwargs["tools"]
    assert isinstance(tools, list) and tools[0]["name"] == "code"
    # The model may answer in text or call code once; never several calls.
    assert kwargs[NATIVE_TOOL_CHOICE_POLICY_KEY] is NativeToolChoicePolicy.SINGLE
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
        assert isinstance(recorded, EndInference)
        assert recorded.ended.goal_revision == 2
        assert result.receipt is None
    replay = (
        await inference.complete(
            model_id="provider/selected",
            snapshot=_snapshot(),
            inference_id=OperationId("inference-a"),
            goal_revision=2,
            deadline=lambda: create_local_deadline(60.0),
            admission_deadline=lambda: create_local_deadline(60.0),
        )
    ).unwrap()
    assert replay == result
    assert registry.requested == ["provider/selected"]
    assert len(submitted) == 1
