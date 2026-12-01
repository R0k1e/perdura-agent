"""GTE-READY-001/002, WAIT-VIEW-008 and the delivered readiness, through the pipeline.

A ``handle.ready`` item states its Handle by ``operation_id``, the id the Agent
reads on the Handle it started. A succeeded item states its reason and names the
reading call by its bare name: the Handle type's methods and signatures were
taught when the type first reached the Task, and ``get()`` takes no argument on
every Handle type this guide serves. The id is stated once, in the gist, for
every kind. A readiness whose
result the context binds carries that result and the call that started its
Handle, and asks for no call.
"""

from __future__ import annotations

import pytest
from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.agent_context import TimezonePolicy
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    DeliveredHandleResult,
    HandleNameBinding,
    HandleResultBinding,
    MessageGuideContribution,
    MessagePresentation,
)
from perdura.abi.tool.handle_ready import (
    BrowserWaitIdentity,
    BrowserWaitKind,
    EmailConnectIdentity,
    HandlePublicIdentity,
    HandleReady,
    McpCallIdentity,
    ShellInvocationIdentity,
    WebDownloadIdentity,
)
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.context.handle_ready_wake import HANDLE_READY_VISIBILITY
from perdura.kernel.operation.handle_ready import (
    HandleReadyPresentation,
    handle_ready_guide,
    handle_ready_message_definition,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)
from support.rendered_item import render_one_item

_MCP = McpCallIdentity(
    call_id="call-1",
    session_id="session-1",
    server_name="toolmaze",
    tool_name="get_flight_info",
)
_SHELL = ShellInvocationIdentity(
    invocation_id="invocation-1",
    session_id="session-1",
    command=("printf", "done"),
)
_DOWNLOAD = WebDownloadIdentity(
    download_id="download-1",
    url="https://example.test/data.txt",
)
_EMAIL_CONNECT = EmailConnectIdentity(connect_id="connect-1", name="main")
_CONDITION_WAIT = BrowserWaitIdentity(
    wait_id="wait-1",
    browser_id="browser-1",
    page_id="page-1",
    wait_kind=BrowserWaitKind.PAGE_FUNCTION,
    event="",
    state="",
)


def _snapshot():
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )
    return registry.build_tool_docs_snapshot()


def _ready(
    *,
    identity: HandlePublicIdentity,
    operation: str,
    status: OperationOutcome,
    operation_id: str = "operation-1",
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(f"ready-{status.value}"),
            name=parse_message_name("handle.ready"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("rendered-item-test"),
            ),
            at=OccurredAt(1.0),
        ),
        data=HandleReady(
            operation_id=OperationId(operation_id),
            context_id=ContextId("context-1"),
            owner_run_id=RunId("run-1"),
            identity=identity,
            operation=operation,
            status=status,
            error_summary="recorded preview",
        ),
    )


def _render(message: Message) -> str:
    contribution = MessageGuideContribution(
        target=message.meta.name,
        contributor_id="readiness",
        contributor=handle_ready_guide,
        injection_rule="Describe the result of this readiness.",
    )
    return render_one_item(
        definition=handle_ready_message_definition(lambda state, _message: state),
        presentation=MessagePresentation(projector=HandleReadyPresentation()),
        visibility=HANDLE_READY_VISIBILITY,
        message=message,
        context=AgentViewContext(
            timezone_policy=TimezonePolicy(),
            tool_docs_snapshot=_snapshot(),
        ),
        guide_contributions=((contribution, "core"),),
    )


def _guide_of(text: str) -> str:
    return text.split("# guide\n", maxsplit=1)[1].strip()


_KINDS = (
    (_SHELL, "shell.invocation"),
    (_MCP, "mcp.call"),
    (_DOWNLOAD, "web.download"),
    (_EMAIL_CONNECT, "email.connect"),
)


@pytest.mark.parametrize(("identity", "operation"), _KINDS)
@pytest.mark.parametrize(
    "status",
    [OperationOutcome.SUCCEEDED, OperationOutcome.FAILED, OperationOutcome.CANCELLED],
)
def test_a_ready_item_states_its_operation_id_once_in_its_gist(
    identity: HandlePublicIdentity, operation: str, status: OperationOutcome
) -> None:
    """READY-STATES-ITS-ID-ONCE: the gist states the id and no guide repeats it."""

    projected = HandleReadyPresentation()(
        _ready(identity=identity, operation=operation, status=status),
        AgentViewContext(),
    )
    assert projected.data["status"] == status.value


