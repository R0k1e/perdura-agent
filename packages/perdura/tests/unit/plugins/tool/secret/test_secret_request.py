from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.plugins.builtin.context.workspace_management import (
    WorkspaceSecretsTool,
    WorkspaceStoreSecretTool,
)


def test_workspace_secret_tools_reuse_context_authority_and_opaque_refs() -> None:
    assert WorkspaceSecretsTool.contract.execution.kernel_ops == {
        ContextHostOperation.SECRETS.value
    }
    assert WorkspaceStoreSecretTool.contract.execution.kernel_ops == {
        ContextHostOperation.STORE_SECRET.value
    }
    assert WorkspaceStoreSecretTool.contract.return_kind.value == "value"


def test_management_is_absent_from_agent_handles() -> None:
    assert not {"secrets", "store_secret"} & {
        method.name for method in AgentHandle.contract.methods
    }
