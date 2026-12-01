"""Install explicit metadata fixtures through the Host document boundary."""

from pathlib import Path

from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.app.plugin_host.context import PluginContext
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.primitive.identities import PluginName


def install_test_document(
    context: PluginContext, document: PluginDeclarationDocument, *, root: Path
) -> None:
    name = (
        context.instance_key.name
        if context.instance_key is not None
        else context.plugin_name
    )
    context.apply_document(
        document,
        package=PluginModulePackage(
            name=PluginName(name), content_digest=document.content_digest, root=root
        ),
        resolve_reference=PLUGIN_MODULE_LOADER.resolve,
        load_module=PLUGIN_MODULE_LOADER.load_module,
    )
