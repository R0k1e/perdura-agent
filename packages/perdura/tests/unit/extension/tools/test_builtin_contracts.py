from __future__ import annotations

from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.tool.specification import ToolEffect
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress


def _registry() -> PluginRegistry:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )
    return registry


def _visible_tool_names(registry: PluginRegistry) -> set[str]:
    names: set[str] = set()
    for module_name, tool_classes in registry.discover_modules().items():
        for tool_class in tool_classes:
            names.add(f"{module_name}.{tool_class.contract.name}")
    for tool_class in registry.discover_top_level_tools():
        names.add(tool_class.contract.name)
    return names


def _visible_handle_methods(registry: PluginRegistry) -> set[str]:
    return {
        f"{handle_class.contract.handle_type}.{method.name}"
        for handle_class in registry.iter_handle_classes()
        for method in handle_class.contract.methods
    }


def test_builtin_tool_specs_cover_current_visible_tools() -> None:
    registry = _registry()
    spec_names = {spec.qualified_name for spec in registry.iter_tool_specs()}

    assert _visible_tool_names(registry).issubset(spec_names)


def test_builtin_handle_specs_cover_current_visible_handle_methods() -> None:
    registry = _registry()
    spec_methods = {
        f"{handle.handle_type}.{method.name}"
        for handle in registry.list_handle_specs()
        for method in handle.methods
    }

    assert _visible_handle_methods(registry).issubset(spec_methods)


def test_builtin_specs_declare_handle_return_references() -> None:
    registry = _registry()
    handle_types = {handle.handle_type for handle in registry.list_handle_specs()}

    missing = [
        spec.qualified_name
        for spec in registry.iter_tool_specs()
        if spec.handle_type and spec.handle_type not in handle_types
    ]

    assert missing == []


def test_shell_input_callables_are_discoverable() -> None:
    registry = _registry()

    assert "ShellSessionHandle.spawn" in _visible_handle_methods(registry)
    assert {"shell.sudo", "shell.external"} <= _visible_tool_names(registry)


def test_mcp_builtin_contracts_declare_tool_effects() -> None:
    # Tools declare their effect: every mcp Tool/HandleTool contract must
    # state an explicit ToolEffect, and mcp.call — a delegating surface whose real
    # effect is decided by an arbitrary remote MCP tool — must stay MUTATE even though
    # a careless read could mistake it for a read-only listing operation.
    registry = _registry()
    tool_specs = {spec.qualified_name: spec for spec in registry.iter_tool_specs()}
    handle_specs = {
        handle.handle_type: handle for handle in registry.list_handle_specs()
    }

    connect_spec = tool_specs["mcp.connect"]
    assert connect_spec.effect is ToolEffect.MUTATE
    list_spec = tool_specs["mcp.list"]
    assert list_spec.effect is ToolEffect.OBSERVE

    mcp_handle = handle_specs["MCPHandle"]
    mcp_methods = {method.name: method for method in mcp_handle.methods}
    # "state" is the universal side-effect-free introspection method every
    # HandleSpec auto-injects (handle_state_contract); it is not declared by
    # the mcp module and is out of scope for mcp-specific classification here.
    assert set(mcp_methods) == {"close", "call", "list", "state"}

    # call() delegates to an arbitrary, unknowable remote MCP tool: its real
    # effect is decided outside this codebase, so it is mutating by
    # definition. This must never be "fixed" to OBSERVE.
    assert mcp_methods["call"].effect is ToolEffect.MUTATE
    # list() only reads this server's own tool catalog.
    assert mcp_methods["list"].effect is ToolEffect.OBSERVE
    # close() mutates session state (tears the session down).
    assert mcp_methods["close"].effect is ToolEffect.MUTATE

    mcp_call_handle = handle_specs["MCPCallHandle"]
    call_handle_methods = {method.name: method for method in mcp_call_handle.methods}
    assert set(call_handle_methods) == {"state"}
    # Awaiting the call only reads its committed terminal result; it performs
    # no new remote call and mutates nothing.
    reader = mcp_call_handle.result_reader()
    assert reader is not None and reader.effect is ToolEffect.OBSERVE


