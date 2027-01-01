"""A clock bounds only the calls that wait for something outside the Host."""

import pytest
from perdura.abi.execution.operation_names import OperationOperation
from perdura.abi.execution.run_owned_operations import (
    InteractionOperation,
    PluginOperation,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.syscall_wait import WAIT_ONLY_SYSCALLS
from perdura.plugins.builtin.context.execution_provider import ContextExecutionProvider
from perdura.plugins.builtin.email.connect_driver import EmailConnectDriver
from perdura.plugins.builtin.events.execution_provider import EventExecutionProvider
from perdura.plugins.builtin.file.driver import FileDriver
from perdura.plugins.builtin.im.setup_driver import IMSetupDriver
from perdura.plugins.builtin.llm_wiki.memory_driver import MemoryDriver
from perdura.plugins.builtin.mcp.driver import MCPDriver
from perdura.plugins.builtin.plugin.execution_provider import PluginExecutionProvider
from perdura.plugins.builtin.primitives.execution_provider import (
    PrimitiveExecutionProvider,
)
from perdura.plugins.builtin.primitives.operation_provider import (
    OperationExecutionProvider,
)
from perdura.plugins.builtin.web.driver import (
    WebDownloadDriver,
    WebRequestDriver,
    WebSearchDriver,
)


def test_no_clock_ends_what_the_host_does_itself() -> None:
    assert {
        registration.ceiling
        for registration in (
            *PrimitiveExecutionProvider.operation_declarations(),
            *ContextExecutionProvider.operation_declarations(),
            *EventExecutionProvider.operation_declarations(),
            *FileDriver.operation_declarations(),
            *MemoryDriver.operation_declarations(),
        )
        if registration.ceiling.seconds is not None
    } == set()


def test_only_a_remote_plugin_source_is_bounded_by_a_clock() -> None:
    """A package's own work is as long as the machine's load makes it."""

    assert {
        registration.name
        for registration in PluginExecutionProvider.operation_declarations()
        if registration.ceiling is not SyscallCeiling.LOCAL
    } == {
        PluginOperation.SEARCH.value,
        PluginOperation.PREPARE_REMOTE_INSTALL.value,
        PluginOperation.INSTALL_REMOTE.value,
    }


@pytest.mark.parametrize(
    ("driver", "ending", "ceiling"),
    [
        # Each waits until a mail server, an IM service or an MCP server let go.
        (EmailConnectDriver, "email.connect_cancel", SyscallCeiling.EXTERNAL),
        (IMSetupDriver, "im.setup.cancel", SyscallCeiling.EXTERNAL),
        (MCPDriver, "mcp.close", SyscallCeiling.EXTERNAL),
        # Each ends a task of the Runtime and records it.
        (WebRequestDriver, "web.request_cancel", SyscallCeiling.LOCAL),
        (WebDownloadDriver, "web.download_cancel", SyscallCeiling.LOCAL),
        (WebSearchDriver, "web.search_cancel", SyscallCeiling.LOCAL),
    ],
)
def test_ending_outside_work_has_the_time_of_what_it_waits_for(
    driver, ending: str, ceiling: SyscallCeiling
) -> None:
    (registration,) = (
        item for item in driver.operation_declarations() if item.name == ending
    )

    assert registration.ceiling is ceiling


def test_no_clock_ends_a_call_that_only_waits() -> None:
    """`await handle` waits until the Operation ends, however long that is."""

    waits = {
        registration.name: registration.ceiling.seconds
        for provider in (OperationExecutionProvider, PrimitiveExecutionProvider)
        for registration in provider.operation_declarations()
        if registration.name in WAIT_ONLY_SYSCALLS
    }
    assert waits == {
        OperationOperation.RESULT_READ.value: None,
        InteractionOperation.GET.value: None,
    }


def _management_tool(tool_type, wire):
    tool = tool_type()
    tool.setup(wire)
    return tool
