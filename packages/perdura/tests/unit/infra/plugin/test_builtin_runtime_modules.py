"""Builtin runtime implementations import without publishing partial modules."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack

import pytest
from helpers.instance_cache import instance_cache_for_tests
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)

_RUNTIME_MODULES = (
    ("tool-browser", "operation_budget"),
    ("tool-browser", "locator_handle"),
    ("claude-code-provider", "service"),
    ("email", "adapter"),
    ("email", "connect_driver"),
    ("email", "imap_fetch"),
    ("feishu", "adapter"),
    ("feishu", "app_registration"),
    ("feishu", "provider"),
    ("tool-file", "arg_types"),
    ("im", "config_provider"),
    ("im", "execution_provider"),
    ("im", "setup_driver"),
    ("litellm", "response_shape"),
    ("litellm", "service"),
    ("llm-wiki", "store"),
    ("tool-mcp", "transports"),
    ("openai-codex-provider", "service"),
    ("tool-shell", "driver"),
    ("tool-web", "arg_types"),
    ("tool-web", "driver"),
    ("tool-web", "http_request"),
    ("weixin", "adapter"),
    ("tool-work", "tools.work_handle"),
)


@pytest.fixture(scope="module")
def packages() -> Iterator[dict[str, PluginModulePackage]]:
    store = PluginPackageRootStore(instance_cache_for_tests())
    shipped = canonical_builtin_plugin_packages()
    available = frozenset(
        (package.manifest.name, package.manifest.version) for package in shipped
    )
    with ExitStack() as holds:
        yield {
            str(package.manifest.name): store.open(
                package,
                holds=holds,
                available_plugins=available,
                trusted_builtin=True,
            ).module
            for package in shipped
        }


@pytest.mark.parametrize(("plugin", "module"), _RUNTIME_MODULES)
def test_builtin_runtime_module_resolves_from_its_immutable_package(
    plugin: str, module: str, packages: dict[str, PluginModulePackage]
) -> None:
    identity = packages[plugin]
    loaded = PLUGIN_MODULE_LOADER.load_module(identity, module)
    assert loaded.__name__ == f"_perdura_plugin_{identity.content_digest}.{module}"
    assert PLUGIN_MODULE_LOADER.load_module(identity, module) is loaded
