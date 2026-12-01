"""Bounded rendering helpers for Agent prompt projections."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.json import JsonObject
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentCapabilityMember,
    AgentContext,
    AgentDataPlaneNamespaceObservation,
    AgentDefinition,
    TimezonePolicy,
)
from perdura.abi.notice.message import EndpointMessageSource, MessageAuthority
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMemoryHit,
    is_tool_result_envelope,
    mailbox_item_kind,
)
from perdura.abi.temporal import drop_explicit_utc_offset
from perdura.abi.tool.agent_handle import (
    CONTEXT_SEARCH_HANDLE_TYPE,
    CONTEXT_SEARCH_METHOD,
)
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.kernel.communication.transform import expand_attachment_paths
from perdura.kernel.execution.agent_prompt_data_plane_rendering import (
    build_data_plane_sections,
    render_data_plane_sections,
)
from perdura.kernel.execution.agent_prompt_mailbox_fold import (
    render_gist,
    rendered_gist,
)
from perdura.kernel.execution.agent_prompt_mailbox_protection import (
    mailbox_row_protection,
)
from perdura.kernel.execution.agent_prompt_media import PromptContentSegment
from perdura.kernel.execution.agent_prompt_namespace_rendering import python_literal
from perdura.kernel.execution.observation_render import to_single_line
from perdura.primitive.identities import ContextId, StepSeq
from perdura.primitive.text import omission_comment, whole_at
from pydantic import BaseModel, ConfigDict, JsonValue

# Re-exported unchanged: every existing importer of the Data Plane rendering
# pair keeps reading it from this module's own path
# (`agent_prompt_data_plane_rendering.py`).
__all__ = [
    "MAILBOX_WINDOW_JUMP_GUIDE",
    "build_data_plane_sections",
    "declares_history_search",
    "mailbox_coordinates",
    "mailbox_window_jumped",
    "render_data_plane_sections",
    "render_guide_lines",
]

_MAILBOX_SECTION_CHAR_LIMIT = 48_000

MAILBOX_WINDOW_JUMP_GUIDE = (
    "# guide\n"
    "Older turns have left the rendered window. This Step's mailbox items "
    "remain. Read a dropped item with me.mailbox[step][i]. Retrieve dropped code "
    "with await me.context.search('<words>', plane='code'), or dropped output "
    "with plane='observation'. Retrieve earlier evidence rather than re-running it."
)
# The same guide when exact history outside the retained window is not readable.
# It does not offer a dropped mailbox coordinate or a search of dropped code.
_MAILBOX_WINDOW_JUMP_GUIDE_WITHOUT_DROPPED_READS = (
    "# guide\n"
    "Older turns have left the rendered window. This Step's mailbox items "
    "remain. Exact history outside this window is not readable through a dropped "
    "mailbox coordinate or a search of dropped code. What is still in the window "
    "stays readable. Not seeing an older turn is not evidence it did not happen."
)
_EXACT_HISTORY_WITHHELD = "Exact history outside the retained window is not readable"


def declares_history_search(definition: AgentDefinition) -> bool:
    """Whether this run's capabilities declare the Context history search."""

    def declares(capability: AgentCapability | AgentCapabilityMember) -> bool:
        return (
            capability.name == CONTEXT_SEARCH_HANDLE_TYPE
            and any(
                member.name == CONTEXT_SEARCH_METHOD for member in capability.members
            )
        ) or any(declares(member) for member in capability.members)

    return any(declares(capability) for capability in definition.capabilities)


def _exact_history_remains_readable(definition: AgentDefinition) -> bool:
    """Whether the projected instruction still teaches dropped history as readable.

    Passage withdrawal writes the withheld sentence when the past is not
    retrievable. A definition that never carried that sentence keeps the
    retrievable guide.
    """

    return not any(
        _EXACT_HISTORY_WITHHELD in instruction
        for instruction in definition.base_instructions
    )


