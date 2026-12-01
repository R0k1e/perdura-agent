"""Deliver the ordinary invocation terminal to its subscription's owner."""

from perdura.abi.json import JsonObject
from perdura.abi.notice.agent_context import TimezonePolicy
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    MessageVisibilityCondition,
    MessageVisibilityContext,
    WakeWhen,
)
from perdura.abi.plugin.shell_denial import shell_command_result
from perdura.abi.temporal import render_iso_timestamp
from perdura.kernel.context.handle_ready_wake import input_wakes_owner
from perdura.kernel.syscall.messages import SyscallSettledInError, SyscallSucceeded


def _addresses_owner(message: Message, context: MessageVisibilityContext) -> bool:
    data = message.data
    return (
        isinstance(data, (SyscallSucceeded, SyscallSettledInError))
        and data.spawn_notice is not None
        and data.spawn_notice.context_id == context.context_id
    )


SPAWN_TERMINAL_VISIBILITY = MessageVisibility(
    audience=ContextBroadcastAudience(),
    admit=MessageVisibilityCondition(
        predicate=_addresses_owner,
        rule="Admit an actionable timer shell terminal to the subscription owner.",
    ),
    wake=WakeWhen(
        condition=MessageVisibilityCondition(
            predicate=input_wakes_owner,
            rule="Wake the owner when the outcome is actionable under its active waits.",
        )
    ),
)


class SpawnTerminalPresentation:
    def __call__(
        self, message: Message, context: AgentViewContext
    ) -> AgentVisibleMessageProjection:
        data = message.data
        if (
            not isinstance(data, (SyscallSucceeded, SyscallSettledInError))
            or data.spawn_notice is None
        ):
            raise ValueError("Spawn input requires its ordinary invocation terminal")
        notice = data.spawn_notice
        fields: JsonObject = {
            "subscription_id": str(notice.origin.subscription_id),
            "fired_message_id": str(notice.origin.fired_message_id),
            "operation_id": str(data.operation_id),
            "fired_at": render_iso_timestamp(
                float(notice.fired_at),
                timezone_name=context.timezone_policy.user_timezone
                if isinstance(context.timezone_policy, TimezonePolicy)
                else None,
            ),
            "pause_reason": notice.paused,
        }
        if notice.subscription_ended:
            # The last invocation of a subscription that used its firings: it
            # names the Handle whose history() holds every invocation.
            fields["subscription_ended"] = True
            subscription = next(
                (
                    name.public_path
                    for name in context.handle_names
                    if name.identity_value("subscription_id")
                    == str(notice.origin.subscription_id)
                ),
                None,
            )
            if subscription is not None:
                fields["subscription"] = subscription
        if isinstance(data, SyscallSucceeded):
            result = data.result.value
            if not isinstance(result, dict):
                raise ValueError(
                    "Shell invocation requires its ordinary command result"
                )
            fields["result"] = shell_command_result(result).model_dump(
                mode="json", exclude_defaults=True
            )
        else:
            fields["error"] = {
                "category": data.error.category,
                "code": str(data.error.code),
                "message": data.error.agent_sentence,
                "details": data.error.details,
            }
        return AgentVisibleMessageProjection(data=fields)
