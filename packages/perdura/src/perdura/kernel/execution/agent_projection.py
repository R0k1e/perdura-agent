"""Pure projections consumed by Job Task supervision."""

from __future__ import annotations

from importlib import resources
from typing import Never

import yaml
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.reference_input import StepReferenceInput
from perdura.abi.execution.syscall import OperationState
from perdura.abi.json import validate_json_object_projection
from perdura.abi.notice.agent_context import (
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneContribution,
    AgentDataPlaneFilesystem,
    AgentDataPlaneSkill,
    AgentDefinition,
    TimezonePolicy,
)
from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_transform import (
    DeliveryModelDisclosureBinding,
    HandleNameBinding,
    IMActivationUserAction,
    IMActivationUserActionBinding,
)
from perdura.abi.plugin.channel import (
    AgentInteractionRequest,
    ModelPermissionRequestView,
)
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import PermissionDisclosure
from perdura.abi.tool.catalog import project_callable_capabilities
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.handle_ready import IMActivationIdentity
from perdura.abi.tool.taught_passage import (
    TaughtPassage,
    require_passages_occur,
    without_withdrawn_passages,
)
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import (
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MediaMessageContent,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.communication.transform import (
    MESSAGE_PREVIEW_CHARS,
    CommunicationParentPreview,
    project_agent_interaction_request,
)
from perdura.kernel.context.goal_status import context_goal_status
from perdura.kernel.context.observation import active_agent_subscriptions
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkState
from perdura.kernel.context.work.wait_render import render_work_wait
from perdura.kernel.delivery.messages import (
    DELIVERY_ABANDONED,
    DELIVERY_FAILED,
    DeliveryAbandoned,
    DeliveryFailed,
)
from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardWorkItem,
    DashboardWorkItemAssembly,
)
from perdura.kernel.execution.code_history_state import (
    render_code_history,
    render_compacted_transcript,
)
from perdura.kernel.execution.instruction_parameters import fill_instruction_parameters
from perdura.kernel.execution.namespace_observation import StepNamespaceObservation
from perdura.kernel.operation.handle_terminal_command import handle_public_identity
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.text import clip_cell
from pydantic import BaseModel, ConfigDict, Field


