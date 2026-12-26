"""What one recorded call of code is, and what it may do."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol, TypeVar

import anyio
from anyio import to_thread
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.context_operations import (
    ContextCaller,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.effect_admission import (
    EffectClaim,
)
from perdura.abi.execution.python_value import (
    PythonValueRef,
)
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationAuthorizationState,
    OperationRecord,
    SyscallName,
    SyscallResult,
)
from perdura.abi.execution.syscall_wait import bound_code_end, tell_person_asked
from perdura.abi.execution.verified_route import (
    GrantedObject,
)
from perdura.abi.json import (
    JsonObject,
    JsonValue,
    validate_json_object_projection,
)
from perdura.abi.plugin.host_ports import (
    PreparedEffect,
    PreparedEffectPort,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    ContextPermissionObject,
    FilesystemRefusalAliases,
    LivePermissionResolver,
    PermissionDisclosureContext,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    RequestDisplay,
)
from perdura.app.authorization_review import complete_recorded_ancestor_reviews
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
)
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.runtime.context_execution_access import (
    LocalContextExecutionAccess,
    only_notes,
    require_recorded_call,
)
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.execution.pre_effect_authorization import (
    AuthorizationVerdict,
    approval_verdict,
    authorization_note_target,
    note_authorization,
    requested_requirements,
)
from perdura.infra.runtime.object_grant import (
    Refusal,
    grant_with_approval,
    unwrap_grant,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.infra.runtime.sandbox.send_places import bound_send_place
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
    AdmitPermissionApproval,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.call_source import require_live_call
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.operation_source import CodeRunOperationSource
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import (
    BuiltContext,
)
from perdura.kernel.context.rows import (
    MESSAGE,
    OPERATION,
    context_of,
    context_record,
)
from perdura.kernel.inbox.claims import calling_code
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import (
    NativeOperationRecord,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
)
from perdura.primitive.text_redaction import (
    REDACTION_PLACEHOLDER,
    secret_argument_replacements,
)
from returns.result import Result

_Granted = TypeVar("_Granted")


class CallSources(Protocol):
    """The source versions one call rests on."""

    @property
    def versions(self) -> tuple[SourceRead, ...]: ...

    async def confirm_pages(self) -> None:
        """Ask the pages again when the call waited for an approval."""
        ...

    async def confirm_held(self) -> None:
        """Compare files and Runtime revisions; the caller holds the Context."""
        ...


class PermissionCards(Protocol):
    """Grants what a call asks for, or posts the card that asks a person."""

    async def grant_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        revision: object,
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display: RequestDisplay | None = None,
        started_with: tuple[PermissionRequirement, ...] = (),
    ) -> Result[GrantedObject, Refusal]: ...


@dataclass
class _AdmittedEffect:
    """What the admission of a call's one effect stated and was granted."""

    needs_its_code: bool = False
    started_with: list[PermissionRequirement] = field(default_factory=list)


