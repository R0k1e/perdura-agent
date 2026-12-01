"""Pure outward queries over one materialized communication state."""

from __future__ import annotations

from bisect import bisect_left
from enum import StrEnum, unique
from itertools import islice

from perdura.abi.notice.message import require_closed_frozen_model_instance
from perdura.abi.plugin.endpoint import (
    context_endpoint_id,
    dashboard_endpoint_id,
    is_dashboard_endpoint_id,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
)
from perdura.abi.plugin.permission import AuthorizationBlock, PermissionRequirement
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.read_index import communication_index
from perdura.kernel.communication.reducer import (
    ChannelProjection,
    CommunicationState,
    EndpointProjection,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    SubscriptionId,
)
from pydantic import BaseModel, ConfigDict, Field


class CommunicationQueryError(ValueError):
    """A query cursor or selected communication identity is invalid."""


class CommunicationMessagePage(BaseModel):
    """One newest-first page bounded by a canonical Message identity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    messages: tuple[PostedCommunicationMessage, ...]
    has_more: bool
    next_before_message_id: MessageId | None


class ChannelCommunicationSummary(BaseModel):
    """A Channel view derived only from the current communication fold."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    channel: ChannelProjection
    members: tuple[EndpointProjection, ...]
    message_count: int = Field(ge=0)
    last_message_id: MessageId | None
    last_occurred_at: OccurredAt | None


class ContextCommunicationSummary(BaseModel):
    """Whole-Job communication totals without an independently stored view."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    channels: tuple[ChannelCommunicationSummary, ...]
    channel_count: int = Field(ge=0)
    message_count: int = Field(ge=0)
    last_message_id: MessageId | None
    last_occurred_at: OccurredAt | None


def channel_by_id(
    state: CommunicationState,
    channel_id: ChannelId,
) -> ChannelProjection | None:
    """Return one exact Channel without converting a missing identity to state."""

    current = _state(state)
    return next(
        (
            channel
            for channel in current.channels
            if channel.definition.channel_id == channel_id
        ),
        None,
    )


def message_by_id(
    state: CommunicationState,
    message_id: MessageId,
) -> PostedCommunicationMessage | None:
    """Return one canonical posted Message by identity."""

    return communication_index(_state(state)).message(message_id)


def interaction_response_for(
    state: CommunicationState,
    request_message_id: MessageId,
) -> PostedCommunicationMessage | None:
    """Resolve the response whose sole correlation identity is ``reply_to``."""

    return communication_index(_state(state)).response_for(request_message_id)


def channels_with_member(
    state: CommunicationState,
    endpoint_id: EndpointId,
) -> tuple[ChannelProjection, ...]:
    """Open Channels one Endpoint is in, in canonical creation order.

    Membership is the authority for which Channels concern an Endpoint.
    """

    current = _state(state)
    return tuple(
        channel
        for channel in current.channels
        if channel.is_open
        and current.is_member(channel.definition.channel_id, endpoint_id)
    )


def context_channels(
    state: CommunicationState,
    context_id: ContextId,
) -> tuple[ChannelProjection, ...]:
    """Every open Channel this Task participates in, whoever else is in it."""

    return channels_with_member(state, context_endpoint_id(str(context_id)))


def context_operator_channel(
    state: CommunicationState,
    context_id: ContextId,
) -> ChannelProjection | None:
    """Read the Context opening's exact operator Channel with its actual members."""

    identity = operator_channel_id(context_id)
    channel = channel_by_id(state, identity)
    if (
        channel is None
        or not channel.is_open
        or not state.is_member(identity, context_endpoint_id(context_id))
        or not state.is_member(identity, dashboard_endpoint_id(context_id))
    ):
        return None
    return channel


def channel_dashboard_reader_endpoint(
    state: CommunicationState,
    channel_id: ChannelId,
) -> EndpointId | None:
    """Resolve the Dashboard Endpoint that reads this Channel, if one is in it.

    A Task installs exactly one Dashboard Endpoint into exactly one operator
    Channel, so membership names at most one. None means the human reader is not
    in this Channel, which is not the same as having read it.
    """

    members = tuple(
        member.endpoint.endpoint_id
        for member in members_for_channel(state, channel_id)
        if is_dashboard_endpoint_id(str(member.endpoint.endpoint_id))
    )
    if len(members) > 1:
        raise CommunicationQueryError(
            "channel_dashboard_reader_endpoint: expected one Dashboard member; "
            f"channel_id={channel_id!r} endpoint_ids={members!r}"
        )
    return members[0] if members else None


