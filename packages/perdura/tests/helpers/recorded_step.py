"""What a recorded Step was, for the tests that drive the Step executor.

A Step is served as a CodeRun, and `RecordedStep` reads it there. The prompt a
Step's decision was given is not served in parts, so `RecordedStepPrompt` reads
it from the committed Context state with the assembler every reader uses.
"""

from __future__ import annotations

from functools import cached_property

from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneSection,
    AgentDataPlaneVariable,
)
from perdura.abi.notice.message_transform import AgentVisibleMessage
from perdura.app.step_code_runs import step_prompt
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunStatus,
    DashboardCodeRunView,
    DashboardOperationView,
    DashboardProviderMessageView,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import AgentPromptSnapshot
from perdura.kernel.execution.agent_prompt_segments import StateSegmentForm
from perdura.kernel.syscall.recorded_prompt import assemble_recorded_prompt
from perdura.primitive.identities import ContextId, RunId, StepId
from pydantic import BaseModel


class RecordedStep(BaseModel, frozen=True):
    """One Step as the CodeRun the Dashboard serves it as."""

    code_run: DashboardCodeRunView

    @property
    def context_id(self) -> ContextId:
        return self.code_run.context_id

    @property
    def step_id(self) -> StepId:
        return StepId(self.code_run.code_run_id)

    @property
    def run_id(self) -> RunId:
        run_id = self.code_run.run_id
        assert run_id is not None, self.code_run
        return run_id

    @property
    def step_seq(self) -> int:
        return self.code_run.number

    @property
    def agent_summary(self) -> str | None:
        return self.code_run.title

    @property
    def status(self) -> DashboardCodeRunStatus:
        return self.code_run.status

    @property
    def tool_calls(self) -> tuple[DashboardOperationView, ...]:
        return self.code_run.operations

    @property
    def error(self) -> str | None:
        return self.code_run.error

    @property
    def input_tokens(self) -> int:
        usage = self.code_run.usage
        return 0 if usage is None else usage.input_tokens

    @property
    def output_tokens(self) -> int:
        usage = self.code_run.usage
        return 0 if usage is None else usage.output_tokens


class MailboxItem(BaseModel, frozen=True):
    index: int
    message: AgentVisibleMessage


class InstructionFile(BaseModel, frozen=True):
    path: str
    text: str


class PinnedSkill(BaseModel, frozen=True):
    name: str
    content: str
    plugin_name: str


class RecordedStepPrompt(BaseModel, frozen=True):
    """The prompt one Step's decision was given."""

    context_id: ContextId
    run_id: RunId
    step_id: StepId
    step_seq: int
    snapshot: AgentPromptSnapshot
    full_context: tuple[DashboardProviderMessageView, ...]

    @property
    def data_plane_sections(self) -> tuple[AgentDataPlaneSection, ...]:
        return self.snapshot.data_plane_sections

    @property
    def capability_instruction(self) -> str | None:
        return self.snapshot.capability_instruction

    @property
    def capabilities(self) -> tuple[AgentCapability, ...] | None:
        return self.snapshot.capabilities

    @cached_property
    def mailbox_items(self) -> tuple[MailboxItem, ...] | None:
        messages = self.snapshot.current_visible_messages
        if messages is None:
            return None
        return tuple(
            MailboxItem(index=index, message=message)
            for index, message in enumerate(messages)
        )

    @property
    def live_handles(self) -> tuple[AgentDataPlaneHandleObservation, ...] | None:
        namespace = self.snapshot.namespace_observation
        return None if namespace is None else namespace.handles

    @property
    def live_variables(self) -> tuple[AgentDataPlaneVariable, ...] | None:
        namespace = self.snapshot.namespace_observation
        return None if namespace is None else namespace.variables

    @property
    def skills(self) -> tuple[PinnedSkill, ...] | None:
        assembly = self.snapshot.dashboard_assembly
        if assembly is None:
            return None
        return tuple(
            PinnedSkill(
                name=item.skill.name,
                content=item.skill.content,
                plugin_name=item.plugin_name,
            )
            for item in assembly.skills
        )

    @property
    def instructions(self) -> tuple[InstructionFile, ...] | None:
        assembly = self.snapshot.dashboard_assembly
        if assembly is None:
            return None
        return tuple(
            InstructionFile(path=file.path, text=file.text)
            for file in assembly.instruction_files
        )

    @property
    def state_form(self) -> StateSegmentForm | None:
        """The form of the prompt's state segment, when it has one."""

        state = self.snapshot.current_state
        if state is None or (
            not state.sections and state.form is not StateSegmentForm.CHANGES
        ):
            return None
        return state.form


def step_decision_prompt(state: ContextState, step_id: StepId) -> RecordedStepPrompt:
    """The recorded prompt of one Step; fails when none was recorded."""

    step = state.step(step_id)
    messages = step_prompt(state, step)
    snapshot = assemble_recorded_prompt(step_id, state)
    assert messages is not None and snapshot is not None, (
        f"no prompt was recorded for Step {step_id}"
    )
    return RecordedStepPrompt(
        context_id=step.context_id,
        run_id=step.run_id,
        step_id=step_id,
        step_seq=int(step.seq),
        snapshot=snapshot,
        full_context=messages,
    )


__all__ = [
    "MailboxItem",
    "RecordedStep",
    "RecordedStepPrompt",
    "step_decision_prompt",
]
