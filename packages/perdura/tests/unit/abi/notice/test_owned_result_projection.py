from __future__ import annotations

from perdura.abi.notice.message_transform import normalize_agent_visible_data
from pydantic import BaseModel, ConfigDict


class _OwnedResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: str


def test_owned_result_projection_is_a_closed_frozen_json_model() -> None:
    result = normalize_agent_visible_data(_OwnedResult(value="ok"))
    assert result == {"value": "ok"}