def open_channels(state: CommunicationState) -> tuple[ChannelProjection, ...]:
    """Return open Channels in canonical creation order."""

    current = _state(state)
    return tuple(channel for channel in current.channels if channel.is_open)


def members_for_channel(
    state: CommunicationState,
    channel_id: ChannelId,
) -> tuple[EndpointProjection, ...]:
    """Return current members in canonical membership order."""

    current = _state(state)
    _require_channel(current, channel_id)
    endpoint_ids = tuple(
        membership.endpoint_id
        for membership in current.memberships
        if membership.channel_id == channel_id
    )
    endpoint_by_id = {
        endpoint.endpoint.endpoint_id: endpoint for endpoint in current.endpoints
    }
    try:
        return tuple(endpoint_by_id[endpoint_id] for endpoint_id in endpoint_ids)
    except KeyError as error:
        raise CommunicationQueryError(
            "members_for_channel: membership references a missing Endpoint; "
            f"channel_id={channel_id!r} endpoint_id={error.args[0]!r}"
        ) from error


def messages_for_channel(
    state: CommunicationState,
    channel_id: ChannelId,
    *,
    limit: int,
    before_message_id: MessageId | None = None,
    sender_endpoint_id: EndpointId | None = None,
    content_kind: MessageContentKind | None = None,
    retained_message_ids: frozenset[MessageId] | None = None,
) -> CommunicationMessagePage:
    """Page newest-first using tuple position selected by canonical MessageId.

    ``retained_message_ids`` of ``None`` applies no identity filter. A set
    keeps only those canonical identities, in the same committed order. A
    cursor that exists and is outside the set is refused before a
    wrong-channel check, and the refusal does not include the message body.
    """

    current = _state(state)
    _require_channel(current, channel_id)
    if limit < 1:
        raise CommunicationQueryError(
            "messages_for_channel: limit must be positive; "
            f"channel_id={channel_id!r} limit={limit}"
        )
    upper_bound = len(current.messages)
    if before_message_id is not None:
        cursor_index = _message_index(current, before_message_id)
        cursor_message = current.messages[cursor_index]
        if (
            retained_message_ids is not None
            and before_message_id not in retained_message_ids
        ):
            raise CommunicationQueryError(
                "messages_for_channel: cursor Message is outside the admitted window; "
                f"channel_id={channel_id!r} "
                f"cursor_message_id={before_message_id!r}"
            )
        if cursor_message.channel_id != channel_id:
            raise CommunicationQueryError(
                "messages_for_channel: cursor Message belongs to another Channel; "
                f"channel_id={channel_id!r} "
                f"cursor_message_id={before_message_id!r} "
                f"cursor_channel_id={cursor_message.channel_id!r}"
            )
        upper_bound = cursor_index
    # Newest first from the cursor, over this Channel's own Messages only, and
    # only as far as one past the page: that one says whether more exist.
    positions = communication_index(current).channel_positions(channel_id)
    newest_first = (
        current.messages[position]
        for position in reversed(positions[: bisect_left(positions, upper_bound)])
    )
    candidates = tuple(
        islice(
            (
                message
                for message in newest_first
                if (
                    sender_endpoint_id is None
                    or message.sender_endpoint_id == sender_endpoint_id
                )
                and (content_kind is None or message.content.kind is content_kind)
                and (
                    retained_message_ids is None
                    or message.message_id in retained_message_ids
                )
            ),
            limit + 1,
        )
    )
    selected = candidates[:limit]
    has_more = len(candidates) > limit
    next_before_message_id = selected[-1].message_id if has_more else None
    return CommunicationMessagePage(
        messages=selected,
        has_more=has_more,
        next_before_message_id=next_before_message_id,
    )


@unique
class ChannelHistoryResolution(StrEnum):
    """Whether a channel history query reaches this Job's persisted messages."""

    RETRIEVED = "retrieved"
    WITHDRAWN = "withdrawn"