class _AgentDefinitionResource(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    base_instruction: str = Field(min_length=1)
    capability_instruction: str = ""
    # CAP-004: the declared order the resident capability block's module
    # region renders in. A property of this one prompt's own file, not of any
    # plugin or module -- read here and passed through
    # `project_agent_definition` (the one place that holds both the loaded
    # prompt file and the tool docs snapshot) to
    # `project_callable_capabilities`. An empty order leaves every module
    # under the catalog's alphabetical ordering.
    module_order: tuple[str, ...] = ()
    taught_passages: tuple[TaughtPassage, ...] = ()


def load_agent_definition(*, step_compute_seconds: float) -> AgentDefinition:
    """Load the Kernel-owned static Agent instruction.

    Always reads ``agent_definition.yaml``. ``PERDURA_STATIC_INSTRUCTION`` is
    not consulted: a leftover env value is a no-op and does not raise.
    """

    resource = resources.files("perdura.kernel.execution").joinpath(
        "agent_definition.yaml"
    )
    payload = yaml.safe_load(resource.read_text(encoding="utf-8"))
    parsed = _AgentDefinitionResource.model_validate(payload)
    base_instruction, *passage_texts = fill_instruction_parameters(
        (
            parsed.base_instruction,
            *(passage.passage for passage in parsed.taught_passages),
        ),
        owner="agent_definition.yaml",
        step_compute_seconds=step_compute_seconds,
    )
    taught_passages = tuple(
        TaughtPassage(
            module=declared.module,
            passage=filled,
            replacement=declared.replacement,
            availability=declared.availability,
        )
        for declared, filled in zip(parsed.taught_passages, passage_texts, strict=True)
    )
    require_passages_occur(
        taught_passages,
        (base_instruction, parsed.capability_instruction),
        owner="agent_definition.yaml",
    )
    return AgentDefinition(
        base_instructions=(base_instruction,),
        capability_instruction=parsed.capability_instruction,
        module_order=parsed.module_order,
        taught_passages=taught_passages,
    )


def project_agent_definition(
    *,
    base_instructions: tuple[str, ...],
    capability_instruction: str = "",
    tool_docs_snapshot: ToolDocsSnapshot,
    module_order: tuple[str, ...] = (),
    taught_passages: tuple[TaughtPassage, ...] = (),
) -> AgentDefinition:
    """The definition one Step renders, as the snapshot's run declares it.

    A base instruction passage that teaches a module the snapshot's run
    withdrew is dropped here, from the same withdrawn set the docs snapshot
    was built under.
    """

    withdrawn_modules = frozenset(tool_docs_snapshot.withdrawn_modules)
    return AgentDefinition(
        base_instructions=tuple(
            without_withdrawn_passages(
                instruction,
                taught_passages,
                withdrawn_modules=withdrawn_modules,
                role=tool_docs_snapshot.caller_role,
            )
            for instruction in base_instructions
        ),
        capability_instruction=without_withdrawn_passages(
            capability_instruction,
            taught_passages,
            withdrawn_modules=withdrawn_modules,
            role=tool_docs_snapshot.caller_role,
        ),
        capabilities=project_callable_capabilities(
            tool_docs_snapshot, module_order=module_order
        ),
        module_order=module_order,
    )


def published_namespace_observation(
    state: ContextState,
) -> StepNamespaceObservation | None:
    """Read the most recent namespace observation committed by execution."""
    return next(
        (
            step.execution.namespace_observation
            for step in reversed(state.steps)
            if step.execution is not None
            and step.execution.namespace_observation is not None
        ),
        None,
    )


def handle_name_bindings(state: ContextState) -> tuple[HandleNameBinding, ...]:
    """Use the latest published namespace, including nested Handle paths."""

    observation = published_namespace_observation(state)
    if observation is None:
        return ()
    return tuple(
        HandleNameBinding(
            handle_type=handle.handle_type,
            public_path=handle.public_path,
            identity=tuple(
                (key, str(value))
                for key, value in validate_json_object_projection(
                    handle.state.identity, location="Handle name binding"
                ).items()
            ),
        )
        for handle in observation.handles
    )


def build_agent_data_plane(
    *,
    state: ContextState,
    skills: tuple[AgentDataPlaneSkill, ...],
    contributions: tuple[AgentDataPlaneContribution, ...],
    filesystem: AgentDataPlaneFilesystem,
    run: RunRecord,
    settings: ExecutionSettings,
    reference_inputs: tuple[StepReferenceInput, ...],
) -> AgentDataPlane:
    """Project Job-owned runtime truth into the non-historical Data Plane."""

    return AgentDataPlane(
        filesystem=filesystem,
        active_subscriptions=active_agent_subscriptions(state),
        context=AgentDataPlaneContext(
            context_id=state.record.context_id,
            goal=state.record.goal,
            arguments_excerpt=state.record.goal_signature.arguments_excerpt,
            return_shape_excerpt=state.record.goal_signature.return_contract_excerpt,
            goal_status=context_goal_status(state),
            reference_inputs=reference_inputs,
        ),
        contributions=contributions,
        skills=skills,
        code_history=render_code_history(state.conversation.code_history),
        compacted_transcript=render_compacted_transcript(
            state.conversation.code_history
        ),
        timezone_policy=TimezonePolicy(user_timezone=settings.user_timezone),
    )


def build_dashboard_work_items(
    work: WorkState,
    *,
    user_timezone: str | None,
    operations: OperationState | None = None,
) -> tuple[DashboardWorkItemAssembly, ...]:
    """Record committed Work as the Dashboard reads it for one historical Step.

    Nothing here reaches the Provider: the Agent reads Work through
    ``WorkItemHandle``'s own declared projection. The record is
    built now rather than looked up later because ``WorkItemRecord.goal`` is
    not unique and is revisable, so a goal-keyed lookup against live state
    would be unsafe for a historical Step.
    """

    return tuple(
        DashboardWorkItemAssembly(
            work_item_id=item.work_item_id,
            item=DashboardWorkItem(
                goal=item.goal,
                done_when=(item.done_when if item.done_when is not None else ()),
                phase=item.phase.value,
                active_wait=(
                    render_work_wait(
                        item.active_wait.wait,
                        user_timezone=user_timezone,
                        operations=operations,
                    )
                    if item.active_wait is not None
                    else None
                ),
            ),
        )
        for item in work.items
    )


def inbox_communication_messages(
    state: ContextState,
    step: StepProjection,
) -> tuple[PostedCommunicationMessage, ...]:
    by_id = {message.message_id: message for message in state.communication.messages}
    by_id.update(
        (item.message_id, state.communication.posted_message(item.source_message_id))
        for item in state.conversation_inputs
        if item.channel_id is not None
    )
    return tuple(
        by_id[message_id]
        for message_id in step.inbox_message_ids
        if message_id in by_id
    )


def delivery_model_disclosure_bindings(
    state: ContextState, messages: tuple[Message, ...]
) -> tuple[DeliveryModelDisclosureBinding, ...]:
    """Join only the projected delivery facts to their canonical request provenance."""
    bindings: list[DeliveryModelDisclosureBinding] = []
    for message in messages:
        if message.meta.name == DELIVERY_FAILED:
            failure = require_closed_frozen_model_instance(
                message.data,
                model_type=DeliveryFailed,
                location="agent_projection.delivery_failed",
            )
            delivery_id = failure.delivery_id
        elif message.meta.name == DELIVERY_ABANDONED:
            abandoned = require_closed_frozen_model_instance(
                message.data,
                model_type=DeliveryAbandoned,
                location="agent_projection.delivery_abandoned",
            )
            delivery_id = abandoned.delivery_id
        else:
            continue
        delivery = state.delivery.require(delivery_id)
        posted = state.communication.posted_message(delivery.message_id)
        content = posted.content
        if not isinstance(content, InteractionRequestContent):
            continue
        disclosure = content.permission_disclosure
        if disclosure.kind is not PermissionDisclosure.MODEL_CONFIGURATION:
            continue
        if disclosure.model_id is None:
            raise ValueError("Model disclosure has no actual selected identity")
        binding = DeliveryModelDisclosureBinding(
            delivery_id=delivery_id, model_id=disclosure.model_id
        )
        if binding not in bindings:
            bindings.append(binding)
    return tuple(bindings)


def im_activation_user_action_bindings(
    state: ContextState, messages: tuple[Message, ...]
) -> tuple[IMActivationUserActionBinding, ...]:
    """An existing failed-send notice explains only a currently necessary action."""
    bindings: list[IMActivationUserActionBinding] = []
    for message in messages:
        if message.meta.name != DELIVERY_ABANDONED:
            continue
        abandoned = require_closed_frozen_model_instance(
            message.data,
            model_type=DeliveryAbandoned,
            location="agent_projection.im_activation_user_action",
        )
        if (
            abandoned.error.category is not DeliveryErrorCategory.UNSUPPORTED_CAPABILITY
            or abandoned.error.possibly_delivered
        ):
            continue
        delivery = state.delivery.require(abandoned.delivery_id)
        target = delivery.provider_target
        if (
            not isinstance(target, ImDeliveryTarget)
            or not target.setup_person
            or not isinstance(target.binding, PreparedAccountDeliveryBinding)
        ):
            continue
        if any(
            isinstance((descriptor := row.endpoint.descriptor), ImEndpointDescriptor)
            and descriptor.session is not None
            and descriptor.setup_person == target.setup_person
            and descriptor.setup_account == target.binding.account
            for row in state.communication.endpoints
        ):
            continue
        pending = any(
            operation.request.name == IMOperation.ACTIVATION.value
            and operation.outcome is None
            and isinstance(
                (identity := handle_public_identity(operation)), IMActivationIdentity
            )
            and identity.delivery is not None
            and identity.delivery.message_id == delivery.message_id
            and identity.delivery.setup_person == target.setup_person
            for operation in state.operations.operations
        )
        if pending:
            bindings.append(
                IMActivationUserActionBinding(
                    delivery_id=delivery.delivery_id,
                    action=IMActivationUserAction(
                        platform=target.provider,
                        name=target.binding.account.profile_name,
                    ),
                )
            )
    return tuple(bindings)


def parent_previews(
    state: ContextState,
    messages: tuple[PostedCommunicationMessage, ...],
) -> tuple[CommunicationParentPreview, ...]:
    parent_ids = dict.fromkeys(
        message.reply_to for message in messages if message.reply_to is not None
    )
    return tuple(
        CommunicationParentPreview(
            parent_message_id=parent_id,
            text=message_preview_text(parent, communication=state.communication),
        )
        for parent_id in parent_ids
        if (parent := message_by_id(state.communication, parent_id)) is not None
    )


def interaction_request_headline(request: AgentInteractionRequest) -> str:
    """What a request asks, in its author's words.

    An approval nobody titled is stated by the reasons the Agent gave for its
    permissions; a renderer that localizes states it from the permissions.
    """

    if isinstance(request, ModelPermissionRequestView):
        return request.model_id
    if request.title is not None:
        return request.title
    return "\n".join(
        permission.reason
        for permission in (
            request.permissions if isinstance(request, ApprovalRequest) else ()
        )
    )


def message_preview_text(
    message: PostedCommunicationMessage,
    *,
    communication: CommunicationState | None = None,
) -> str:
    """One bounded preview, using the answered request's title when available."""

    content = message.content
    if isinstance(content, TextMessageContent):
        raw = content.text
    elif isinstance(content, MediaMessageContent):
        raw = content.caption or content.media_type
    elif isinstance(content, InteractionRequestContent):
        # The Agent's own wording for what it asked, not the wire shape it asked
        # in: a serialized request cut at MESSAGE_PREVIEW_CHARS is a broken
        # JSON fragment.
        raw = interaction_request_headline(project_agent_interaction_request(content))
    elif isinstance(content, InteractionResponseContent):
        # What was answered, in the Agent's own words; the intent is a wire
        # discriminator, not something a reader asked.
        request = (
            message_by_id(communication, message.reply_to)
            if communication is not None and message.reply_to is not None
            else None
        )
        raw = (
            interaction_request_headline(
                project_agent_interaction_request(request.content)
            )
            if request is not None
            and isinstance(request.content, InteractionRequestContent)
            else ""
        )
    else:
        _require_known_content(content)
    normalized = raw.strip()
    if not normalized:
        normalized = content.kind.value
    return clip_cell(normalized, MESSAGE_PREVIEW_CHARS)


def _require_known_content(content: BaseModel) -> Never:
    raise TypeError(
        "message_preview_text: unsupported communication content; "
        f"type={type(content).__module__}.{type(content).__qualname__}"
    )
