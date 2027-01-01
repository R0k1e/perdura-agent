"""Content identity shared by historical Runs and native Inferences."""

from pydantic import BaseModel, ConfigDict, Field


class RunConfigurationRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size: int = Field(gt=0)