def resolve_channel_history(
    state: CommunicationState,
    channel_id: ChannelId,
    *,
    limit: int,
    before_message_id: MessageId | None = None,
    resolution: ChannelHistoryResolution = ChannelHistoryResolution.RETRIEVED,
    retained_message_ids: frozenset[MessageId] | None = None,
) -> CommunicationMessagePage:
    """Answer one channel history read under this run's own resolution.

    The Handle method, its declaration and its capability entry are the same
    at both resolutions. ``RETRIEVED`` is ``messages_for_channel`` unchanged.
    ``WITHDRAWN`` keeps the method, validates the channel and the page bound,
    and returns the messages whose canonical identities are in
    ``retained_message_ids``, in committed order. No recorded identities means
    an empty page. Occurrence time is not a membership test.
    """

    if resolution is ChannelHistoryResolution.RETRIEVED:
        return messages_for_channel(
            state,
            channel_id,
            limit=limit,
            before_message_id=before_message_id,
        )
    return messages_for_channel(
        state,
        channel_id,
        limit=limit,
        before_message_id=before_message_id,
        retained_message_ids=(
            frozenset() if retained_message_ids is None else retained_message_ids
        ),
    )


def withheld_channel_history(
    state: CommunicationState,
    channel_id: ChannelId,
    *,
    limit: int,
) -> CommunicationMessagePage:
    """Validate the channel and the page bound, then return an empty page.

    This is the caller's own error for a missing channel or a non-positive
    limit. It is not the withdrawn resolution: that resolution pages the
    retained identity set and does not treat an empty retained set as a claim
    that the channel posted nothing.
    """

    current = _state(state)
    _require_channel(current, channel_id)
    if limit < 1:
        raise CommunicationQueryError(
            "withheld_channel_history: limit must be positive; "
            f"channel_id={channel_id!r} limit={limit}"
        )
    return CommunicationMessagePage(
        messages=(),
        has_more=False,
        next_before_message_id=None,
    )


def latest_readable_message(
    state: CommunicationState,
    channel_id: ChannelId,
    reader_endpoint_id: EndpointId,
) -> PostedCommunicationMessage | None:
    """Return the latest Channel Message only when the reader is a member."""

    current = _state(state)
    _require_channel(current, channel_id)
    if not current.is_member(channel_id, reader_endpoint_id):
        return None
    return next(
        (
            message
            for message in reversed(current.messages)
            if message.channel_id == channel_id
        ),
        None,
    )


def channel_summary(
    state: CommunicationState,
    channel_id: ChannelId,
) -> ChannelCommunicationSummary | None:
    """Derive one Channel summary without an audit-count projection."""

    current = _state(state)
    channel = channel_by_id(current, channel_id)
    if channel is None:
        return None
    channel_messages = tuple(
        message for message in current.messages if message.channel_id == channel_id
    )
    latest = channel_messages[-1] if channel_messages else None
    return ChannelCommunicationSummary(
        channel=channel,
        members=members_for_channel(current, channel_id),
        message_count=len(channel_messages),
        last_message_id=latest.message_id if latest is not None else None,
        last_occurred_at=latest.occurred_at if latest is not None else None,
    )


def context_communication_summary(
    state: CommunicationState,
) -> ContextCommunicationSummary:
    """Derive all Channel summaries and whole-Job message totals."""

    current = _state(state)
    summaries_in_creation_order = tuple(
        _required_channel_summary(current, channel.definition.channel_id)
        for channel in current.channels
    )
    channel_creation_indexes = {
        channel.definition.channel_id: index
        for index, channel in enumerate(current.channels)
    }
    summaries = tuple(
        sorted(
            summaries_in_creation_order,
            key=lambda summary: (
                _last_channel_message_index(
                    current,
                    summary.channel.definition.channel_id,
                ),
                channel_creation_indexes[summary.channel.definition.channel_id],
            ),
            reverse=True,
        )
    )
    latest = current.messages[-1] if current.messages else None
    return ContextCommunicationSummary(
        channels=summaries,
        channel_count=len(summaries),
        message_count=len(current.messages),
        last_message_id=latest.message_id if latest is not None else None,
        last_occurred_at=latest.occurred_at if latest is not None else None,
    )


def _state(state: CommunicationState) -> CommunicationState:
    return require_closed_frozen_model_instance(
        state,
        model_type=CommunicationState,
        location="communication.queries.state",
    )


