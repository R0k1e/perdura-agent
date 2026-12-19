"""APPEND-004: the whole-list prompt property, as generated Step sequences.

Between two jumps, `render_agent_prompt`'s complete Provider message list for
Step N is a byte prefix of Step N+1's -- the *whole* list, including Step N's
own current user message, which is exactly the message the narrower property
this file replaces excluded (`test_prompt_changes_at_its_tail.py`'s own
docstring named that exclusion explicitly). That excluded message is where
the append invariant can break: dropping a CHANGES-form state segment from a
retained turn rewrites an already-sent message from its first character. Observation
bodies are no exception (OBS-005, an-observation-is-never-rewritten): stdout produced in
Step K is rendered in full and every later request that retains that turn carries the
same bytes, whatever the body's size, so this property compares the two
complete lists directly with nothing normalized. Mailbox text and completions
only ever extend as well. This property drives `render_agent_prompt` itself
(not a hand-built `AgentPromptSnapshot`), so it exercises the real anchor
scan, the real visibility/clearing rule (APPEND-002), and the real CHANGES
diff (APPEND-008) -- the same code path production admission uses.

A jump is modeled at the harness level, by starting the next Step's
`prior_turns` from empty rather than from the accumulated history: this
mirrors what an evicting `RetainedTurnWindow.retain` does to
`render_agent_prompt`'s own input, without needing to reproduce the window's
own floor/ceiling arithmetic here. `system_change`/`definition_change`/
`compression` are not modeled: freezing the definition segment and Capabilities
block onto a jump (APPEND-011/012) is a different specification's scope, and
this property, scoped to APPEND-001..004/008/009, only needs the two
transitions its own contract distinguishes -- ordinary and jump.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from helpers.long_context_history import long_context
from hypothesis import example, given, settings
from hypothesis import strategies as st
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneVariable,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall, UsageMetrics
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.communication.transform import DurableCommunicationMessageProjection
from perdura.kernel.execution.agent_call_result import call_result_step
from perdura.kernel.execution.agent_observation_rendering import CallResult
from perdura.kernel.execution.agent_prompt import (
    AgentGenerationTurn,
    AgentPromptSnapshot,
    render_agent_prompt,
)
from perdura.kernel.execution.step_prompt_record import (
    derive_step_prompt_record,
    recorded_definition_segment,
)
from perdura.kernel.execution.step_report import StepReport, StepReportOutcome
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    StepId,
    StepSeq,
)

_ORDINARY_EVENT = "none"
_EVENT_KINDS = (_ORDINARY_EVENT, _ORDINARY_EVENT, _ORDINARY_EVENT, "jump")

_VARIABLE_NAMES = ("a", "b", "c")
_MUTATION_KINDS = ("none", "assign", "remove")

# Observation body sizes, in characters: none, short, long, and past the
# bound on the observation text one Step carries
# (`OBSERVATION_TEXT_CHAR_LIMIT`).
_OBSERVATION_SIZES = (0, 30, 3_000, 40_000)
_DEFAULT_OBSERVATION_CHARS = 30


def _run() -> RunRecord:
    run = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.runs[-1]
    return run.model_copy(
        update={
            "invocation": run.invocation.model_copy(
                update={"name": "Append run", "instructions": "Retain exact requests"}
            ),
            "driver": LlmDriverSpec(model_id="provider/model", description=""),
        }
    )


def _context(message_id: str, observation_chars: int = 30) -> AgentContext:
    mailbox_meta = AgentVisibleMessageMeta(
        message_id=MessageId(message_id),
        name=parse_message_name("communication.message_posted"),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test:append"),
        ),
        authority=MessageAuthority.RUNTIME,
        at="1970-01-01T00:00:01+00:00",
    )
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Do the task.",),
            capabilities=(
                AgentCapability(kind="module", name="context", description="Context."),
            ),
        ),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=_run().invocation.context_id, instructions="Run"
            ),
            skills=(),
            timezone_policy=TimezonePolicy(),
        ),
        visible_messages=(
            AgentVisibleMessage(
                meta=mailbox_meta,
                data=DurableCommunicationMessageProjection(
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text=message_id
                    ),
                    attachments=(),
                    parent_preview=None,
                ),
                guide=("read",),
            ),
            *_stdout_reports(mailbox_meta, message_id, observation_chars),
        ),
    )


def _stdout_reports(
    mailbox_meta: AgentVisibleMessageMeta,
    message_id: str,
    observation_chars: int,
) -> tuple[AgentVisibleMessage, ...]:
    """One `step.report` carrying `observation_chars` of stdout, or none at
    all for zero, which renders no observation section."""

    if observation_chars == 0:
        return ()
    body = f"stdout-body-{message_id}-".ljust(observation_chars, "o")
    return (
        AgentVisibleMessage(
            meta=mailbox_meta.model_copy(
                update={
                    "message_id": MessageId(f"report-{message_id}"),
                    "name": parse_message_name("step.report"),
                }
            ),
            data={"text": body},
            guide=("read",),
        ),
    )


def _call_result(
    step_index: StepSeq, message_id: str, observation_chars: int
) -> CallResult:
    """The answered Step's result: its report carries the same stdout the
    plain form would have shown, or it minted none."""

    return CallResult(
        step_index=step_index,
        outcome=StepReportOutcome.COMPLETED,
        report=(
            None
            if observation_chars == 0
            else StepReport(
                context_id=_run().invocation.context_id,
                run_id=_run().invocation.run_id,
                step_id=StepId(f"step-{int(step_index)}"),
                index=step_index,
                mode=StepMode.NORMAL,
                outcome=StepReportOutcome.COMPLETED,
                text_output=f"stdout-body-{message_id}-".ljust(observation_chars, "o"),
            )
        ),
    )


def _policy(*, replay_retained_calls: bool = False) -> AgentPromptWindowPolicy:
    # A ceiling far above any generated step count: this harness models a
    # jump explicitly (by truncating `prior_turns`), so the window itself
    # must never evict on its own and confound the two mechanisms.
    return AgentPromptWindowPolicy(
        observation_window=64,
        code_context_keep_steps=0,
        replay_retained_calls=replay_retained_calls,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
    )


@dataclass(frozen=True)
class _StepMutation:
    kind: str
    name: str


@dataclass
class _NamespaceModel:
    """Tracks each Variable's value and the Step it last changed at, exactly
    as production `TaskExecutionNamespace` stamps `last_changed_step_id` --
    the field change detection reads, not a value comparison."""

    values: dict[str, int] = field(default_factory=dict)
    changed_at: dict[str, int] = field(default_factory=dict)

    def apply(self, mutation: _StepMutation, step_index: int) -> None:
        if mutation.kind == "assign":
            self.values[mutation.name] = self.values.get(mutation.name, 0) + 1
            self.changed_at[mutation.name] = step_index
        elif mutation.kind == "remove":
            self.values.pop(mutation.name, None)
            self.changed_at.pop(mutation.name, None)

    def observation(self) -> AgentDataPlaneNamespaceObservation:
        variables = tuple(
            AgentDataPlaneVariable(
                public_path=name,
                value_type="int",
                bounded_value_excerpt=str(value),
                estimated_bytes=8,
                last_changed_step_id=StepId(f"step-{self.changed_at[name]}"),
            )
            for name, value in sorted(self.values.items())
        )
        return AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=variables,
            variable_memory_total_bytes=8 * len(variables),
        )


def _retained_turn(
    snapshot: AgentPromptSnapshot, completion: ModelCompletion
) -> AgentGenerationTurn:
    """Retain the exact tail minted by the canonical prompt-record producer."""

    step_index = snapshot.current_step_index
    assert step_index is not None
    record = derive_step_prompt_record(
        snapshot, step_id=StepId(f"step-{int(step_index)}")
    )
    turn = record.turn
    return AgentGenerationTurn(
        step_id=record.step_id,
        step_index=step_index,
        mailbox_content=turn.mailbox_content,
        mailbox_segments=turn.mailbox_segments,
        observations_content=turn.observations_content,
        observation_segments=turn.observation_segments,
        observation_is_call_result=turn.observation_is_call_result,
        completion=completion,
        state=turn.state_segment,
        definition=recorded_definition_segment(snapshot),
    )


def _turn_completion(text: str) -> ModelCompletion:
    return ModelCompletion(
        content=text,
        finish_reason="stop",
        usage=UsageMetrics(
            input_tokens=1, cached_input_tokens=0, output_tokens=1, total_tokens=2
        ),
    )


# How a generated Step answered: a call beside its intent text, a call with no
# text, or a reply that makes no call.
_COMPLETION_KINDS = ("call", "call", "bare_call", "reply")


def _step_completion(kind: str, step_index: int) -> ModelCompletion:
    if kind == "reply":
        return _turn_completion(f"assistant-{step_index}")
    return ModelCompletion(
        content="" if kind == "bare_call" else f"assistant-{step_index}",
        finish_reason="tool_calls",
        usage=UsageMetrics(
            input_tokens=1, cached_input_tokens=0, output_tokens=1, total_tokens=2
        ),
        tool_calls=(
            ModelToolCall(
                call_id=f"call-{step_index}",
                name="execute_python",
                arguments={"code": f"print('step-{step_index}')"},
            ),
        ),
    )


@st.composite
def _step_sequences(
    draw: st.DrawFn,
) -> tuple[tuple[_StepMutation, ...], tuple[str, ...], tuple[int, ...]]:
    step_count = draw(st.integers(min_value=2, max_value=6))
    mutations = tuple(
        _StepMutation(
            kind=draw(st.sampled_from(_MUTATION_KINDS)),
            name=draw(st.sampled_from(_VARIABLE_NAMES)),
        )
        for _ in range(step_count)
    )
    events = tuple(draw(st.sampled_from(_EVENT_KINDS)) for _ in range(step_count - 1))
    observation_sizes = tuple(
        draw(st.sampled_from(_OBSERVATION_SIZES)) for _ in range(step_count)
    )
    return mutations, events, observation_sizes


def _render_sequence(
    mutations: tuple[_StepMutation, ...],
    events: tuple[str, ...],
    observation_sizes: tuple[int, ...] | None = None,
    *,
    completion_kinds: tuple[str, ...] | None = None,
    replay_retained_calls: bool = False,
) -> tuple[AgentPromptSnapshot, ...]:
    kinds = completion_kinds or ("reply",) * len(mutations)
    sizes = observation_sizes or (_DEFAULT_OBSERVATION_CHARS,) * len(mutations)
    namespace = _NamespaceModel()
    prior_turns: tuple[AgentGenerationTurn, ...] = ()
    snapshots: list[AgentPromptSnapshot] = []
    for index, mutation in enumerate(mutations):
        if index > 0 and events[index - 1] == "jump":
            prior_turns = ()
        namespace.apply(mutation, index)
        policy = _policy(replay_retained_calls=replay_retained_calls)
        answered = call_result_step(
            policy, prior_turns=prior_turns, step_index=StepSeq(index)
        )
        # An answered call's report is its result, not a Mailbox item.
        snapshot = render_agent_prompt(
            run_started_at=OccurredAt(100.0),
            context=_context(
                f"message-{index}", 0 if answered is not None else sizes[index]
            ),
            run=_run(),
            step_index=StepSeq(index),
            prior_turns=prior_turns,
            window_policy=policy,
            namespace=namespace.observation(),
            call_result=(
                None
                if answered is None
                else _call_result(answered, f"message-{index}", sizes[index])
            ),
        )
        snapshots.append(snapshot)
        prior_turns = (
            *prior_turns,
            _retained_turn(snapshot, _step_completion(kinds[index], index)),
        )
    return tuple(snapshots)


@settings(max_examples=150, deadline=None)
@example(
    (
        (
            _StepMutation("assign", "a"),
            _StepMutation("assign", "b"),
            _StepMutation("none", "a"),
            _StepMutation("remove", "a"),
        ),
        ("none", "none", "none"),
        (3_000, 30, 0, 40_000),
    )
)
@example(
    (
        (
            _StepMutation("assign", "a"),
            _StepMutation("assign", "b"),
            _StepMutation("assign", "c"),
        ),
        ("none", "jump"),
        (30, 3_000, 30),
    )
)
@given(_step_sequences())
def test_no_jump_means_the_complete_message_list_only_ever_extends(
    drawn: tuple[tuple[_StepMutation, ...], tuple[str, ...], tuple[int, ...]],
) -> None:
    """APPEND-004 / OBS-005: for any two Steps with no jump between them,
    Step N's complete Provider message list -- including its own current user
    message, the one the narrower property this file replaces excluded -- is a
    byte prefix of Step N+1's, with nothing normalized on either side, whatever
    size each Step's observation body was."""

    mutations, events, observation_sizes = drawn
    snapshots = _render_sequence(mutations, events, observation_sizes)
    for index in range(len(snapshots) - 1):
        if events[index] != _ORDINARY_EVENT:
            continue
        earlier = snapshots[index].provider_messages
        later = snapshots[index + 1].provider_messages
        observed_head = later[: len(earlier)]
        assert observed_head == earlier, (
            "APPEND-004: Step N's complete Provider message list must be a "
            "byte prefix of Step N+1's; "
            f"step_index={index} earlier={earlier!r} "
            f"observed_head={observed_head!r}"
        )


