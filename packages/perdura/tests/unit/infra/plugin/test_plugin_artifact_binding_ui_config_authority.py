"""Context application projection follows exact canonical package bindings."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.ownership import (
    OwnerScopeKind,
    PluginBinding,
    PluginInstanceKey,
)
from perdura.abi.plugin.ui import PluginUiUnavailable, UiView
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_applications import project_context_applications
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.infra.plugin.context_package_materialization import (
    ContextPluginRuntimeView,
)
from perdura.infra.runtime.plugin_ui import DashboardPluginUi
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RunId,
)

ROOT = ContextId("personal")
CHILD = ContextId("research")
NAME = PluginName("bound-dashboard")


@dataclass
class Fixture:
    registry: PluginRegistry
    root: ContextRecord
    child: ContextRecord
    inherited: PluginBinding
    local: PluginBinding

    def configuration(self, *, local: bool) -> ResolvedContext:
        child = (
            self.child
            if local
            else self.child.model_copy(update={"declarations": ContextDeclarations()})
        )
        return resolve_context(ContextLineage(nodes=(self.root, child)))


def _fixture() -> Fixture:
    registry = PluginRegistry()
    pins = []
    for owner, version, icon in (
        (ROOT, "1.0.0", "root-icon"),
        (CHILD, "2.0.0", "local-icon"),
    ):
        content = f"{NAME}-{version}-actual-package".encode()
        package = PluginPackageRegistration(
            manifest=PluginManifest.model_validate(
                {
                    "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                    "name": NAME,
                    "version": version,
                    "description": "Application",
                    "extensions": {
                        "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
                    },
                }
            ),
            root=Path("/packages") / owner / version,
            content=content,
            content_digest=PluginContentDigest(sha256(content).hexdigest()),
            provided_surfaces=frozenset(),
        )
        registry.record_plugin_package(package)
        pin = PluginBinding(
            name=NAME,
            version=PluginVersion(version),
            content_digest=package.content_digest,
            binding_message_id=MessageId(f"bound-{owner}"),
        )
        pins.append(pin)
        key = PluginInstanceKey(
            owner_kind=OwnerScopeKind.CONTEXT,
            owner_id=owner,
            name=NAME,
            plugin_version=version,
        )
        registry.register_ui(
            UiView(path="dashboard/index.html", icon=icon),
            owner=key.registry_key,
            plugin_name=NAME,
            instance_key=key,
            plugin_root=package.root,
        )
    inherited, local = pins
    return Fixture(
        registry,
        ContextRecord(
            context_id=ROOT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Personal",
            instructions="",
            declarations=ContextDeclarations(plugin_bindings=(inherited,)),
        ),
        ContextRecord(
            context_id=CHILD,
            parent_context_id=ROOT,
            layer=AgentRole.WORKSPACE,
            title="Research",
            instructions="",
            declarations=ContextDeclarations(plugin_bindings=(local,)),
        ),
        inherited,
        local,
    )


@pytest.mark.parametrize("local", (False, True))
def test_effective_context_binding_projects_one_winner_and_exact_source_grant(
    local: bool,
) -> None:
    fixture = _fixture()
    (application,) = project_context_applications(
        fixture.registry,
        bindings=fixture.registry,
        context_id=CHILD,
        configuration=fixture.configuration(local=local),
        inference_id=InferenceAddress("report"),
    )
    expected = fixture.local if local else fixture.inherited
    assert application.plugin_version == expected.version
    assert application.context_id == CHILD
    assert application.inference_id == InferenceAddress("report")
    assert application.bridge is not None
    binding = fixture.registry.resolve_plugin_port_binding(application.bridge.token)
    assert binding is not None
    assert binding.instance_key.owner_id == (CHILD if local else ROOT)
    assert binding.activation_message_id == expected.binding_message_id


def test_content_revision_is_stable_and_derived_from_exact_package_bytes() -> None:
    fixture = _fixture()

    def revision() -> int:
        (application,) = project_context_applications(
            fixture.registry,
            bindings=fixture.registry,
            context_id=CHILD,
            configuration=fixture.configuration(local=True),
        )
        return application.content_revision

    assert revision() == int(str(fixture.local.content_digest)[:12], 16)
    assert revision() == revision()


@pytest.mark.parametrize("local,icon", ((False, "root-icon"), (True, "local-icon")))
def test_icon_comes_from_the_effective_manifest_registration(
    local: bool, icon: str
) -> None:
    fixture = _fixture()
    (application,) = project_context_applications(
        fixture.registry,
        bindings=fixture.registry,
        context_id=CHILD,
        configuration=fixture.configuration(local=local),
    )
    assert application.icon == icon


def test_a_disabled_context_binding_projects_no_application() -> None:
    fixture = _fixture()
    child = fixture.child.model_copy(
        update={"declarations": ContextDeclarations(disabled_plugins=(NAME,))}
    )
    assert (
        project_context_applications(
            fixture.registry,
            bindings=fixture.registry,
            context_id=CHILD,
            configuration=resolve_context(ContextLineage(nodes=(fixture.root, child))),
        )
        == ()
    )


class Query:
    def __init__(self, fixture: Fixture):
        self.fixture = fixture

    async def plugin_configuration(
        self, context_id: ContextId, run_id: RunId | None
    ) -> ResolvedContext:
        if context_id != CHILD:
            raise LookupError("Unknown Context")
        return self.fixture.configuration(local=run_id is None)

    def runtime_for(self, configuration: ResolvedContext) -> ContextPluginRuntimeView:
        return ContextPluginRuntimeView(
            self.fixture.registry,
            RuntimeDriverRegistry(None, browser_driver=None),
            VFSDispatcher(),
            tuple(
                (
                    binding,
                    PluginModulePackage(
                        name=binding.name,
                        content_digest=binding.content_digest,
                        root=Path("/packages") / name / version,
                    ),
                )
                for binding, name, version in (
                    (self.fixture.inherited, ROOT, "1.0.0"),
                    (self.fixture.local, CHILD, "2.0.0"),
                )
            ),
        )


async def test_browser_refuses_an_app_replaced_in_current_configuration() -> None:
    fixture = _fixture()
    ui = DashboardPluginUi(
        query=Query(fixture),
        coordinator=ContextAdmissionCoordinator(),
        authorize=AsyncMock(),
        app_data_dir=lambda context, name: Path("/instance") / context / "apps" / name,
    )
    with pytest.raises(PluginUiUnavailable):
        await ui.resolve(
            context_id=CHILD,
            run_id=RunId("report"),
            name=NAME,
            version=fixture.inherited.version,
        )


async def test_browser_refuses_a_version_absent_from_its_execution() -> None:
    fixture = _fixture()
    ui = DashboardPluginUi(
        query=Query(fixture),
        coordinator=ContextAdmissionCoordinator(),
        authorize=AsyncMock(),
        app_data_dir=lambda context, name: Path("/instance") / context / "apps" / name,
    )
    with pytest.raises(PluginUiUnavailable):
        await ui.resolve(
            context_id=CHILD,
            run_id=RunId("report"),
            name=NAME,
            version=fixture.local.version,
        )
