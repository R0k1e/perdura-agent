from __future__ import annotations

from enum import StrEnum

from perdura.abi.execution.process_boundary import ProcessBoundaryDegradationCode
from perdura.abi.plugin.provider import ReasoningEffort
from perdura.primitive.identities import ModelId
from pydantic import BaseModel, ConfigDict, Field


class ModelEntryView(BaseModel):
    model_config = ConfigDict(frozen=True)

    model_id: ModelId
    model_name: str = ""
    protocol: str = ""
    api_base: str = ""
    api_key_ref: str = ""
    stream: bool = True
    context_window: int = Field(default=128_000, ge=1)
    input_price_per_1m: float = 0.0
    output_price_per_1m: float = 0.0
    args: dict[str, object] = Field(default_factory=dict)
    reasoning_effort: ReasoningEffort | None = None
    supports_image_input: bool | None = None
    supports_pdf_input: bool | None = None
    supports_audio_input: bool | None = None
    supports_video_input: bool | None = None


class ModelEntryPatch(BaseModel):
    model_config = ConfigDict(frozen=True)

    model_id: ModelId
    model_name: str = ""
    protocol: str = ""
    api_base: str = ""
    api_key: str | None = Field(default=None, exclude=True)
    api_key_ref: str | None = None
    stream: bool = True
    context_window: int = Field(default=128_000, ge=1)
    input_price_per_1m: float = 0.0
    output_price_per_1m: float = 0.0
    args: dict[str, object] = Field(default_factory=dict)
    reasoning_effort: ReasoningEffort | None = None
    supports_image_input: bool | None = None
    supports_pdf_input: bool | None = None
    supports_audio_input: bool | None = None
    supports_video_input: bool | None = None


class ModelSettingsView(BaseModel):
    model_config = ConfigDict(frozen=True)

    default_model_id: ModelId = ModelId("")
    models: tuple[ModelEntryView, ...] = ()


class ModelSettingsPatch(BaseModel):
    model_config = ConfigDict(frozen=True)

    default_model_id: ModelId
    models: tuple[ModelEntryPatch, ...]


class RuntimeCheckStatus(StrEnum):
    OPTIONAL_UNAVAILABLE = "optional-unavailable"
    OK = "ok"
    MISSING = "missing"
    FAILED = "failed"
    SKIPPED = "skipped"


class RuntimeCheckResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    code: ProcessBoundaryDegradationCode | None = None
    requires_sudo: bool = False
    status: RuntimeCheckStatus
    detail: str | None = None
    reason: str | None = None
    fix: str | None = None
