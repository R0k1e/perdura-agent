"""An admitted Context Handle crosses a different package's nominal boundary."""

from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.instance_cache import plugin_package_root_store_for_tests
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.handle import BaseHandle
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.primitive.identities import ContextId


def test_an_admitted_context_handle_uses_the_shared_nominal_identity() -> None:
    packages = {
        str(package.manifest.name): package
        for package in builtin_plugin_package_snapshot()
    }
    context_package = packages["tool-context"]
    context_document = context_package.declarations
    assert context_document is not None
    (handle,) = tuple(
        handle
        for surface in context_document.tools
        for handle in surface.handles
        if handle.contract.handle_type == "AgentHandle"
    )
    assert handle.binding.module == "dev.perdura/plugin.py"
    assert handle.binding.cls == "AgentHandle"
    assert handle.abi_identity == "perdura.abi.tool.agent_handle:AgentHandle"
    store = plugin_package_root_store_for_tests()
    context_type = PLUGIN_MODULE_LOADER.resolve(
        store.module_package(
            name=context_package.manifest.name,
            content_digest=context_package.content_digest,
            root=context_package.root,
        ),
        PluginCallableReference(
            module=handle.binding.module, attribute=handle.binding.cls
        ),
    )
    assert isinstance(context_type, type) and issubclass(context_type, BaseHandle)
    context = context_type.model_validate({"context_id": "target"})
    assert isinstance(context, AgentHandle)
    assert context.context_id == ContextId("target")
    assert context_type is AgentHandle