@pytest.mark.parametrize(("identity", "operation"), _KINDS)
def test_every_kind_reads_the_same_succeeded_guide(
    identity: HandlePublicIdentity, operation: str
) -> None:
    """No Handle kind is special: only the reading call's Handle type differs."""

    def guide(
        ready_identity: HandlePublicIdentity, ready_operation: str
    ) -> tuple[str, ...]:
        return handle_ready_guide(
            _ready(
                identity=ready_identity,
                operation=ready_operation,
                status=OperationOutcome.SUCCEEDED,
            ),
            _reachable(),
        )

    reached = guide(identity, operation)
    assert reached
    assert reached == guide(_SHELL, "shell.invocation")


def test_a_failed_ready_item_preserves_its_recorded_failure() -> None:
    text = _render(
        _ready(identity=_MCP, operation="mcp.call", status=OperationOutcome.FAILED)
    )

    gist = text.split("# guide\n", maxsplit=1)[0]
    assert "failed" in gist
    assert "recorded preview" in gist


def test_two_ready_items_of_identical_handles_differ_only_by_operation_id() -> None:
    def render(operation_id: str) -> str:
        return _render(
            _ready(
                identity=_SHELL,
                operation="shell.invocation",
                status=OperationOutcome.SUCCEEDED,
                operation_id=operation_id,
            )
        )

    first = render("operation-1")
    second = render("operation-2")

    # Historical message waits share this projection and still match this field.
    assert first != second
    assert first.replace("operation-1", "operation-2") == second


def test_a_ready_items_gist_carries_operation_id_status_and_error_sentence() -> None:
    text = _render(
        _ready(identity=_MCP, operation="mcp.call", status=OperationOutcome.FAILED)
    )

    gist = text.split("# guide\n", maxsplit=1)[0]
    assert "failed" in gist
    assert "recorded preview" in gist


# A readiness states this key only when it delivers its Handle's value, so its
# absence is how a readiness says no value is left to read.
_DELIVERED_VALUE_KEY = "result"


def _context(*bindings: HandleResultBinding) -> AgentViewContext:
    return AgentViewContext(
        timezone_policy=TimezonePolicy(),
        tool_docs_snapshot=_snapshot(),
        handle_results=bindings,
    )


def _handle_name(
    operation_id: str = "operation-1",
    *,
    handle_type: str = "BrowserWaitHandle",
    public_path: str = "h",
    identity: tuple[tuple[str, str], ...] | None = None,
) -> HandleNameBinding:
    return HandleNameBinding(
        handle_type=handle_type,
        public_path=public_path,
        identity=identity
        if identity is not None
        else (("operation_id", operation_id),),
    )


def _reachable(*bindings: HandleResultBinding) -> AgentViewContext:
    return _context(*bindings).model_copy(update={"handle_names": (_handle_name(),)})


def _wait_result(*, held_at_start: bool | None) -> DeliveredHandleResult:
    return DeliveredHandleResult(
        value={
            "wait_kind": "page_function",
            "value": 42,
            "held_at_start": held_at_start,
        }
    )


def _wait_binding(
    delivered: DeliveredHandleResult | None,
    *,
    call: str | None = "PageHandle.wait_for_function",
    line: int | None = 4,
) -> HandleResultBinding:
    return HandleResultBinding(
        operation_id="operation-1",
        handle_type="BrowserWaitHandle",
        delivered=delivered,
        call=call,
        step=3,
        line=line,
    )


def _wait_ready(status: OperationOutcome = OperationOutcome.SUCCEEDED) -> Message:
    return _ready(
        identity=_CONDITION_WAIT,
        operation="browser.page.wait_for_function",
        status=status,
    )


def _projected(message: Message, context: AgentViewContext) -> dict[str, object]:
    return dict(HandleReadyPresentation()(message, context).data)


def test_a_delivered_readiness_carries_the_result_and_the_call_that_started_it() -> (
    None
):
    """READY-DELIVERS-THE-RESULT and READY-NAMES-ITS-CALL, from the binding."""

    delivered = _wait_result(held_at_start=False)
    data = _projected(_wait_ready(), _context(_wait_binding(delivered)))

    assert data["result"] == delivered.value
    assert (data["call"], data["step"], data["line"]) == (
        "PageHandle.wait_for_function",
        3,
        4,
    )
    assert data["handle_type"] == "BrowserWaitHandle"