@dataclass(frozen=True)
class RecordedCall:
    """One recorded call of code: its rows, its authority and its commits.

    It knows no capability and no operation by name.
    """

    contexts: ContextSupervisor
    access: LocalContextExecutionAccess
    commands: ContextCommandAdmission
    coordinator: ContextAdmissionCoordinator
    configurations: ContextRuntimeQueries
    context_id: ContextId
    operation_id: OperationId
    operation_origin: CodeRunOperationOrigin
    instance_root: Path
    clock: Callable[[], OccurredAt]
    deadline_factory: Callable[[], LocalDeadline]
    user_timezone: str | None
    live_permissions: LivePermissionResolver
    cards: Callable[["RecordedCall", int], PermissionCards]
    # As the registry of the code states them, read once for the whole call.
    secret_parameters: tuple[str, ...] = ()
    sources: CallSources | None = None
    # Shared with the Operations this call goes on as.
    _handed_out: list[str] = field(default_factory=list, repr=False)
    _posted_message_ids: list[MessageId] = field(default_factory=list, init=False)
    _committed: list[CommandId] = field(default_factory=list, init=False)
    _effect: _AdmittedEffect = field(default_factory=_AdmittedEffect, init=False)

    def for_operation(self, operation_id: str) -> "RecordedCall":
        """This call, acting for the ongoing Operation this call started."""

        return replace(self, operation_id=OperationId(operation_id))

    @property
    def needs_its_code(self) -> bool:
        """Whether only the code that made this call can use what it gives."""

        return self._effect.needs_its_code

    @property
    def code_claim_id(self) -> MessageId:
        return self.operation_origin.claim_message_id

    @property
    def source_versions(self) -> tuple[SourceRead, ...]:
        return () if self.sources is None else self.sources.versions

    async def configuration_held(self, state: ContextNow) -> BuiltContext:
        """The configuration code reads now."""

        self.coordinator.require_held()
        return await self.configurations.configuration_for_held(state)

    @property
    def caller(self) -> ContextCaller:
        return ContextCaller(
            context_id=self.context_id,
            run_id=None,
            operation_id=self.operation_id,
        )

    @property
    def committed_message_ids(self) -> tuple[MessageId, ...]:
        return tuple(dict.fromkeys(self._posted_message_ids))

    async def read[AnswerT](
        self, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        """Ask the rows of the Context this call belongs to."""

        return await self.contexts.read(self.context_id, question)

    def read_at_once[AnswerT](
        self, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return self.contexts.read_at_once(self.context_id, question)

    def tool_call_operations(self, invocation_key: str) -> tuple[OperationRecord, ...]:
        def made(rows: ContextRows) -> tuple[OperationRecord, ...]:
            self.recorded(rows)
            return tuple(
                item
                for item in rows.where(OPERATION, "claim", str(self.code_claim_id))
                if item.request.invocation_key == invocation_key
            )

        return self.read_at_once(made)

    async def require_callable_availability(
        self, name: str, *, provider_owner: str
    ) -> None:
        async with self.coordinator.held():
            state = await self.live_held()
            source = await self.read(self.recorded)
            if str(source.request.name) != name:
                raise ContextAccessDenied(
                    "Structural admission requires the exact native operation"
                )
            queries = self.configurations
            configuration = await self.configuration_held(state)
            condition = queries.runtime_for(
                configuration
            ).registry.resolve_syscall_availability(name, provider_owner=provider_owner)
            # An internal native operation may have no public callable in this
            # provider. Its typed target preparation remains authoritative.
            if condition is None:
                return
            arguments = validate_json_object_projection(
                source.request.arguments,
                location="Registered native operation arguments",
            )
            if not condition.allows(
                configuration.layer,
                caller=self.context_id,
                arguments=arguments,
            ):
                raise ContextAccessDenied(
                    "Registered operation is not available to this caller and target"
                )

    async def live_held(self) -> ContextNow:
        """The Context of this call, while the call may still act in it.

        It answers before and after the start of the effect. A provider command
        asks ``access.now``, which answers for a started call only.
        """

        self.coordinator.require_held()
        state = await self.access.preparation_state(self.caller)
        await self.read(self.recorded)
        return state

    async def validate(self, name: str, arguments: JsonObject) -> ContextNow:
        """`live_held`, for a call recorded with this name and these arguments."""

        state = await self.live_held()
        await self.require_recorded(name, arguments)
        return state

    async def require_recorded(self, name: str, arguments: JsonObject) -> None:
        source = await self.read(self.recorded)
        require_recorded_call(
            source.request,
            SyscallName(name),
            arguments,
            secret_parameters=self.secret_parameters,
            repository=FilesystemPythonValueRepository(
                context_store_root(self.instance_root, self.context_id)
            ),
        )

    def recorded(self, rows: RowReader) -> NativeOperationRecord:
        operation = rows.get(OPERATION, str(self.operation_id))
        if (
            operation is None
            or operation.context_id != self.context_id
            or operation.run_id is not None
            or operation.origin != self.operation_origin
        ):
            raise ContextAccessDenied("Operation does not match its admitted origin")
        return operation

    def goal_epoch(self, rows: RowReader) -> int:
        """The goal this call was admitted under."""

        authorization = self.recorded(rows).authorization
        return (
            context_of(rows).permission_goal_epoch
            if authorization is None
            else authorization.goal_epoch
        )

    def source(self, goal_epoch: int | None = None) -> CodeRunOperationSource:
        """This call as the source of a request, under the goal it was admitted for."""

        return CodeRunOperationSource(
            context_id=self.context_id,
            claim_message_id=self.code_claim_id,
            operation_id=self.operation_id,
            goal_epoch=self.read_at_once(self.goal_epoch)
            if goal_epoch is None
            else goal_epoch,
        )

    async def submit(self, command: Command) -> AppendReceipt:
        self.coordinator.require_held()
        if command.name != ADMIT_PERMISSION_APPROVAL and not only_notes(command):
            # Later commits belong to an effect that already began.
            if self.sources is not None and not self._committed:
                await self.sources.confirm_held()
            self._committed.append(command.command_id)
        receipt = await self.access.submit(self.caller, command)
        posted_id: MessageId | None = None
        if command.name == POST_MESSAGE:
            if not isinstance(command.data, PostCommunicationMessage):
                raise TypeError("Post Message command requires its canonical payload")
            posted_id = command.data.message.message_id
        elif command.name == ADMIT_PERMISSION_APPROVAL:
            if not isinstance(command.data, AdmitPermissionApproval):
                raise TypeError("Approval admission requires its canonical payload")
            # A card already pending for the same objects is reused, not posted.
            if command.data.post.message.message_id in receipt.message_ids:
                posted_id = command.data.post.message.message_id
        if posted_id is not None:
            if posted_id not in receipt.message_ids:
                raise RuntimeError("Post Message receipt omitted the committed message")
            self._posted_message_ids.append(posted_id)
        return receipt

    def command_id(self, operation: str) -> CommandId:
        return CommandId(f"syscall:{self.operation_id}:{operation}")

    def secret_replacements(self, arguments: JsonObject) -> tuple[tuple[str, str], ...]:
        """The secrets among these arguments, each with what a text shows for it."""

        self.read_at_once(self.recorded)
        return secret_argument_replacements(arguments, self.secret_parameters)

    def hand_out(self, secret: str) -> None:
        self._handed_out.append(secret)

    def handed_out_replacements(self) -> tuple[tuple[str, str], ...]:
        """The values this call was handed, each with what an error shows for it."""

        return tuple(
            (secret, REDACTION_PLACEHOLDER)
            for secret in dict.fromkeys(self._handed_out)
        )

    def context_read_requirement(self) -> PermissionRequirement:
        return self.context_requirement(PermissionLevel.READ)

    def context_requirement(self, level: PermissionLevel) -> PermissionRequirement:
        return PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, context_id=self.context_id
            ),
            level=level,
        )

    async def may_read_context_held(self, reason: str) -> None:
        read = self.context_read_requirement()
        await self.require_permissions_held((read,), ownership=(read,), reason=reason)

    def committed_under_hold(self, prepared: PreparedEffectPort) -> PreparedEffect:
        """The one commit of a prepared effect.

        The call is checked once more, live and permitted, in the hold its
        effect commits in.
        """

        async def commit(
            _caller: ContextCaller, execution: StepKernelCtx
        ) -> SyscallResult | JsonValue:
            async with self.coordinator.held():
                await self.require_permissions_held(
                    prepared.requirements,
                    reason="Execute the exact prepared effect",
                    ownership=prepared.ownership,
                    disclosure=prepared.disclosure,
                    refusal_aliases=prepared.refusal_aliases,
                    display=prepared.display,
                )
                return await prepared.invoke(execution)

        return PreparedEffect(
            provider_input=self.caller,
            _execute=commit,
            requirements=prepared.requirements,
            ownership=prepared.ownership,
            disclosure=prepared.disclosure,
            target_evidence=prepared.target_evidence,
            refusal_aliases=prepared.refusal_aliases,
            _close=prepared.close,
            display=prepared.display,
        )

    def _require_live_source(self, rows: RowReader) -> None:
        require_live_call(
            rows,
            self.recorded(rows),
            goal_epoch=self.goal_epoch(rows),
            require_interactive=False,
        )

    def _standing_grants(self) -> tuple[AlwaysAllowEntry, ...]:
        """What a person allowed for good, as Settings hold it now."""

        return self.configurations.security.always_allow

    async def _grant_waiting(
        self, attempt: Callable[[], Awaitable[_Granted]]
    ) -> _Granted:
        async def attempt_or_wait() -> _Granted:
            await self._wait_for_open_card()
            return await attempt()

        return await grant_with_approval(
            coordinator=self.coordinator,
            contexts=self.contexts,
            context_id=self.context_id,
            validate_source=self._require_live_source,
            standing=self._standing_grants,
            code_end=await self._end_of_waiting_code(),
            note=self._note_pre_effect_authorization,
            attempt=attempt_or_wait,
        )

    async def _end_of_waiting_code(self) -> anyio.Event | None:
        """The end of the code that waits for this call, if any waits.

        No code waits for a call that already gave its Handle: its work goes on
        after that code, and so does what the work asks a person.
        """

        code_end = bound_code_end(self.operation_id)
        if code_end is None or await self.read(
            lambda rows: self.recorded(rows).returned_handle
        ):
            return None
        return code_end

    async def _wait_for_open_card(self) -> None:
        """Wait on the card this call of code already asked, if it is unanswered.

        A preparation posts the card under its own hold and waits in a later
        attempt. Its code may be cancelled or end between the two, or during
        that attempt, and may then ask nothing: evaluating the permissions
        again would fail a call that only waits. The wait itself decides what
        becomes of a call whose code is gone. A call continued after its code
        ended waits for nothing and is evaluated.
        """

        if await self._end_of_waiting_code() is None:
            return
        asked = await self.read(self._open_card)
        if not asked:
            return
        raise PermissionRequiredError(
            requirements=tuple(requirement for requirement, _ in asked),
            request_message_ids=tuple(message_id for _, message_id in asked),
        )

    def _open_card(
        self, rows: RowReader
    ) -> tuple[tuple[PermissionRequirement, MessageId], ...]:
        operation = self.recorded(rows)
        authorization = operation.authorization
        if (
            authorization is None
            or approval_verdict(rows, operation) is not AuthorizationVerdict.PENDING
        ):
            return ()
        return tuple(
            (requirement, message_id)
            for message_id in authorization.request_message_ids
            if (card := rows.get(MESSAGE, str(message_id))) is not None
            and isinstance(card.content, InteractionRequestContent)
            and isinstance(card.content.request, ApprovalRequest)
            for requirement in requested_requirements(card.content.request.permissions)
        )

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display: RequestDisplay | None = None,
    ) -> GrantedObject:
        """Grant the requirements once, waiting outside the hold for a decision."""

        async def attempt(*, waits: bool = True) -> GrantedObject:
            return await self.require_permissions_held(
                requirements,
                reason=reason,
                ownership=ownership,
                disclosure=disclosure,
                refusal_aliases=refusal_aliases,
                display=display,
                waits=waits,
            )

        if self.coordinator.held_by_current_task():
            return await attempt(waits=False)
        return await self._grant_waiting(attempt)

    async def admit_prepared_effect(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display: RequestDisplay | None = None,
        needs_its_code: bool = False,
        claim: EffectClaim,
    ) -> GrantedObject:
        """Recheck this effect and append its one execution claim under one hold.

        A missing approval waits outside the hold. The hold ends before the
        caller enters the provider. A denial or a lost claim does not enter.
        """

        self._effect.needs_its_code = needs_its_code

        async def attempt() -> GrantedObject:
            granted = await self.require_permissions_held(
                requirements,
                reason=reason,
                ownership=ownership,
                disclosure=disclosure,
                refusal_aliases=refusal_aliases,
                display=display,
            )
            if self.sources is not None:
                await self.sources.confirm_held()
            await claim()
            self._effect.started_with.extend(requirements)
            return granted

        if self.coordinator.held_by_current_task():
            return await attempt()
        if self.sources is not None:
            await self.sources.confirm_pages()
        return await self._grant_waiting(attempt)

    async def require_permissions_held(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...],
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display: RequestDisplay | None = None,
        waits: bool = False,
    ) -> GrantedObject:
        """Grant the requirements, or post the card of what is missing and refuse.

        Nobody waits for a card posted by the commit of a started call. What
        the call was started with and has lost since is refused without one,
        unless this caller `waits`.
        """

        state = await self.live_held()
        if (await self.read(self.recorded)).authorization is not None:
            await complete_recorded_ancestor_reviews(
                contexts=self.contexts,
                context_id=self.context_id,
                operation_id=self.operation_id,
                now=self.contexts.now,
                read_receipt=self.contexts.read_command_receipt,
                get_message=self.contexts.get_message,
                submit=lambda writer_id, command: self.commands.submit_held(
                    writer_id, command, deadline=self.deadline_factory()
                ),
                occurred_at=self.clock(),
            )
        return unwrap_grant(
            await self.cards(
                self, state.record.permission_goal_epoch
            ).grant_permissions(
                requirements,
                reason=reason,
                ownership=ownership,
                disclosure=disclosure,
                refusal_aliases=refusal_aliases,
                display=display,
                revision=self.permission_revision(),
                started_with=() if waits else tuple(self._effect.started_with),
            )
        )

    async def _note_pre_effect_authorization(
        self,
        message_ids: tuple[MessageId, ...],
        state: OperationAuthorizationState,
    ) -> None:
        """Record the wait or the grant while this operation has not entered.

        The note is skipped once the provider barrier has marked EXECUTING.
        A grant keeps the card and goal already stored on the operation.
        """

        if (
            state is OperationAuthorizationState.AWAITING
            and (place := bound_send_place()) is not None
        ):
            # Nobody knows when a person answers: later sends go ahead.
            place.give_up()

        if not message_ids:
            return
        operation, current_epoch = await self.read(
            lambda rows: (
                rows.get(OPERATION, str(self.operation_id)),
                context_of(rows).permission_goal_epoch,
            )
        )
        if operation is None:
            return
        target = authorization_note_target(
            operation,
            state=state,
            request_message_ids=message_ids,
            goal_epoch=current_epoch,
        )
        if target is not None:
            noted_ids, goal_epoch = target
            await note_authorization(
                self.submit,
                operation=operation,
                state=state,
                request_message_ids=noted_ids,
                goal_epoch=goal_epoch,
                needs_its_code=self.needs_its_code,
                occurred_at=self.clock(),
            )
        if state is OperationAuthorizationState.AWAITING:
            tell_person_asked(self.operation_id)

    def code_author(self) -> str:
        claim, record = self.read_at_once(
            lambda rows: (calling_code(rows, self.recorded(rows)), context_record(rows))
        )
        if claim is None:
            raise ContextAccessDenied("This operation was not made by code")
        name = (record.title or "").strip() or "Agent"
        return f"{name} ({record.context_id}), code {claim.code_run_id}"

    def permission_revision(self) -> object:
        try:
            return self.configurations.permission_revision(self.context_id)
        except (ContextRuntimeUnavailableError, ValueError):
            return object()

    async def python_value_fingerprint(self, reference: PythonValueRef) -> str:
        repository = FilesystemPythonValueRepository(
            context_store_root(self.instance_root, self.context_id)
        )
        return await to_thread.run_sync(repository.fingerprint, reference)
