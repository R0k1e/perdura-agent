"""Native invocation records without fixed user-scope ownership."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Self

from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.run_name import RUN_NAME_MAX_CHARS, RunNameSource
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReason
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.unread_configuration import (
    RunConfigurationNotRead,
    UnreadRunConfiguration,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    CancellationMode,
    CancellationModeOrigin,
    CancellationReason,
)
from perdura.kernel.execution.skill import ExecutionSkillPin
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from perdura.primitive.identity_span import IdentitySpan
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_serializer,
    model_validator,
)

ANSWERABLE_RUN_PHASES = frozenset({RunPhase.RUNNING, RunPhase.PAUSING})
# A Run that ended in one of these may be gone on with: recovered, retried
# or resumed in a native Inference that reads its input.
CONTINUABLE_RUN_PHASES = frozenset({RunPhase.FAILED, RunPhase.PAUSED})
SETTLED_RUN_PHASES = frozenset(
    {
        RunPhase.SUCCEEDED,
        RunPhase.FAILED,
        RunPhase.CANCELLED,
        RunPhase.WAITING,
        RunPhase.PAUSED,
    }
)
MUTATING_RUN_PHASES = frozenset(
    {RunPhase.RUNNING, RunPhase.PAUSING, RunPhase.CANCELLING}
)


class RunInvocation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId
    operation_id: OperationId
    communication_origin: RunCommunicationOrigin | None = None
    wake_message_id: MessageId | None = None
    recovery_of: RunId | None = None

    @property
    def input_message_id(self) -> MessageId | None:
        """The message this Run was started to answer."""

        origin = self.communication_origin
        return self.wake_message_id if origin is None else origin.message_id


class RunNameRecord(BaseModel):
    """The name recorded for a Run, by whom, and what an automatic one cost.

    Display metadata only: no prompt section or Agent-facing read renders it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, max_length=RUN_NAME_MAX_CHARS)
    source: RunNameSource
    # The model and usage of the one naming inference.
    model_id: str
    usage: UsageMetrics

    @model_validator(mode="after")
    def _require_source_facts(self) -> Self:
        if self.name != self.name.strip():
            raise ValueError("A Run name has no surrounding whitespace")
        return self


class RunNameEntry(BaseModel):
    """One Run's recorded name, kept beside its execution record.

    A name never touches the RunRecord, so a name that lands while the Run
    executes changes nothing an execution guard compares.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: RunId
    record: RunNameRecord


class RunFacts(BaseModel):
    model_config = ConfigDict(
        frozen=True, extra="forbid", revalidate_instances="always"
    )

    invocation: RunInvocation
    responsible_endpoint_id: EndpointId
    driver: LlmDriverSpec
    permission_goal_epoch: int = Field(ge=0)
    # The flags it was admitted under, absent on Runs recorded before. Work it
    # started reads them here, so nobody opens an ended Run's configuration.
    request_flags: RequestFlags | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    step_ids: tuple[StepId, ...] = ()
    attempt: AttemptOrdinal | None = None
    transition_message_id: MessageId | None = None
    transitioned_at: OccurredAt | None = None
    wait_message_ids: tuple[MessageId, ...] = ()
    wait_reason: RunWaitReason | None = None
    error: RunFailure | None = None
    failure_claim_origin: RunFailureClaimOrigin | None = None
    pause_requested: bool = False
    cancellation_reason: CancellationReason | None = None
    cancellation_mode: CancellationMode | None = None
    cancellation_mode_origin: CancellationModeOrigin | None = None
    system_recovery_restarts: int = Field(default=0, ge=0)
    # The Host's recovery ceiling when this Run was admitted, so whether its
    # failure is final is a fact of the record (`kernel/run/final_failure.py`).
    system_recovery_ceiling: int = Field(ge=0)
    observed_handle_types: tuple[str, ...] = ()
    execution_skills: tuple[ExecutionSkillPin, ...] = ()
    phase: RunPhase = RunPhase.QUEUED
    admitted_message_id: MessageId | None = None
    admitted_at: OccurredAt | None = None
    started_at: OccurredAt | None = None
    settled_at: OccurredAt | None = None


class RunRecord(RunFacts):
    # An `UnreadRunConfiguration` while the one of an ended Run is only stored.
    configuration: ResolvedContext

    @field_serializer("configuration", mode="wrap")
    def _serialize_read_configuration(
        self, value: ResolvedContext, handler: SerializerFunctionWrapHandler
    ) -> object:
        if isinstance(value, UnreadRunConfiguration):
            raise RunConfigurationNotRead(value.sha256)
        return handler(value)

    @property
    def effective_model_id(self) -> str | None:
        """The model this invocation runs on: its driver's, else its default."""

        return self.driver.model_id or self.configuration.settings.default_model_id

    @classmethod
    def admit_change(
        cls,
        *,
        previous: BaseModel,
        candidate: BaseModel,
        fields: Mapping[str, object],
        spans: Mapping[str, IdentitySpan],
    ) -> RunRecord | None:
        if any(
            fields[name] is not getattr(previous, name)
            for name in cls.model_fields.keys() - {"execution_skills"}
        ):
            return None
        admitted = cls.model_construct(set(fields), **fields)
        if isinstance(admitted.configuration, UnreadRunConfiguration):
            return None
        try:
            admitted._require_skill_bindings()
        except ValueError:
            return None
        return admitted

    @model_validator(mode="after")
    def _require_owner_snapshot(self) -> Self:
        if self.phase is RunPhase.PAUSING and not self.pause_requested:
            raise ValueError("A pausing Run requires its recorded pause request")
        if self.pause_requested and self.phase is not RunPhase.PAUSING:
            raise ValueError(
                "A pending pause request belongs only to a pausing execution"
            )
        if len(set(self.step_ids)) != len(self.step_ids):
            raise ValueError("Run Step identities must be unique")
        if isinstance(self.configuration, UnreadRunConfiguration):
            return self
        self._require_skill_bindings()
        if not self.configuration.lineage:
            raise ValueError("Run requires its admitted lineage")
        if self.configuration.lineage[-1].context_id != self.invocation.context_id:
            raise ValueError("Run lineage must end at its owning Context")
        return self

    def _require_skill_bindings(self) -> None:
        skill_names = tuple(pin.name for pin in self.execution_skills)
        if len(skill_names) != len(set(skill_names)):
            raise ValueError("Run Skill selections require unique names")
        available_plugins = frozenset(
            item.name for item in self.configuration.plugins if item.binding is not None
        )
        if any(
            pin.plugin_name not in available_plugins for pin in self.execution_skills
        ):
            raise ValueError("Run Skill selection requires its frozen Plugin binding")
