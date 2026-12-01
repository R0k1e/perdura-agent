"""Canonical interaction intents shared by requests and permission refusals."""

from enum import StrEnum, unique


@unique
class InteractionIntent(StrEnum):
    APPROVAL = "approval"
    CONFIRMATION = "confirmation"
    COLLECT_INPUT = "collect_input"
    COLLECT_SECRET = "_".join(("collect", "secret"))
    CHOOSE_ONE = "choose_one"
    CHOOSE_MANY = "choose_many"
