"""The Agent-visible wait binding a pure Work-decision test supplies.

A wait's `cel_condition` is evaluated over `{meta, gist}`, what the owning
Task's mailbox item returns (WAIT-VIEW-001). Producing that from a canonical
Message is the presentation registry's job, and the registry needs a whole
Job state; a test whose subject is the Work decision itself holds neither.

These helpers state the same two members through the same models the mailbox
item reads -- `AgentVisibleMessageMeta` as `item.meta` dumps it, and
`agent_visible_gist` -- so an expression written for a mailbox item is the
expression those waits carry. The end-to-end relation, that the binding a
condition saw equals `item.meta`/`item.gist` for the delivered Message, is
proved against the real runtime registry in
tests/integration/runtime/test_observation_wait_public_lifecycle.py.
"""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageMeta,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    agent_visible_gist,
)
from perdura.abi.notice.message_visibility import AgentVisibleWaitBinding
from perdura.abi.temporal import render_iso_timestamp
from perdura.primitive.identities import TaskId
from pydantic import BaseModel


def agent_visible_binding(meta: MessageMeta, data: object) -> JsonObject | None:
    """The `{meta, gist}` a Task is shown for one candidate Message."""

    visible = AgentVisibleMessage.model_validate(
        {
            "meta": {
                "message_id": meta.id,
                "name": meta.name,
                "source": meta.source,
                "authority": (
                    MessageAuthority.RUNTIME
                    if isinstance(meta.source, RuntimeMessageSource)
                    else MessageAuthority.AGENT
                ),
                "at": render_iso_timestamp(float(meta.at), timezone_name=None),
                "reply_to": meta.reply_to,
                "caused_by": meta.caused_by,
            },
            "data": (
                data.model_dump(mode="json") if isinstance(data, BaseModel) else data
            ),
        }
    )
    return {
        "meta": visible.meta.model_dump(mode="json"),
        "gist": agent_visible_gist(visible.data),
    }


def never_shown_binding(meta: MessageMeta, data: object) -> JsonObject | None:
    """The view a Message this Task was never shown produces."""

    del meta, data
    return None


def agent_visible_views(task_id: TaskId) -> AgentVisibleWaitBinding:
    """Every Task sees each candidate as `agent_visible_binding` states it."""

    del task_id
    return agent_visible_binding


def never_shown_views(task_id: TaskId) -> AgentVisibleWaitBinding:
    """No Task is shown any candidate."""

    del task_id
    return never_shown_binding


__all__ = [
    "agent_visible_binding",
    "agent_visible_views",
    "never_shown_binding",
    "never_shown_views",
]
