"""Canonical interaction intents shared by requests and permission refusals."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum, unique
from types import MappingProxyType


@unique
class InteractionIntent(StrEnum):
    APPROVAL = "approval"
    CONFIRMATION = "confirmation"
    COLLECT_INPUT = "collect_input"
    COLLECT_SECRET = "_".join(("collect", "secret"))
    CHOOSE_ONE = "choose_one"
    CHOOSE_MANY = "choose_many"


INTERACTION_REQUEST_HANDLE_TYPES: Mapping[InteractionIntent, str] = MappingProxyType(
    {
        InteractionIntent.APPROVAL: "ApprovalRequestHandle",
        InteractionIntent.CONFIRMATION: "ConfirmationRequestHandle",
        InteractionIntent.COLLECT_INPUT: "InputRequestHandle",
        InteractionIntent.COLLECT_SECRET: "SecretRequestHandle",  # pragma: allowlist secret
        InteractionIntent.CHOOSE_ONE: "ChooseOneRequestHandle",
        InteractionIntent.CHOOSE_MANY: "ChooseManyRequestHandle",
    }
)
if INTERACTION_REQUEST_HANDLE_TYPES.keys() != set(InteractionIntent):
    raise ValueError(
        "interaction_intent: every InteractionIntent needs a request Handle "
        f"type; mapped={sorted(INTERACTION_REQUEST_HANDLE_TYPES)!r}"
    )

__all__ = [
    "INTERACTION_REQUEST_HANDLE_TYPES",
    "InteractionIntent",
]
