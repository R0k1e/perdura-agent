"""Visible tool values and failures retain evidence without duplicate Mailbox records.

Real sandbox Steps call builtin tools through the recorded dispatcher and SQLite
message log. Only the external operation executor is substituted. Returned Handle
identity, audit projection, refusal and syscall attribution remain observable;
synchronous values and errors are no longer repeated as Mailbox records (F2).

The invocation-boundary scenarios exercise authored gist/receipt planes and reject
invalid tool contracts with public exceptions (F7), retaining the original typed
contract failure in the internal outcome report.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager

import anyio
import pytest
from helpers.conversation_state import conversation_of
from hypothesis import example, given, settings
from hypothesis import strategies as st
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.tool_outcome import (
    ToolOutcomeReport,
    ToolRaised,
    ToolReturned,
)
from perdura.abi.json import JsonValue
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.definition import ToolCallOutcome
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.specification import ToolEffect, ToolGist, ToolReturnKind
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.sandbox.bootstrap_builtins import invoke_visible_tool_async
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.plugins.builtin.im.im import IMConfiguredProfileHandle
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)

_CONTEXT_ID = ContextId("context-1")
_RUN_ID = RunId("run-1")
_PROCESS_REGISTRY: ProcessRegistry | None = None


# Only a test that runs a sandbox process starts a broker: a pure tool-boundary
# test has no process to own, and a broker start is a process launch the
# machine's load decides the length of.
@pytest.fixture
def _bind_process_registry(process_registry: ProcessRegistry) -> Iterator[None]:
    global _PROCESS_REGISTRY
    _PROCESS_REGISTRY = process_registry
    try:
        yield
    finally:
        _PROCESS_REGISTRY = None


_STEP_ID = StepId("step-1")
_STEP_INDEX = StepSeq(0)
# The Step that returns what the Step above observed. It raises no syscall of
# its own, so it needs no StepProjection in `_initial_state`.
# The Agent calls comms.list_configured; the tool issues the im syscall.


# `PluginInstallTool` is the exemplar for "one visible tool call, two real
# syscalls": like the deleted `ReplaceTool` (`file.read` then `file.replace`)
# it issues `plugin_prepare_install` then `plugin_install` sequentially, and
# its `_call` helper raises `ValueError` locally when a syscall's own result
# is malformed -- the same "the tool refuses by itself" shape `ReplaceTool`
# used to demonstrate with a missing `old_string`.

# A return is its own block, so none of the programs
# below returns: each makes its visible tool call and binds `report`, and
# `_RETURN_REPORT_PROGRAM` is submitted as a second Step that returns it. The
# calling Step's outcome is where the ToolCallRecord lands and the returning
# Step's outcome is where the namespace payload lands, so `_run_step` reads
# each plane from the Step that actually produced it.
#
# Every report is built by the calling Step rather than assembled inside the
# returned expression: condition 2 forbids a Call, an Await and a
# comprehension there, and `type(x).__name__`, `repr(error)`, `str(...)` and
# the list comprehensions below are all of the first or third kind.
_RETURN_REPORT_PROGRAM = "return report"

# One Agent statement, two Agent-visible planes: `profiles` is the namespace
# value and the same call's mailbox entry is the control plane.

# The Agent catches the tool's own failure, so the Step still completes and
# every plane can be read from the same call. It reports the typed fields its
# own exception carries, which is what the mailbox is compared against.

# The tool itself refuses: workspace.plugins.install's `_call` helper raises ValueError
# locally when a syscall's own result is not a JSON object, before the tool
# body ever reaches its second syscall -- so nothing minted the failure but
# the tool body.


# workspace.plugins.install raises two syscalls of its own — plugin_prepare_install then
# plugin_install — and still is one visible tool call.


def _initial_state() -> ContextState:
    record = ContextRecord(
        context_id=_CONTEXT_ID,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Tool shape integration Context",
        instructions="Keep a visible tool call consistent across all Agent-visible planes",
        lifecycle=ContextLifecycle.OPEN,
        opened_message_id=MessageId("context-opened"),
    )
    step = StepProjection(
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        step_id=_STEP_ID,
        seq=_STEP_INDEX,
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId("step-started-1"),
        started_at=OccurredAt(0.5),
        inbox_message_ids=(),
    )
    run = RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            operation_id=OperationId("run-admitted"),
        ),
        responsible_endpoint_id=EndpointId("context:context-1"),
        driver=LlmDriverSpec(description="Tool shape integration test"),
        configuration=resolve_context(ContextLineage(nodes=(record,))),
        step_ids=(_STEP_ID,),
        attempt=AttemptOrdinal(1),
        phase=RunPhase.RUNNING,
        system_recovery_ceiling=3,
    )
    return ContextState(
        record=record,
        runs=(run,),
        steps=(step,),
        conversation=conversation_of((step,)),
    )


class _RecordingInvocationContext:
    """The runtime seam the invocation boundary publishes both planes through.

    Everything above it is production: the invoker, the outcome split, the
    projection and the redaction. What lands here is exactly what the Step's
    audit and the Host each receive for one call.
    """

    def __init__(self) -> None:
        self.tool_calls: list[dict[str, object]] = []
        self.tool_outcome_reports: list[ToolOutcomeReport] = []

    @contextmanager
    def tool_scope(self, tool_name: str, effect: ToolEffect | None) -> Iterator[None]:
        del effect
        del tool_name
        yield None

    def append_tool_call(
        self,
        *,
        invocation: object,
        args: object,
        result: JsonValue,
        duration_ms: float,
        error: str | None,
    ) -> None:
        del invocation, args, duration_ms
        self.tool_calls.append({"result": result, "error": error})

    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        self.tool_outcome_reports.append(report)


async def _invoke(
    context: _RecordingInvocationContext,
    fn: Callable[[], Awaitable[object]],
    gist: ToolGist | None = ToolGist.VALUE,
) -> object:
    contract_payload = {"return_kind": ToolReturnKind.VALUE.value}
    if gist is not None:
        contract_payload["gist"] = gist.value
    return await invoke_visible_tool_async(
        context,
        tool_name="probe.call",
        signature="await probe.call() -> object",
        description="A visible call whose return value this scenario chooses.",
        contract_payload=contract_payload,
        fn=fn,
        call_args=(),
        call_kwargs={},
    )


def _reported_value(context: _RecordingInvocationContext) -> JsonValue:
    reports = context.tool_outcome_reports
    if len(reports) != 1:
        raise AssertionError(
            "one visible tool call reports its outcome exactly once; "
            f"reports={reports!r}"
        )
    report = reports[0]
    if not isinstance(report, ToolReturned):
        raise AssertionError(f"expected a returned outcome; report={report!r}")
    return report.value


_PROBE_HANDLE = IMConfiguredProfileHandle(
    platform="weixin",
    name="main",
    owner_context_id=_CONTEXT_ID,
)


@pytest.mark.asyncio
async def test_a_tool_call_outcome_gives_each_plane_what_the_tool_authored() -> None:
    """GIST-PLANE-001: the code, the row and the audit each take their own plane."""

    context = _RecordingInvocationContext()
    returned = {"alpha": "the value"}
    gist = {"alpha": "the value", "beta": "guidance"}

    async def tool() -> ToolCallOutcome[dict[str, str]]:
        return ToolCallOutcome(
            return_value=returned, gist=gist, receipt_payload=_PROBE_HANDLE
        )

    namespace = await _invoke(context, tool, ToolGist.DIGEST)

    assert namespace is returned, "the namespace receives return_value"
    assert _reported_value(context) == gist, (
        f"the tool_result carries the gist; reported={_reported_value(context)!r}"
    )
    audit = context.tool_calls[0]["result"]
    assert isinstance(audit, Mapping)
    assert audit["handle_type"] == "IMConfiguredProfileHandle", (
        f"the audit receives receipt_payload; audit={audit!r}"
    )


def _raised_report(context: _RecordingInvocationContext) -> ToolRaised:
    reports = context.tool_outcome_reports
    if len(reports) != 1 or not isinstance(reports[0], ToolRaised):
        raise AssertionError(f"expected one raised outcome; reports={reports!r}")
    return reports[0]


@pytest.mark.asyncio
async def test_a_digest_callable_that_returns_a_plain_value_is_refused() -> None:
    """GIST-DECLARED: nothing makes a value the gist of a callable that declared a digest."""

    context = _RecordingInvocationContext()

    async def tool() -> dict[str, str]:
        return {"alpha": "the value"}

    with pytest.raises(ValueError):
        await _invoke(context, tool, ToolGist.DIGEST)

    assert _raised_report(context).exception_type == "ToolGistContractError"


@pytest.mark.asyncio
async def test_a_value_callable_cannot_author_another_gist() -> None:
    """GIST-DECLARED: a callable that declared its value as its gist reports that value."""

    context = _RecordingInvocationContext()

    async def tool() -> ToolCallOutcome[dict[str, str]]:
        return ToolCallOutcome(
            return_value={"alpha": "the value"},
            gist={"alpha": "something else"},
            receipt_payload=None,
        )

    with pytest.raises(ValueError):
        await _invoke(context, tool, ToolGist.VALUE)

    assert _raised_report(context).exception_type == "ToolGistContractError"


@pytest.mark.asyncio
async def test_a_callable_that_declares_no_form_is_refused_at_the_boundary() -> None:
    """GIST-DECLARED: an emitting call with no declared form reports no value."""

    context = _RecordingInvocationContext()

    async def tool() -> str:
        return "the value"

    with pytest.raises(ValueError):
        await _invoke(context, tool, None)

    assert _raised_report(context).exception_type == "ToolGistContractError"


def _count_handles(value: object) -> int:
    if isinstance(value, BaseHandle):
        return 1
    if isinstance(value, Mapping):
        return sum(_count_handles(item) for item in value.values())
    if isinstance(value, list | tuple):
        return sum(_count_handles(item) for item in value)
    return 0


_RETURN_VALUES = st.recursive(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(min_value=-1000, max_value=1000),
        st.text(alphabet="abc", max_size=4),
        st.just(_PROBE_HANDLE),
    ),
    lambda children: st.one_of(
        st.lists(children, max_size=3),
        st.dictionaries(
            st.sampled_from(("alpha", "beta", "nested")),
            children,
            max_size=3,
        ),
    ),
    max_leaves=6,
)


@given(value=_RETURN_VALUES)
@example(value=None)
@example(value=[])
@example(value={})
@example(value=_PROBE_HANDLE)
@example(value={"nested": {"alpha": [_PROBE_HANDLE]}})
@settings(deadline=None, max_examples=60)
def test_both_agent_visible_planes_derive_from_the_one_returned_value(
    value: object,
) -> None:
    """SHAPE-SCENARIO-006: whatever a tool returns, both planes derive from it."""

    context = _RecordingInvocationContext()

    async def probe() -> object:
        return value

    namespace = anyio.run(_invoke, context, probe)
    reported = _reported_value(context)
    audit = context.tool_calls[0]["result"]

    assert namespace is value, "the namespace holds the tool's own object"
    assert reported == audit, (
        "the mailbox and the audit describe one call one way; "
        f"reported={reported!r} audit={audit!r}"
    )
    assert json.loads(json.dumps(reported)) == reported, (
        f"an Agent-visible plane carries JSON; reported={reported!r}"
    )
    assert json.dumps(reported).count('"handle_type"') == _count_handles(value), (
        "every Handle presents its own projection wherever it appears; "
        f"reported={reported!r} value={value!r}"
    )


pytestmark = pytest.mark.contract_family("runtime.execution")
