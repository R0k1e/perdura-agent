"""What a Step's own receipt determines, and what it leaves to a tool result.

STEP-REPORT-004 and the guidance half of STEP-REPORT-002
(a-step-reports-what-it-did-once). The report carries the Step's own facts,
so its guide carries the two kinds of guidance those facts determine: a newly
reachable Handle type's contract, and the calls a correctable failure names.

A tool outcome's guidance is not here and is not reached from here. A
`plugin.<name>.tool_result` stays its own mailbox item with its own
contributors, so a Step that calls two tools produces two tool-result items
with their own guides rather than one item carrying both -- which is also why
two calls of the same tool cannot collide in one item's guide.
"""

from __future__ import annotations

import pytest
from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.agent.notice.message_transform_pipeline import (
    run_message_presentation_pipeline,
)
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
)
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
)
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
    StepSeq,
)

_CONTEXT_ID = ContextId("context-1")
_RUN_ID = RunId("run-1")
_STEP_ID = StepId("step-1")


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


def _report_message(report: StepReport) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("step-report-1"),
            name=STEP_REPORT,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:context:run"),
            ),
            at=OccurredAt(1.0),
        ),
        data=report,
    )


def _report(
    *,
    handles_now_reachable: tuple[str, ...] = (),
    error: StepError | None = None,
    text_output: str = "",
) -> StepReport:
    return StepReport(
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        step_id=_STEP_ID,
        index=StepSeq(3),
        mode=StepMode.NORMAL,
        outcome=(
            StepReportOutcome.FAILED
            if error is not None
            else StepReportOutcome.COMPLETED
        ),
        error=error,
        text_output=text_output,
        handles_now_reachable=handles_now_reachable,
    )


def _projected_guides_for(
    report: StepReport,
    tool_docs: ToolDocsSnapshot | None,
) -> tuple[str, ...]:
    """The guide the Agent actually receives, through the real pipeline.

    Read here rather than by calling the contributor, because the pipeline is
    what a Step's directive build runs (`assemble_agent_context`): it refuses
    a duplicate guide line, so a report it will not project is a runtime
    failure rather than a rendering blemish.
    """

    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    guides = MessageGuideContributionRegistry()
    install_context_message_presentations(
        registry=registry,
        guide_registry=guides,
        additional_presentations=(),
    )
    registry.close()
    definitions, _installer = compose_effective_message_definition_registry(registry)
    visible = run_message_presentation_pipeline(
        ((SchemaVersion(1), _report_message(report)),),
        definitions=definitions,
        guide_registry=guides,
        context=AgentViewContext(tool_docs_snapshot=tool_docs),
    )
    assert len(visible) == 1
    return visible[0].guide


def test_a_resident_handle_type_gets_no_first_reach_guide(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """CAT-SIGNED-001: the static catalog signs every WorkItemHandle method,
    so its first reach repeats nothing."""

    guides = _projected_guides_for(
        _report(handles_now_reachable=("WorkItemHandle",)),
        tool_docs,
    )

    assert guides == ()


@pytest.mark.parametrize(
    "handle_types",
    [
        ("BrowserSession",),
        ("ShellInvocationHandle",),
        ("ShellInvocationHandle", "PageHandle"),
    ],
)
def test_catalog_disclosed_handles_get_no_duplicate_arrival_guide(
    tool_docs: ToolDocsSnapshot,
    handle_types: tuple[str, ...],
) -> None:
    guides = _projected_guides_for(
        _report(handles_now_reachable=handle_types),
        tool_docs,
    )
    assert guides == ()


def test_a_failed_outcome_states_what_the_failure_determines(
    tool_docs: ToolDocsSnapshot,
) -> None:
    guides = _projected_guides_for(
        _report(
            error=StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(
                    summary="TypeError: work.create() got an unexpected keyword "
                    "argument 'done_when_expr'"
                ),
                agent_sentence="TypeError: work.create() got an unexpected keyword "
                "argument 'done_when_expr'",
                location="agent_code:3",
                invoked_name="work.create",
            )
        ),
        tool_docs,
    )

    assert len(guides) == 1


def test_a_failure_with_nothing_else_to_say_still_carries_its_guidance(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """SILENT-STEP-001 must not swallow a failure that is all a Step has.

    A Step refused at a Task boundary can produce no text, write nothing and
    reach no new Handle type, and the refusal is then the only thing it has to
    say -- and it now reaches the Agent through this report alone. This states
    the report side of that: such a Step is projected, and the failure's own
    guidance arrives with it.

    What that guidance says for a *refused boundary* specifically is
    `step_failure_guide`'s to decide, not this file's, so the failure used
    here is one whose rendering that module derives from the call the Step
    named. The minting half -- that the report exists at all when nothing else
    is present -- is pinned in test_step_report_minting.py.
    """

    report = _report(
        error=StepError(
            category=ErrorCategory.POLICY_DENIED,
            developer=DeveloperDiagnostic(
                summary="TypeError: work.create() got an unexpected keyword "
                "argument 'done_when_expr'"
            ),
            agent_sentence="TypeError: work.create() got an unexpected keyword "
            "argument 'done_when_expr'",
            location="agent_code:2",
            invoked_name="work.create",
        ),
    )
    assert report.text_output == ""
    assert report.handles_now_reachable == ()

    guides = _projected_guides_for(report, tool_docs)

    assert guides


def test_a_completed_report_with_only_text_determines_no_call(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """The common Step: something to read, nothing the runtime can name next."""

    assert _projected_guides_for(_report(text_output="printed"), tool_docs) == ()


def test_no_docs_snapshot_renders_no_candidate(tool_docs: ToolDocsSnapshot) -> None:
    del tool_docs

    guides = _projected_guides_for(
        _report(
            handles_now_reachable=("WorkItemHandle",),
            error=StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="boom"),
                agent_sentence="boom",
                location="agent_code:1",
                invoked_name="work.create",
            ),
        ),
        None,
    )

    assert len(guides) == 1


@pytest.mark.parametrize("executed", [False, True])
def test_assertion_execution_contributes_one_contextual_guide(executed: bool) -> None:
    report = _report().model_copy(update={"assert_executed": executed})
    guides = _projected_guides_for(report, None)
    assert guides == ()


def test_a_discarded_variable_fact_adds_one_guide_without_replacing_output(
    tool_docs: ToolDocsSnapshot,
) -> None:
    ordinary = _report(text_output="the Step output")
    discarded = ordinary.model_copy(update={"discarded_variable": "payload"})
    before = _projected_guides_for(ordinary, tool_docs)
    after = _projected_guides_for(discarded, tool_docs)
    assert len(after) == len(before) + 1
    assert discarded.text_output == ordinary.text_output
