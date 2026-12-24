"""An in-memory Context at work: an Inference answers it and its code runs.

Every change is one of the Context's own Commands, decided and folded as its
owner does, so a test states what happens and not which fields that leaves.
"""

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.code_run_definitions import (
    CLAIM_CODE_RUN,
    ClaimCodeRun,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_state import (
    SUBMIT_CODE_RUN,
    CodeRunClaim,
    CodeRunId,
    CodeRunSubmission,
    InferenceAdmission,
)
from perdura.kernel.context.commands import ADMIT_INFERENCE, AdmitInference
from perdura.kernel.context.conversation import InferenceInvocation
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.reduced_message import finish_context_message
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.instance.settings_models import ResolvedSettings
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)
from pydantic import BaseModel

from helpers.context_definitions import context_commands, context_message_registry
from helpers.context_execution import bind_responsible, read_responsible
from helpers.python_values import encoded_python_value

CONTEXT_ID = ContextId("research")
INFERENCE = OperationId("inference")
CODE_RUN = CodeRunId("code-run")
CODE_CLAIM = MessageId("code-claim")
SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:native-work"),
)


def opened_context(context_id: ContextId = CONTEXT_ID) -> ContextState:
    """A Context that was just opened, with nobody at work in it."""

    return bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Research",
                instructions="Research",
                opened_message_id=MessageId("opened"),
            )
        )
    )


def folded(state: ContextState, facts: tuple[Message, ...]) -> ContextState:
    """The Context after these facts, at the positions its log would give them."""

    definitions = context_message_registry()
    for fact in facts:
        definition = definitions.resolve_current(fact.meta.name)
        after = finish_context_message(
            definition.reducer(state, fact),
            position=LogPosition(int(state.log_position) + 1),
            schema_version=definition.schema_version,
            message=fact,
            definitions=definitions,
        )
        if not isinstance(after, ContextState):
            raise TypeError("A Context reducer returned another state")
        state = after.model_copy(
            update={"log_position": LogPosition(int(state.log_position) + 1)}
        )
    return state


def happens(state: ContextState, name: CommandName, data: BaseModel) -> ContextState:
    """One Command of the Context, decided and folded."""

    command = next(item for item in context_commands() if item.name == name)
    if not command.authorizer(data, state):
        raise PermissionError(f"The Context refuses {name}")
    return folded(state, command.decision(data, state))


def inference_admission(
    state: ContextState,
    lineage: ContextLineage | None = None,
    *,
    inference_id: OperationId = INFERENCE,
    defaults: ExecutionSettings | ResolvedSettings | None = None,
    at: float = 1.0,
) -> AdmitInference:
    """What a Host sends when an Inference is to answer what opened a Context."""

    opened = state.record.opened_message_id
    if opened is None:
        raise ValueError("An Inference answers a Context that is open")
    ancestors = () if lineage is None else lineage.nodes[:-1]
    lineage = (lineage or ContextLineage(nodes=(state.record,))).model_copy(
        update={"nodes": (*ancestors, state.record)}
    )
    return AdmitInference(
        invocation=InferenceInvocation(
            context_id=state.record.context_id,
            operation_id=inference_id,
            wake_message_id=opened,
        ),
        lineage=lineage,
        configuration=resolve_context(
            lineage, defaults=ExecutionSettings() if defaults is None else defaults
        ),
        responsible=read_responsible(state),
        message_id=MessageId(f"{inference_id}:admitted"),
        occurred_at=OccurredAt(at),
        source=SOURCE,
    )


def with_inference(
    state: ContextState,
    lineage: ContextLineage | None = None,
    *,
    inference_id: OperationId = INFERENCE,
    defaults: ExecutionSettings | ResolvedSettings | None = None,
    at: float = 1.0,
) -> ContextState:
    """The Context while an Inference answers what opened it."""

    if state.record.opened_message_id is None:
        state = state.model_copy(
            update={
                "record": state.record.model_copy(
                    update={"opened_message_id": MessageId("opened")}
                )
            }
        )
    return happens(
        state,
        ADMIT_INFERENCE,
        inference_admission(
            state, lineage, inference_id=inference_id, defaults=defaults, at=at
        ),
    )


def with_code(
    state: ContextState,
    *,
    code_run_id: CodeRunId = CODE_RUN,
    claim_id: MessageId = CODE_CLAIM,
    at: float = 2.0,
) -> ContextState:
    """The Context while code runs, submitted by its Inference if it has one."""

    inference = state.code_runs.active_inference()
    revision = state.code_runs.goal_revision.value
    state = happens(
        state,
        SUBMIT_CODE_RUN,
        SubmitCodeRun(
            submission=CodeRunSubmission(
                code_run_id=code_run_id,
                context_id=state.record.context_id,
                canonical_code="pass",
                inputs=CodeRuntimePreparation(args=encoded_python_value({})),
                goal_revision=revision,
                inference_origin=None if inference is None else inference.origin,
                inference_turn=None if inference is None else 0,
            ),
            message_id=MessageId(f"{code_run_id}:submitted"),
            occurred_at=OccurredAt(at),
            source=SOURCE,
        ),
    )
    return happens(
        state,
        CLAIM_CODE_RUN,
        ClaimCodeRun(
            claim=CodeRunClaim(
                code_run_id=code_run_id,
                context_id=state.record.context_id,
                claim_id=claim_id,
                goal_revision=revision,
            ),
            message_id=claim_id,
            occurred_at=OccurredAt(at),
            source=SOURCE,
        ),
    )


def active_inference(state: ContextState) -> InferenceAdmission:
    inference = state.code_runs.active_inference()
    if inference is None:
        raise ValueError("No Inference answers this Context")
    return inference


def code_caller(state: ContextState, operation_id: str) -> ContextCaller:
    """Who a call of the Context's running code acts as."""

    return ContextCaller(
        context_id=state.record.context_id,
        run_id=None,
        operation_id=OperationId(operation_id),
    )
