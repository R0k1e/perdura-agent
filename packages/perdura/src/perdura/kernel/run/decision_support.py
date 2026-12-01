"""Preparation values shared by canonical Run command handlers."""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.run.commands import RunCommand
from perdura.kernel.run.inbox_lane import PendingLaneClassifier
from perdura.kernel.run.reducer import reduce_run_message
from perdura.primitive.identities import StepSeq
from pydantic import BaseModel


@dataclass(frozen=True)
class RunDecisionServices:
    execution_config: StepExecutionConfig
    pending_lane: PendingLaneClassifier
    message_definitions: EffectiveMessageDefinitionRegistry


@dataclass(frozen=True)
class PreparedRunDecision:
    data: RunCommand
    message: Message
    reduced: ContextState
    trailing_messages: tuple[Message, ...] = ()
    no_progress_since: StepSeq | None = None


def prepare_run_message(
    data: RunCommand,
    context: ContextState,
    name: MessageName,
    payload: BaseModel,
    *,
    trailing_messages: tuple[Message, ...] = (),
    no_progress_since: StepSeq | None = None,
) -> PreparedRunDecision:
    message = Message(
        meta=MessageMeta(
            id=data.message_id, name=name, at=data.occurred_at, source=data.source
        ),
        data=payload,
    )
    reduced = require_closed_frozen_model_instance(
        reduce_run_message(context, message),
        model_type=ContextState,
        location="run.command.projected_state",
    )
    return PreparedRunDecision(
        data, message, reduced, trailing_messages, no_progress_since
    )
