"""Frozen operator source for one bounded Context messaging setup worker."""

from perdura.abi.plugin.im_profile import IMPluginProfileConfig
from perdura.abi.plugin.ownership import PluginBinding
from perdura.app.application_boundary import MutationCallContext
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, Field


class OperatorIMSetupAdmission(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call: MutationCallContext
    context_id: ContextId
    binding: PluginBinding
    profile_name: str = Field(min_length=1)
    revision: int = Field(ge=0)
    session_id: str = Field(min_length=1)
    deadline_at: float = Field(gt=0, allow_inf_nan=False)
    other_profiles: tuple[IMPluginProfileConfig, ...]
