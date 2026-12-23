"""Message visibility registrations and declared Plugin guide contributions."""

from __future__ import annotations

import inspect
from collections import defaultdict

from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MessageGuideContribution
from perdura.abi.notice.message_visibility import MessageVisibility
from pydantic import BaseModel, ConfigDict


class RegisteredMessageVisibility(BaseModel):
    """One owner-attributed Message name and who it is for."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        arbitrary_types_allowed=True,
    )

    target: MessageName
    owner: str
    visibility: MessageVisibility


class RegisteredMessageGuideContribution(BaseModel):
    """One owner-attributed additive guide contribution."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        arbitrary_types_allowed=True,
    )

    owner: str
    contribution: MessageGuideContribution


class MessageVisibilityRegistry:
    """Mutable registration boundary with exactly one visibility per Message."""

    def __init__(self) -> None:
        self._visibilities: dict[MessageName, RegisteredMessageVisibility] = {}

    def register(
        self,
        target: MessageName,
        *,
        owner: str,
        visibility: MessageVisibility,
    ) -> None:
        existing = self._visibilities.get(target)
        if existing is not None:
            raise ValueError(
                "MessageVisibilityRegistry.register requires one visibility "
                f"per Message; target={target!r} existing_owner={existing.owner!r} "
                f"owner={owner!r}"
            )
        self._visibilities[target] = RegisteredMessageVisibility(
            target=target,
            owner=_normalized_owner(owner),
            visibility=visibility,
        )

    def resolve(self, target: MessageName) -> MessageVisibility:
        registered = self._visibilities.get(target)
        if registered is None:
            raise LookupError(
                "MessageVisibilityRegistry.resolve: no visibility registered; "
                f"target={target!r}"
            )
        return registered.visibility

    def contains(self, target: MessageName) -> bool:
        return target in self._visibilities

    def registrations(self) -> tuple[RegisteredMessageVisibility, ...]:
        return tuple(
            self._visibilities[target]
            for target in sorted(self._visibilities, key=_message_name_sort_key)
        )


class MessageGuideContributionRegistry:
    """Owner-closed deterministic guide contribution registry."""

    def __init__(self) -> None:
        self._contributions: dict[
            MessageName,
            list[RegisteredMessageGuideContribution],
        ] = defaultdict(list)

    def register(
        self,
        contribution: MessageGuideContribution,
        *,
        owner: str,
    ) -> None:
        normalized_owner = _normalized_owner(owner)
        _require_sync_callable(
            contribution.contributor,
            location="MessageGuideContributionRegistry.register.contributor",
            target=contribution.target,
            owner=normalized_owner,
        )
        existing = tuple(
            item
            for item in self._contributions[contribution.target]
            if item.owner == normalized_owner
            and item.contribution.contributor_id == contribution.contributor_id
        )
        if existing:
            raise ValueError(
                "MessageGuideContributionRegistry.register requires unique owner "
                "and contributor id per target; "
                f"target={contribution.target!r} owner={normalized_owner!r} "
                f"contributor_id={contribution.contributor_id!r}"
            )
        self._contributions[contribution.target].append(
            RegisteredMessageGuideContribution(
                owner=normalized_owner,
                contribution=contribution,
            )
        )

    def unregister_owner(self, owner: str) -> None:
        normalized_owner = _normalized_owner(owner)
        next_contributions: dict[
            MessageName,
            list[RegisteredMessageGuideContribution],
        ] = defaultdict(list)
        for target, registered in self._contributions.items():
            retained = [item for item in registered if item.owner != normalized_owner]
            if retained:
                next_contributions[target].extend(retained)
        self._contributions = next_contributions

    def registrations(self) -> tuple[RegisteredMessageGuideContribution, ...]:
        return tuple(
            item
            for target in sorted(self._contributions, key=_message_name_sort_key)
            for item in sorted(
                self._contributions[target],
                key=lambda item: (item.owner, item.contribution.contributor_id),
            )
        )


def _normalized_owner(owner: str) -> str:
    normalized = owner.strip()
    if not normalized or normalized != owner:
        raise ValueError(
            "Message visibility and guide owner must be non-empty normalized text; "
            f"owner={owner!r}"
        )
    return normalized


def _message_name_sort_key(value: MessageName) -> str:
    return value


def _require_sync_callable(
    value: object,
    *,
    location: str,
    target: MessageName,
    owner: str,
) -> None:
    if not callable(value) or inspect.iscoroutinefunction(value):
        raise ValueError(
            f"{location} requires a synchronous callable; target={target!r} "
            f"owner={owner!r} callable_type={type(value).__qualname__!r}"
        )
    if inspect.iscoroutinefunction(type(value).__call__):
        raise ValueError(
            f"{location} requires a synchronous callable object; target={target!r} "
            f"owner={owner!r} callable_type={type(value).__qualname__!r}"
        )


__all__ = [
    "MessageGuideContributionRegistry",
    "MessageVisibilityRegistry",
    "RegisteredMessageGuideContribution",
    "RegisteredMessageVisibility",
]
