"""Stored contracts drive Host catalog projection without implementation imports."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from threading import Barrier, Event, get_ident
from typing import ClassVar

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.declaration_document import (
    PluginDeclarationDocument,
    PluginHookDocument,
    PluginHookSurfaceDocument,
    PluginKernelRegistrarDocument,
    PluginOperationDocument,
    PluginPortProviderDocument,
    PluginPortSurfaceDocument,
    PluginProviderMetadata,
    PluginProviderSurfaceDocument,
    PluginToolSurfaceDocument,
)
from perdura.abi.plugin.hooks import (
    HookInput,
    HookPhase,
    HookResult,
    ToolPreUseHookInput,
)
from perdura.abi.plugin.host_ports import KernelOperationRegistration
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.abi.plugin.ownership import (
    INSTANCE_CONTRIBUTION_OWNER,
    OwnerScopeKind,
    PluginInstanceKey,
)
from perdura.abi.plugin.port import PluginPort, PluginPortAuth, PluginPortContext
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ProviderError,
    ProviderInferenceConfig,
    ProviderSpec,
)
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.abi.plugin.sandbox_bindings import (
    ClassBindingSpec,
    PluginHandleClassSpec,
    ToolClassSpec,
)
from perdura.abi.tool.definition import ToolCallKind, ToolReturnKind, tool_contract
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.handle_ready import HandleIdentityKind
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
    HandleAttributeSpec,
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleSpec,
    ToolGist,
    ToolTier,
)
from perdura.abi.tool.visible_handles import ConfirmationRequestHandle
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.runtime_context import PluginRuntimeContext
from perdura.app.plugin_host.tool_admission import handle_class_spec
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.primitive.identities import (
    ContextId,
    PluginContentDigest,
    PluginName,
    RunId,
    StepId,
)
from pydantic import Field
from returns.result import Result, Success


def test_stored_tool_contract_drives_catalog_docs_and_sandbox_selection() -> None:
    contract = tool_contract(
        name="ping",
        description="Return the package response.",
        signature="await remote.ping() -> dict[str, object]",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )
    declaration = ToolClassSpec(
        module="package_unavailable_during_metadata",
        cls="Ping",
        contract=contract,
        is_async=True,
        pass_context=False,
    )
    registry = PluginRegistry()

    registry.register_tool_surface(
        PluginToolSurfaceDocument(module="remote", tools=(declaration,)),
        owner="package",
    )

    owned = registry.list_plugin_tools_for_owner("package")
    assert [tool.qualified_name for tool in owned] == ["remote.ping"]
    assert registry.iter_tool_specs()[0].qualified_name == "remote.ping"
    assert registry.build_tool_docs_snapshot().tool_specs == registry.iter_tool_specs()
    assert registry.sandbox_modules(registry.iter_tool_specs())[0].tools == (
        declaration,
    )
    registry.unregister_owner("package")
    assert registry.iter_tool_specs() == ()


async def test_document_hook_remains_deferred_until_invocation(tmp_path: Path) -> None:
    marker = tmp_path / "executed"
    source = (
        "from pathlib import Path\n"
        "from perdura.abi.plugin.hooks import HookResult\n"
        f"Path({str(marker)!r}).write_text('loaded')\n"
        "class Guard:\n"
        "    name = 'guard'\n"
        "    async def run(self, value):\n"
        "        return HookResult()\n"
        "def create(ctx):\n"
        "    return Guard()\n"
    )
    (tmp_path / "runtime.py").write_text(source)
    digest = PluginContentDigest(sha256(source.encode()).hexdigest())
    document = PluginDeclarationDocument(
        content_digest=digest,
        hooks=(
            PluginHookSurfaceDocument(
                hooks=(
                    PluginHookDocument(
                        name="guard",
                        phase=HookPhase.TOOL_PRE_USE,
                        factory=PluginCallableReference(
                            module="runtime", attribute="create"
                        ),
                    ),
                )
            ),
        ),
    )
    registry = PluginRegistry()
    context = PluginContext(plugin_name="deferred", registry=registry)
    context.apply_document(
        document,
        package=PluginModulePackage(
            name=PluginName("deferred"),
            content_digest=digest,
            root=tmp_path,
        ),
        resolve_reference=PLUGIN_MODULE_LOADER.resolve,
        load_module=PLUGIN_MODULE_LOADER.load_module,
    )
    selected = registry.hook_registry.hooks_for(HookPhase.TOOL_PRE_USE)
    assert [item.hook.name for item in selected] == ["guard"]
    assert marker.exists() is False
    result = await selected[0].hook.run(
        ToolPreUseHookInput(
            phase=HookPhase.TOOL_PRE_USE,
            context_id=ContextId("context"),
            run_id=RunId("run"),
            step_id=StepId("step"),
            step_seq=0,
            tool_name="ping",
        )
    )
    assert result.refusal is None
    assert marker.read_text() == "loaded"


async def test_ports_share_their_declared_factory_within_one_runtime_owner(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "acquisitions"
    source = (
        "from pathlib import Path\n"
        "from pydantic import BaseModel\n"
        "class Output(BaseModel):\n"
        "    count: int\n"
        "class Handler:\n"
        "    def __init__(self):\n"
        "        self.count = 0\n"
        "    async def invoke(self, context):\n"
        "        if context.port_name == 'calculate':\n"
        "            self.count += 1\n"
        "        return Output(count=self.count)\n"
        "def create(ctx):\n"
        f"    with Path({str(marker)!r}).open('a') as output:\n"
        "        output.write('acquired\\n')\n"
        "    return Handler()\n"
    )
    (tmp_path / "runtime.py").write_text(source)
    digest = PluginContentDigest(sha256(source.encode()).hexdigest())
    factory = PluginCallableReference(module="runtime", attribute="create")
    document = PluginDeclarationDocument(
        content_digest=digest,
        ports=tuple(
            PluginPortSurfaceDocument(
                ports=(
                    PluginPort(
                        name=name,
                        input_schema_ref="input.json",
                        output_schema_ref="output.json",
                        auth_mode=PluginPortAuth.INTERNAL,
                    ),
                ),
                providers=(
                    PluginPortProviderDocument(
                        port_name=name, factory=factory, timeout_ms=1000
                    ),
                ),
            )
            for name in ("calculate", "history")
        ),
    )
    registry = PluginRegistry()
    for owner in ("first", "second"):
        PluginContext(plugin_name=owner, registry=registry).apply_document(
            document,
            package=PluginModulePackage(
                name=PluginName("calculator"), content_digest=digest, root=tmp_path
            ),
            resolve_reference=PLUGIN_MODULE_LOADER.resolve,
            load_module=PLUGIN_MODULE_LOADER.load_module,
        )
    assert not marker.exists()

    async def invoke(owner: str, name: str) -> dict[str, object]:
        provider = registry.resolve_plugin_port_provider(owner, name)
        assert provider is not None
        result = await provider.provider.invoke(
            PluginPortContext(
                instance_key=PluginInstanceKey(
                    name="calculator",
                    owner_kind=OwnerScopeKind.INSTANCE,
                    owner_id="instance",
                    plugin_version="1.0.0",
                ),
                port_name=name,
                context_id=None,
                inference_id=None,
                request={},
            )
        )
        return result.model_dump()

    assert await invoke("first", "calculate") == {"count": 1}
    assert await invoke("first", "history") == {"count": 1}
    assert await invoke("second", "history") == {"count": 0}
    assert marker.read_text().splitlines() == ["acquired", "acquired"]


async def test_deferred_registrar_preserves_context_and_run_release(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    class Registrar:
        def ops(self) -> tuple[KernelOperationRegistration, ...]:
            async def invoke() -> object:
                calls.append("invoke")
                return {"status": "done"}

            return (
                KernelOperationRegistration(
                    name="sample.call",
                    provider=invoke,
                    ceiling=SyscallCeiling.INLINE,
                ),
            )

        async def open_context(self, context_id: ContextId) -> None:
            calls.append(f"open:{context_id}")

        async def release_context(self, context_id: ContextId) -> None:
            calls.append(f"context:{context_id}")

        async def release_run(self, context_id: ContextId, run_id: RunId) -> None:
            calls.append(f"run:{context_id}:{run_id}")

        async def shutdown(self) -> None:
            calls.append("shutdown")

    def factory(context: object) -> Registrar:
        assert isinstance(context, PluginRuntimeContext)
        calls.append("factory")
        return Registrar()

    def resolve(
        package: PluginModulePackage, reference: PluginCallableReference
    ) -> object:
        assert package.name == "sample"
        assert reference.attribute == "create"
        calls.append("resolve")
        return factory

    digest = PluginContentDigest("a" * 64)
    package = PluginModulePackage(
        name=PluginName("sample"), content_digest=digest, root=tmp_path
    )
    document = PluginDeclarationDocument(
        content_digest=digest,
        tools=(
            PluginToolSurfaceDocument(
                module="sample",
                kernel_op_registrars=(
                    PluginKernelRegistrarDocument(
                        factory=PluginCallableReference(
                            module="runtime", attribute="create"
                        ),
                        operations=(
                            PluginOperationDocument(
                                name="sample.call",
                                has_preparation=False,
                                ceiling=SyscallCeiling.INLINE,
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )
    registry = PluginRegistry()
    drivers = RuntimeDriverRegistry(None, browser_driver=None)
    context = PluginContext(
        plugin_name="sample", registry=registry, driver_registry=drivers
    )
    context.apply_document(
        document,
        package=package,
        resolve_reference=resolve,
        load_module=PLUGIN_MODULE_LOADER.load_module,
    )
    await drivers.open_context(ContextId("context"))
    assert calls == []

    registrar = drivers.require_execution_registrar(
        "sample.call", scope=INSTANCE_CONTRIBUTION_OWNER
    )
    assert await registrar.ops()[0].provider() == {"status": "done"}
    await drivers.release_run(ContextId("context"), RunId("run"))
    await drivers.release_context(ContextId("context"))
    await registry.shutdown_owner("sample")
    assert calls == [
        "resolve",
        "factory",
        "open:context",
        "invoke",
        "run:context:run",
        "context:context",
        "shutdown",
    ]


def test_concurrent_hook_demand_joins_one_owner_factory(tmp_path: Path) -> None:
    entered = Event()
    release = Event()
    starting = Barrier(8)
    factories: list[object] = []

    class Guard:
        name = "guard"

        async def run(self, hook_input: HookInput, /) -> HookResult:
            return HookResult()

    def create(context: object) -> Guard:
        factories.append(context)
        entered.set()
        if not release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise TimeoutError("The test did not release runtime construction")
        return Guard()

    def resolve(
        package: PluginModulePackage, reference: PluginCallableReference
    ) -> object:
        return create

    digest = PluginContentDigest("b" * 64)
    document = PluginDeclarationDocument(
        content_digest=digest,
        hooks=(
            PluginHookSurfaceDocument(
                hooks=(
                    PluginHookDocument(
                        name="guard",
                        phase=HookPhase.TOOL_PRE_USE,
                        factory=PluginCallableReference(
                            module="runtime", attribute="create"
                        ),
                    ),
                )
            ),
        ),
    )
    registry = PluginRegistry()
    context = PluginContext(plugin_name="sample", registry=registry)
    context.apply_document(
        document,
        package=PluginModulePackage(
            name=PluginName("sample"), content_digest=digest, root=tmp_path
        ),
        resolve_reference=resolve,
        load_module=PLUGIN_MODULE_LOADER.load_module,
    )
    hook = registry.hook_registry.hooks_for(HookPhase.TOOL_PRE_USE)[0].hook
    hook_input = ToolPreUseHookInput(
        phase=HookPhase.TOOL_PRE_USE,
        context_id=ContextId("context"),
        run_id=RunId("run"),
        step_id=StepId("step"),
        step_seq=0,
        tool_name="ping",
    )

    def invoke() -> HookResult:
        starting.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        return asyncio.run(hook.run(hook_input))

    with ThreadPoolExecutor(max_workers=8) as pool:
        attempts = [pool.submit(invoke) for _ in range(8)]
        try:
            assert entered.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        finally:
            release.set()
        results = [
            attempt.result(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
            for attempt in attempts
        ]
    assert len(factories) == 1
    assert results == [HookResult()] * 8


async def test_failed_hook_factory_retries_in_the_same_owner(tmp_path: Path) -> None:
    attempts: list[object] = []

    class Guard:
        name = "guard"

        async def run(self, hook_input: HookInput, /) -> HookResult:
            return HookResult()

    def create(context: object) -> Guard:
        attempts.append(context)
        if len(attempts) == 1:
            raise ValueError("initial preparation failed")
        return Guard()

    def resolve(
        package: PluginModulePackage, reference: PluginCallableReference
    ) -> object:
        return create

    digest = PluginContentDigest("c" * 64)
    document = PluginDeclarationDocument(
        content_digest=digest,
        hooks=(
            PluginHookSurfaceDocument(
                hooks=(
                    PluginHookDocument(
                        name="guard",
                        phase=HookPhase.TOOL_PRE_USE,
                        factory=PluginCallableReference(
                            module="runtime", attribute="create"
                        ),
                    ),
                )
            ),
        ),
    )
    registry = PluginRegistry()
    context = PluginContext(plugin_name="sample", registry=registry)
    context.apply_document(
        document,
        package=PluginModulePackage(
            name=PluginName("sample"), content_digest=digest, root=tmp_path
        ),
        resolve_reference=resolve,
        load_module=PLUGIN_MODULE_LOADER.load_module,
    )
    hook = registry.hook_registry.hooks_for(HookPhase.TOOL_PRE_USE)[0].hook
    hook_input = ToolPreUseHookInput(
        phase=HookPhase.TOOL_PRE_USE,
        context_id=ContextId("context"),
        run_id=RunId("run"),
        step_id=StepId("step"),
        step_seq=0,
        tool_name="ping",
    )
    with pytest.raises(ValueError, match="initial preparation failed"):
        await hook.run(hook_input)
    assert await hook.run(hook_input) == HookResult()
    assert len(attempts) == 2


async def test_provider_service_prepares_off_loop_only_on_first_completion(
    tmp_path: Path,
) -> None:
    threads: list[int] = []
    completions: list[int] = []
    expected = Success(
        ModelCompletion(content="done", finish_reason="stop", usage=UsageMetrics())
    )

    class Service:
        async def complete(
            self, *args: object, **kwargs: object
        ) -> Result[ModelCompletion, ProviderError]:
            completions.append(get_ident())
            return expected

    def create(context: object) -> ProviderSpec:
        threads.append(get_ident())
        return ProviderSpec(
            name="sample",
            provider_names=("sample",),
            factory=lambda config, name: Service(),
        )

    def resolve(
        package: PluginModulePackage, reference: PluginCallableReference
    ) -> object:
        return create

    digest = PluginContentDigest("d" * 64)
    document = PluginDeclarationDocument(
        content_digest=digest,
        providers=(
            PluginProviderSurfaceDocument(
                factory=PluginCallableReference(module="runtime", attribute="create"),
                metadata=PluginProviderMetadata(
                    name="sample", provider_names=("sample",)
                ),
            ),
        ),
    )
    registry = PluginRegistry()
    context = PluginContext(plugin_name="sample", registry=registry)
    context.apply_document(
        document,
        package=PluginModulePackage(
            name=PluginName("sample"), content_digest=digest, root=tmp_path
        ),
        resolve_reference=resolve,
        load_module=PLUGIN_MODULE_LOADER.load_module,
    )
    spec = registry.provider_registry.require(
        "sample", chain=(INSTANCE_CONTRIBUTION_OWNER,)
    )
    service = spec.factory(
        ProviderInferenceConfig(default_model_id="sample", seed=1, models={}), "sample"
    )
    assert threads == []
    for _ in range(2):
        assert (
            await service.complete(
                (),
                deadline=LocalDeadline.idle_only(),
                stream_idle_timeout_seconds=10,
                model_name="sample",
            )
            == expected
        )
    assert len(threads) == 1
    assert threads[0] != get_ident()
    assert completions == [get_ident(), get_ident()]


def test_handle_attribute_target_and_sandbox_contracts_use_stored_data() -> None:
    parent = HandleSpec(
        handle_type="Parent",
        description="Parent handle.",
        resource_type="sample",
        identity_fields=("id",),
        tier=HandleDisclosureTier.CHAIN,
        visible_prefix="sample.parent",
        attributes=(
            HandleAttributeSpec(
                name="child", description="Child handle.", return_handle_type="Child"
            ),
        ),
    )
    child = HandleSpec(
        handle_type="Child",
        description="Child handle.",
        resource_type="sample",
        identity_fields=("id",),
        tier=HandleDisclosureTier.CHAIN,
        visible_prefix="sample.child",
    )
    declarations = tuple(
        PluginHandleClassSpec(
            binding=ClassBindingSpec(
                module="unavailable_runtime", cls=spec.handle_type
            ),
            contract=spec,
        )
        for spec in (parent, child)
    )
    registry = PluginRegistry()
    registry.register_tool_surface(
        PluginToolSurfaceDocument(module="sample", handles=declarations),
        owner="package",
    )
    registry.validate_contract_references()
    assert registry.handle_classes.is_attribute_target("Child")
    assert registry.iter_handle_classes() == declarations
    assert {
        spec.handle_type for spec in registry.build_tool_docs_snapshot().handle_specs
    } == {"Parent", "Child"}
    registry.unregister_owner("package")
    assert registry.handle_classes.declared_types() == ()


def test_shared_public_abi_handle_aliases_retain_one_package_bound_reference(
    tmp_path: Path,
) -> None:
    declaration = handle_class_spec(ConfirmationRequestHandle)
    first_package = PluginModulePackage(
        name=PluginName("first"),
        content_digest=PluginContentDigest("1" * 64),
        root=tmp_path / "first",
    )
    second_package = PluginModulePackage(
        name=PluginName("second"),
        content_digest=PluginContentDigest("2" * 64),
        root=tmp_path / "second",
    )
    first = declaration.model_copy(
        update={
            "binding": ClassBindingSpec(
                module="runtime",
                cls=declaration.contract.handle_type,
                package=first_package,
            )
        }
    )
    second = declaration.model_copy(
        update={"binding": first.binding.model_copy(update={"package": second_package})}
    )
    registry = PluginRegistry()
    registry.register_tool_surface(
        PluginToolSurfaceDocument(handles=(first,)), owner="first"
    )
    registry.register_tool_surface(
        PluginToolSurfaceDocument(handles=(second,)), owner="second"
    )
    assert registry.iter_handle_classes() == (first,)
    assert registry.list_handle_specs() == (declaration.contract,)
    assert registry.build_tool_docs_snapshot(
        excluded_plugins=frozenset({"first"})
    ).handle_specs == (declaration.contract,)
    assert (
        registry.build_tool_docs_snapshot(
            excluded_plugins=frozenset({"first", "second"})
        ).handle_specs
        == ()
    )
    resolved_packages: list[str] = []

    def resolve(
        package: PluginModulePackage, reference: PluginCallableReference
    ) -> object:
        resolved_packages.append(package.name)
        return ConfirmationRequestHandle

    registry.handle_classes.bind_resolver(resolve)
    assert (
        registry.handle_classes.resolve(declaration.contract.handle_type)
        is ConfirmationRequestHandle
    )
    assert resolved_packages == ["first"]

    registry.unregister_owner("first")
    assert registry.iter_handle_classes() == (second,)
    assert registry.list_handle_specs() == (declaration.contract,)
    assert registry.build_tool_docs_snapshot().handle_specs == (declaration.contract,)
    assert (
        registry.handle_classes.resolve(declaration.contract.handle_type)
        is ConfirmationRequestHandle
    )
    assert resolved_packages == ["first", "second"]

    registry.unregister_owner("second")
    assert registry.iter_handle_classes() == ()
    assert registry.list_handle_specs() == ()
    with pytest.raises(KeyError, match="not declared"):
        registry.handle_classes.resolve(declaration.contract.handle_type)


def test_a_handle_whose_result_nothing_reads_is_refused() -> None:
    class UnreadHandle(BaseHandle):
        contract: ClassVar[HandleSpec] = HandleSpec(
            handle_type="UnreadHandle",
            tier=HandleDisclosureTier.RESIDENT,
            description="Work whose result has no reader.",
            native_identity_kind=HandleIdentityKind.RUNTIME_INSTALL,
            visible_prefix="unread",
            resource_type="unread",
            identity_fields=("operation_id",),
            lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
            protocols=(
                AsyncResultProtocol(
                    gist=ToolGist.VALUE, result_authority=MessageAuthority.RUNTIME
                ),
            ),
        )
        operation_id: str = Field(frozen=True)

    with pytest.raises(TypeError, match="AsyncResultMixin"):
        handle_class_spec(UnreadHandle)


@pytest.mark.parametrize(
    ("module", "name"),
    (
        ("perdura.abi.execution.sandbox", "SuspendSignal"),
        ("perdura.abi.tool.async_result", "HandleNotReady"),
    ),
)
def test_a_name_that_is_gone_says_what_to_do_instead(module: str, name: str) -> None:
    with pytest.raises(ImportError, match=f"{name} does not exist any more"):
        getattr(import_module(module), name)


@pytest.mark.parametrize(
    "shared_identity", [None, "perdura.abi.tool.visible_handles:DifferentHandle"]
)
def test_different_plugin_handle_bindings_cannot_claim_the_same_type(
    tmp_path: Path, shared_identity: str | None
) -> None:
    declaration = handle_class_spec(ConfirmationRequestHandle)
    first_package = PluginModulePackage(
        name=PluginName("first"),
        content_digest=PluginContentDigest("3" * 64),
        root=tmp_path,
    )
    first = declaration.model_copy(
        update={
            "binding": ClassBindingSpec(
                module="runtime",
                cls=declaration.contract.handle_type,
                package=PluginModulePackage(
                    name=PluginName("first"),
                    content_digest=PluginContentDigest("3" * 64),
                    root=tmp_path,
                ),
            )
        }
    )
    different = first.model_copy(
        update={
            "binding": first.binding.model_copy(
                update={
                    "package": first_package.model_copy(
                        update={"content_digest": PluginContentDigest("4" * 64)}
                    )
                }
            ),
            "abi_identity": shared_identity,
        }
    )
    registry = PluginRegistry()
    registry.register_tool_surface(
        PluginToolSurfaceDocument(handles=(first,)), owner="first"
    )
    with pytest.raises(ValueError, match="conflicting bindings"):
        registry.register_tool_surface(
            PluginToolSurfaceDocument(handles=(different,)), owner="second"
        )
    assert registry.iter_handle_classes() == (first,)