def _require_channel(
    state: CommunicationState,
    channel_id: ChannelId,
) -> ChannelProjection:
    channel = channel_by_id(state, channel_id)
    if channel is None:
        raise CommunicationQueryError(
            "communication query selected a missing Channel; "
            f"channel_id={channel_id!r} channel_count={len(state.channels)}"
        )
    return channel


def _message_index(state: CommunicationState, message_id: MessageId) -> int:
    position = communication_index(state).position(message_id)
    if position is not None:
        return position
    raise CommunicationQueryError(
        "messages_for_channel: cursor Message does not exist; "
        f"message_id={message_id!r} message_count={len(state.messages)}"
    )


def _required_channel_summary(
    state: CommunicationState,
    channel_id: ChannelId,
) -> ChannelCommunicationSummary:
    summary = channel_summary(state, channel_id)
    if summary is None:
        raise CommunicationQueryError(
            "context_communication_summary: Channel disappeared from one frozen state; "
            f"channel_id={channel_id!r}"
        )
    return summary


def _last_channel_message_index(
    state: CommunicationState,
    channel_id: ChannelId,
) -> int:
    latest_index = -1
    for index, message in enumerate(state.messages):
        if message.channel_id == channel_id:
            latest_index = index
    return latest_index


__all__ = [
    "ChannelCommunicationSummary",
    "ChannelHistoryResolution",
    "CommunicationMessagePage",
    "CommunicationQueryError",
    "ContextCommunicationSummary",
    "channel_by_id",
    "channel_dashboard_reader_endpoint",
    "channel_summary",
    "channels_with_member",
    "context_channels",
    "context_communication_summary",
    "context_operator_channel",
    "interaction_response_for",
    "latest_readable_message",
    "members_for_channel",
    "message_by_id",
    "messages_for_channel",
    "open_channels",
    "resolve_channel_history",
    "withheld_channel_history",
]


def pending_permission_request(
    state: CommunicationState,
    *,
    context_id: ContextId,
    goal_epoch: int,
    requirement: PermissionRequirement,
    blocks: tuple[AuthorizationBlock, ...] | None = None,
    waits_for_decision: bool | None = None,
    subscription_id: SubscriptionId | None = None,
) -> PostedCommunicationMessage | None:
    """Find retained pending authority for exactly one object and level.

    ``blocks`` and ``waits_for_decision`` select the card that can actually
    decide this admission. A plain missing-grant card does not cover a later
    review of an explicit revocation, and a remediation card does not wait.
    ``subscription_id`` selects the cards that subscription raised; without
    it, only the cards a Run raised.
    """
    for posted in state.messages:
        content = posted.content
        if (
            isinstance(content, InteractionRequestContent)
            and content.context_id == context_id
            and content.subscription_id == subscription_id
            and isinstance(content.request, ApprovalRequest)
            and content.request.goal_epoch == goal_epoch
            and any(
                requirement in permission.requirements
                for permission in content.request.permissions
            )
            and interaction_response_for(state, posted.message_id) is None
            and (blocks is None or content.request.blocks == blocks)
            and (
                waits_for_decision is None
                or content.request.waits_for_decision is waits_for_decision
            )
        ):
            return posted
    return None


def denied_permission_request(
    state: CommunicationState,
    *,
    context_id: ContextId,
    goal_epoch: int,
    requirement: PermissionRequirement,
    subscription_id: SubscriptionId | None = None,
) -> PostedCommunicationMessage | None:
    """An explicit refusal for exactly this object and level in the current goal.

    ``subscription_id`` selects the cards that subscription raised; without
    it, only the cards a Run raised.
    """

    for posted in reversed(state.messages):
        content = posted.content
        if (
            not isinstance(content, InteractionRequestContent)
            or content.context_id != context_id
            or content.subscription_id != subscription_id
            or not isinstance(content.request, ApprovalRequest)
            or content.request.goal_epoch != goal_epoch
        ):
            continue
        if not any(
            requirement in permission.requirements
            for permission in content.request.permissions
        ):
            continue
        answer = interaction_response_for(state, posted.message_id)
        if (
            answer is not None
            and isinstance(answer.content, InteractionResponseContent)
            and isinstance(answer.content.response, ApprovalResponse)
            and answer.content.response.decision is ApprovalDecision.DENY
        ):
            return posted
    return None
