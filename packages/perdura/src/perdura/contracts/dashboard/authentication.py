"""Browser handoff contracts for the Dashboard plane."""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DashboardPairingPollStatus(StrEnum):
    PENDING = "pending"


class DashboardSignInCode(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", min_length=43, max_length=43)


class DashboardPairingCode(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", min_length=43, max_length=43)


class DashboardPairingIssued(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    display_code: str = Field(min_length=4, max_length=4)
    dashboard_url: str


class DashboardPairingPending(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    pairing_id: str
    display_code: str = Field(min_length=4, max_length=4)
    expires_in_seconds: float = Field(ge=0)
    status: Literal[DashboardPairingPollStatus.PENDING] = (
        DashboardPairingPollStatus.PENDING
    )
