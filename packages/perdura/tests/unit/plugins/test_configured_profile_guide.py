"""The next-call guide the IM Plugin carries on its own tool-result Message.

It reads ``im.list_configured``: the reported failure is an Agent that read an
empty list, concluded no mailbox transport was exposed by the runtime, and
repeated that conclusion for the rest of the run while ``comms.email.setup.begin``
was registered and callable the whole time. An empty handle collection carries
no Handle, so the only thing that can travel with it is the guide on the
tool-result fact that call publishes.

The guide is registered by the IM Plugin itself, so this module drives that
registration rather than the kernel presentation catalog. The setup-status
branch belongs to each gateway Plugin's own Message and is covered by
``test_im_setup_guide.py``.
"""

from __future__ import annotations

import pytest
from helpers.builtin_plugins import (
    builtin_plugin_message_artifacts,
    load_builtin_plugin,
    register_standard_plugins,
)
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.tool_result import (
    PERMISSION_DENIAL_CONTRIBUTOR_ID,
    PluginToolResultPayload,
)
from perdura.abi.tool.documentation_snapshot import (
    ToolDocsSnapshot,
    resolve_callable_contract,
)
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.agent.notice.message_transform_pipeline import (
    run_message_presentation_pipeline,
)
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.im.configured_profile_guide import (
    IM_TOOL_RESULT_MESSAGE,
    LIST_CONFIGURED_TOOL_NAME,
    im_no_configured_profile_guide,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
    SchemaVersion,
)

_SUPPORTED_PLATFORMS = ("email", "feishu", "telegram", "weixin")


def _im_message_definitions():
    return builtin_plugin_message_artifacts("im").definitions


def _im_message_presentations():
    return builtin_plugin_message_artifacts("im").presentations


@pytest.fixture(scope="module")
def tool_docs() -> ToolDocsSnapshot:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        )
    )
    return registry.build_tool_docs_snapshot()


def _im_plugin_registry() -> PluginRegistry:
    registry = PluginRegistry()
    load_builtin_plugin(
        PluginContext(
            plugin_name="im",
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        ),
        "im",
    )
    return registry


def _im_result(tool_name: str, value: object) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("im-tool-result"),
            name=IM_TOOL_RESULT_MESSAGE,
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


def test_the_im_plugin_installs_the_empty_listing_contribution() -> None:
    """The guide is only guidance once the IM Plugin's registration carries it."""

    registry = _im_plugin_registry()

    installed = {
        registration.contribution.contributor_id
        for registration in registry.message_guide_registry.registrations()
        if registration.contribution.target == IM_TOOL_RESULT_MESSAGE
    }

    assert installed == {
        "im-no-configured-profile",
    }


def test_the_kernel_catalog_no_longer_contributes_an_im_guide() -> None:
    """The knowledge has one home, and it is not the kernel."""

    registry = MessageDefinitionRegistry()
    for definition in _im_message_definitions():
        registry.register(definition)
    guides = _im_plugin_registry().message_guide_registry
    install_context_message_presentations(
        registry=registry,
        guide_registry=guides,
        additional_presentations=_im_message_presentations(),
    )

    # The permission-denial guide is the one contribution the kernel catalog
    # makes to every Plugin's tool result, and it knows nothing about IM. What
    # this test protects is that no IM knowledge lives beside it.
    im_knowledge_owners = {
        item.owner
        for item in guides.resolve(IM_TOOL_RESULT_MESSAGE)
        if item.contribution.contributor_id != PERMISSION_DENIAL_CONTRIBUTOR_ID
    }

    assert im_knowledge_owners == {"im"}


def test_the_list_configured_tool_name_is_the_one_the_runtime_publishes() -> None:
    assert LIST_CONFIGURED_TOOL_NAME == "comms.list_configured"
    assert IM_TOOL_RESULT_MESSAGE == parse_message_name("plugin.im.tool_result")


