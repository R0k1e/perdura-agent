"""Browser automation configuration contract.

Cross-boundary runtime config consumed by the builtin browser plugin and the
host's browser runtime backing. It lives in ``sdk`` (peer of the MCP server
config in ``sdk.execution.run_contract``) so the plugin ABI can reference it
without a kernel dependency.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum

from perdura.abi.tool.handle_status import SessionState
from perdura.abi.tool.resource_closed import ResourceClosed
from pydantic import BaseModel, field_validator

DEFAULT_HAS_TOUCH = False

BROWSER_TOOL_MODULE = "browser"
"""The Tool module the Agent reaches the browser through; Host composition withdraws it by this name."""


BROWSER_CLOSED_RESOURCE = "browser_session"


class BrowserSessionEnded(ResourceClosed):
    """A call named a browser session its owner held and that has since ended.

    Expected: the Agent is told the browser process ended, that the session and
    its pages are gone, and that browser.create() opens a new session. `reason`
    is the recorded ending, so a crash and an Agent's own close stay distinct
    and neither is the refusal of a session another Context holds.
    """

    def __init__(self, *, browser_id: str, reason: SessionState) -> None:
        self.browser_id = browser_id
        super().__init__(
            resource=BROWSER_CLOSED_RESOURCE,
            reason=reason,
            identity={"browser_id": browser_id},
            sentence=_browser_sentence(reason),
        )


def _browser_sentence(reason: SessionState) -> str:
    if reason is SessionState.CRASHED:
        return (
            "The browser process crashed (it ended unexpectedly), so this "
            "session and its pages are gone and nothing ran. "
            "browser.create() opens a new session."
        )
    return (
        "This browser session was closed, so it and its pages are gone and "
        "nothing ran. browser.create() opens a new session."
    )


class BrowserBackend(StrEnum):
    PLAYWRIGHT_CHROMIUM = "playwright_chromium"


class BrowserConfig(BaseModel, frozen=True, extra="forbid"):
    """Configuration for browser automation sessions."""

    backend: BrowserBackend = BrowserBackend.PLAYWRIGHT_CHROMIUM
    """Browser backend used to launch Playwright Chromium."""

    has_touch: bool = DEFAULT_HAS_TOUCH
    headless: bool = True
    """Launch local Playwright Chromium in headless mode."""

    stream_fps: float = 2.0
    """Dashboard read-only browser screenshot stream frame rate."""


def browser_backend(
    value: object,
    *,
    location: str = "perdura.abi.plugin.browser.browser_backend",
    field: str = "browser.backend",
) -> BrowserBackend:
    if isinstance(value, BrowserBackend):
        return value
    allowed = tuple(item.value for item in BrowserBackend)
    if isinstance(value, str):
        try:
            return BrowserBackend(value)
        except ValueError as error:
            raise ValueError(
                f"{location}: invalid browser backend field={field!r} "
                f"value={value!r} allowed={allowed!r}"
            ) from error
    raise ValueError(
        f"{location}: invalid browser backend field={field!r} "
        f"value={value!r} allowed={allowed!r}"
    )


_BROWSER_SETTINGS_DEFAULTS = BrowserConfig()


class _BrowserSettingsFields(BaseModel, frozen=True, extra="ignore"):
    """Dashboard browser settings. Defaults come from one BrowserConfig."""

    backend: BrowserBackend = _BROWSER_SETTINGS_DEFAULTS.backend
    has_touch: bool = _BROWSER_SETTINGS_DEFAULTS.has_touch
    headless: bool = _BROWSER_SETTINGS_DEFAULTS.headless

    @field_validator("backend", mode="before")
    @classmethod
    def _validate_backend(cls, value: object) -> BrowserBackend:
        return browser_backend(value)


class BrowserSettingsView(_BrowserSettingsFields):
    """Effective browser settings shown by a configuration read."""


class BrowserSettingsPatch(_BrowserSettingsFields):
    """Browser settings accepted by a configuration write."""


def project_browser_config_values(
    stored_values: Mapping[str, object],
    *,
    location: str,
    field: str = "tool-browser.backend",
) -> dict[str, object]:
    """Fill browser settings from stored values without loading the runtime.

    Missing fields take the BrowserConfig defaults. stream_fps stays on the
    runtime config and is not part of this view.
    """

    normalized_values = dict(stored_values)
    backend_value = normalized_values.get("backend")
    if backend_value is not None:
        normalized_values["backend"] = browser_backend(
            backend_value,
            location=location,
            field=field,
        )
    return BrowserSettingsView.model_validate(normalized_values).model_dump(mode="json")


__all__ = [
    "BROWSER_TOOL_MODULE",
    "DEFAULT_HAS_TOUCH",
    "BrowserBackend",
    "BrowserConfig",
    "BrowserSettingsPatch",
    "BrowserSettingsView",
    "browser_backend",
    "project_browser_config_values",
]
