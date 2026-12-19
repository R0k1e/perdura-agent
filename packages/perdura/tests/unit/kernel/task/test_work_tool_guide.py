from __future__ import annotations

import pytest
from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.notice.message_transform import (
    AgentViewContext,
)
from perdura.abi.plugin.tool_result import (
    PluginToolResultPayload,
)
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.context.work.tool_guide import (
    work_tool_result_payload_guide,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    OperationId,
)

# Each of these guides is about the WorkItem the result or wake belongs to.
_WORK_ITEM = ("WorkItemHandle",)


@pytest.fixture(scope="module")
def tool_docs() -> ToolDocsSnapshot:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        )
    )
    return registry.build_tool_docs_snapshot()


def _work_refusal(details: object) -> PluginToolResultPayload:
    return PluginToolResultPayload(
        operation_id=OperationId("operation-1"),
        tool_name="work.complete",
        error=SyscallError(
            category=SyscallErrorCategory.VALIDATION,
            code=SyscallErrorCode("work_transition_invalid"),
            developer=DeveloperDiagnostic(
                summary="the WorkItem refused this transition"
            ),
            agent_sentence="the WorkItem refused this transition",
            details=details,
        ),
    )


def test_a_refusal_with_no_mapped_trigger_adds_nothing(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """An allowed trigger this module cannot map to a Handle method (a
    retired or unknown trigger name) never fabricates a candidate."""

    assert (
        work_tool_result_payload_guide(
            _work_refusal(
                {
                    "phase": "completed",
                    "trigger": "start",
                    "allowed_triggers": ["reopen"],
                }
            ),
            AgentViewContext(tool_docs_snapshot=tool_docs),
        )
        == ()
    )