def test_an_empty_result_names_every_registered_onboarding_call(
    tool_docs: ToolDocsSnapshot,
) -> None:
    guide = im_no_configured_profile_guide(
        _im_result(LIST_CONFIGURED_TOOL_NAME, []),
        AgentViewContext(tool_docs_snapshot=tool_docs),
    )

    assert len(guide) == len(_SUPPORTED_PLATFORMS)
    for platform, line in zip(_SUPPORTED_PLATFORMS, guide, strict=True):
        contract = resolve_callable_contract(tool_docs, f"comms.{platform}.setup.begin")
        assert contract is not None
        assert contract.signature in line


def test_a_result_that_holds_a_profile_adds_nothing(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """Guidance belongs to the case with nothing else to carry it."""

    assert (
        im_no_configured_profile_guide(
            _im_result(
                LIST_CONFIGURED_TOOL_NAME,
                [{"platform": "email", "name": "main", "status": "running"}],
            ),
            AgentViewContext(tool_docs_snapshot=tool_docs),
        )
        == ()
    )


def test_other_im_calls_and_failures_add_nothing(
    tool_docs: ToolDocsSnapshot,
) -> None:
    context = AgentViewContext(tool_docs_snapshot=tool_docs)

    assert (
        im_no_configured_profile_guide(_im_result("im.list_sessions", []), context)
        == ()
    )
    assert (
        im_no_configured_profile_guide(
            _im_result("comms.email.setup.begin", {"status": "completed"}), context
        )
        == ()
    )

    failed = Message(
        meta=MessageMeta(
            id=MessageId("im-tool-error"),
            name=IM_TOOL_RESULT_MESSAGE,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:job"),
            ),
            at=OccurredAt(1.0),
        ),
        data=PluginToolResultPayload(
            operation_id=OperationId("operation-2"),
            tool_name=LIST_CONFIGURED_TOOL_NAME,
            error=SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode("im.list_configured.unavailable"),
                developer=DeveloperDiagnostic(
                    summary="the gateway session store is unavailable"
                ),
                agent_sentence="the gateway session store is unavailable",
                details=None,
            ),
        ),
    )
    assert im_no_configured_profile_guide(failed, context) == ()


def test_a_foreign_message_and_a_missing_snapshot_add_nothing(
    tool_docs: ToolDocsSnapshot,
) -> None:
    published = _im_result(LIST_CONFIGURED_TOOL_NAME, [])
    foreign = published.model_copy(
        update={
            "meta": published.meta.model_copy(
                update={"name": parse_message_name("plugin.tool_im.tool_result")}
            )
        }
    )

    assert (
        im_no_configured_profile_guide(
            foreign, AgentViewContext(tool_docs_snapshot=tool_docs)
        )
        == ()
    )
    assert im_no_configured_profile_guide(published, AgentViewContext()) == ()


def test_the_empty_listing_reaches_the_agent_view_through_the_plugin_surface(
    tool_docs: ToolDocsSnapshot,
) -> None:
    """The plugin-declared surface projects into the same pipeline the kernel used."""

    registry = MessageDefinitionRegistry()
    for definition in _im_message_definitions():
        registry.register(definition)
    guides = _im_plugin_registry().message_guide_registry
    install_context_message_presentations(
        registry=registry,
        guide_registry=guides,
        additional_presentations=_im_message_presentations(),
    )
    registry.close()
    definitions, _installer = compose_effective_message_definition_registry(registry)

    visible = run_message_presentation_pipeline(
        ((SchemaVersion(1), _im_result(LIST_CONFIGURED_TOOL_NAME, [])),),
        definitions=definitions,
        guide_registry=guides,
        context=AgentViewContext(tool_docs_snapshot=tool_docs),
    )

    assert len(visible) == 1
    # agent_projections.toml invariant 1: {tool, gist}, not tool_name;
    # MAILBOX-ITEM-002/the "an empty list renders as a list" scenario: an
    # empty `gist` list is the tool result's own value and is kept, not
    # dropped as if absent.
    assert visible[0].data["tool"] == LIST_CONFIGURED_TOOL_NAME
    assert visible[0].data["gist"] == []
