"""What a waiting Task was shown of a candidate Message.

A Work wait's `cel_condition` is evaluated over the Agent-visible message and
nothing else: `{meta, gist}`, exactly what the Task's own mailbox item returns
as `item.meta` and `item.gist` for the same delivered Message. The binding is
produced by running the candidate through the one presentation pipeline the
mailbox itself runs, so matching adds no visibility rule of its own: a name
with no registered presentation, and a projector that produces nothing for
this Task, are both "the Agent was never shown this", and a condition matches
neither.

Four sites match a candidate against a wait -- Step admission's planner, the
wake decision at the scheduling boundary, the resolution decision that re-checks the
pairing, and the executor's explicit resolve path -- and all four build their
binding here, so a wake and its resolution can never disagree about what a
condition read.
"""

from __future__ import annotations

from typing import Protocol

from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.notice.message import EndpointMessageSource, Message, MessageMeta
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    WorkItemGoalBinding,
    agent_visible_gist,
)
from perdura.abi.notice.message_visibility import AgentVisibleWaitBinding
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.agent.notice.message_transform_pipeline import (
    run_message_presentation_pipeline,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_projection import (
    delivery_model_disclosure_bindings,
    handle_name_bindings,
    im_activation_user_action_bindings,
    parent_previews,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.message_log import FramedMessage
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.primitive.identities import RunId
from pydantic import BaseModel

# A wait binding carries no guide text. `item.guide` is prose written for a
# reader, not a value an expression can key on, and a wait binding has two
# members: meta and gist. The pipeline is therefore run against an empty
# contribution registry rather than the Step's own, which is also what keeps
# this cheap enough for the reducer.
_NO_GUIDES = MessageGuideContributionRegistry()


class RunWaitMessageView:
    """The Agent-visible binding one waiting Task's conditions are read over.

    Built per Task and used for many candidates, so the view context is
    derived once, on first use: constructing a view for a Task whose waits
    carry no `cel_condition` costs nothing. A candidate's frame is looked up
    in the inbox's own index.
    """

    def __init__(
        self,
        state: ContextState,
        run_id: RunId | None,
        definitions: EffectiveMessageDefinitionRegistry,
    ) -> None:
        self._state = state
        self._run_id = run_id
        self._definitions = definitions
        self._context: AgentViewContext | None = None

    def __call__(self, meta: MessageMeta, data: object) -> JsonObject | None:
        """Project one candidate, or `None` when this Task was not shown it.

        `None` also answers a candidate this Task cannot be shown here: the
        wait sites hold no Step, so a projection needing a Task filesystem or
        a tool-documentation snapshot cannot be completed, and a Message
        whose source endpoint is no longer registered has no visible
        authority. Reporting those as condition failures would tell an Agent
        its expression is wrong when it is not; they are the same answer as a
        projector that returned nothing, and the wait stays registered until
        its deadline or a Message it can be shown.
        """

        if not self._definitions.has_presentation(meta.name):
            return None
        context = self._view_context()
        if isinstance(meta.source, EndpointMessageSource) and not any(
            binding.endpoint_id == meta.source.endpoint_id
            for binding in context.endpoint_authorities
        ):
            return None
        frame = self._framed(meta, data)
        candidate_context = context.model_copy(
            update={
                "delivery_model_disclosures": delivery_model_disclosure_bindings(
                    self._state, (frame[1],)
                ),
                "im_activation_user_actions": im_activation_user_action_bindings(
                    self._state, (frame[1],)
                ),
            }
        )
        visible = run_message_presentation_pipeline(
            (frame,),
            definitions=self._definitions,
            guide_registry=_NO_GUIDES,
            context=candidate_context,
        )
        if not visible:
            return None
        item = visible[0]
        return validate_json_object_projection(
            {
                "meta": item.meta.model_dump(mode="json"),
                "gist": agent_visible_gist(item.data),
            },
            location=(
                f"work.wait agent-visible Message binding message_id={str(meta.id)!r}"
            ),
        )

    def _framed(self, meta: MessageMeta, data: object) -> FramedMessage:
        """Frame one candidate at the schema version its delivery recorded.

        A delivered candidate is re-read through its own inbox frame, the one
        authority that pairs a stored payload with the version it was written
        under. A candidate with no frame is one this Task's inbox does not
        hold yet -- the Message the reducer is projecting right now -- and is
        read at the current version, the only version a payload minted now
        can have been written under.
        """

        inbox = self._state.inbox
        if inbox.has_frame(meta.id):
            return inbox.frame(meta.id).framed_message(self._definitions)
        version = self._definitions.resolve_current(meta.name).schema_version
        payload = (
            data
            if isinstance(data, BaseModel)
            else self._definitions.decode_payload(meta.name, version, data)
        )
        return version, Message(meta=meta, data=payload)

    def _view_context(self) -> AgentViewContext:
        if self._context is None:
            self._context = _wait_view_context(self._state, self._run_id)
        return self._context


def run_wait_message_view(
    state: ContextState,
    run_id: RunId,
    definitions: EffectiveMessageDefinitionRegistry,
) -> RunWaitMessageView:
    """The view one named Task's wait conditions read."""

    return RunWaitMessageView(state, run_id, definitions)


def context_wait_message_view(
    state: ContextState, definitions: EffectiveMessageDefinitionRegistry
) -> RunWaitMessageView:
    """The same visible binding before a new execution has been admitted."""
    return RunWaitMessageView(state, None, definitions)


class RunWaitMessageViews(Protocol):
    """Resolve the Agent-visible binding one named Task's conditions read.

    The shape the sites that learn a Task's identity only after they start
    receive -- the resolution decision finds the owning WorkItem first, and
    the planner walks this Job's items.
    """

    def __call__(self, run_id: RunId) -> AgentVisibleWaitBinding: ...


class ContextWaitMessageViews:
    """Every Task's wait view over one committed Job state."""

    def __init__(
        self,
        state: ContextState,
        definitions: EffectiveMessageDefinitionRegistry,
    ) -> None:
        self._state = state
        self._definitions = definitions

    def __call__(self, run_id: RunId) -> RunWaitMessageView:
        return RunWaitMessageView(self._state, run_id, self._definitions)


def _wait_view_context(state: ContextState, run_id: RunId | None) -> AgentViewContext:
    """The bounded projection inputs a wait site can state from Job state.

    Every field here is the same value the Step's own view context carries
    (`JobAgentProjectionResolver.context`), read from the same committed
    state. Parent previews come from the same `parent_previews` authority the
    Step mailbox uses, over every posted communication Message, because wait
    candidates include replies posted after the wait registered. The fields
    left unset are the ones no Job state holds -- the Task's filesystem
    roots, the tool-documentation snapshot, handle results, mounts and the
    run's timezone policy, which is an execution setting rather than a
    committed fact. A projector that needs one of them produces no binding
    here rather than an invented value.
    """

    if run_id is not None:
        state.run(run_id)
    return AgentViewContext(
        viewer_role=state.record.layer,
        handle_names=handle_name_bindings(state),
        bounded_parent_previews=parent_previews(state, state.communication.messages),
        endpoint_authorities=state.communication.endpoint_authority_bindings(),
        viewer_endpoint_id=state.record.responsible_endpoint_id,
        requester_endpoint_id=(
            context_endpoint_id(state.record.parent_context_id)
            if state.record.parent_context_id is not None
            else None
        ),
        work_item_goals=tuple(
            WorkItemGoalBinding(
                work_item_id=str(item.work_item_id),
                goal=item.goal,
                context_id=str(item.context_id),
                is_open=not item.phase.is_terminal,
            )
            for item in state.work.waiting_items()
        ),
    )


__all__ = [
    "ContextWaitMessageViews",
    "RunWaitMessageView",
    "RunWaitMessageViews",
    "context_wait_message_view",
    "run_wait_message_view",
]
