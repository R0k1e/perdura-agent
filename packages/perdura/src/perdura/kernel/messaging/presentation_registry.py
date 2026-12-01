"""Exact Message presentations and compositional guide contributions."""

from __future__ import annotations

import inspect
from collections import defaultdict

from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import (
    MessageGuideContribution,
    MessagePresentation,
)
from perdura.abi.notice.message_visibility import MessageVisibility
from pydantic import BaseModel, ConfigDict


class RegisteredMessagePresentation(BaseModel):
    """One owner-attributed exact Message presentation and its audience."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        arbitrary_types_allowed=True,
    )

    target: MessageName
    owner: str
    presentation: MessagePresentation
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


class MessagePresentationRegistry:
    """Mutable registration boundary with exact-one presentation ownership."""

    def __init__(self) -> None:
        self._presentations: dict[MessageName, RegisteredMessagePresentation] = {}

    def register(
        self,
        target: MessageName,
        presentation: MessagePresentation,
        *,
        owner: str,
        visibility: MessageVisibility,
    ) -> None:
        _require_sync_callable(
            presentation.projector,
            location="MessagePresentationRegistry.register.projector",
            target=target,
            owner=owner,
        )
        existing = self._presentations.get(target)
        if existing is not None:
            raise ValueError(
                "MessagePresentationRegistry.register requires one presentation "
                f"per Message; target={target!r} existing_owner={existing.owner!r} "
                f"owner={owner!r}"
            )
        self._presentations[target] = RegisteredMessagePresentation(
            target=target,
            owner=_normalized_owner(owner),
            presentation=presentation,
            visibility=visibility,
        )

    def resolve(self, target: MessageName) -> MessagePresentation:
        return self._require(target, location="resolve").presentation

    def resolve_visibility(self, target: MessageName) -> MessageVisibility:
        return self._require(target, location="resolve_visibility").visibility

    def _require(
        self,
        target: MessageName,
        *,
        location: str,
    ) -> RegisteredMessagePresentation:
        registered = self._presentations.get(target)
        if registered is None:
            raise LookupError(
                f"MessagePresentationRegistry.{location}: exact presentation not "
                f"found; target={target!r}"
            )
        return registered

    def contains(self, target: MessageName) -> bool:
        return target in self._presentations

    def registrations(self) -> tuple[RegisteredMessagePresentation, ...]:
        return tuple(
            self._presentations[target]
            for target in sorted(self._presentations, key=_message_name_sort_key)
        )

    def unregister_owner(self, owner: str) -> None:
        normalized_owner = _normalized_owner(owner)
        self._presentations = {
            target: registered
            for target, registered in self._presentations.items()
            if registered.owner != normalized_owner
        }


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

    def resolve(
        self,
        target: MessageName,
        *,
        excluded_owners: frozenset[str] = frozenset(),
    ) -> tuple[RegisteredMessageGuideContribution, ...]:
        return tuple(
            sorted(
                (
                    item
                    for item in self._contributions.get(target, ())
                    if item.owner not in excluded_owners
                ),
                key=lambda item: (
                    str(item.contribution.target),
                    item.owner,
                    item.contribution.contributor_id,
                ),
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
            for item in self.resolve(target)
        )


def _normalized_owner(owner: str) -> str:
    normalized = owner.strip()
    if not normalized or normalized != owner:
        raise ValueError(
            "Message presentation and guide owner must be non-empty normalized text; "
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
    "MessagePresentationRegistry",
    "RegisteredMessageGuideContribution",
    "RegisteredMessagePresentation",
]
