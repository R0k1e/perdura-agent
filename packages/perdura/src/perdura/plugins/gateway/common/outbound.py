"""The steps every IM adapter shares when it sends."""

from __future__ import annotations

from collections.abc import AsyncIterator

from perdura.abi.json import JsonObject
from perdura.abi.plugin.delivery import ProviderDeliveryPartialError
from perdura.abi.plugin.gateway import IMMessageRef, IMSendResult, IMSendStatus
from perdura.abi.plugin.interaction import (
    ApprovalInteraction,
    ApprovalKind,
    FormKind,
    Interaction,
)


def sent(platform: str, chat_id: str, message_id: str) -> IMSendResult:
    return IMSendResult(
        status=IMSendStatus.SENT,
        message_ref=IMMessageRef(
            platform=platform, chat_id=chat_id, message_id=message_id
        ),
        raw={},
    )


RULE_REVIEW = "rule_review"

# What each button of an approval card answers, by the kind of card and the
# button's key. A card and the press it causes read this one table, so a button
# cannot answer in another intent than the request it was rendered from.
APPROVAL_ANSWERS: dict[str, dict[str, JsonObject]] = {
    "approval": {
        "approve": {"intent": "approval", "decision": "approve"},
        "always": {"intent": "approval", "decision": "always"},
        "deny": {"intent": "approval", "decision": "deny"},
    },
    "confirmation": {
        "confirm": {"intent": "confirmation", "confirmed": True},
        "cancel": {"intent": "confirmation", "confirmed": False},
    },
    RULE_REVIEW: {
        "change": {"intent": "approval", "decision": "always"},
        "keep": {
            "intent": "approval",
            "decision": "deny",
            "termination": "keep_blocked",
        },
    },
}


def approval_choices(
    interaction: ApprovalInteraction,
) -> tuple[str, tuple[tuple[str, str], ...]]:
    """The kind of one approval card and the (key, label) of each button.

    The first button grants and the last one refuses. A request that waits for
    no decision has no button.
    """

    if interaction.blocks:
        kind = RULE_REVIEW
        change = (
            "Change shown rules and their wider scope"
            if any(block.broader for block in interaction.blocks)
            else "Change shown rules"
        )
        choices = (("change", change), ("keep", "Keep blocked"))
    elif interaction.approval_kind is ApprovalKind.CONFIRMATION:
        kind = "confirmation"
        choices = (
            ("confirm", interaction.approve_label),
            ("cancel", interaction.deny_label),
        )
    else:
        kind = "approval"
        choices = (
            ("approve", interaction.approve_label),
            *(
                (("always", interaction.always_label),)
                if interaction.allow_always
                else ()
            ),
            ("deny", interaction.deny_label),
        )
    return kind, choices if interaction.waits_for_decision else ()


async def send_in_parts(
    platform: str, chat_id: str, parts: AsyncIterator[str]
) -> IMSendResult:
    """Send one message as the provider messages *parts* creates, in order.

    *parts* sends one provider message for each id it yields. The last id names
    the whole message. A failure after the first one states that the message may
    be partly delivered, so the Host does not send it again on its own.
    """

    message_id: str | None = None
    try:
        async for part_id in parts:
            message_id = part_id
    except Exception as error:
        if message_id is not None:
            raise ProviderDeliveryPartialError(error) from error
        raise
    return sent(platform, chat_id, message_id or "")


def require_button_interaction(interaction: Interaction) -> None:
    """Admit what buttons can carry: a decision, or one question with options."""

    if isinstance(interaction, ApprovalInteraction) or (
        interaction.form_kind is FormKind.CHOOSE_ONE
        and len(interaction.fields) == 1
        and interaction.options
    ):
        return
    raise ValueError(
        "gateway: interaction has no semantics-preserving native renderer; "
        f"form_kind={interaction.form_kind.value!r}"
    )


__all__ = ["require_button_interaction", "send_in_parts", "sent"]
