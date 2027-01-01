"""The dispatcher fills a tool's declared secret inputs and nothing else.

Each migrated tool's real contract declares its secret inputs. A call crosses a
real `VFSDispatcher` with a reference in a declared position, and the provider
sees the call as recorded and reads the value only through the boundary's
filled copy; with a reference in a position the contract does not declare, the
call is refused before the provider runs. The Run-owned port is the production
fill steps over a fixture secret store, and records each time its secret-use
step ran so a tool that skipped it would show.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from helpers.secret_resolver import secret_resolver_from_mapping
from perdura.abi.execution.agent_signal import AgentSignal
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import SyscallName, SyscallRequest
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.host_ports import (
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import PUBLIC_PERMISSION_DISCLOSURE
from perdura.abi.plugin.secret_boundary import (
    ResolvedSecretArguments,
    declared_secret_leaves,
    fill_secret_leaves,
    filled_arguments,
)
from perdura.abi.plugin.security import SecretInjectionError, secret_placeholder
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.browser.locator_handle import member_contract
from perdura.plugins.builtin.browser.locator_surface import LOCATOR_MEMBERS
from perdura.plugins.builtin.mcp.handles import MCPHandle
from perdura.plugins.builtin.shell.driver import (
    ShellExternalTool,
    ShellSudoTool,
)
from perdura.plugins.builtin.telegram.setup_tools import TelegramSetupBeginTool
from perdura.plugins.builtin.web.driver import WebDownloadTool, WebRequestTool
from perdura.primitive.identities import ContextId, OperationId, RunId, StepId
from perdura.primitive.secret_input import SecretInput

_STORED = "stored-value-17"  # pragma: allowlist secret
_NAME = "stored_secret"
_REF = {"kind": "opaque_secret_ref", "name": _NAME}
_OWNER = (OwnerScopeKind.CONTEXT, "context-1")


@dataclass
class _Port:
    """The production fill steps, recording each run of the secret-use step."""

    inputs: tuple[SecretInput, ...]
    secret_use_steps: list[str] = field(default_factory=list)

    async def resolve_secret_inputs(
        self, tool_name: str, arguments: JsonObject
    ) -> ResolvedSecretArguments | None:
        leaves = declared_secret_leaves(arguments, self.inputs)
        if not leaves:
            return None
        self.secret_use_steps.append(tool_name)
        return fill_secret_leaves(
            arguments, leaves, secret_resolver_from_mapping({_NAME: _STORED})
        )


@dataclass
class _Ctx:
    run_owned_operations: _Port
    run_id: RunId = field(default_factory=lambda: RunId("run-1"))
    deadline: LocalDeadline = field(
        default_factory=lambda: LocalDeadline(monotonic() + 300)
    )
    operation_id: OperationId = field(
        default_factory=lambda: OperationId("operation-1")
    )
    step_id: StepId = field(default_factory=lambda: StepId("step-1"))
    pending_signals: set[AgentSignal] = field(default_factory=set)
    context_id: ContextId = field(default_factory=lambda: ContextId("context-1"))
    settings: ExecutionSettings = field(default_factory=ExecutionSettings)

    @property
    def context_lineage(self):
        return (self.context_id,)

    async def require_permissions(self, requirements, **_: object) -> None:
        del requirements


@dataclass
class _Seen:
    original: JsonObject | None = None
    filled: JsonObject | None = None


def _registered(seen: _Seen) -> VFSDispatcher:
    async def provider(arguments: JsonObject, ctx: object) -> object:
        raise AssertionError("the prepared effect is the provider")

    async def prepare(arguments: JsonObject, ctx: object) -> PreparedEffectPort:
        async def invoke(execution: object) -> object:
            seen.original = dict(arguments)
            seen.filled = filled_arguments()
            return {"sent": True}

        effect = Mock(spec=PreparedEffectPort)
        effect.provider_input = SimpleNamespace()
        effect.requirements = ()
        effect.ownership = ()
        effect.refusal_aliases = ()
        effect.disclosure = PUBLIC_PERMISSION_DISCLOSURE
        effect.target_evidence = ()
        effect.invoke = AsyncMock(side_effect=invoke)
        return effect

    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        kernel_op(
            "tool.call",
            provider,
            prepare=prepare,
            ceiling=SyscallCeiling.INLINE,
        ),
        owner=_OWNER,
    )
    return dispatcher


def _request(tool_name: str, arguments: JsonObject) -> SyscallRequest:
    return SyscallRequest(
        name=SyscallName("tool.call"),
        result_authority=MessageAuthority.RUNTIME,
        tool_name=tool_name,
        arguments=arguments,
    )


_MCP_CALL = next(
    method for method in MCPHandle.contract.methods if method.name == "call"
)

# (label, declared inputs, a call with a reference in a declared position, the
# path of the filled value in it, a call with a reference outside every
# declared position)
_FILL = next(item for item in LOCATOR_MEMBERS if item.name == "fill")

_TOOLS = [
    (
        "browser fill",
        member_contract(_FILL).secret_inputs,
        {"page_id": "page", "arguments": {"value": secret_placeholder(_NAME)}},
        ("arguments", "value"),
        {
            "page_id": "page",
            "arguments": {"value": "plain", "force": secret_placeholder(_NAME)},
        },
    ),
    (
        "telegram setup",
        TelegramSetupBeginTool.contract.secret_inputs,
        {"platform": "telegram", "fields": {"token": _REF}},
        ("fields", "token"),
        {"platform": "telegram", "fields": {"token": "123:ABC", "poll_timeout": _REF}},
    ),
    (
        "mcp call",
        _MCP_CALL.secret_inputs,
        {"tool": "echo", "arguments": {"text": _REF}},
        ("arguments", "text"),
        {"tool": secret_placeholder(_NAME), "arguments": {"text": "plain"}},
    ),
    (
        "web request",
        WebRequestTool.contract.secret_inputs,
        {
            "method": "GET",
            "url": "https://origin.example/x",
            "headers": {"Authorization": _REF},
        },
        ("headers", "Authorization"),
        {
            "method": secret_placeholder(_NAME),
            "url": "https://origin.example/x",
        },
    ),
    (
        "web download",
        WebDownloadTool.contract.secret_inputs,
        {"url": "https://origin.example/f", "headers": {"X-Key": _REF}},
        ("headers", "X-Key"),
        {"url": "https://origin.example/f", "filename": secret_placeholder(_NAME)},
    ),
    (
        "shell sudo",
        ShellSudoTool.contract.secret_inputs,
        {"command": ["tool"], "env": {"API_TOKEN": _REF}},
        ("env", "API_TOKEN"),
        {"command": ["tool", secret_placeholder(_NAME)]},
    ),
    (
        "shell external",
        ShellExternalTool.contract.secret_inputs,
        {"command": ["tool"], "input": _REF},
        ("input",),
        {"command": ["tool", secret_placeholder(_NAME)]},
    ),
]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("label", "inputs", "declared", "path", "undeclared"),
    _TOOLS,
    ids=[row[0] for row in _TOOLS],
)
async def test_a_reference_in_a_declared_input_reaches_the_provider_filled(
    label: str,
    inputs: tuple[SecretInput, ...],
    declared: JsonObject,
    path: tuple[str, ...],
    undeclared: JsonObject,
) -> None:
    del undeclared
    seen = _Seen()
    port = _Port(inputs)

    await _registered(seen).dispatch(_request(label, declared), _Ctx(port))

    assert seen.original == declared
    node: object = seen.filled
    for segment in path:
        assert isinstance(node, dict)
        node = node[segment]
    assert node == _STORED
    assert port.secret_use_steps == [label]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("label", "inputs", "declared", "path", "undeclared"),
    _TOOLS,
    ids=[row[0] for row in _TOOLS],
)
async def test_a_reference_outside_every_declared_input_is_refused_before_the_provider(
    label: str,
    inputs: tuple[SecretInput, ...],
    declared: JsonObject,
    path: tuple[str, ...],
    undeclared: JsonObject,
) -> None:
    del declared, path
    seen = _Seen()
    port = _Port(inputs)

    with pytest.raises(SecretInjectionError):
        await _registered(seen).dispatch(_request(label, undeclared), _Ctx(port))

    assert seen.original is None
    assert port.secret_use_steps == []
