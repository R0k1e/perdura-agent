"""Pure projections consumed by Job Task supervision."""

from __future__ import annotations

from importlib import resources
from typing import Never

import yaml
from perdura.abi.notice.agent_context import (
    AgentDefinition,
)
from perdura.abi.plugin.channel import (
    AgentInteractionRequest,
    ModelPermissionRequestView,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.tool.catalog import project_callable_capabilities
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.taught_passage import (
    TaughtPassage,
    require_passages_occur,
    without_withdrawn_passages,
)
from perdura.kernel.communication.models import (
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
    project_agent_interaction_request,
)
from perdura.kernel.execution.instruction_parameters import fill_instruction_parameters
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


_PARENT_PREVIEW_MAX_CHARS = 512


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
