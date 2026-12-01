"""Closed runtime configurations crossing the Host/MCP implementation port."""

from pathlib import Path

from perdura.abi.plugin.runtime_settings import CodexAppId, McpTransport
from pydantic import BaseModel, ConfigDict, Field


class MCPRuntimeServerConfig(BaseModel):
    """One effective server after origin merge and secret resolution."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    transport: McpTransport
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)
    description: str = ""
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    # Package HTTP servers require an admitted credential before connection.
    credential_required: bool = False
    # An unbound Instance reference cannot select a Context fallback.
    credential_unbound: bool = False
    cwd: str | None = None
    connect_timeout_ms: int = Field(gt=0)
    package_root: Path | None = None
    data_root: Path | None = None


class CodexAppRuntimeServerConfig(BaseModel):
    """One effective Codex App connector behind the MCP public surface."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=3)
    app_id: CodexAppId
    connect_timeout_ms: int = Field(gt=0)


ExternalToolRuntimeConfig = MCPRuntimeServerConfig | CodexAppRuntimeServerConfig
