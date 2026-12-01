"""Closed browser intents retained between permission admission and execution."""

from __future__ import annotations

import json

from perdura.abi.json import JsonObject
from perdura.abi.plugin.browser import BrowserConfig
from perdura.plugins.builtin.browser.locator_chain import LocatorChain, WireValue
from pydantic import BaseModel, ConfigDict, Field, StrictStr


class BrowserSessionCall(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    browser_id: StrictStr = Field(min_length=1)


class BrowserSessionCallArguments(BaseModel):
    """Arguments object on a session call that declares no parameters."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class BrowserSessionMethodWire(BrowserSessionCall):
    """Wire for a no-parameter session method.

    The shared member emitter always sends ``arguments``. This call has no
    parameters, so that object is present and empty. ``close`` does not use
    this wire: it sends session identity alone and stays on
    ``BrowserSessionCall``.
    """

    arguments: BrowserSessionCallArguments


class BrowserCreate(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    config: BrowserConfig


class BrowserCallWire(BrowserSessionCall):
    page_id: StrictStr = Field(min_length=1)
    chain: LocatorChain | None = None
    arguments: dict[str, WireValue] = Field(default_factory=dict)


class BrowserCall(BaseModel):
    """Canonical JSON retains validated arguments without mutable nested values."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    browser_id: StrictStr
    page_id: StrictStr
    wire_json: StrictStr
    source_urls: tuple[str, ...]

    def arguments(self) -> JsonObject:
        request = BrowserCallWire.model_validate_json(self.wire_json)
        return request.model_dump(mode="json", exclude_none=True)

    @classmethod
    def freeze(
        cls,
        request: BrowserCallWire,
        source_urls: tuple[str, ...],
    ) -> BrowserCall:
        return cls(
            browser_id=request.browser_id,
            page_id=request.page_id,
            wire_json=json.dumps(request.model_dump(mode="json", exclude_none=True)),
            source_urls=source_urls,
        )
