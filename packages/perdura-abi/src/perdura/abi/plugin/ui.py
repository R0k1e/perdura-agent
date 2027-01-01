"""Plugin UI contracts.

This module owns what a plugin manifest declares for a UI contribution: its
render endpoint and bridge ports. A Plugin UI is an app of the workspace that
binds the Plugin; the manifest declares no placement. Dashboard response
contracts belong to the Dashboard boundary, not the Plugin ABI.

The sys/job split is intentional and fixed in the contract:
  - sys dashboards are declared in plugin manifests (compile-time); they cannot
    be produced at runtime, and a plugin cannot publish one dynamically.
  - job dashboards are published by a running task session (runtime-only); they cannot
    be declared statically in a manifest.
The binding is locked: no "runtime sys" and no "declarative job" is possible.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Annotated, Protocol
from urllib.parse import quote, unquote, urlsplit

from perdura.abi.plugin.ownership import PluginInstanceKey
from perdura.abi.tool.shell_arguments import ShellSpawnArguments
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RunId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)


class CommandAppWidget(StrEnum):
    FORM = "form"
    LIST = "list"
    GLANCE = "glance"
    MANAGE = "manage"
    TOOL = "tool"


APP_PAGE_MAX_FILES = 32
APP_PAGE_MAX_FILE_BYTES = 256 * 1024
APP_PAGE_MAX_TOTAL_BYTES = 1024 * 1024
APP_PAGE_TEXT_SUFFIXES = frozenset({".html", ".css", ".js"})
APP_PAGE_IMAGE_TYPES = {
    ".avif": "image/avif",
    ".gif": "image/gif",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


class AppCommandPort(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    spawn: ShellSpawnArguments
    script: str | None = None

    @model_validator(mode="after")
    def _interactive_spawn(self) -> AppCommandPort:
        if self.spawn.timeout is None or self.spawn.input is not None:
            raise ValueError(
                "An App command needs a finite timeout and takes stdin from the call"
            )
        if any(not isinstance(value, str) for _, value in self.spawn.env):
            raise ValueError("An App command environment accepts only fixed text")
        if self.script is not None:
            member = PurePosixPath(self.script)
            if (
                len(member.parts) < 2
                or member.parts[0] != "commands"
                or ".." in member.parts
                or member.as_posix() != self.script
            ):
                raise ValueError(
                    "An App script must name a package member under commands/"
                )
        return self


class CommandAppListAction(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    label: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)
    ]
    command: str = Field(min_length=1)


class CommandAppListPage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str = Field(min_length=1)
    actions: tuple[CommandAppListAction, ...] = ()


class CommandAppView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str = Field(min_length=1, max_length=120)
    widget: CommandAppWidget | None = None
    commands: tuple[AppCommandPort, ...] = Field(min_length=1)
    list_page: CommandAppListPage | None = None
    page_files: tuple[str, ...] = Field(default=(), max_length=APP_PAGE_MAX_FILES)

    @model_validator(mode="before")
    @classmethod
    def _default_widget(cls, value: object) -> object:
        if isinstance(value, dict) and not value.get("page_files"):
            return {"widget": CommandAppWidget.FORM, **value}
        return value

    @model_validator(mode="after")
    def _validate_commands(self) -> CommandAppView:
        ports = {command.name for command in self.commands}
        if len(ports) != len(self.commands):
            raise ValueError("An App must declare each command port once")
        if self.page_files:
            if self.widget is not None or self.list_page is not None:
                raise ValueError("Choose a trusted widget or App page files")
            if len(set(self.page_files)) != len(self.page_files):
                raise ValueError("Declare each App page file once")
            for filename in self.page_files:
                member = PurePosixPath(filename)
                if (
                    len(member.parts) < 2
                    or member.parts[0] != "dashboard"
                    or ".." in member.parts
                    or member.as_posix() != filename
                    or any(char in filename for char in "\\?#%")
                    or (
                        member.suffix not in APP_PAGE_TEXT_SUFFIXES
                        and member.suffix not in APP_PAGE_IMAGE_TYPES
                    )
                    or (member.suffix == ".html" and filename != "dashboard/index.html")
                ):
                    raise ValueError("Invalid App page file")
            if "dashboard/index.html" not in self.page_files:
                raise ValueError("App page files need dashboard/index.html")
        elif self.widget is None:
            raise ValueError("An App needs a trusted widget or page files")
        elif self.widget is CommandAppWidget.LIST:
            page = self.list_page
            if page is None:
                raise ValueError("A list widget needs a list_page declaration")
            if page.status not in ports or any(
                action.command not in ports for action in page.actions
            ):
                raise ValueError(
                    "List status and actions must name declared App commands"
                )
        elif self.list_page is not None:
            raise ValueError("Only a list widget accepts list_page")
        elif self.widget is not CommandAppWidget.FORM and len(self.commands) != 1:
            raise ValueError("A starter widget needs exactly one snapshot command")
        return self


class UiView(BaseModel):
    """A system dashboard declared by a plugin manifest (``ui``).

    The plugin declares its render endpoint (``path`` inside the plugin's
    ``dashboard/`` directory, served as a static iframe). The host shows it as
    an app of the workspace that binds the plugin.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    icon: str = "plug"
    path: str
    requires_host_bridge: str = ""
    ports: tuple[str, ...] = ()
    command_app: CommandAppView | None = None

    @field_validator(
        "icon",
        "path",
        "requires_host_bridge",
    )
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("ports", mode="before")
    @classmethod
    def _normalize_port_names(cls, value: object) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, tuple):
            raw_values = value
        elif isinstance(value, list):
            raw_values = tuple(value)
        else:
            raise TypeError("UiView.ports must be a string list")
        normalized = tuple(
            str(item).strip() for item in raw_values if str(item).strip()
        )
        if len(normalized) != len(set(normalized)):
            raise ValueError("UiView.ports must not contain duplicate port names")
        return normalized

    @model_validator(mode="after")
    def _validate_path(self) -> UiView:
        if not self.path:
            raise ValueError("UiView.path is required")
        static_path = PurePosixPath(self.path)
        if static_path.is_absolute() or ".." in static_path.parts:
            raise ValueError("UiView.path must be a relative dashboard path")
        if static_path.parts[0] != "dashboard":
            raise ValueError("UiView.path must point inside the dashboard/ directory")
        if self.command_app is not None and (
            self.path != "dashboard/index.html"
            or self.ports
            != tuple(command.name for command in self.command_app.commands)
            or self.requires_host_bridge != "perdura.dashboard.bridge.v1"
        ):
            raise ValueError(
                "A command App must grant exactly its declared Bridge commands"
            )
        return self


