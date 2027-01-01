"""Frozen Skill reference shared by native and retained execution facts."""

from perdura.primitive.identities import MessageId, PluginName
from pydantic import BaseModel, ConfigDict, Field


class ExecutionSkillPin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    plugin_name: PluginName
    name: str = Field(min_length=1)
    activation_message_id: MessageId
