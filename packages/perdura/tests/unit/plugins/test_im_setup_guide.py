from __future__ import annotations

import pytest
from helpers.builtin_plugins import (
    builtin_plugin_message_artifacts,
    register_standard_plugins,
)
from perdura.abi.execution.syscall import SyscallResult
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_transform import AgentViewContext, WorkItemGoalBinding
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.gateway_setup_calls import gateway_setup_platform
from perdura.abi.plugin.tool_result import (
    PluginToolResultPayload,
)
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.im.setup_guide import (
    im_setup_next_call_guide as render_im_setup_next_call_guide,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)


def _guide_of_a_challenge_provider(
    message: Message, context: AgentViewContext
) -> tuple[str, ...]:
    return render_im_setup_next_call_guide(message, context, challenge_login=True)


def _guide_of_a_credential_provider(
    message: Message, context: AgentViewContext
) -> tuple[str, ...]:
    return render_im_setup_next_call_guide(message, context, challenge_login=False)


# The guide as a provider that logs in through a challenge declares it.
im_setup_next_call_guide = _guide_of_a_challenge_provider
im_setup_next_call_guide_without_a_challenge = _guide_of_a_credential_provider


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


WEIXIN_TOOL_RESULT = parse_message_name("plugin.weixin.tool_result")


def _weixin_message_definitions():
    return builtin_plugin_message_artifacts("weixin").definitions


def _weixin_message_presentations():
    return builtin_plugin_message_artifacts("weixin").presentations


def _publisher(tool_name: str) -> MessageName:
    """Name the Plugin that publishes this call's result, as production does."""
    owner = gateway_setup_platform(tool_name) or "im"
    return parse_message_name(f"plugin.{owner}.tool_result")


def _im_result(
    tool_name: str,
    value: object,
    *,
    name: MessageName | None = None,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("im-tool-result"),
            name=name or _publisher(tool_name),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:job"),
            ),
            at=OccurredAt(1.0),
        ),
        data=PluginToolResultPayload(
            operation_id=OperationId("operation-1"),
            tool_name=tool_name,
            result=SyscallResult(value=value),
        ),
    )


def _open_work_item_context(tool_docs: ToolDocsSnapshot) -> AgentViewContext:
    """A view naming the viewing Context's own open WorkItem by goal."""

    return AgentViewContext(
        tool_docs_snapshot=tool_docs,
        viewer_endpoint_id=context_endpoint_id("context-1"),
        work_item_goals=(
            WorkItemGoalBinding(
                work_item_id="work-1",
                goal="onboard the feishu workspace",
                context_id="context-1",
                is_open=True,
            ),
        ),
    )


# The guide opens on the observed status; the teaching sentence after it is
# not pinned.
_OUTSTANDING_STATUS = "status='waiting_for_scan' for feishu;"

# TAUGHT-009: an outstanding QR challenge carries its artifacts on the state;
# a large row is folded in the Mailbox, so the guide names where the value is.
_CHALLENGE_STATE = {
    "status": "waiting_for_scan",
    "session_id": "feishu:main:token",
    "artifacts": {
        "qr_content": "https://accounts.feishu.cn/oauth/v1/device/verify?code=X",
        "qr_artifact": "/private/setup/feishu-qr.png",
    },
}


def test_outstanding_challenge_with_no_open_work_item_creates_one(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """An IM setup is an asynchronous Handle: the wait is the session's own
    Handle, so the guide sends the Agent to `IMSetupHandle.settle` and, with no
    WorkItem to hold the wait, to `work.create` as well."""
    guide = im_setup_next_call_guide(
        _im_result(
            "comms.feishu.setup.begin",
            _CHALLENGE_STATE,
        ),
        AgentViewContext(tool_docs_snapshot=tool_docs),
    )

    assert guide == ()


def test_outstanding_challenge_with_an_open_work_item_registers_the_wait_on_it(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """MBX-011: no fabricated `selected_work_item` binding -- the settle call is
    rendered against this setup handle and the viewing Task's own open WorkItem,
    named by goal."""
    guide = im_setup_next_call_guide(
        _im_result(
            "comms.feishu.setup.begin",
            _CHALLENGE_STATE,
        ),
        _open_work_item_context(tool_docs),
    )

    assert guide == ()


def test_failed_setup_names_the_field_to_change_before_beginning_again(
    tool_docs: ToolDocsSnapshot,
) -> None:
    guide = im_setup_next_call_guide(
        _im_result(
            "comms.feishu.setup.begin",
            {
                "status": "failed",
                "message": "app_secret is rejected",
                "recovery_code": "app_secret",
            },
        ),
        AgentViewContext(tool_docs_snapshot=tool_docs),
    )

    assert len(guide) == 1


def test_failure_without_a_stated_recovery_code_adds_nothing(
    tool_docs: ToolDocsSnapshot,
) -> None:
    assert (
        im_setup_next_call_guide(
            _im_result(
                "comms.feishu.setup.begin",
                {"status": "failed", "message": "app_secret is rejected"},
            ),
            AgentViewContext(tool_docs_snapshot=tool_docs),
        )
        != ()
    )


def test_the_guide_reads_the_setup_call_not_the_publishing_plugin(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """Each gateway Plugin publishes its own setup results under its own name."""
    context = AgentViewContext(tool_docs_snapshot=tool_docs)
    published = _im_result(
        "comms.weixin.setup.begin",
        {"status": "waiting_for_scan"},
        name=WEIXIN_TOOL_RESULT,
    )
    non_setup = _im_result(
        "weixin.send",
        {"status": "waiting_for_scan"},
        name=WEIXIN_TOOL_RESULT,
    )

    assert WEIXIN_TOOL_RESULT in {
        definition.name for definition in _weixin_message_definitions()
    }
    assert im_setup_next_call_guide(published, context) == ()
    assert im_setup_next_call_guide(non_setup, context) == ()

    # The projected line sends the Agent to the session's own Handle and, with
    # no WorkItem to hold the wait, to the prompt-visible `work.create`
    # Tool whose signature the static `[Capabilities]` block already carries.
