"""Validated Host entropy for deterministic sandbox execution."""

import base64
import os

from perdura.abi.json import JsonObject
from pydantic import BaseModel, ConfigDict, Field


class EntropyRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    n: int = Field(strict=True, gt=0, le=1_048_576)

    def host_result(self) -> JsonObject:
        return {"data_b64": base64.b64encode(os.urandom(self.n)).decode("ascii")}
