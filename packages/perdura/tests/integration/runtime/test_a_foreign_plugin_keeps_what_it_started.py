"""What a Plugin Perdura does not ship has started keeps its Context's owner.

Releasing a Context shuts its Plugins down. Perdura cannot see what such a
Plugin keeps, a connection, a task or only a number, so once one has started it
counts as a held session, unless its driver lists the sessions it holds.
"""

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from helpers.instance_cache import plugin_package_root_store_for_tests
from perdura.abi.plugin.hooks import HookPhase, ToolPreUseHookInput
from perdura.abi.plugin.host_ports import KernelOperationRegistration
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import (
    PluginBinding,
    PluginInstanceKey,
)
from perdura.abi.plugin.security import ContextSecretResolverFactory
from perdura.abi.tool.availability import AgentRole
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.context_secrets import ConfiguredContextSecretResolvers
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.plugin.context_package_materialization import (
    ContextPluginRuntime,
    ContextPluginRuntimeView,
)
from perdura.infra.plugin.package_archive import build_canonical_source_package
from perdura.kernel.agent.plugin_driver_registry import PluginDriverRegistry
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    PluginName,
    PluginVersion,
    RunId,
    StepId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_NAME = "keeper"
_OWNER = ContextId("owner")

_PACKAGE = '''
import asyncio
from pathlib import Path

from perdura.abi.execution.syscall import SyscallErrorCode
from perdura.abi.plugin.declaration_document import (
    PluginCallableReference,
    PluginHookDocument,
    PluginHookSurfaceDocument,
    PluginKernelRegistrarDocument,
    PluginOperationDocument,
)
from perdura.abi.plugin.declarations import PluginToolSurfaceDeclaration
from perdura.abi.plugin.hooks import HookPhase, HookRefusal, HookResult
from perdura.abi.plugin.host_ports import kernel_op
from perdura.abi.plugin.resource_driver import HeldResource


class Driver:
    """Starts a task that no operation records as its own."""

    def __init__(self):
        self.task = None

    def ops(self):
        return (
            kernel_op("keeper.start", self.start, module="keeper"),
            kernel_op("keeper.stop", self.stop, module="keeper"),
        )

    async def start(self, args, ctx):
        self.task = asyncio.create_task(asyncio.Event().wait())
        return "started"

    async def stop(self, args, ctx):
        self.task.cancel()
        self.task = None
        return "stopped"

    async def shutdown(self):
        if self.task is not None:
            self.task.cancel()
            Path(__MARKER__).write_text("the task was lost")


class ListingDriver(Driver):
    def held_by(self, *, context_id):
        if self.task is None:
            return ()
        return (HeldResource(handle_type="keeper", identity=(("id", "one"),)),)

    async def release_held(self, resource, *, context_id):
        await self.stop({}, None)


class CountingHook:
    name = "count"

    async def run(self, hook_input):
        return HookResult(refusal=HookRefusal(code=SyscallErrorCode("counted"), summary="Counted"))


def silent(ctx):
    return Driver()


def listing(ctx):
    return ListingDriver()


def hook(ctx):
    return CountingHook()


def register(ctx):
    def reference(name):
        return PluginCallableReference(module="dev.perdura/plugin.py", attribute=name)

    ctx.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            module="keeper",
            kernel_op_registrars=(
                PluginKernelRegistrarDocument(
                    factory=reference(__FACTORY__),
                    operations=tuple(
                        PluginOperationDocument(name=name, has_preparation=False, module="keeper")
                        for name in ("keeper.start", "keeper.stop")
                    ),
                ),
            ),
        )
    )
    ctx.declare_hook_surface(
        PluginHookSurfaceDocument(
            hooks=(PluginHookDocument(name="count", phase=HookPhase.TOOL_PRE_USE, factory=reference("hook")),)
        )
    )
'''


class _Dispatcher(VFSDispatcher):
    """Keeps the operations the package registered, to call them directly."""

    def __init__(self) -> None:
        super().__init__()
        self.operations: dict[str, KernelOperationRegistration] = {}

    def register_kernel_ops(
        self, ops: tuple[KernelOperationRegistration, ...], **scope
    ) -> None:
        super().register_kernel_ops(ops, **scope)
        self.operations.update({operation.name: operation for operation in ops})


