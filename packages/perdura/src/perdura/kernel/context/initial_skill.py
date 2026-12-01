"""An eager Skill selection retained with prepared Context creation."""

from perdura.primitive.identities import PluginName
from pydantic import BaseModel, ConfigDict, Field


class InitialRunSkill(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    plugin_name: PluginName
    name: str = Field(min_length=1)