def test_im_builtin_contracts_declare_tool_effects() -> None:
    # Tools declare their effect: comms.list_configured only reads the
    # configured-profile list;
    # profile.sessions() is a read-only discovery view that does not connect
    # automatically; activate_for_context() and disconnect() both change runtime
    # connection/attachment state and must stay mutating.
    registry = _registry()
    tool_specs = {spec.qualified_name: spec for spec in registry.iter_tool_specs()}
    handle_specs = {
        handle.handle_type: handle for handle in registry.list_handle_specs()
    }

    list_configured_spec = tool_specs["comms.list_configured"]
    assert list_configured_spec.effect is ToolEffect.OBSERVE

    profile_handle = handle_specs["IMConfiguredProfileHandle"]
    profile_methods = {method.name: method for method in profile_handle.methods}
    # "state" is the universal side-effect-free introspection method every
    # HandleSpec auto-injects (handle_state_contract); it is not declared by
    # the im module and is out of scope for im-specific classification here.
    assert set(profile_methods) == {
        "sessions",
        "activate_for_context",
        "disconnect",
        "state",
    }

    # sessions() lists already-discovered sessions; it makes no state change.
    assert profile_methods["sessions"].effect is ToolEffect.OBSERVE
    # activate_for_context() attaches a session to the task and delivers a
    # verification message: a real-world side effect.
    assert profile_methods["activate_for_context"].effect is ToolEffect.MUTATE
    # disconnect() tears down the runtime transport.
    assert profile_methods["disconnect"].effect is ToolEffect.MUTATE


def test_email_builtin_contracts_declare_tool_effects() -> None:
    # Tools declare their effect: comms.email.connect establishes a live
    # account connection and must stay mutating; send() and reply() are the tools a
    # check context must never expose, since a completion check that sends mail would
    # itself be a defect.
    registry = _registry()
    tool_specs = {spec.qualified_name: spec for spec in registry.iter_tool_specs()}
    handle_specs = {
        handle.handle_type: handle for handle in registry.list_handle_specs()
    }

    connect_spec = tool_specs["comms.email.connect"]
    assert connect_spec.effect is ToolEffect.MUTATE

    account_handle = handle_specs["EmailHandle"]
    account_methods = {method.name: method for method in account_handle.methods}
    # "state" is the universal auto-injected introspection method; see the
    # im/mcp classification tests above for why it is out of scope here.
    assert set(account_methods) == {
        "disconnect",
        "attach",
        "detach",
        "list",
        "list_folders",
        "open",
        "send",
        "state",
    }
    # list(), list_folders(), and open() only read already-persisted mailbox
    # state; open() does not even call the kernel, it builds a message handle
    # locally from a known folder/uid locator.
    assert account_methods["list"].effect is ToolEffect.OBSERVE
    assert account_methods["list_folders"].effect is ToolEffect.OBSERVE
    assert account_methods["open"].effect is ToolEffect.OBSERVE
    # disconnect(), attach(), and detach() all change runtime connection or
    # per-task delivery-binding state.
    assert account_methods["disconnect"].effect is ToolEffect.MUTATE
    assert account_methods["attach"].effect is ToolEffect.MUTATE
    assert account_methods["detach"].effect is ToolEffect.MUTATE
    # send() queues a durable outbound envelope: never observation-safe.
    assert account_methods["send"].effect is ToolEffect.MUTATE

    message_handle = handle_specs["EmailMessageHandle"]
    message_methods = {method.name: method for method in message_handle.methods}
    assert set(message_methods) == {
        "read",
        "mark_read",
        "move",
        "reply",
        "download_attachment",
        "state",
    }
    # read() reads the headers, bodies and attachment metadata.
    assert message_methods["read"].effect is ToolEffect.OBSERVE
    # mark_read() and move() both change persisted mailbox state.
    assert message_methods["mark_read"].effect is ToolEffect.MUTATE
    assert message_methods["move"].effect is ToolEffect.MUTATE
    # reply() queues a durable outbound envelope: never observation-safe.
    assert message_methods["reply"].effect is ToolEffect.MUTATE
    # download_attachment() leaves the mailbox alone but writes a file the
    # Agent did not have, so a check context must not take it for a read.
    assert message_methods["download_attachment"].effect is ToolEffect.MUTATE

    # send()/reply() must never be reachable from a check context: sending
    # mail during a completion check would change the world it judges.
    assert account_methods["send"].effect is not ToolEffect.OBSERVE
    assert message_methods["reply"].effect is not ToolEffect.OBSERVE
