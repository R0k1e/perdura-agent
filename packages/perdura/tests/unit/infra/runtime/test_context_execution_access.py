"""Context calls compare with their existing redacted and spilled recording."""

from pathlib import Path

import pytest
from helpers.tool_surfaces import register_tool_classes
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.syscall import SyscallName, SyscallRequest
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.context_execution_access import require_recorded_call
from perdura.infra.runtime.execution.long_text_spill import spill_json_value
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    redact_syscall_request,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.plugins.builtin.context.workspace_management import (
    WorkspaceStoreSecretTool,
)
from perdura.plugins.builtin.mcp.handles import MCPRegisterTool
from perdura.primitive.identities import OccurredAt
from perdura.primitive.text_redaction import REDACTION_PLACEHOLDER


def test_call_compares_canonical_long_text_without_spill_marker_alias(
    tmp_path: Path,
) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    arguments: JsonObject = {"context_id": "owner", "message": "Long argument " * 1000}
    raw = SyscallRequest(
        name=SyscallName(ContextHostOperation.SEND.value),
        result_authority=MessageAuthority.RUNTIME,
        arguments=arguments,
    )
    redacted = redact_syscall_request(raw)
    recorded = redacted.model_copy(
        update={
            "arguments": spill_json_value(
                redacted.arguments, repository=repository, created_at=OccurredAt(1)
            )
        }
    )
    require_recorded_call(
        recorded,
        SyscallName(ContextHostOperation.SEND.value),
        arguments,
        repository=repository,
    )
    changed: JsonObject = {**arguments, "context_id": "foreign"}
    with pytest.raises(ContextAccessDenied):
        require_recorded_call(
            recorded,
            SyscallName(ContextHostOperation.SEND.value),
            changed,
            repository=repository,
        )
    with pytest.raises(ContextAccessDenied):
        require_recorded_call(
            recorded,
            SyscallName("work.complete"),
            arguments,
            repository=repository,
        )


def test_secret_call_uses_the_same_existing_record_redaction(tmp_path: Path) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    arguments: JsonObject = {
        "context_id": "owner",
        "name": "credential",
        "secret_value": "test-private-credential",
    }
    request = SyscallRequest(
        name=SyscallName(ContextHostOperation.STORE_SECRET.value),
        result_authority=MessageAuthority.RUNTIME,
        arguments=arguments,
    )
    registry = PluginRegistry()
    register_tool_classes(
        registry, "workspace.secrets", tools=(WorkspaceStoreSecretTool,)
    )
    secret_parameters = registry.resolve_syscall_secret_parameters(
        ContextHostOperation.STORE_SECRET.value
    )
    recorded = redact_syscall_request(request, secret_parameters)
    assert recorded.arguments["secret_value"] == REDACTION_PLACEHOLDER
    require_recorded_call(
        recorded,
        SyscallName(ContextHostOperation.STORE_SECRET.value),
        arguments,
        repository=repository,
        secret_parameters=secret_parameters,
    )


def test_mcp_source_keeps_public_target_and_opaque_provenance_without_uri_secrets(
    tmp_path: Path,
) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    arguments: JsonObject = {
        "name": "server",
        "url": "https://raw:private-probe@api.example.test/mcp?route=one&token=private-probe",
        "query_credentials": {"token": {"kind": "opaque_secret_ref", "name": "api"}},
        "userinfo": {
            "username": {"kind": "text", "value": "public"},
            "password": {"kind": "opaque_secret_ref", "name": "api"},
        },
    }
    request = SyscallRequest(
        name=SyscallName(ContextHostOperation.REGISTER_MCP_SERVER.value),
        result_authority=MessageAuthority.RUNTIME,
        arguments=arguments,
    )
    registry = PluginRegistry()
    register_tool_classes(registry, "mcp", tools=(MCPRegisterTool,))
    secret_parameters = registry.resolve_syscall_secret_parameters(str(request.name))
    assert "url" in secret_parameters
    recorded = redact_syscall_request(request, secret_parameters)
    assert "private-probe" not in recorded.model_dump_json()
    assert recorded.arguments["url"] == (
        "https://api.example.test:443/mcp?route=one&token="
    )
    require_recorded_call(
        recorded,
        request.name,
        arguments,
        repository=repository,
        secret_parameters=secret_parameters,
    )
    for changed in (
        {
            **arguments,
            "url": str(arguments["url"]).replace(
                "api.example.test", "other.example.test"
            ),
        },
        {**arguments, "url": str(arguments["url"]).replace("route=one", "route=two")},
        {
            **arguments,
            "query_credentials": {
                "token": {"kind": "opaque_secret_ref", "name": "other"}
            },
        },
    ):
        with pytest.raises(ContextAccessDenied):
            require_recorded_call(
                recorded,
                request.name,
                changed,
                repository=repository,
                secret_parameters=secret_parameters,
            )