@settings(max_examples=150, deadline=None)
@example(
    (
        (
            _StepMutation("assign", "a"),
            _StepMutation("assign", "b"),
            _StepMutation("none", "a"),
            _StepMutation("remove", "a"),
        ),
        ("none", "none", "none"),
        (3_000, 0, 30, 40_000),
    ),
    ("call", "bare_call", "reply", "call"),
)
@given(
    _step_sequences(),
    st.lists(st.sampled_from(_COMPLETION_KINDS), min_size=6, max_size=6),
)
def test_replayed_calls_keep_the_complete_message_list_only_extending(
    drawn: tuple[tuple[_StepMutation, ...], tuple[str, ...], tuple[int, ...]],
    completion_kinds: list[str],
) -> None:
    """RTC-006: with retained calls replayed, Step N's complete Provider
    message list is still a byte prefix of Step N+1's for any two Steps with
    no jump between them -- a call's result is the observation Step N sent
    as its own current input, now moved in front of that input unchanged."""

    mutations, events, observation_sizes = drawn
    snapshots = _render_sequence(
        mutations,
        events,
        observation_sizes,
        completion_kinds=tuple(completion_kinds),
        replay_retained_calls=True,
    )
    for index in range(len(snapshots) - 1):
        if events[index] != _ORDINARY_EVENT:
            continue
        earlier = snapshots[index].provider_messages
        later = snapshots[index + 1].provider_messages
        observed_head = later[: len(earlier)]
        assert observed_head == earlier, (
            "RTC-006: Step N's complete Provider message list must be a "
            "byte prefix of Step N+1's with retained calls replayed; "
            f"step_index={index} earlier={earlier!r} "
            f"observed_head={observed_head!r}"
        )


def test_a_jump_breaks_the_prefix_so_the_skip_above_is_not_vacuous() -> None:
    """The one modeled disruptive event -- a jump -- must actually change
    what `render_agent_prompt` renders, or skipping the assertion after it
    would prove nothing."""

    mutations = (
        _StepMutation("assign", "a"),
        _StepMutation("assign", "b"),
        _StepMutation("assign", "c"),
    )
    baseline = _render_sequence(mutations, ("none", "none"))
    baseline_earlier = baseline[1].provider_messages

    jumped = _render_sequence(mutations, ("none", "jump"))
    jumped_later = jumped[2].provider_messages

    observed_head = jumped_later[: len(baseline_earlier)]
    assert observed_head != baseline_earlier, (
        "a jump did not change the rendered messages, so skipping the "
        "property assertion after it would be vacuous"
    )
