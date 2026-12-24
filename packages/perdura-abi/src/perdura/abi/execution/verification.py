"""The receipt a Step-era ``verify`` call left, kept to decode old records.

The ``verify`` primitive is gone; a recorded ``step.check_receipt`` still
decodes through :class:`VerifyPassReceipt`.
"""

from __future__ import annotations

from perdura.primitive.text import clip_cell
from pydantic import BaseModel, ConfigDict, field_validator

# What a passing check could cost the Step audit, applied when the receipt
# was built and again when it is read back.
CHECK_LABEL_CHARACTERS = 48


class VerifyPassReceipt(BaseModel):
    """What one passing ``verify`` call stated: its label."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str

    @field_validator("label")
    @classmethod
    def _bound_label(cls, value: str) -> str:
        return clip_cell(value, CHECK_LABEL_CHARACTERS)


__all__ = ["CHECK_LABEL_CHARACTERS", "VerifyPassReceipt"]
