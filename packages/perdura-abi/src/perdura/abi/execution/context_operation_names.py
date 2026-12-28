"""Operation names for native Context calls between sandbox code and the Host."""

from __future__ import annotations

from enum import StrEnum, unique


@unique
class ContextHostOperation(StrEnum):
    CREATE = "agents.create"
    OPEN = "workspace.open"
    SEND = "agents.send"
    DELEGATE = "agents.delegate"
    LIST = "workspace.list"
    SEARCH = "agents.search"
    SETTINGS_SCHEMA = "workspace.settings.schema"
    SETTINGS = "workspace.settings.read"
    CONFIGURE = "workspace.settings.configure"
    ENABLE_PLUGIN = "workspace.plugins.enable"
    CONFIGURE_PLUGIN = "workspace.plugins.configure"
    DISABLE_PLUGIN = "workspace.plugins.disable"
    CAPABILITIES = "agents.capabilities"
    SECRETS = ".".join(("workspace", "secrets", "list"))
    STORE_SECRET = ".".join(("workspace", "secrets", "store"))
    CLOSE = "agents.close"
    REOPEN = "agents.reopen"
    CANCEL = "agents.cancel"
    PAUSE = "agents.pause"
    RESUME = "agents.resume"
    REFERENCE = "agents.reference"
    HISTORY = "agents.history"
    DELIVERIES = "agents.deliveries"
    FETCH = "agents.fetch"
    REGISTER_MCP_SERVER = "mcp.register"
    # Personal's operations on a workspace it reaches through its AgentHandle.
    RENAME = "agents.rename"
    REVISE = "agents.revise"
    CANCEL_SUBSCRIPTION = "agents.cancel_subscription"
    DELETE = "agents.delete"
    DELETE_SECRET = ".".join(("workspace", "secrets", "delete"))
    # Personal's operations on the instance, each behind the person's card.
    INSTANCE_DELETE_SECRET = ".".join(("instance", "secrets", "delete"))
    INSTANCE_ENABLE_PLUGIN = "instance.plugins.enable"
    INSTANCE_DISABLE_PLUGIN = "instance.plugins.disable"
    INSTANCE_CONFIGURE_PLUGIN = "instance.plugins.configure"
    INSTANCE_WRITE_SETTING = "instance.settings.write"


CONTEXT_CREATION_OPERATIONS = frozenset(
    {ContextHostOperation.CREATE, ContextHostOperation.OPEN}
)
# Writes the caller's own Context configuration for a Tool another module owns;
# that module registers the operation and calls the Host through this port.
DELEGATED_CONTEXT_OPERATIONS = frozenset({ContextHostOperation.REGISTER_MCP_SERVER})

__all__ = [
    "CONTEXT_CREATION_OPERATIONS",
    "DELEGATED_CONTEXT_OPERATIONS",
    "ContextHostOperation",
]