def plugin_display_name(name: str) -> str:
    """Derive presentation text without creating a second Plugin identity."""

    normalized = name.strip()
    if not normalized:
        raise ValueError("plugin_display_name requires a non-empty PluginName")
    return normalized.replace("_", " ").title()


class PluginUiRegistration(BaseModel, frozen=True):
    """Loaded system UI view owned by one plugin."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plugin_name: str
    view: UiView
    instance_key: PluginInstanceKey | None = None
    plugin_root: Path | None = None
    dashboard_debug_only: bool = False


PLUGIN_UI_HOST = "plugin-ui.perdura.invalid"
"""The reserved host a browser reaches one Plugin's UI at.

The `.invalid` top level domain never resolves, so this name can only mean what
the browser plugin makes it mean: the Host's Dashboard workbench page for the
Plugin named by the URL's path.
"""

_PLUGIN_NAME = TypeAdapter(PluginName)
_PLUGIN_VERSION = TypeAdapter(PluginVersion)


def plugin_ui_url(name: PluginName, version: PluginVersion) -> str:
    """The one reserved URL that reaches one exact Plugin's UI."""

    return f"http://{PLUGIN_UI_HOST}/{quote(name, safe='')}/{quote(version, safe='')}"


def parse_plugin_ui_url(url: str) -> tuple[PluginName, PluginVersion] | None:
    """The Plugin a reserved URL names, or `None` for any other URL.

    A URL on the reserved host that is not `/<name>/<version>` also answers
    `None`: it names no Plugin, and the caller refuses it.
    """

    parts = urlsplit(url)
    if parts.scheme != "http" or parts.hostname != PLUGIN_UI_HOST:
        return None
    segments = parts.path.strip("/").split("/")
    if len(segments) != 2:
        return None
    try:
        return (
            _PLUGIN_NAME.validate_python(unquote(segments[0])),
            _PLUGIN_VERSION.validate_python(unquote(segments[1])),
        )
    except ValidationError:
        return None


class PluginUiLocation(BaseModel):
    """One Plugin UI an Agent's browser can reach, as `workspace.plugins.list()` states it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    url: str


class PluginUiUnavailable(ValueError):
    """The Host cannot resolve a reserved URL to exactly one available UI."""


@dataclass(frozen=True)
class PluginUiTarget:
    """Exact app identity retained by the Host for one browser document."""

    activation: MessageId
    digest: PluginContentDigest


@dataclass(frozen=True)
class PluginUiResponse:
    body: bytes
    media_type: str
    headers: dict[str, str] | None = None
    status: int = 200


class PluginUiResolver(Protocol):
    """The Host's answer to a browser that navigated to a reserved URL."""

    async def resolve(
        self,
        *,
        context_id: ContextId,
        run_id: RunId | None,
        name: PluginName,
        version: PluginVersion,
    ) -> PluginUiTarget:
        """Raise `PluginUiUnavailable` unless exactly one UI is available."""
        ...

    async def respond(
        self,
        *,
        context_id: ContextId,
        run_id: RunId | None,
        name: PluginName,
        version: PluginVersion,
        target: PluginUiTarget,
        method: str,
        path: str,
        body: bytes | None,
        entry: bool,
        is_current: Callable[[], bool],
    ) -> PluginUiResponse:
        """Serve a request only while the document's exact binding remains active."""
        ...


__all__ = [
    "PLUGIN_UI_HOST",
    "AppCommandPort",
    "CommandAppListAction",
    "CommandAppListPage",
    "CommandAppView",
    "CommandAppWidget",
    "PluginUiLocation",
    "PluginUiRegistration",
    "PluginUiResolver",
    "PluginUiResponse",
    "PluginUiTarget",
    "PluginUiUnavailable",
    "UiView",
    "parse_plugin_ui_url",
    "plugin_display_name",
    "plugin_ui_url",
]
