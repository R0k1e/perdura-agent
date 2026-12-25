"""The steps every IM adapter shares when it sends."""

from __future__ import annotations

from collections.abc import AsyncIterator

from perdura.abi.plugin.delivery import ProviderDeliveryPartialError
from perdura.abi.plugin.gateway import IMMessageRef, IMSendResult, IMSendStatus
from perdura.abi.plugin.interaction import (
    ApprovalInteraction,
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