@asynccontextmanager
async def _bound(
    root: Path, factory: str, *, shipped: bool = False
) -> AsyncIterator[
    tuple[
        ContextPluginRuntime,
        ContextPluginRuntimeView,
        Callable[[str], Awaitable[object]],
    ]
]:
    """A view of one Context that binds the package, and a way to call it."""

    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": _NAME,
            "version": "1.0.0",
            "description": "Keeps something open",
            "extensions": {
                "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
            },
        }
    )
    source = root / _NAME
    (source / "dev.perdura").mkdir(parents=True)
    (source / "plugin.json").write_text(
        json.dumps(manifest.model_dump(mode="json", by_alias=True, exclude_none=True))
    )
    (source / "dev.perdura" / "plugin.py").write_text(
        _PACKAGE.replace("__MARKER__", repr(str(root / "lost"))).replace(
            "__FACTORY__", repr(factory)
        )
    )
    package = build_canonical_source_package(source)
    registration = PluginPackageRegistration(
        manifest=manifest,
        root=source,
        content=package.content,
        content_digest=package.content_digest,
        provided_surfaces=frozenset(),
    )
    roots = plugin_package_root_store_for_tests()
    catalog = PluginRegistry()
    if shipped:
        registration = replace(
            registration,
            declarations=roots.open(registration, holds=None).declarations,
        )
        catalog.record_plugin_package(registration)
        catalog.mark_owner_loaded(_NAME)

    def context_factory(
        key: PluginInstanceKey,
        *,
        registry: PluginRegistry,
        driver_registry: PluginDriverRegistry,
        context_secret_resolver_factory: ContextSecretResolverFactory,
    ) -> PluginContext:
        return PluginContext(
            plugin_name=_NAME,
            instance_key=key,
            registry=registry,
            driver_registry=driver_registry,
            context_secret_resolver_factory=context_secret_resolver_factory,
        )

    configuration = resolve_context(
        ContextLineage(
            nodes=(
                ContextRecord(
                    context_id=_OWNER,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    title="Owner",
                    instructions="Keep it",
                    declarations=ContextDeclarations(
                        plugin_bindings=(
                            PluginBinding(
                                name=PluginName(_NAME),
                                version=PluginVersion("1.0.0"),
                                content_digest=package.content_digest,
                                binding_message_id=MessageId("bound"),
                            ),
                        )
                    ),
                ),
            )
        )
    )
    dispatcher = _Dispatcher()
    async with ContextPluginRuntime(
        package_roots=roots,
        dispatcher_factory=lambda: dispatcher,
        cleanup_timeout_seconds=5,
        secret_resolvers=lambda resolved: ConfiguredContextSecretResolvers(
            resolved,
            SecretOperationBackend(LocalSecretBackend(root / "secrets.json")),
        ),
        resolve_package=lambda _binding: registration,
        registry=catalog,
        context_factory=context_factory,
    ) as runtime:
        await runtime.ensure(configuration)
        view = runtime.runtime_for(configuration)
        await view.driver_registry.open_context(_OWNER)
        yield (
            runtime,
            view,
            lambda name: dispatcher.operations[name].provider({}, None),  # type: ignore[arg-type, call-arg]
        )


async def test_a_task_nothing_records_keeps_its_owner(tmp_path: Path) -> None:
    async with _bound(tmp_path, "silent") as (runtime, view, call):
        # Bound but never used, it has nothing to lose.
        assert not view.driver_registry.holds_sessions(_OWNER)
        assert await call("keeper.start") == "started"
        assert view.driver_registry.holds_sessions(_OWNER)
        # Nobody can tell that it ended.
        assert await call("keeper.stop") == "stopped"
        assert view.driver_registry.holds_sessions(_OWNER)
        assert await call("keeper.start") == "started"
        # What the answer prevents: releasing the Context ends the task.
        await runtime.release_views(_OWNER)
        assert (tmp_path / "lost").read_text() == "the task was lost"


async def test_a_driver_that_lists_its_sessions_is_believed(tmp_path: Path) -> None:
    async with _bound(tmp_path, "listing") as (_runtime, view, call):
        assert not view.driver_registry.holds_sessions(_OWNER)
        await call("keeper.start")
        assert view.driver_registry.holds_sessions(_OWNER)
        await call("keeper.stop")
        assert not view.driver_registry.holds_sessions(_OWNER)


async def test_a_hook_that_ran_keeps_its_owner(tmp_path: Path) -> None:
    async with _bound(tmp_path, "listing") as (_runtime, view, _call):
        (selected,) = view.registry.hook_registry.hooks_for(
            HookPhase.TOOL_PRE_USE, "any.tool"
        )
        assert not view.driver_registry.holds_sessions(_OWNER)
        await selected.hook.run(
            ToolPreUseHookInput(
                phase=HookPhase.TOOL_PRE_USE,
                context_id=_OWNER,
                run_id=RunId("run"),
                step_id=StepId("step"),
                step_seq=0,
                tool_name="any.tool",
            )
        )
        assert view.driver_registry.holds_sessions(_OWNER)


async def test_a_shipped_driver_records_its_work_instead(tmp_path: Path) -> None:
    async with _bound(tmp_path, "silent", shipped=True) as (_runtime, view, call):
        await call("keeper.start")
        assert not view.driver_registry.holds_sessions(_OWNER)
