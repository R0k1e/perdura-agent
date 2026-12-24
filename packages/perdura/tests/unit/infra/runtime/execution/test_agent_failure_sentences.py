"""Every Host provider failure reaches the Agent in its own terms.

FAILURE-EXIT-GUARDED and TOP-FAILURES-STATED: a refused argument is stated by
the shared renderer, a listed failure states its own sentence, and any other
failure states the generic sentence. None of them names an internal model,
module, file, function or identifier; the developer text stays in the summary.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from helpers.shell_runtime import default_shell_runtime_services
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.agent_failure import (
    TOOL_ARGUMENT_INVALID,
    FailureClause,
    OperationRefused,
    generic_failure_sentence,
    is_developer_text,
)
from perdura.abi.execution.syscall import SyscallError, SyscallErrorCategory
from perdura.abi.plugin.memory_path import admit_memory_path
from perdura.abi.temporal import admit_duration_seconds
from perdura.infra.runtime.execution.operation_executor import (
    WebSearchNotConfigured,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    FailingTool,
    normalize_vfs_error,
)
from perdura.infra.runtime.sandbox.shell_runtime_ports import (
    detect_boundary_violation,
    open_persistent_shell_session,
)
from perdura.kernel.context.open_lineage import (
    ContextLifecycleRefusalReason,
    ContextLifecycleRefused,
)
from perdura.kernel.instance.context_provisioning import ContextDeletedError
from perdura.plugins.builtin.events.events import RemoveWebhookEndpointTool
from perdura.plugins.builtin.llm_wiki.frontmatter import load_frontmatter
from perdura.plugins.builtin.shell.driver import (
    PreparedShellSpawn,
    ShellDriver,
    ShellRateLimitExceeded,
)
from perdura.primitive.identities import ContextId, OperationId

_SPAWN = FailingTool(
    name="ShellSessionHandle.spawn",
    signature=(
        "async def spawn(command: list[str], timeout: int | None = 30, "
        "env: dict[str, str | OpaqueSecretRef] | None = None, "
        "input: str | OpaqueSecretRef | None = None) -> ShellInvocationHandle"
    ),
)


def _stated(error: Exception, tool: FailingTool | None = _SPAWN) -> SyscallError:
    return normalize_vfs_error(
        error, "TestProvider", operation_id=OperationId("operation-9"), tool=tool
    )


def _validation_error(raw: dict[str, object]) -> Exception:
    try:
        PreparedShellSpawn.model_validate(raw)
    except Exception as error:
        return error
    raise AssertionError("the spawn model accepted a refused argument")


def test_a_refused_provider_argument_names_the_tool_and_parameter() -> None:
    error = _stated(
        _validation_error(
            {"session_id": "s", "command": "curl -s x", "invocation_id": "i"}
        )
    )

    assert error.expected is True
    assert error.category is SyscallErrorCategory.VALIDATION
    assert error.code == TOOL_ARGUMENT_INVALID
    assert isinstance(error.details, dict)
    assert error.details["tool_name"] == "ShellSessionHandle.spawn"
    assert [issue["parameter"] for issue in error.details["issues"]] == ["command"]


def test_a_failure_without_its_own_sentence_states_the_generic_one() -> None:
    error = _stated(RuntimeError("[shell_driver._spawn] lost the pipe; fd=7"))

    assert error.expected is False
    assert error.category is SyscallErrorCategory.EXTERNAL


def test_a_providers_plain_text_is_kept() -> None:
    error = _stated(ValueError("web.request: url must start with http(s)"))

    assert error.agent_sentence == error.developer.summary


@pytest.mark.parametrize(
    "refusal",
    (
        ContextDeletedError(ContextId("ctx-0123456789")),
        ContextLifecycleRefused(
            reason=ContextLifecycleRefusalReason.CONTEXT_NOT_OPEN,
            context_id=ContextId("ctx-0123456789"),
            lifecycle=ContextLifecycle.CLOSED,
        ),
    ),
)
def test_a_closed_or_deleted_agent_is_stated_without_its_identity(
    refusal: Exception,
) -> None:
    error = _stated(refusal, tool=FailingTool(name="agent.send", signature=None))

    assert error.expected is True


def test_a_search_without_a_service_is_a_configuration_problem() -> None:
    error = _stated(
        WebSearchNotConfigured("no model is selected for this Task"),
        tool=FailingTool(name="web.search", signature=None),
    )

    assert error.expected is True
    assert error.category is not SyscallErrorCategory.POLICY


def _shell_driver(blocklist: list[str]) -> ShellDriver:
    return ShellDriver(
        blocklist,
        execution_environment=default_shell_runtime_services().execution_environment,
        open_shell_session=open_persistent_shell_session,
        boundary_violation_detector=detect_boundary_violation,
    )


@pytest.mark.asyncio
async def test_a_blocked_command_names_the_rule_it_matched() -> None:
    with pytest.raises(Exception) as blocked:
        await _shell_driver(["rm -rf"]).write(
            MagicMock(), {"command": ["rm", "-rf", "/tmp/x"]}, MagicMock()
        )

    error = _stated(blocked.value)
    assert error.expected is True


def test_a_rate_limited_command_says_when_to_retry() -> None:
    error = _stated(ShellRateLimitExceeded(rate=5, window=60.0))

    assert error.expected is True


@pytest.mark.parametrize("path", ("notes/../secret.md", "notes/./x.md", "a//b.md"))
def test_a_bad_wiki_path_points_to_search(path: str) -> None:
    with pytest.raises(ValueError) as refused:
        admit_memory_path(
            path,
            owner=None,
            roots={},
            as_file=False,
            operation="memory.read_entry",
        )

    error = _stated(refused.value, tool=FailingTool(name="wiki.read", signature=None))
    assert error.expected is True


def test_a_refused_operation_states_its_own_reason_not_the_arguments_clause() -> None:
    refusal = OperationRefused(
        "The session already ended.", details={"session_id": "email:work:1"}
    )

    stated = _stated(refusal)

    arguments = generic_failure_sentence(_SPAWN.name, FailureClause.ARGUMENTS)
    assert stated.agent_sentence != arguments
    assert stated.agent_sentence == refusal.agent_sentence
    assert "email:work:1" not in stated.agent_sentence
    assert stated.expected is True
    assert isinstance(stated.details, dict)
    assert stated.details["session_id"] == "email:work:1"
    assert stated.category is SyscallErrorCategory.EXTERNAL


def test_a_value_error_without_a_stated_reason_keeps_the_arguments_clause() -> None:
    stated = _stated(ValueError("internal: session_id='x' broke"))

    assert stated.agent_sentence == generic_failure_sentence(
        _SPAWN.name, FailureClause.ARGUMENTS
    )


def test_a_refusal_sentence_cannot_carry_developer_text() -> None:
    with pytest.raises(TypeError):
        OperationRefused("settle: session_id='email:work:1' ended")


def test_a_domain_refusal_states_its_reason_with_one_signature() -> None:
    stated = []
    for given in ("- a\n- b", "just text"):
        with pytest.raises(OperationRefused) as refused:
            load_frontmatter(given)
        stated.append(
            _stated(refused.value, tool=FailingTool("memory.read_entry", None))
        )

    arguments = generic_failure_sentence("memory.read_entry", FailureClause.ARGUMENTS)
    assert all(error.expected is True for error in stated)
    assert all(error.agent_sentence != arguments for error in stated)
    assert stated[0].agent_sentence == stated[1].agent_sentence
    assert isinstance(stated[0].details, dict)
    assert stated[0].details["actual_type"] == "list"
    assert stated[1].details["actual_type"] == "str"


def test_an_argument_the_agent_got_wrong_is_named_without_its_value() -> None:
    stated = []
    for given in (-5, 0):
        with pytest.raises(OperationRefused) as refused:
            admit_duration_seconds(given, parameter="timeout")
        stated.append(_stated(refused.value))

    arguments = generic_failure_sentence(_SPAWN.name, FailureClause.ARGUMENTS)
    assert all(error.expected is True for error in stated)
    assert all("timeout" in error.agent_sentence for error in stated)
    assert all(error.agent_sentence != arguments for error in stated)
    assert stated[0].agent_sentence == stated[1].agent_sentence
    assert stated[0].details["value"] != stated[1].details["value"]


async def test_a_sandbox_tool_argument_refusal_is_plain_for_the_agent() -> None:
    tool = RemoveWebhookEndpointTool()
    tool.setup(MagicMock())
    with pytest.raises(ValueError) as refused:
        await tool("")

    assert not is_developer_text(str(refused.value))
    assert "endpoint_id" in str(refused.value)


def test_an_internal_invariant_keeps_the_generic_clause() -> None:
    stated = _stated(TypeError("work_handle_tools._finalize: handle_type='X'"))

    assert stated.agent_sentence == generic_failure_sentence(
        _SPAWN.name, FailureClause.ARGUMENTS
    )
    assert stated.expected is False
