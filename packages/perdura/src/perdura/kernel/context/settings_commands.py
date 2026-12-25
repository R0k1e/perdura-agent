"""Versioned local Context settings on the canonical command and fact mechanism."""

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message import (
    MessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator

CHANGE_CONTEXT_SETTINGS = CommandName("context.change_settings")
CONTEXT_SETTINGS_CHANGED = parse_message_name("context.settings_changed")


class ContextSettingsChanged(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    expected_revision: int = Field(ge=0)
    settings: ExecutionSettings


class ChangeContextSettings(ContextSettingsChanged):
    fields: tuple[str, ...] | None = None
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource

    @field_validator("fields")
    @classmethod
    def _known_patch_fields(
        cls, value: tuple[str, ...] | None
    ) -> tuple[str, ...] | None:
        if value is None:
            return None
        if not value or len(set(value)) != len(value):
            raise ValueError("Settings patch requires unique nonempty fields")
        if set(value) - ExecutionSettings.model_fields.keys():
            raise ValueError("Unknown Context setting patch field")
        return tuple(sorted(value))