def test_an_operation_recorded_before_its_call_was_names_only_its_step() -> None:
    """PERSISTED-SHAPES-MIGRATE-OR-INVALIDATE: no call and no line are recorded."""

    binding = _wait_binding(_wait_result(held_at_start=True), call=None, line=None)
    data = _projected(_wait_ready(), _context(binding))

    assert (data["call"], data["step"], data["line"]) == (None, 3, None)


def test_a_readiness_with_no_binding_carries_no_result() -> None:
    data = _projected(_wait_ready(), _context())

    assert _DELIVERED_VALUE_KEY not in data


def test_a_delivered_value_is_followed_by_no_call() -> None:
    """READY-GUIDES-ONLY-TO-A-REMAINING-CALL: nothing is left to read."""

    unbound = handle_ready_guide(_wait_ready(), _context())
    delivered = handle_ready_guide(
        _wait_ready(), _context(_wait_binding(_wait_result(held_at_start=False)))
    )
    reachable = handle_ready_guide(_wait_ready(), _reachable())

    assert unbound == ()
    assert delivered == ()
    assert reachable != ()


def test_a_condition_that_already_held_adds_exactly_one_guide_line() -> None:
    """STEP-HELD-AT-START-IS-NOT-AN-EVENT, as a relation between two wakes."""

    def guide(held_at_start: bool | None) -> tuple[str, ...]:
        binding = _wait_binding(_wait_result(held_at_start=held_at_start))
        return handle_ready_guide(_wait_ready(), _context(binding))

    held = guide(True)
    later = guide(False)

    assert len(held) == len(later) + 1
    assert held[: len(later)] == later
    assert guide(None) == later


def test_a_handle_valued_get_keeps_the_guide_that_names_it() -> None:
    """A readiness whose get() returns a Handle carries no value to deliver."""

    ready = _ready(
        identity=_EMAIL_CONNECT,
        operation="email.connect",
        status=OperationOutcome.SUCCEEDED,
    )
    binding = HandleResultBinding(
        operation_id="operation-1",
        handle_type="EmailConnectHandle",
        call="email.connect",
        step=3,
        line=2,
    )

    assert _DELIVERED_VALUE_KEY not in _projected(ready, _context(binding))
    named = _reachable(binding)
    unnamed = _reachable()
    assert handle_ready_guide(ready, named) == handle_ready_guide(ready, unnamed)
    assert handle_ready_guide(ready, unnamed) != ()
    assert handle_ready_guide(ready, _context(binding)) == ()


@pytest.mark.parametrize(
    "status",
    [OperationOutcome.FAILED, OperationOutcome.TIMED_OUT, OperationOutcome.CANCELLED],
)
def test_a_readiness_that_did_not_succeed_keeps_its_failure_guide(
    status: OperationOutcome,
) -> None:
    bound = _context(_wait_binding(None))
    ready = _wait_ready(status)

    assert handle_ready_guide(ready, bound) == handle_ready_guide(ready, _context())
    if status is OperationOutcome.CANCELLED:
        assert handle_ready_guide(ready, _reachable()) == ()
        return
    # BrowserWaitHandle has no history method. A shell Handle does, so a
    # reachable failure names that call and an absent one keeps only the reason.
    shell = _ready(identity=_SHELL, operation="shell.invocation", status=status)
    absent = handle_ready_guide(shell, _context())
    present = handle_ready_guide(shell, _reachable())
    assert len(absent) == len(present) == 1
    assert present[0].startswith(absent[0])
    assert present[0] != absent[0]


def test_an_unreachable_handle_is_not_named_and_gets_no_call() -> None:
    """A recorded operation id is not a currently callable Python binding."""

    ready = _ready(
        identity=_SHELL,
        operation="shell.invocation",
        status=OperationOutcome.FAILED,
    )
    other_operation = _context().model_copy(
        update={"handle_names": (_handle_name("operation-2"),)}
    )
    builtin_me = _context().model_copy(
        update={
            "handle_names": (
                _handle_name(
                    handle_type="UserChannelHandle",
                    public_path="me",
                    identity=(("context_id", "context-1"),),
                ),
            )
        }
    )
    absent = handle_ready_guide(ready, _context())

    assert "handle" not in _projected(ready, _context())
    assert _projected(ready, _reachable())["handle"] == "h"
    assert handle_ready_guide(ready, other_operation) == absent
    assert handle_ready_guide(ready, builtin_me) == absent
    assert (
        handle_ready_guide(
            _ready(
                identity=_SHELL,
                operation="shell.invocation",
                status=OperationOutcome.SUCCEEDED,
            ),
            _context(),
        )
        == ()
    )
