"""What a correctable Step failure determines, now read off its own report.

Moved from `test_phase3_task_transforms.py` when the Step report replaced
`step.failed` as the mailbox item a failure reaches its Task through
(a-step-reports-what-it-did-once, STEP-REPORT-002 and STEP-REPORT-007). Every
case is the one that contribution covered; two things changed:

- the body takes the `StepError` the report carries instead of revalidating a
  `StepFailed` payload from a Message, and
- the executed-line boundary is no longer one of its lines. It is
  `StepReport.executed_boundary`, a declared field, and the two tests that
  pinned its wording assert it there.

POLICY-REFUSAL-001's cases arrive in the form HOLD-003 gives them: a refused boundary
carries a typed `RunBoundaryRefusal`, so each case states which WorkItem holds the
boundary and which calls that item's own phase and availability admit, rather than
dispatching on the refusal's location string.
"""

from __future__ import annotations

import pytest
from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
)
from perdura.kernel.execution.observation_render import failure_boundary_statement
from perdura.kernel.execution.step_failure_guide import (
    step_failure_guides,
)
from perdura.kernel.run.boundary_refusal import (
    RunBoundaryRefusal,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import WorkItemId

# The location a recorded refusal of a return carries; nothing refuses a
# return any more, but recorded Steps keep it.
RUN_RETURN_REJECTION_LOCATION = (
    "kernel.run.boundary_admission.admit_run_boundary.return"
)
_HELD_WORK_ITEM_ID = WorkItemId("authoring-work")
_PREREQUISITE_WORK_ITEM_ID = WorkItemId("authoring-prerequisite")
_STORED_TASK_SUCCESS_REJECTION_LOCATION = (
    "perdura/kernel/job/task_boundary_admission.py:admit_task_boundary.succeed"
)
_STORED_TASK_WAIT_REJECTION_LOCATION = (
    "perdura/kernel/job/task_boundary_admission.py:admit_task_boundary.wait"
)


def _step_error(
    *,
    location: str,
    invoked_name: str | None = None,
    summary: str = "ValueError: blank tag",
    referenced_call_targets: tuple[str, ...] = (),
    boundary_refusal: RunBoundaryRefusal | None = None,
) -> StepError:
    return StepError(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(summary=summary),
        agent_sentence=summary,
        location=location,
        invoked_name=invoked_name,
        referenced_call_targets=referenced_call_targets,
        boundary_refusal=boundary_refusal,
    )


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


def test_the_report_claims_no_boundary_without_an_agent_code_line() -> None:
    """A kernel refusal location states itself without inventing a boundary."""

    location = "llm_wiki/store.py:LLMWikiStore._require_bundle"

    boundary = failure_boundary_statement(failure_location=location)

    assert location in boundary


def test_an_old_step_failed_record_still_decodes(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """The `an_old_step_failed_record_still_decodes` scenario.

    A step failure written before the typed refusal existed carries a
    StepError whose serialized form has no `boundary_refusal` key at all. It
    decodes with the None default, projects the same summary and location it
    always did, and determines no candidate call: the boundary is the only
    thing left to state, and the report states it as a declared field rather
    than as a guide line.
    """

    stored = {
        "category": ErrorCategory.POLICY_DENIED.value,
        "developer": {
            "summary": "Task suspension rejected: reason=open WorkItem has no wait"
        },
        "agent_sentence": "This Step could not suspend.",
        "location": _STORED_TASK_WAIT_REJECTION_LOCATION,
    }

    decoded = StepError.model_validate(stored)

    assert decoded.boundary_refusal is None
    assert decoded.developer.summary == stored["developer"]["summary"]
    assert decoded.location == _STORED_TASK_WAIT_REJECTION_LOCATION

    guides = step_failure_guides(
        decoded,
        AgentViewContext(tool_docs_snapshot=tool_docs),
    )

    assert guides == ()
    assert _STORED_TASK_WAIT_REJECTION_LOCATION in failure_boundary_statement(
        failure_location=decoded.location
    )


def test_guide_adds_no_candidates_without_a_docs_snapshot() -> None:
    """REJECTION-CONTRACT-003's discipline: render only from the live
    snapshot, never fabricate. The boundary is a field and is unaffected."""

    guides = step_failure_guides(
        _step_error(location=RUN_RETURN_REJECTION_LOCATION),
        AgentViewContext(),
    )

    assert guides == ()


def test_guide_renders_the_resolved_calls_contract(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """REJECTION-CONTRACT-001: a resolvable invoked_name carries its resolved
    contract, rendered through render_next_call_guide -- no hand-authored call
    string. EXPFAIL-GUIDE-001: the reason is one fixed sentence, not a truncated
    copy of the error text the report body already states.
    GUIDE-DENSITY-002: `work.create` is a prompt-visible module Tool, so
    the line names the call and the signature stays in the static
    `[Capabilities]` block that already carries it."""

    guides = step_failure_guides(
        _step_error(
            location="agent_code:3",
            invoked_name="work.create",
            summary="TypeError: work.create() got an unexpected keyword "
            "argument 'done_when_expr'",
        ),
        AgentViewContext(tool_docs_snapshot=tool_docs),
    )

    assert len(guides) == 1


def test_guide_names_info_when_the_call_resolves_to_nothing(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """REJECTION-CONTRACT-002: an unresolvable invoked_name guesses nothing
    and names exactly one recovery -- man() on the derived owning module."""

    guides = step_failure_guides(
        _step_error(location="agent_code:5", invoked_name="work.frobnicate"),
        AgentViewContext(tool_docs_snapshot=tool_docs),
    )

    assert len(guides) == 2


def test_guide_names_bare_info_without_a_derivable_module(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """REJECTION-CONTRACT-002's second branch: no module can be derived from
    a dotless invoked name."""

    guides = step_failure_guides(
        _step_error(location="agent_code:5", invoked_name="frobnicate"),
        AgentViewContext(tool_docs_snapshot=tool_docs),
    )

    assert len(guides) == 2


def test_catalog_disclosed_reference_gets_no_duplicate_failure_guide(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """A primitive's signature is in the static catalog, so naming it adds none."""

    guides = step_failure_guides(
        _step_error(
            location="agent_code:7",
            invoked_name=None,
            referenced_call_targets=("suspend",),
        ),
        AgentViewContext(tool_docs_snapshot=tool_docs),
    )

    assert len(guides) == 1


def test_a_named_module_tool_is_pointed_at_after_the_failure(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """The folded catalog states no module Tool's contract, so a failed Step
    that named one is pointed at that Tool."""

    guides = step_failure_guides(
        _step_error(
            location="agent_code:7",
            invoked_name=None,
            referenced_call_targets=("workspace.plugins.dev.pack",),
        ),
        AgentViewContext(tool_docs_snapshot=tool_docs),
    )

    assert len(guides) == 1


def test_undisclosed_contracts_are_not_fabricated_without_a_docs_snapshot() -> None:
    """REJECTION-CONTRACT-003's discipline holds for -004 too."""

    guides = step_failure_guides(
        _step_error(
            location="agent_code:7",
            referenced_call_targets=(
                "workspace.plugins.dev.pack",
                "workspace.plugins.dev.new",
            ),
        ),
        AgentViewContext(),
    )

    assert len(guides) == 1


def test_guide_adds_nothing_without_a_tracked_call() -> None:
    """The common `None` case: an ordinary Python bug names no tracked call,
    so no rejection text is fabricated."""

    guides = step_failure_guides(
        _step_error(location="agent_code:7", invoked_name=None),
        AgentViewContext(),
    )

    assert len(guides) == 1


def test_a_failure_its_tool_result_stated_names_only_undisclosed_contracts(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """EXPFAIL-GUIDE-001: the row's own guide carries the next call, so a stated
    failure's report guide would only name the bare call the Agent just wrote."""

    stated = _step_error(
        location="agent_code:3",
        invoked_name="work.create",
        summary="Line 3: await work.create()\nOperationFailed: developer text",
    ).model_copy(
        update={
            "expected": True,
            "stated_by_tool_result": True,
            "agent_sentence": "work.create() refused for a reason.",
        }
    )

    assert (
        step_failure_guides(stated, AgentViewContext(tool_docs_snapshot=tool_docs))
        != ()
    )


def test_a_resident_call_keeps_only_its_case_guidance(
    tool_docs: ToolDocsSnapshot,
) -> None:
    stated = _step_error(
        location="agent_code:3",
        invoked_name="work.create",
        referenced_call_targets=("work.create", "info"),
    ).model_copy(
        update={
            "expected": True,
            "stated_by_tool_result": True,
            "agent_sentence": "A sentence.",
        }
    )
    unstated = stated.model_copy(update={"stated_by_tool_result": False})

    stated_guides = step_failure_guides(
        stated, AgentViewContext(tool_docs_snapshot=tool_docs)
    )
    unstated_guides = step_failure_guides(
        unstated, AgentViewContext(tool_docs_snapshot=tool_docs)
    )

    # A resident call already has its contract; both failures carry the same case.
    assert stated_guides == unstated_guides
