"""Configured and authorization-waiting MCP servers are named to the Agent."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.builtin_plugins import builtin_registry
from helpers.lived_context import open_lived_context
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.app.plugin_host.runtime_config_binding import (
    project_context_runtime_config,
)
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.run_bound_capabilities import format_mcp_server_lines
from perdura.kernel.context.code_run_state import InferenceExecution
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.inference_prompt import (
    InferenceFacts,
    render_inference_prompt,
)
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    PluginName,
    PluginVersion,
    SecretName,
    SecretRevision,
)


class _RecordingSecretBackend(SecretOperationBackend):
    def __init__(self, root: Path) -> None:
        super().__init__(LocalSecretBackend(root / "secrets.json"))
        self.value_reads: list[SecretBindingKey] = []

    def resolve(
        self, binding: SecretBindingKey, revision: SecretRevision
    ) -> str | None:
        self.value_reads.append(binding)
        return super().resolve(binding, revision)


@pytest.mark.anyio
async def test_prompt_names_configured_and_authorization_waiting_mcp_servers(
    tmp_path: Path,
) -> None:
    backend = _RecordingSecretBackend(tmp_path)
    key = SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.CONTEXT,
        owner_id="workspace-ctx",
        name="api",
    )
    revision = backend.set(CommandId("seed-mcp-secret"), key, "never-show-this-secret")
    registry = builtin_registry()
    package = next(
        item
        for item in registry.list_plugin_packages()
        if item.manifest.name == "tool-mcp"
    )
    plugin_name = PluginName("tool-mcp")
    node = ContextRecord(
        context_id=ContextId("workspace-ctx"),
        parent_context_id=None,
        layer=AgentRole.WORKSPACE,
        title="Workspace",
        instructions="Use MCP tools",
        declarations=ContextDeclarations(
            plugin_bindings=(
                PluginBinding(
                    name=plugin_name,
                    version=PluginVersion(str(package.manifest.version)),
                    content_digest=package.content_digest,
                    binding_message_id=MessageId("bound-mcp"),
                ),
            ),
            plugin_configurations=(
                ContextPluginConfiguration(
                    name=plugin_name,
                    configuration_message_id=MessageId("configured-mcp"),
                    config=ValidatedPluginConfig(
                        content_digest=package.content_digest,
                        values={
                            "servers": [
                                {
                                    "name": "docs",
                                    "description": "Internal documentation search",
                                    "command": "unused",
                                    "env": {
                                        "TOKEN": {
                                            "kind": "opaque_secret_ref",
                                            "name": "api",
                                        },
                                    },
                                },
                                {
                                    "name": "github",
                                    "description": "GitHub workspace issues",
                                    "command": "unused",
                                    "env": {
                                        "TOKEN": {
                                            "kind": "opaque_secret_ref",
                                            "name": "missing_oauth_token",
                                        },
                                    },
                                },
                            ]
                        },
                    ),
                ),
            ),
            secret_bindings=(
                InstanceSecretBinding(
                    binding_identity=derive_secret_binding_id(
                        CommandId("seed-mcp-secret"),
                        SecretName("api"),
                    ),
                    name=SecretName("api"),
                    revision=revision,
                ),
            ),
        ),
    )
    configuration = resolve_context(ContextLineage(nodes=(node,)))
    service = project_context_runtime_config(
        plugin_name,
        configuration=configuration,
        registry=registry,
        secret_backend=backend,
    )
    effective = registry.read_mcp_effective_servers(service, ())
    assert [server.connect_id for server in effective] == ["docs", "github"]
    assert [server.can_be_called for server in effective] == [True, False]
    assert backend.value_reads == []

    lines = format_mcp_server_lines(effective)
    context = await open_lived_context(tmp_path / "context.db")
    try:
        admission = await context.answers(await context.hears("Check MCP"))
        rendered = await context.store.read(
            lambda rows: render_inference_prompt(
                rows,
                InferenceExecution(
                    admission=admission,
                    configuration=kept_configuration(rows, admission.configuration_ref),
                ),
                admission.origin,
                facts=InferenceFacts(mcp_servers=lines),
            )
        )
        segments = rendered.snapshot.context_segments
        assert segments is not None
        assert "[MCP servers]" in segments.agent
        assert "docs" in segments.agent
        assert "github" in segments.agent
        assert "waiting for authorization" in segments.agent
        assert "never-show-this-secret" not in segments.agent
    finally:
        await context.close()
