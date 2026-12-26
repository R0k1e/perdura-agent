"""A Context whose rows come from what happened in it.

A person writes, the Agent answers with an Inference, its code runs, reads files
and ends: each is the Command the Host sends, on one real store. A test says
what happened and reads what the Context then holds, so no test decides which
rows an event leaves.
"""

from collections.abc import Mapping
from pathlib import Path

from perdura.abi.context import ContextControlAction
from perdura.abi.context_resources import ContextResourceGrant
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.file_read_capture import CapturedSourceReads
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationAuthorization,
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.permission import ObjectPermissionRule, PermissionConfiguration
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.communication.channel_rows import (
    CHANNEL_COMMANDS,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.interaction_rows import INTERACTION_COMMANDS
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.context.admission_commands import (
    admission_commands,
    resolve_inference_configuration,
)
from perdura.kernel.context.code_run_commands import CODE_RUN_COMMANDS
from perdura.kernel.context.code_run_definitions import (
    CLAIM_CODE_RUN,
    END_INFERENCE,
    SETTLE_CODE_RUN,
    ClaimCodeRun,
    EndInference,
    InferenceEnded,
    SettleCodeRun,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_state import (
    SUBMIT_CODE_RUN,
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
    InferenceAdmission,
    InferencePhase,
)
from perdura.kernel.context.commands import (
    ADMIT_CONVERSATION_INFERENCE,
    ADMIT_INFERENCE,
    OPEN_CONTEXT,
    AdmitConversationInference,
    AdmitInference,
    OpenContext,
)
from perdura.kernel.context.context_sections import ContextEdit
from perdura.kernel.context.control import CONTROL_CONTEXT, ControlContext
from perdura.kernel.context.control_commands import CONTROL_COMMANDS
from perdura.kernel.context.conversation import (
    InferenceInvocation,
    RunCommunicationOrigin,
)
from perdura.kernel.context.creation_rows import CREATION_COMMANDS
from perdura.kernel.context.declaration_commands import DECLARATION_COMMANDS
from perdura.kernel.context.events.firing_rows import FIRING_COMMANDS
from perdura.kernel.context.events.subscription_rows import SUBSCRIPTION_COMMANDS
from perdura.kernel.context.inference_admission import (
    TERMINATE_INFERENCE,
    TerminateInference,
)
from perdura.kernel.context.inference_commands import INFERENCE_COMMANDS
from perdura.kernel.context.lifecycle_commands import (
    FINALIZE_CONTEXT_CLOSE,
    OPERATOR_LIFECYCLE_COMPONENT,
    REOPEN_CONTEXT,
    REQUEST_CONTEXT_CLOSE,
    FinalizeContextClose,
    ReopenContext,
    RequestContextClose,
)
from perdura.kernel.context.lifecycle_rows import LIFECYCLE_COMMANDS
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.received_rows import RECEIVED_COMMANDS
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.result_delivered_rows import RESULT_DELIVERED_COMMANDS
from perdura.kernel.context.routing_rows import ROUTING_COMMANDS
from perdura.kernel.context.rows import (
    INFERENCE,
    OPERATION,
    ContextTransaction,
    context_record,
)
from perdura.kernel.context.security_commands import (
    CHANGE_CONTEXT_PERMISSIONS,
    CHANGE_CONTEXT_RESOURCE_GRANTS,
    ChangeContextPermissions,
    ChangeContextResourceGrants,
)
from perdura.kernel.context.shown_rows import SHOWN_COMMANDS
from perdura.kernel.context.work.delegation_rows import DELEGATION_COMMANDS
from perdura.kernel.context.work.item_rows import WORK_COMMANDS
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.inbox.claims import goal_revision
from perdura.kernel.inbox.lost_input_notice import LOST_INPUT_COMMANDS
from perdura.kernel.instance.settings_models import ResolvedSettings
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.kernel.messaging.row_commands import RowCommand
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.maintenance_round import idle_maintenance_inference_id
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
    RecordSyscallAuthorization,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.kernel.syscall.operation_rows import OPERATION_COMMANDS
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
)
from pydantic import BaseModel

from helpers.context_definitions import context_message_registry
from helpers.context_execution import responsible_descriptor
from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from helpers.conversation_rows import post
from helpers.python_values import encoded_python_value
from helpers.stored_context import StoredContext

CONTEXT_COMMANDS: Mapping[CommandName, RowCommand[ContextTransaction]] = {
    **LIFECYCLE_COMMANDS,
    **CHANNEL_COMMANDS,
    **CREATION_COMMANDS,
    **ROUTING_COMMANDS,
    **RESULT_DELIVERED_COMMANDS,
    **MESSAGE_COMMANDS,
    **INTERACTION_COMMANDS,
    **RECEIVED_COMMANDS,
    **CONTROL_COMMANDS,
    **DECLARATION_COMMANDS,
    **admission_commands(lambda _configuration, _plugin, _name: True),
    **INFERENCE_COMMANDS,
    **CODE_RUN_COMMANDS,
    **SHOWN_COMMANDS,
    **SUBSCRIPTION_COMMANDS,
    **FIRING_COMMANDS,
    **WORK_COMMANDS,
    **DELEGATION_COMMANDS,
    **LOST_INPUT_COMMANDS,
    **OPERATION_COMMANDS,
}
PROVISIONED = MessageId("provisioned")
_DEFAULTS = ResolvedSettings(values=ExecutionSettings(), origin={})


class LivedContext(StoredContext):
    """One Context and what happened in it, in the order it was told."""

    def __init__(self, store: ContextStore) -> None:
        super().__init__(store, commands=CONTEXT_COMMANDS, time=1.0)
        self._sent = 0

    async def happens(self, name: CommandName, data: BaseModel) -> None:
        """Send one Command as the Host does. Time goes on by a second."""

        self._sent += 1
        self.time += 1.0
        await self.store.run(
            dict(CONTEXT_COMMANDS), name, data, command_id=f"lived-{self._sent}"
        )

    async def hears(self, text: str) -> MessageId:
        """The person writes in the Agent's own conversation."""

        context_id = self.store.context_id
        await self.happens(
            POST_MESSAGE,
            post(
                text,
                sender=dashboard_endpoint_id(context_id),
                at=self.time,
                channel_id=operator_channel_id(context_id),
            ),
        )
        return MessageId(text)

    async def answers(
        self,
        message_id: MessageId,
        *,
        claims: tuple[MessageId, ...] = (),
        inference_id: str | None = None,
        channel_id: ChannelId | None = None,
    ) -> InferenceAdmission:
        """An Inference is admitted to answer one message."""

        context_id = self.store.context_id
        lineage = await self._lineage()
        identity = OperationId(inference_id or f"answers-{message_id}")
        await self.happens(
            ADMIT_CONVERSATION_INFERENCE,
            AdmitConversationInference(
                invocation=InferenceInvocation(
                    context_id=context_id,
                    operation_id=identity,
                    communication_origin=RunCommunicationOrigin(
                        channel_id=channel_id or operator_channel_id(context_id),
                        source_context_id=context_id,
                        message_id=message_id,
                    ),
                ),
                configuration=await self.store.read(
                    lambda rows: resolve_inference_configuration(
                        rows, lineage, defaults=_DEFAULTS, input_message_id=message_id
                    )
                ),
                responsible=responsible_descriptor(context_id),
                claimed_input_ids=claims,
                message_id=MessageId(f"{identity}:admitted"),
                occurred_at=OccurredAt(self.time),
                source=SOURCE,
            ),
        )
        return await self._admitted(identity)

    async def maintains(self, wake: MessageId) -> InferenceAdmission:
        """A Maintenance is admitted because of `wake`, and stages the context."""

        identity = idle_maintenance_inference_id(self.store.context_id, wake)
        return await self._wakes(identity, wake, maintenance=True)

    async def goes_on(
        self, wake: MessageId, *, settings: ExecutionSettings | None = None
    ) -> InferenceAdmission:
        """An Inference is admitted for something other than a message.

        `settings` are what the Instance states when it is admitted.
        """

        return await self._wakes(
            OperationId(f"answers-{wake}"), wake, settings=settings
        )

    async def _lineage(self) -> ContextLineage:
        """This Context below its parent, which declares nothing."""

        record = await self.store.read(context_record)
        if record.parent_context_id is None:
            return ContextLineage(nodes=(record,))
        parent = record.model_copy(
            update={
                "context_id": record.parent_context_id,
                "parent_context_id": None,
                "declarations": ContextDeclarations(),
            }
        )
        return ContextLineage(nodes=(parent, record))

    async def _wakes(
        self,
        identity: OperationId,
        wake: MessageId,
        *,
        maintenance: bool = False,
        settings: ExecutionSettings | None = None,
    ) -> InferenceAdmission:
        context_id = self.store.context_id
        lineage = await self._lineage()
        defaults = (
            _DEFAULTS
            if settings is None
            else ResolvedSettings(values=settings, origin={})
        )
        await self.happens(
            ADMIT_INFERENCE,
            AdmitInference(
                invocation=InferenceInvocation(
                    context_id=context_id,
                    operation_id=identity,
                    wake_message_id=wake,
                    maintenance=maintenance,
                ),
                lineage=lineage,
                configuration=await self.store.read(
                    lambda rows: resolve_inference_configuration(
                        rows, lineage, defaults=defaults, input_message_id=wake
                    )
                ),
                responsible=responsible_descriptor(context_id),
                message_id=MessageId(f"{identity}:admitted"),
                occurred_at=OccurredAt(self.time),
                source=SOURCE,
            ),
        )
        return await self._admitted(identity)

    async def _admitted(self, identity: OperationId) -> InferenceAdmission:
        admitted = await self.store.read(lambda rows: rows.get(INFERENCE, identity))
        assert admitted is not None
        return admitted

    def next_turn(self) -> int:
        """A turn no earlier code of this Context was submitted in."""

        return self._sent

    async def runs(
        self,
        name: str,
        inference: InferenceAdmission | None = None,
        *,
        code: str | None = "pass",
        turn: int = 0,
        **submitted: object,
    ) -> CodeRunClaim:
        """Code is submitted, by an Inference or by nobody, and starts to run."""

        revision = await self.store.read(goal_revision)
        submission = CodeRunSubmission.model_validate(
            {
                "code_run_id": CodeRunId(name),
                "context_id": self.store.context_id,
                "canonical_code": code,
                "inputs": CodeRuntimePreparation(args=encoded_python_value({})),
                "goal_revision": revision,
                "inference_origin": None if inference is None else inference.origin,
                "inference_turn": None if inference is None else turn,
                **submitted,
            }
        )
        await self.happens(
            SUBMIT_CODE_RUN,
            SubmitCodeRun(
                submission=submission,
                provider_completion=None
                if inference is None
                else _said("", "tool_calls", code=code),
                requested_at=None if inference is None else OccurredAt(self.time),
                message_id=MessageId(f"{name}:submitted"),
                occurred_at=OccurredAt(self.time),
                source=SOURCE,
            ),
        )
        claim = CodeRunClaim(
            code_run_id=submission.code_run_id,
            context_id=submission.context_id,
            claim_id=MessageId(f"{name}:claimed"),
            goal_revision=revision,
            control_revision=(await self.store.read(context_record)).control_revision,
        )
        await self.happens(
            CLAIM_CODE_RUN,
            ClaimCodeRun(
                claim=claim,
                message_id=claim.claim_id,
                occurred_at=OccurredAt(self.time),
                source=SOURCE,
            ),
        )
        return claim

    async def ends(
        self,
        claim: CodeRunClaim,
        *,
        reads: tuple[SourceRead, ...] = (),
        edit: ContextEdit | None = None,
        outcome: CodeRunOutcome = CodeRunOutcome.SUCCEEDED,
        awaited: bool = True,
        **reported: object,
    ) -> MessageId:
        """Code ends, with the files it read and the edit it left."""

        settled = MessageId(f"{claim.code_run_id}:settled")
        await self.happens(
            SETTLE_CODE_RUN,
            SettleCodeRun(
                settlement=CodeRunSettlement.model_validate(
                    {
                        "claim": claim,
                        "outcome": outcome,
                        "source_reads": CapturedSourceReads(
                            operation_id=OperationId(f"{claim.code_run_id}:read"),
                            reads=reads,
                        )
                        if reads
                        else None,
                        "context_edit": edit,
                        **reported,
                    }
                ),
                awaited=awaited,
                message_id=settled,
                occurred_at=OccurredAt(self.time),
                source=SOURCE,
            ),
        )
        return settled

    async def calls(
        self,
        claim: CodeRunClaim,
        name: str,
        arguments: dict[str, object],
        *,
        phase: OperationPhase = OperationPhase.EXECUTING,
        gives_handle: bool = False,
    ) -> NativeOperationRecord:
        """Running code makes a call, which starts at once unless `phase` says not."""

        identity = OperationId(f"call-{claim.code_run_id}-{self._sent + 1}")
        at = OccurredAt(self.time + 1.0)
        await self.happens(
            RECORD_OPERATION,
            RecordOperation(
                operation_id=identity,
                occurred_at=at,
                request=RecordSyscallRequest(
                    operation_id=identity,
                    context_id=self.store.context_id,
                    run_id=None,
                    origin=CodeRunOperationOrigin(claim_message_id=claim.claim_id),
                    request=SyscallRequest.model_validate(
                        {
                            "name": name,
                            "result_authority": MessageAuthority.RUNTIME,
                            "arguments": arguments,
                        }
                    ),
                    message_id=MessageId(f"{identity}:requested"),
                    occurred_at=at,
                    deadline_at=None,
                    host_handle_source_operation_id=None,
                ),
                started=RecordSyscallExecutionStarted(
                    operation_id=identity,
                    message_id=MessageId(f"{identity}:started"),
                    occurred_at=at,
                    returned_handle=gives_handle,
                )
                if phase is OperationPhase.EXECUTING
                else None,
            ),
        )
        return await self.call(identity)

    async def call(self, identity: OperationId) -> NativeOperationRecord:
        """What the Context holds of one call now."""

        held = await self.store.read(lambda rows: rows.get(OPERATION, str(identity)))
        assert held is not None
        return held

    async def asks(self, call: NativeOperationRecord, *cards: MessageId) -> None:
        """A call that has not started waits for a person to answer these cards."""

        goal = await self.store.read(
            lambda rows: context_record(rows).permission_goal_epoch
        )
        await self.happens(
            RECORD_OPERATION,
            RecordOperation(
                operation_id=call.operation_id,
                occurred_at=OccurredAt(self.time + 1.0),
                authorization=RecordSyscallAuthorization(
                    operation_id=call.operation_id,
                    authorization=OperationAuthorization(
                        state=OperationAuthorizationState.AWAITING,
                        request_message_ids=cards,
                        goal_epoch=goal,
                    ),
                    message_id=MessageId(f"{call.operation_id}:asks"),
                    occurred_at=OccurredAt(self.time + 1.0),
                ),
            ),
        )

    async def returns(
        self,
        call: NativeOperationRecord,
        value: object = None,
        *,
        sources: tuple[SourceRead, ...] = (),
    ) -> NativeOperationRecord:
        """A call ends with its result."""

        return await self._ends_call(
            call,
            {
                "outcome": OperationOutcome.SUCCEEDED,
                "result": {"value": value},
                "sources": sources,
            },
        )

    async def breaks(
        self,
        call: NativeOperationRecord,
        outcome: OperationOutcome = OperationOutcome.FAILED,
        *,
        taken_back: bool = False,
    ) -> NativeOperationRecord:
        """A call ends without a result."""

        return await self._ends_call(
            call,
            {
                "outcome": outcome,
                "error": SyscallError(
                    category=SyscallErrorCategory.INTERNAL,
                    code=SyscallErrorCode("broken"),
                    developer=DeveloperDiagnostic(summary="broken"),
                    agent_sentence="The call broke.",
                    details={},
                ),
                "taken_back": taken_back,
            },
        )

    async def _ends_call(
        self, call: NativeOperationRecord, end: dict[str, object]
    ) -> NativeOperationRecord:
        await self.happens(
            RECORD_OPERATION,
            RecordOperation(
                operation_id=call.operation_id,
                occurred_at=OccurredAt(self.time + 1.0),
                end=OperationEnd.model_validate(end),
                end_message_id=MessageId(f"{call.operation_id}:ended"),
            ),
        )
        return await self.call(call.operation_id)

    async def concludes(
        self, inference: InferenceAdmission, text: str = "Done.", *, turn: int = 0
    ) -> None:
        """The model's last turn calls no tool, which ends its Inference."""

        origin = inference.origin
        await self.happens(
            END_INFERENCE,
            EndInference(
                ended=InferenceEnded(
                    context_id=self.store.context_id,
                    inference_id=origin.operation_id,
                    goal_revision=await self.store.read(goal_revision),
                    inference_origin=origin,
                    provider_completion=_said(text, "stop"),
                    inference_turn=turn,
                    requested_at=OccurredAt(self.time),
                ),
                message_id=MessageId(f"{origin.operation_id}:ended"),
                occurred_at=OccurredAt(self.time),
                source=SOURCE,
            ),
        )

    async def fails(self, inference: InferenceAdmission, failure: RunFailure) -> None:
        """The active Inference ends with a failure."""

        inference_id = inference.origin.operation_id
        await self.happens(
            TERMINATE_INFERENCE,
            TerminateInference(
                context_id=self.store.context_id,
                inference_id=inference_id,
                phase=InferencePhase.FAILED,
                failure=failure,
                message_id=MessageId(f"{inference_id}:failed"),
                occurred_at=OccurredAt(self.time),
                source=SOURCE,
            ),
        )

    async def closes(self) -> None:
        """The Context stops new work, and closes once nothing runs in it."""

        await self.asked_to_close()
        await self.happens(
            FINALIZE_CONTEXT_CLOSE, await self.changes(FinalizeContextClose)
        )

    async def asked_to_close(self, *, by_a_person: bool = False) -> None:
        """Closing begins, or a person archives what a reclaim closes."""

        request = await self.changes(RequestContextClose)
        if by_a_person:
            source = SOURCE.model_copy(
                update={"component_id": OPERATOR_LIFECYCLE_COMPONENT}
            )
            request = request.model_copy(update={"source": source})
        await self.happens(REQUEST_CONTEXT_CLOSE, request)

    async def reopens(self, *ancestors: ContextRecord) -> None:
        """The closed Context opens again under these ancestors."""

        lineage = ContextLineage(
            nodes=(*ancestors, await self.store.read(context_record))
        )
        await self.happens(
            REOPEN_CONTEXT, await self.changes(ReopenContext, lineage=lineage)
        )

    async def changes[ChangeT: BaseModel](
        self, change: type[ChangeT], **fields: object
    ) -> ChangeT:
        """The input of one lifecycle Command at the present revision."""

        held = await self.store.read(context_record)
        return change.model_validate(
            {
                "context_id": held.context_id,
                "expected_revision": held.revision,
                "message_id": MessageId(f"{change.__name__}-{held.revision}"),
                "occurred_at": OccurredAt(self.time),
                "source": SOURCE,
                **fields,
            }
        )

    async def stops(self) -> None:
        """A person cancels the work of this Context."""

        await self._controlled(ContextControlAction.CANCEL)

    async def pauses(self) -> None:
        """A person pauses this Context."""

        await self._controlled(ContextControlAction.PAUSE)

    async def cancels(self) -> None:
        """A person cancels the work of this Context."""

        await self._controlled(ContextControlAction.CANCEL)

    async def resumes(self) -> None:
        """A person lets this paused Context go on."""

        await self._controlled(ContextControlAction.RESUME)

    async def _controlled(self, action: ContextControlAction) -> None:
        self.time += 1.0
        await self.happens(
            CONTROL_CONTEXT,
            ControlContext(
                context_id=self.store.context_id,
                action=action,
                message_id=MessageId(f"{action.value}-{self._sent}"),
                occurred_at=OccurredAt(self.time),
                source=SOURCE,
            ),
        )

    async def is_told(self, instructions: str) -> None:
        """The person replaces the instructions, which ends the work under them."""

        held = await self.store.read(context_record)
        await self.happens(
            CHANGE_CONTEXT_METADATA,
            ChangeContextMetadata(
                context_id=held.context_id,
                expected_revision=held.revision,
                instructions=instructions,
                message_id=MessageId(f"told-{held.revision}"),
                occurred_at=OccurredAt(self.time),
                source=SOURCE,
            ),
        )

    async def permits(self, *rules: ObjectPermissionRule) -> None:
        """The operator replaces the permission rules of this Context."""

        held = await self.store.read(context_record)
        await self.happens(
            CHANGE_CONTEXT_PERMISSIONS,
            ChangeContextPermissions(
                edit_intent_digest=None,
                context_id=held.context_id,
                expected_revision=held.revision,
                permissions=PermissionConfiguration(rules=rules),
                message_id=MessageId(f"permitted-{held.revision}"),
                occurred_at=OccurredAt(self.time),
                source=SOURCE,
            ),
        )

    async def shares(self, *grants: ContextResourceGrant) -> None:
        """The operator replaces what other Contexts may read here."""

        held = await self.store.read(context_record)
        await self.happens(
            CHANGE_CONTEXT_RESOURCE_GRANTS,
            ChangeContextResourceGrants(
                context_id=held.context_id,
                expected_revision=held.revision,
                resource_grants=grants,
                message_id=MessageId(f"shared-{held.revision}"),
                occurred_at=OccurredAt(self.time),
                source=SOURCE,
            ),
        )

    async def close(self) -> None:
        await self.store.log.close()

    async def reopened(self, path: Path) -> "LivedContext":
        """The same Context as a later Host process opens its store."""

        await self.close()
        log = await SQLiteMessageLog.open(
            path,
            definitions=context_message_registry(),
            scope=MessageScope.CONTEXT,
            owner_id=LogOwnerId(str(self.store.context_id)),
            existing_only=True,
        )
        later = LivedContext(ContextStore(log, self.store.context_id))
        later._sent, later.time = self._sent, self.time
        return later


async def open_lived_context(
    path: Path,
    *declared: PluginBinding,
    context_id: ContextId = CONTEXT,
    parent: ContextId | None = None,
    layer: AgentRole = AgentRole.PERSONAL,
    provisioned_by: MessageId = PROVISIONED,
) -> LivedContext:
    """A Context that was just opened: it can talk, and nothing was said."""

    store = await open_context_store(path, *declared, context_id=context_id)
    await store.step(lambda tx: _provision(tx, parent, layer, provisioned_by))
    context = LivedContext(store)
    await context.happens(
        OPEN_CONTEXT,
        OpenContext(
            context_id=context_id,
            provisioning_message_id=provisioned_by,
            initial_responsible=responsible_descriptor(context_id),
            parent_endpoint=None if parent is None else responsible_descriptor(parent),
            message_id=MessageId("opened"),
            occurred_at=OccurredAt(0.5),
            source=SOURCE,
        ),
    )
    return context


def _provision(
    tx: ContextTransaction,
    parent: ContextId | None,
    layer: AgentRole,
    provisioned_by: MessageId,
) -> None:
    """The row a new store begins with, before its Context is opened."""

    tx.put(
        tx.context.model_copy(
            update={
                "layer": layer,
                "provisioning_message_id": provisioned_by,
                "parent_context_id": parent,
                "opened_message_id": None,
            }
        )
    )


def _said(text: str, reason: str, *, code: str | None = None) -> object:
    """One answer of the model, which cost three tokens to ask and one to give."""

    return ModelCompletion(
        content=text,
        usage=UsageMetrics(input_tokens=3, output_tokens=1, total_tokens=4),
        finish_reason=reason,
        tool_calls=()
        if code is None
        else (ModelToolCall(call_id="call", name="code", arguments={"code": code}),),
    ).model_dump(mode="json")


__all__ = ["CONTEXT_COMMANDS", "LivedContext", "open_lived_context"]
