"""The Agent catalog exposes Context capabilities and retains historical pin facts."""

from __future__ import annotations

import perdura.abi.execution.run_owned_operations as run_owned_operations
from helpers.builtin_plugins import register_standard_plugins
from helpers.long_context_history import long_context
from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDefinition,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.communication.transform import DurableCommunicationMessageProjection
from perdura.kernel.run.models import RunRecord
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    MessageId,
    RuntimeComponentId,
)

_RETIRED_CONTEXT_CALLS = frozenset({"context.pin", "context.unpin", "context.refresh"})


def _registry() -> PluginRegistry:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(
                VFSDispatcher(),
                browser_driver=None,
            ),
        )
    )
    return registry


def test_the_catalog_exposes_canonical_context_tools_without_pin_tools() -> None:
    snapshot = _registry().build_tool_docs_snapshot()
    names = {spec.qualified_name for spec in snapshot.tool_specs}
    modules = set(snapshot.module_nodes)

    assert _RETIRED_CONTEXT_CALLS.isdisjoint(names)
    assert "agents" in modules
    assert {"workspace.list", "workspace.open", "agents.create"} <= names


def test_retired_context_operations_have_no_compatibility_alias() -> None:
    assert not hasattr(run_owned_operations, "ContextOperation")


def _run() -> RunRecord:
    run = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.runs[-1]
    return run.model_copy(
        update={
            "driver": LlmDriverSpec(
                kind=DriverKind.LLM, model_id="provider/model", description=""
            ),
        }
    )


def _context() -> AgentContext:
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Do the task.",),
            capability_instruction="Handle model:\n  Inspect concrete types.",
            capabilities=(
                AgentCapability(
                    kind="module",
                    name="task",
                    description="Persistent task execution.",
                ),
            ),
        ),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(context_id="context-1", instructions="Run"),
            skills=(),
            timezone_policy=TimezonePolicy(),
        ),
        visible_messages=(
            AgentVisibleMessage(
                meta=AgentVisibleMessageMeta(
                    message_id=MessageId("message-1"),
                    name=parse_message_name("communication.message_posted"),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test:context"),
                    ),
                    authority=MessageAuthority.RUNTIME,
                    at="1970-01-01T00:00:01+00:00",
                ),
                data=DurableCommunicationMessageProjection(
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text="message-1"
                    ),
                    attachments=(),
                    parent_preview=None,
                ),
                guide=("read",),
            ),
        ),
    )
