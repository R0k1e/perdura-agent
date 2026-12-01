"""Prepare exact native Run capabilities and recorded mailbox bindings."""

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from loguru import logger
from perdura.abi.context import ContextRevision
from perdura.abi.execution.file_write_capture import GroundedWriteGrant
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    MailboxItemKind,
    mailbox_item_kind,
)
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    parse_endpoint_id,
)
from perdura.infra.persistence.context.layout import (
    context_store_root,
)
from perdura.infra.runtime.execution.attachment_materialization import (
    materialize_context_attachments,
)
from perdura.infra.runtime.execution.long_text_spill import resolve_json_value
from perdura.infra.runtime.execution.work_item_step_bindings import (
    work_item_bindings_for_run,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.kernel.communication.queries import (
    channel_by_id,
    context_operator_channel,
)
from perdura.kernel.communication.transform import expand_attachment_paths
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.execution.admitted_history import admitted_step_floor
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.grounded_write_gate import grounded_write_grants
from perdura.kernel.execution.namespace_state import (
    RuntimeMailboxHandleType,
    StepMailboxBodyBinding,
    StepMailboxSnapshotBinding,
    StepRuntimeMailboxHandleBinding,
    StepRuntimePreparation,
)
from perdura.kernel.execution.runtime_context import (
    StepContextBinding,
    StepDashboardBinding,
    StepParentBinding,
    StepSettingsBinding,
)
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.execution.step_visible_messages import (
    recorded_step_visible_messages,
)
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import ContextId, MessageId, RunId, StepSeq


class ContextResidentReader(Protocol):
    def resident_state(self, context_id: ContextId) -> ContextState: ...


@dataclass(frozen=True)
class BoundStepRuntimePreparationResolver:
    access: ContextResidentReader
    context_id: ContextId
    instance_root: Path
    filesystem: ContextFilesystemProjection
    shown_root_index_grants: Callable[[RunRecord], tuple[tuple[str, str], ...]]
    commitment_authority: bool
    past_is_retrievable: bool

    def resolve(self, execution: CommittedStepExecution) -> StepRuntimePreparation:
        invocation = execution.run.invocation
        if invocation.context_id != self.context_id:
            raise ValueError("Step preparation belongs to another Context")
        state = self.access.resident_state(self.context_id)
        signature = state.record.goal_signature
        run = state.run(invocation.run_id)
        step = state.step(execution.step_id)
        if (
            run.phase not in {RunPhase.RUNNING, RunPhase.PAUSING}
            or step.terminal is not None
            or run.invocation != invocation
            or run.configuration != execution.run.configuration
            or run.driver != execution.run.driver
            or run.responsible_endpoint_id != execution.run.responsible_endpoint_id
        ):
            raise ValueError("Step preparation requires its current admitted Run")
        if (step.run_id, step.attempt, step.seq, step.started_message_id) != (
            invocation.run_id,
            execution.attempt,
            execution.step_index,
            execution.step_started_message_id,
        ):
            raise ValueError("Step preparation does not match committed execution")
        if run.started_at is None or run.admitted_message_id is None:
            raise ValueError("Step preparation requires a started Run")
        channel = context_operator_channel(state.communication, self.context_id)
        if channel is None:
            raise ValueError("Executing Context has no canonical operator Channel")
        parent = _parent_channel_binding(state, context_id=self.context_id)
        repository = FilesystemPythonValueRepository(
            context_store_root(self.instance_root, self.context_id)
        )
        arguments = (
            None
            if signature.arguments is None
            else repository.read(signature.arguments)
        )
        signature_contract = (
            None
            if signature.return_contract is None
            else repository.read(signature.return_contract)
        )

        filesystem = self.filesystem
        if (filesystem.context_id, filesystem.run_id) != (
            self.context_id,
            invocation.run_id,
        ):
            raise ValueError("Step preparation filesystem belongs to another Run")
        materialize_context_attachments(
            state=state,
            instance_root=self.instance_root,
            context_id=self.context_id,
            private_root=filesystem.shared_root,
        )
        floor = admitted_step_floor(step, past_is_retrievable=self.past_is_retrievable)
        historical = _historical_mailbox_snapshots(
            state,
            before_seq=execution.step_index,
            at_or_above=None if floor is None or floor < 0 else StepSeq(floor),
        )
        current = execution.agent_context.visible_messages
        handles = _mailbox_handle_bindings(
            state,
            run_id=invocation.run_id,
            step=execution.step_index,
            current_messages=current,
            historical_mailbox_snapshots=historical,
        )
        bodies = _mailbox_body_bindings(
            state,
            current_step=execution.step_index,
            value_repository=repository,
            current_messages=current,
            historical_mailbox_snapshots=historical,
        )
        return StepRuntimePreparation(
            context_id=self.context_id,
            run_id=invocation.run_id,
            step_id=execution.step_id,
            endpoint_id=run.responsible_endpoint_id,
            step=execution.step_index,
            workdir=filesystem.workdir,
            shared=filesystem.shared_root,
            user_root=filesystem.user_root,
            started_at=run.started_at,
            arguments=arguments,
            return_contract=signature_contract
            if state.record.goal_outcome is None
            else None,
            signature_return_contract=signature_contract,
            goal_return=execution.mode is StepMode.NORMAL,
            context=StepContextBinding(
                revision=ContextRevision(
                    context_id=self.context_id, revision=state.record.revision
                ),
                goal=state.record.goal,
                arguments_ref=signature.arguments,
                return_contract_ref=signature.return_contract,
                return_contract_excerpt=signature.return_contract_excerpt,
                opened_message_id=state.record.opened_message_id,
                reference_inputs=step.reference_inputs,
            ),
            settings=StepSettingsBinding(
                user_timezone=execution.settings.user_timezone,
            ),
            mailbox=_resolve_mailbox_messages(
                current,
                value_repository=repository,
                private_root=filesystem.shared_root,
            ),
            mailbox_handle_bindings=handles,
            mailbox_body_bindings=bodies,
            historical_mailbox_snapshots=tuple(
                snapshot.model_copy(
                    update={
                        "mailbox": _resolve_mailbox_messages(
                            snapshot.mailbox,
                            value_repository=repository,
                            private_root=filesystem.shared_root,
                        )
                    }
                )
                for snapshot in historical
            ),
            dashboard=StepDashboardBinding(
                session_id=str(self.context_id),
                channel_id=str(channel.definition.channel_id),
                context_id=self.context_id,
                owner_context_id=self.context_id,
                status=run.phase.value,
                display_name=str(channel.definition.name),
            ),
            parent=parent,
            work_item_bindings=work_item_bindings_for_run(
                state,
                run_id=invocation.run_id,
                user_timezone=execution.settings.user_timezone,
            )
            if self.commitment_authority
            else (),
            grounded_write_grants=grounded_write_grants(
                context_id=self.context_id,
                operations=state.operations,
            )
            + tuple(
                GroundedWriteGrant(path=os.path.realpath(path), sha256=digest)
                for path, digest in self.shown_root_index_grants(run)
            ),
            active_work_item_ids=tuple(
                sorted(
                    str(item.work_item_id)
                    for item in state.work.open_items(self.context_id)
                    if item.phase is WorkPhase.ACTIVE
                )
            )
            if self.commitment_authority
            else (),
            function_provenance_bound=True,
        )


def _parent_channel_binding(
    state: ContextState,
    *,
    context_id: ContextId,
) -> StepParentBinding | None:
    """Resolve only the already-created canonical Channel with this Context's parent."""

    parent_context_id = state.record.parent_context_id
    if parent_context_id is None:
        return None
    channel_id = parent_context_channel_id(context_id, parent_context_id)
    channel = channel_by_id(state.communication, channel_id)
    if channel is None or not channel.is_open:
        return None
    expected_members = frozenset(
        {
            context_endpoint_id(context_id),
            context_endpoint_id(parent_context_id),
        }
    )
    actual_members = frozenset(
        membership.endpoint_id
        for membership in state.communication.memberships
        if membership.channel_id == channel_id
    )
    if actual_members != expected_members:
        return None
    return StepParentBinding(
        channel_id=channel_id,
        owner_context_id=context_id,
    )


def _historical_mailbox_snapshots(
    state: ContextState,
    *,
    before_seq: StepSeq,
    at_or_above: StepSeq | None = None,
) -> tuple[StepMailboxSnapshotBinding, ...]:
    snapshots: list[StepMailboxSnapshotBinding] = []
    for prior_step in state.prior_history_steps(
        before_seq=before_seq, at_or_above=at_or_above
    ):
        recording = recorded_step_visible_messages(
            state.operations,
            state.step_prompts,
            prior_step.step_id,
        )
        if recording.visible_messages is None:
            continue
        snapshots.append(
            StepMailboxSnapshotBinding(
                step=prior_step.seq,
                mailbox=recording.visible_messages,
            )
        )
    return tuple(snapshots)


def _resolve_mailbox_messages(
    messages: tuple[AgentVisibleMessage, ...],
    *,
    value_repository: FilesystemPythonValueRepository,
    private_root: Path,
) -> tuple[AgentVisibleMessage, ...]:
    """Replace each long-text marker in a mailbox row with the whole body.

    An unavailable body stays a stated unavailable fact on the row. Preparation
    does not fail: the bounded display is already on the marker, the same way a
    missing Step report body leaves the bounded report intact.
    """

    resolved: list[AgentVisibleMessage] = []
    for message in messages:
        data = resolve_json_value(message.data, repository=value_repository)
        if not isinstance(data, dict):
            raise ValueError(
                "step_runtime_preparation._resolve_mailbox_messages: "
                "resolved mailbox data must remain a JSON object; "
                f"message_id={message.meta.message_id!r} "
                f"actual_type={type(data).__name__!r}"
            )
        resolved.append(
            message.model_copy(
                update={
                    "data": expand_attachment_paths(
                        data, private_root=str(private_root)
                    )
                }
            )
        )
    return tuple(resolved)


def _mailbox_body_bindings(
    state: ContextState,
    *,
    current_step: StepSeq,
    value_repository: FilesystemPythonValueRepository,
    current_messages: tuple[AgentVisibleMessage, ...],
    historical_mailbox_snapshots: tuple[StepMailboxSnapshotBinding, ...],
) -> tuple[StepMailboxBodyBinding, ...]:
    """Resolve retained Step stdout only for the sandbox mailbox view.

    The complete body remains in the Context-scoped Python value repository. This
    ephemeral binding makes it reachable through the existing ``item.gist``
    property without adding a second Agent method or embedding the body in a
    canonical Message/prompt snapshot.
    """

    steps = state.steps
    candidates = (
        *((current_step, message) for message in current_messages),
        *(
            (snapshot.step, message)
            for snapshot in historical_mailbox_snapshots
            for message in snapshot.mailbox
        ),
    )
    bindings: list[StepMailboxBodyBinding] = []
    seen: set[tuple[StepSeq, MessageId]] = set()
    for candidate_step, message in candidates:
        if message.meta.name != STEP_REPORT:
            continue
        raw_index = message.data.get("step_index")
        if type(raw_index) is not int:
            continue
        step = steps[raw_index] if 0 <= raw_index < len(steps) else None
        if step is None or step.execution is None:
            continue
        reference = step.execution.text_output.body_ref
        if reference is None:
            continue
        key = (candidate_step, message.meta.message_id)
        if key in seen:
            continue
        try:
            text = value_repository.read_text(reference)
        except Exception as error:
            # The normal bounded report remains available. A missing body is
            # reported by its existing storage/recovery authority rather than
            # turning runtime preparation into an unrelated mailbox failure.
            logger.debug(
                "[mailbox] retained Step report body unavailable; "
                "leaving the bounded report intact reference={} error={!r}",
                reference,
                error,
            )
            continue
        bindings.append(
            StepMailboxBodyBinding(
                step=key[0],
                message_id=key[1],
                text=text,
            )
        )
        seen.add(key)
    return tuple(sorted(bindings, key=lambda item: (int(item.step), item.message_id)))


def _mailbox_handle_bindings(
    state: ContextState,
    *,
    run_id: RunId,
    step: StepSeq,
    current_messages: tuple[AgentVisibleMessage, ...],
    historical_mailbox_snapshots: tuple[StepMailboxSnapshotBinding, ...],
) -> tuple[StepRuntimeMailboxHandleBinding, ...]:
    bindings: list[StepRuntimeMailboxHandleBinding] = []
    seen: set[tuple[StepSeq, MessageId]] = set()
    candidates = (
        *((step, candidate) for candidate in current_messages),
        *(
            (snapshot.step, candidate)
            for snapshot in historical_mailbox_snapshots
            for candidate in snapshot.mailbox
        ),
    )
    for candidate_step, candidate in candidates:
        message_id = candidate.meta.message_id
        if mailbox_item_kind(candidate.meta.name) is MailboxItemKind.RECORD:
            continue
        key = (candidate_step, message_id)
        if key in seen:
            raise ValueError(
                "step_runtime_preparation:_mailbox_handle_bindings: duplicate "
                f"communication binding key={key!r}"
            )
        posted = state.communication.posted_message(message_id)
        parsed_sender = parse_endpoint_id(str(posted.sender_endpoint_id))
        if parsed_sender is None:
            raise ValueError(
                "step_runtime_preparation:_mailbox_handle_bindings: canonical "
                "sender endpoint is unsupported; "
                f"message_id={message_id!r} sender_endpoint_id="
                f"{posted.sender_endpoint_id!r}"
            )
        handle_type = (
            RuntimeMailboxHandleType.USER_CHANNEL_REPLY
            if parsed_sender.kind is EndpointKind.IM and bool(parsed_sender.session)
            else RuntimeMailboxHandleType.CHANNEL_REPLY
        )
        bindings.append(
            StepRuntimeMailboxHandleBinding(
                step=candidate_step,
                message_id=message_id,
                handle_type=handle_type,
                channel_id=posted.channel_id,
                owner_context_id=state.record.context_id,
                reply_to_message_id=posted.message_id,
            )
        )
        seen.add(key)
    expected_keys = frozenset(
        (candidate_step, candidate.meta.message_id)
        for candidate_step, candidate in candidates
        if mailbox_item_kind(candidate.meta.name) is MailboxItemKind.MESSAGE
    )
    actual_keys = frozenset(seen)
    if actual_keys != expected_keys:
        raise ValueError(
            "step_runtime_preparation:_mailbox_handle_bindings: private binding "
            f"cardinality mismatch; missing={sorted(expected_keys - actual_keys)!r} "
            f"extra={sorted(actual_keys - expected_keys)!r}"
        )
    return tuple(bindings)


@dataclass(frozen=True)
class StepRuntimePreparationResolverFactory:
    access: ContextResidentReader
    shown_root_index_grants: Callable[[RunRecord], tuple[tuple[str, str], ...]]
    commitment_authority: bool
    past_is_retrievable: bool

    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> BoundStepRuntimePreparationResolver:
        return BoundStepRuntimePreparationResolver(
            access=self.access,
            context_id=activation.run.invocation.context_id,
            instance_root=instance_root,
            filesystem=filesystem,
            shown_root_index_grants=self.shown_root_index_grants,
            commitment_authority=self.commitment_authority,
            past_is_retrievable=self.past_is_retrievable,
        )
