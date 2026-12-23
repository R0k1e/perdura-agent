"""Where each WorkItem ref sits in the Mailbox its Task saw, for the Handle line.

A WorkItem ref records a MessageId only. Rendered as a role count it tells the
Agent that something is cited and nothing about what; after the Step that
received the item leaves the rendered window, the Agent has no way back to it
from the WorkItem. Every earlier Step's Mailbox stays addressable as
``me.mailbox[step][index]`` wherever WorkItems exist, so the coordinate is the
way back, and a one-line excerpt says which item it is. A ref to the Task's
own opening Message -- its goal, cited through ``me.context`` --
sits in no Mailbox; its coordinate is ``me.context``.

The coordinate is read from what the Agent actually saw: the Step whose inbox
carried the message, and that Step's recorded Agent-visible Mailbox, whose
order is the order ``me.mailbox[step]`` binds. The recording is read as the
committed JSON value rather than decoded as a whole prompt snapshot, because a
Handle is re-observed every Step and needs one entry of one list.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.steps import StepPromptState
from perdura.primitive.identities import ChannelId, MessageId, StepId
from perdura.primitive.text import clip_cell
from pydantic import BaseModel, ConfigDict

REF_EXCERPT_CHARACTERS = 60
_TEXT_FIELDS = ("text", "content", "body", "summary", "goal", "path", "filename")


class WorkRefLocation(BaseModel):
    """One cited Message as the Agent saw it: its coordinate and an excerpt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: ChannelId | None = None
    coordinate: str
    name: str
    excerpt: str


def work_ref_locations(
    state: ContextState,
    message_ids: Iterable[MessageId],
) -> dict[MessageId, WorkRefLocation]:
    """Locate citations in the Context's recorded Mailboxes and goal."""
    wanted = set(message_ids)
    if not wanted:
        return {}
    located: dict[MessageId, WorkRefLocation] = {}
    opened_message_id = state.record.opened_message_id
    if opened_message_id is not None and opened_message_id in wanted:
        located[opened_message_id] = WorkRefLocation(
            coordinate="me.context",
            name="context.opened",
            excerpt=_excerpt(state.record.instructions),
        )
        wanted.discard(opened_message_id)
    for step_id in (step.step_id for step in legacy_steps.retained_steps(state)):
        step = legacy_steps.step_by_id(state, step_id)
        carried = wanted.intersection(step.inbox_message_ids)
        if not carried:
            continue
        for index, visible in enumerate(
            _recorded_visible_messages(legacy_steps.step_prompts(state), step_id)
        ):
            message_id = _visible_message_id(visible)
            if message_id is None or message_id not in carried:
                continue
            posted = message_by_id(state.communication, message_id)
            located[message_id] = WorkRefLocation(
                channel_id=posted.channel_id if posted is not None else None,
                coordinate=f"me.mailbox[{int(step.seq)}][{index}]",
                name=_visible_name(visible),
                excerpt=_excerpt(visible.get("data")),
            )
        wanted -= set(located)
        if not wanted:
            break
    return located


def _recorded_visible_messages(
    step_prompts: StepPromptState,
    step_id: StepId,
) -> tuple[dict[str, object], ...]:
    """One Step's recorded mailbox, read by identity and by key only.

    This reader wants message ids, names and one excerpt, so it reads the
    record's mailbox as the JSON the record stores rather than validating
    every item into a model it would immediately dump again.
    """

    prompt = step_prompts.get(step_id)
    if prompt is None:
        return ()
    visible = prompt.visible_messages
    if not isinstance(visible, list | tuple):
        return ()
    return tuple(keyed for keyed in (_string_keyed(item) for item in visible) if keyed)


def _string_keyed(item: object) -> dict[str, object]:
    if not isinstance(item, Mapping):
        return {}
    keyed: dict[str, object] = {}
    for key, value in item.items():
        keyed[str(key)] = value
    return keyed


def _visible_message_id(visible: Mapping[str, object]) -> MessageId | None:
    meta = visible.get("meta")
    if not isinstance(meta, Mapping):
        return None
    message_id = meta.get("message_id")
    return MessageId(message_id) if isinstance(message_id, str) else None


def _visible_name(visible: Mapping[str, object]) -> str:
    meta = visible.get("meta")
    name = meta.get("name") if isinstance(meta, Mapping) else None
    return name if isinstance(name, str) else ""


def _excerpt(data: object) -> str:
    text = _first_text(data)
    single_line = " ".join(text.split())
    return clip_cell(single_line, REF_EXCERPT_CHARACTERS)


def _first_text(data: object) -> str:
    if isinstance(data, str):
        return data
    if not isinstance(data, Mapping):
        return ""
    for field in _TEXT_FIELDS:
        value = data.get(field)
        if isinstance(value, str) and value.strip():
            return value
    for value in data.values():
        nested = _first_text(value) if isinstance(value, Mapping) else ""
        if nested:
            return nested
    return ""


__all__ = ["REF_EXCERPT_CHARACTERS", "WorkRefLocation", "work_ref_locations"]
