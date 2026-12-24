"""Message visibility registrations."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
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


def _normalized_owner(owner: str) -> str:
    normalized = owner.strip()
    if not normalized or normalized != owner:
        raise ValueError(
            "Message visibility owner must be non-empty normalized text; "
            f"owner={owner!r}"
        )
    return normalized


def _message_name_sort_key(value: MessageName) -> str:
    return value


__all__ = [
    "MessageVisibilityRegistry",
    "RegisteredMessageVisibility",
]