class AgentVisibleMessageRenderedSections(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    meta: str
    data: str
    guide: str
    memory: str


class MailboxRendering(BaseModel):
    """One Step's rendered mailbox text and what it left out.

    ``omitted`` is what the bounded section could not fit. It is returned
    rather than recovered from the text, because the identifiers a caller
    used to scan for are exactly what the rendering no longer prints
    (IDENTIFIER-POLICY-001).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    omitted: int
    items: tuple[PromptContentSegment, ...] = ()


def mailbox_window_jumped(
    prior_turns: tuple[object, ...],
    retained_turns: tuple[object, ...],
) -> bool:
    """True when this Step dropped more than one oldest retained turn.

    A jumping floor holds, then advances by more than one Step; a sliding
    window that drops a single oldest turn is not a jump and must not
    annotate every later Mailbox.
    """

    if not prior_turns:
        return False
    if not retained_turns:
        return True
    oldest_prior = getattr(prior_turns[0], "step_index", None)
    oldest_retained = getattr(retained_turns[0], "step_index", None)
    if oldest_prior is None or oldest_retained is None:
        return False
    return int(oldest_retained) > int(oldest_prior) + 1


def render_mailbox(
    context: AgentContext,
    *,
    step_index: StepSeq,
    window_jumped: bool = False,
    viewer_context_id: ContextId | None = None,
    namespace: AgentDataPlaneNamespaceObservation | None = None,
) -> MailboxRendering:
    """Render visible mailbox facts and bounded bodies within one section.

    Each item is headed by the exact expression that reads it and then one
    comment stating what the item is. How to read a mailbox is the same on
    every Step, so it is a rule and lives in the static instruction rather
    than in this header. Every row's gist is bounded by the one rule of
    ``agent_prompt_mailbox_fold``, whatever the row is. Rows are admitted by
    the tier each declares (``mailbox_row_protection``): control facts first,
    then ordinary rows; this is a presentation priority, not a second inbox
    or a reordering of canonical Messages, and it decides only which rows a
    full section keeps. A jump annotates this header with
    ``MAILBOX_WINDOW_JUMP_GUIDE`` once; mid-cycle Mailboxes do not.

    ``viewer_context_id`` is the Task this Mailbox is rendered for. An ``agent``
    item it sent itself is headed ``sender=me.context``; other items use a
    current Handle binding from the namespace, or a readable source label.
    """

    lines = [f"[Mailbox] Step={int(step_index)}"]
    if window_jumped:
        guide = (
            MAILBOX_WINDOW_JUMP_GUIDE
            if declares_history_search(context.definition)
            and _exact_history_remains_readable(context.definition)
            else _MAILBOX_WINDOW_JUMP_GUIDE_WITHOUT_DROPPED_READS
        )
        lines.extend(("", *guide.splitlines()))
    coordinates = mailbox_coordinates(context, step_index=step_index)
    budget = _MAILBOX_SECTION_CHAR_LIMIT - len("\n".join(lines))
    rendered_items: dict[int, str] = {}
    compact_items: dict[int, str] = {}
    protection = {
        index: mailbox_row_protection(message)
        for index, message in enumerate(context.visible_messages)
    }
    admission_order = sorted(
        protection, key=lambda index: (protection[index].rank, index)
    )
    private_root = context.data_plane.filesystem.shared
    for index, message in enumerate(context.visible_messages):
        rendered_items[index] = _render_mailbox_item(
            message,
            step_index=step_index,
            message_index=index,
            coordinates=coordinates,
            viewer_context_id=viewer_context_id,
            namespace=namespace,
            private_root=private_root,
        )
        compact_items[index] = _render_mailbox_item(
            message,
            step_index=step_index,
            message_index=index,
            coordinates=coordinates,
            compact=True,
            viewer_context_id=viewer_context_id,
            namespace=namespace,
            private_root=private_root,
        )

    selected_rows: dict[int, str] = {}
    used = 0

    def admit(index: int) -> None:
        nonlocal used
        row = rendered_items[index]
        separator = 1 if selected_rows else 0
        if used + separator + len(row) <= budget:
            selected_rows[index] = row
            used += separator + len(row)
            return
        compact = compact_items[index]
        separator = 1 if selected_rows else 0
        if used + separator + len(compact) <= budget:
            selected_rows[index] = compact
            used += separator + len(compact)

    for index in admission_order:
        admit(index)

    def build_text() -> tuple[str, tuple[int, ...]]:
        omitted_indices = tuple(
            index
            for index in range(len(context.visible_messages))
            if index not in selected_rows
        )
        output_lines = list(lines)
        for selected_index in sorted(selected_rows):
            output_lines.extend(("", selected_rows[selected_index]))
        if omitted_indices:
            coordinates_text = _format_omitted_coordinates(
                step_index,
                omitted_indices,
            )
            output_lines.extend(
                (
                    "",
                    omission_comment(
                        len(omitted_indices),
                        "mailbox items",
                        whole_at(coordinates_text),
                    ),
                )
            )
        return "\n".join(output_lines), omitted_indices

    # Omission accounting and its coordinate marker are part of the same
    # envelope. If the marker itself pushes the rendering over the bound,
    # remove ordinary rows from the end before touching control rows. This
    # keeps the failure/wait fact and the user's own instruction visible even
    # in an error storm.
    while True:
        rendered_text, omitted_indices = build_text()
        if len(rendered_text) <= _MAILBOX_SECTION_CHAR_LIMIT:
            break
        # Lowest tier first, and within a tier the highest index first:
        # `-rank` ascending puts ORDINARY before CONTROL,
        # and `-index` ascending is index descending.
        removable = sorted(
            selected_rows,
            key=lambda index: (-protection[index].rank, -index),
        )
        if not removable:
            break
        del selected_rows[removable[0]]
    header = f"[Mailbox] Step={int(step_index)}"
    item_rows: list[PromptContentSegment] = []
    for position, index in enumerate(sorted(selected_rows)):
        text = selected_rows[index]
        if position == 0:
            text = f"{header}\n\n{text}"
        item_rows.append(
            PromptContentSegment(
                text=text,
                media=context.visible_messages[index].media,
            )
        )
    items = tuple(item_rows)
    return MailboxRendering(
        text=rendered_text,
        omitted=len(omitted_indices),
        items=items,
    )


def render_agent_visible_message_sections(
    message: AgentVisibleMessage,
    *,
    policy: TimezonePolicy,
) -> AgentVisibleMessageRenderedSections:
    """Render one mailbox item through the same bounded projection rules."""

    del policy
    payload, tool, error = _agent_facing_payload(_mailbox_data(message))
    body_lines = [f"gist = {rendered_gist(payload)}"]
    if tool is not None:
        body_lines.append(f"# tool={tool}")
    if error is not None:
        body_lines.append(f"# error={error}")
    return AgentVisibleMessageRenderedSections(
        meta=_render_meta_comment(message, coordinates={}),
        data="\n".join(body_lines),
        guide="\n".join(render_guide_lines(message.guide)),
        memory="\n".join(_render_memory_lines(message.memory)),
    )


def _mailbox_coordinate(step_index: StepSeq, message_index: int) -> str:
    return f"me.mailbox[{int(step_index)}][{message_index}]"


def mailbox_coordinates(
    context: AgentContext, *, step_index: StepSeq
) -> dict[str, str]:
    """Every MessageId this rendering can state a coordinate for.

    Only this Step's own items: a coordinate is an expression that reads an
    item, and the renderer is handed no recorded prior mailbox to address one
    in. A `reply_to` that resolves to nothing here prints no pair at all,
    because a bare MessageId is exactly what IDENTIFIER-POLICY-002 forbids.
    """

    return {
        str(message.meta.message_id): _mailbox_coordinate(step_index, message_index)
        for message_index, message in enumerate(context.visible_messages)
    }


# The exact meta fields the rendering prints, in order. Named rather than
# derived by removing keys from a dump, so a field added to
# AgentVisibleMessageMeta later is absent from the rendering until someone
# names it here (IDENTIFIER-POLICY-001). message_id and caused_by are
# deliberately not among them: message_id's address is this item's own
# coordinate, and caused_by is execution provenance rather than context.
def _agent_sender(
    message: AgentVisibleMessage,
    *,
    viewer_context_id: ContextId | None,
    namespace: AgentDataPlaneNamespaceObservation | None,
) -> str | None:
    """Who sent an ``agent`` item, in the form its reader can match.

    ``authority`` states the source for every other value: a user, an
    external endpoint, the runtime. ``agent`` alone covers the reader's own
    receipt and every other Context's message, so only it states a sender:
    ``me.context`` for the reader's own, otherwise the sending Context's id.
    An agent endpoint that is no Context
    states its endpoint id.
    """

    source = message.meta.source
    if message.meta.authority is not MessageAuthority.AGENT or not isinstance(
        source, EndpointMessageSource
    ):
        return None
    sender_context_id = message.meta.sender_context_id
    if sender_context_id is None:
        return "another Agent"
    if sender_context_id == viewer_context_id:
        return "me.context"
    if namespace is not None:
        for handle in namespace.handles:
            identity = handle.state.identity
            if not isinstance(identity, dict):
                continue
            if identity.get("context_id") == sender_context_id:
                return handle.public_path
            if viewer_context_id is not None and identity.get(
                "channel_id"
            ) == parent_context_channel_id(viewer_context_id, sender_context_id):
                return handle.public_path
    return "another Agent"


def _render_meta_comment(
    message: AgentVisibleMessage,
    *,
    coordinates: Mapping[str, str],
    viewer_context_id: ContextId | None = None,
    namespace: AgentDataPlaneNamespaceObservation | None = None,
) -> str:
    # The kind leads: only a `message` can be answered. `source` is not
    # printed where kind and authority determine it (MBX-004, INV-20).
    # `agent` is the reader's own receipt and every other
    # Task's message alike, so that one authority states its sender.
    #
    # `at` was already converted into the Task's resolved user_timezone at
    # seconds precision by message_transform_pipeline.py's `_visible_meta`
    # (`render_iso_timestamp`); `drop_explicit_utc_offset` performs no
    # second conversion here, only removal of the now-redundant explicit
    # offset -- the effective timezone is stated once, in
    # `me.settings.user_timezone` (or the UTC default when unset), not
    # repeated on every mailbox item (HDR-001).
    parts = [
        mailbox_item_kind(message.meta.name).value,
        f"name={message.meta.name}",
        f"authority={message.meta.authority.value}",
    ]
    sender = _agent_sender(
        message, viewer_context_id=viewer_context_id, namespace=namespace
    )
    if sender is not None:
        parts.append(f"sender={python_literal(sender) if ' ' in sender else sender}")
    parts.append(f"at={drop_explicit_utc_offset(message.meta.at)}")
    reply_to = message.meta.reply_to
    if reply_to is not None:
        address = coordinates.get(str(reply_to))
        if address is not None:
            parts.append(f"reply_to={address}")
    return "# " + " ".join(parts)


def _agent_facing_payload(
    data: JsonObject,
) -> tuple[JsonValue, str | None, str | None]:
    """Map kernel envelope to Agent-facing gist payload plus sibling fields."""

    if is_tool_result_envelope(data):
        error = data.get("error")
        tool = data.get("tool")
        return (
            data.get("gist"),
            tool if isinstance(tool, str) else None,
            error if isinstance(error, str) else None,
        )
    return data, None, None


def _render_mailbox_item(
    message: AgentVisibleMessage,
    *,
    step_index: StepSeq,
    message_index: int,
    coordinates: Mapping[str, str],
    compact: bool = False,
    viewer_context_id: ContextId | None = None,
    private_root: str = "",
    namespace: AgentDataPlaneNamespaceObservation | None = None,
) -> str:
    coordinate = _mailbox_coordinate(step_index, message_index)
    payload, tool, error = _agent_facing_payload(
        expand_attachment_paths(_mailbox_data(message), private_root=private_root)
    )
    gist = render_gist(payload, coordinate=coordinate, compact=compact)
    lines = [
        coordinate,
        _render_meta_comment(
            message,
            coordinates=coordinates,
            viewer_context_id=viewer_context_id,
            namespace=namespace,
        ),
        gist.line,
    ]
    if tool is not None:
        lines.append(f"# tool={tool}")
    if error is not None:
        lines.append(f"# error={error}")
    lines.extend(gist.guide)
    lines.extend(render_guide_lines(message.guide))
    lines.extend(_render_memory_lines(message.memory))
    return "\n".join(lines)


def _mailbox_data(message: AgentVisibleMessage) -> JsonObject:
    """Keep stdout and shown text out of the mailbox text projection."""

    if str(message.meta.name) not in {
        "step.report",
        "plugin.tool-file.shown",
        "observation.show",
    }:
        return message.data
    return {key: value for key, value in message.data.items() if key != "text"}


def _format_omitted_coordinates(
    step_index: StepSeq,
    indices: tuple[int, ...],
) -> str:
    if not indices:
        return ""
    ranges: list[str] = []
    start = previous = indices[0]
    for index in indices[1:]:
        if index == previous + 1:
            previous = index
            continue
        ranges.append(_format_coordinate_range(step_index, start, previous))
        start = previous = index
    ranges.append(_format_coordinate_range(step_index, start, previous))
    return ", ".join(ranges)


def _format_coordinate_range(step_index: StepSeq, start: int, end: int) -> str:
    if start == end:
        return _mailbox_coordinate(step_index, start)
    return (
        f"{_mailbox_coordinate(step_index, start)}"
        f"-{_mailbox_coordinate(step_index, end)}"
    )


def render_guide_lines(values: tuple[str, ...] | tuple[JsonObject, ...]) -> list[str]:
    if not values:
        return []
    return [
        "# guide",
        *(
            to_single_line(value if isinstance(value, str) else python_literal(value))
            for value in values
        ),
    ]


def _render_memory_lines(
    hits: tuple[AgentVisibleMessageMemoryHit, ...],
) -> list[str]:
    if not hits:
        return []
    return [
        "# memory",
        *(
            to_single_line(
                f"path={hit.path} "
                f"score={round(hit.score, 2)} "
                f"title={hit.title} tags={','.join(hit.tags)}"
                f"{''.join(f' [{marker}]' for marker in hit.markers)} "
                f"excerpt={hit.excerpt}"
            )
            for hit in hits
        ),
    ]
