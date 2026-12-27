from __future__ import annotations

from unittest.mock import Mock

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.syscall import SyscallName, SyscallRequest
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    kernel_op,
)
from perdura.abi.plugin.ownership import (
    INSTANCE_CONTRIBUTION_OWNER,
    OwnerScopeKind,
    PluginContributionOwner,
)
from perdura.abi.plugin.resource_driver import HeldResource
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import ContextId

_CONTEXT_SCOPE: PluginContributionOwner = (OwnerScopeKind.CONTEXT, "context-1")
_INSTANCE_OWNER = "instance:instance:package:1.0.0"
_CONTEXT_OWNER = "context:context-1:package:2.0.0"


async def _first_provider(
    _arguments: dict[str, object],
    _context: StepKernelCtx,
) -> str:
    return "first"


async def _second_provider(
    _arguments: dict[str, object],
    _context: StepKernelCtx,
) -> str:
    return "second"


def _below_instance_op(
    name: str,
    provider: object = _first_provider,
) -> KernelOperationRegistration:
    """One operation a Context-scoped registrar may contribute."""

    return kernel_op(
        name,
        provider,  # type: ignore[arg-type]
        module="package",
        ceiling=SyscallCeiling.INLINE,
    )


class _Registrar:
    def __init__(self, ops: tuple[KernelOperationRegistration, ...]) -> None:
        self._ops = ops

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return self._ops

    async def shutdown(self) -> None:
        return None


class _PluginUiResolver:
    async def resolve(self, **_kwargs: object) -> object:
        raise AssertionError("the registry only binds this resolver")


class _BrowserDashboardRegistrar:
    resource_type = "browser"

    def __init__(self) -> None:
        self.resolvers: list[object] = []

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return (
            kernel_op(
                "browser.create",
                _first_provider,
                ceiling=SyscallCeiling.INLINE,
            ),
        )

    async def shutdown(self) -> None:
        return None

    def bind_plugin_ui(self, resolver: object) -> None:
        self.resolvers.append(resolver)

    async def open(self, *_args: object) -> object:
        raise AssertionError("not used")

    async def read(self, *_args: object) -> object:
        raise AssertionError("not used")

    async def write(self, *_args: object) -> object:
        raise AssertionError("not used")

    async def close(self, *_args: object) -> None:
        raise AssertionError("not used")


class _RecordingDispatcher(VFSDispatcher):
    """A dispatcher that keeps what the registry handed it, in order."""

    def __init__(self) -> None:
        super().__init__()
        self.registered: list[KernelOperationRegistration] = []

    def register_kernel_ops(
        self,
        ops: tuple[KernelOperationRegistration, ...],
        *,
        owner: PluginContributionOwner,
    ) -> None:
        super().register_kernel_ops(ops, owner=owner)
        self.registered.extend(ops)


def test_execution_registrar_collision_is_atomic() -> None:
    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        kernel_op(
            "owned",
            _first_provider,
            ceiling=SyscallCeiling.INLINE,
        ),
        owner=INSTANCE_CONTRIBUTION_OWNER,
    )
    registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    registrar = _Registrar(
        (
            kernel_op(
                "new",
                _second_provider,
                ceiling=SyscallCeiling.INLINE,
            ),
            kernel_op(
                "owned",
                _second_provider,
                ceiling=SyscallCeiling.INLINE,
            ),
        )
    )

    with pytest.raises(ValueError, match="already registered"):
        registry.install_execution_registrar(
            registrar,
            owner=_INSTANCE_OWNER,
            scope=INSTANCE_CONTRIBUTION_OWNER,
        )

    assert dispatcher.has_provider("owned", owner=INSTANCE_CONTRIBUTION_OWNER)
    assert not dispatcher.has_provider("new", owner=INSTANCE_CONTRIBUTION_OWNER)


def test_an_installation_requires_the_registration_owner() -> None:
    registry = RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None)

    with pytest.raises(ValueError, match="owner must be non-empty"):
        registry.install_execution_registrar(
            _Registrar(
                (
                    kernel_op(
                        "named",
                        _first_provider,
                        ceiling=SyscallCeiling.INLINE,
                    ),
                )
            ),
            owner="   ",
            scope=INSTANCE_CONTRIBUTION_OWNER,
        )


@pytest.mark.parametrize(
    ("case_value_1",),
    [
        pytest.param(
            "unrefusable",
            id="a_context_contribution_registers_without_an_operation_annotation",
        ),
        pytest.param(
            "work.create",
            id="context_operation_discovery_does_not_imply_invocation_permission",
        ),
    ],
)
def test_a_context_contribution_registers_without_an_operation_annotation(
    case_value_1: str,
) -> None:
    dispatcher = VFSDispatcher()
    registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    registry.install_execution_registrar(
        _Registrar(
            (
                kernel_op(
                    case_value_1,
                    _first_provider,
                    ceiling=SyscallCeiling.INLINE,
                ),
            )
        ),
        owner=_CONTEXT_OWNER,
        scope=_CONTEXT_SCOPE,
    )
    assert dispatcher.has_provider(case_value_1, owner=_CONTEXT_SCOPE)


@pytest.mark.anyio
async def test_registration_without_preparation_cannot_execute_a_memory_effect() -> (
    None
):
    dispatcher = VFSDispatcher()
    registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    registry.install_execution_registrar(
        _Registrar(
            (
                kernel_op(
                    "memory.write_entry",
                    _first_provider,
                    ceiling=SyscallCeiling.INLINE,
                ),
            )
        ),
        owner=_CONTEXT_OWNER,
        scope=_CONTEXT_SCOPE,
    )
    context = Mock(spec=StepKernelCtx)
    context.context_lineage = (ContextId("context-1"),)
    with pytest.raises(ValueError, match="no typed effect preparation"):
        await dispatcher.dispatch(
            SyscallRequest(
                name=SyscallName("memory.write_entry"),
                arguments={},
                result_authority=MessageAuthority.RUNTIME,
            ),
            context,
        )
    context.require_permissions.assert_not_called()


def test_instance_scope_keeps_its_deliberately_ungated_operations() -> None:
    """At instance scope an ungated operation is a reviewed decision.

    The built-in providers reach the dispatcher this way, and several of their
    operations are ungated on purpose — `request_approval` is the mechanism for
    asking, and gating it would make asking require permission.
    """

    dispatcher = VFSDispatcher()
    registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)

    registry.install_execution_registrar(
        _Registrar(
            (
                kernel_op(
                    "ungated",
                    _first_provider,
                    ceiling=SyscallCeiling.INLINE,
                ),
            )
        ),
        owner=_INSTANCE_OWNER,
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )

    assert dispatcher.has_provider("ungated", owner=INSTANCE_CONTRIBUTION_OWNER)


def test_a_second_scope_may_contribute_the_same_operation_name() -> None:
    dispatcher = VFSDispatcher()
    registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)

    registry.install_execution_registrar(
        _Registrar(
            (
                kernel_op(
                    "shared",
                    _first_provider,
                    ceiling=SyscallCeiling.INLINE,
                ),
            )
        ),
        owner=_INSTANCE_OWNER,
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )
    registry.install_execution_registrar(
        _Registrar((_below_instance_op("shared", _second_provider),)),
        owner=_CONTEXT_OWNER,
        scope=_CONTEXT_SCOPE,
    )

    assert dispatcher.has_provider("shared", owner=INSTANCE_CONTRIBUTION_OWNER)
    assert dispatcher.has_provider("shared", owner=_CONTEXT_SCOPE)


def test_execution_registrar_rejects_duplicate_names_without_partial_install() -> None:
    dispatcher = VFSDispatcher()
    registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    registrar = _Registrar(
        (
            kernel_op(
                "duplicate",
                _first_provider,
                ceiling=SyscallCeiling.INLINE,
            ),
            kernel_op(
                "duplicate",
                _second_provider,
                ceiling=SyscallCeiling.INLINE,
            ),
        )
    )

    with pytest.raises(ValueError, match="duplicate"):
        registry.install_execution_registrar(
            registrar,
            owner=_INSTANCE_OWNER,
            scope=INSTANCE_CONTRIBUTION_OWNER,
        )

    assert not dispatcher.has_provider("duplicate", owner=INSTANCE_CONTRIBUTION_OWNER)


def test_release_owner_removes_only_that_owners_operations() -> None:
    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        kernel_op(
            "core",
            _first_provider,
            ceiling=SyscallCeiling.INLINE,
        ),
        owner=INSTANCE_CONTRIBUTION_OWNER,
    )
    registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    registry.install_execution_registrar(
        _Registrar(
            (
                kernel_op(
                    "plugin.first",
                    _first_provider,
                    ceiling=SyscallCeiling.INLINE,
                ),
                kernel_op(
                    "plugin.second",
                    _second_provider,
                    ceiling=SyscallCeiling.INLINE,
                ),
            )
        ),
        owner=_INSTANCE_OWNER,
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )

    registry.release_owner(_INSTANCE_OWNER)

    assert dispatcher.has_provider("core", owner=INSTANCE_CONTRIBUTION_OWNER)
    assert not dispatcher.has_provider(
        "plugin.first", owner=INSTANCE_CONTRIBUTION_OWNER
    )
    assert not dispatcher.has_provider(
        "plugin.second", owner=INSTANCE_CONTRIBUTION_OWNER
    )


def test_release_owner_leaves_the_same_operation_name_of_another_scope() -> None:
    dispatcher = VFSDispatcher()
    registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    registry.install_execution_registrar(
        _Registrar(
            (
                kernel_op(
                    "shared",
                    _first_provider,
                    ceiling=SyscallCeiling.INLINE,
                ),
            )
        ),
        owner=_INSTANCE_OWNER,
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )
    registry.install_execution_registrar(
        _Registrar((_below_instance_op("shared", _second_provider),)),
        owner=_CONTEXT_OWNER,
        scope=_CONTEXT_SCOPE,
    )

    registry.release_owner(_CONTEXT_OWNER)

    assert dispatcher.has_provider("shared", owner=INSTANCE_CONTRIBUTION_OWNER)
    assert not dispatcher.has_provider("shared", owner=_CONTEXT_SCOPE)


def test_release_owner_frees_the_scope_for_the_next_version() -> None:
    dispatcher = VFSDispatcher()
    registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    registry.install_execution_registrar(
        _Registrar((_below_instance_op("shared"),)),
        owner="context:context-1:package:1.0.0",
        scope=_CONTEXT_SCOPE,
    )

    registry.release_owner("context:context-1:package:1.0.0")
    registry.install_execution_registrar(
        _Registrar((_below_instance_op("shared", _second_provider),)),
        owner=_CONTEXT_OWNER,
        scope=_CONTEXT_SCOPE,
    )

    assert dispatcher.has_provider("shared", owner=_CONTEXT_SCOPE)


def test_require_execution_registrar_resolves_within_one_scope() -> None:
    dispatcher = VFSDispatcher()
    registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    instance_registrar = _Registrar(
        (
            kernel_op(
                "shared",
                _first_provider,
                ceiling=SyscallCeiling.INLINE,
            ),
        )
    )
    context_registrar = _Registrar((_below_instance_op("shared", _second_provider),))

    registry.install_execution_registrar(
        instance_registrar,
        owner=_INSTANCE_OWNER,
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )
    registry.install_execution_registrar(
        context_registrar,
        owner=_CONTEXT_OWNER,
        scope=_CONTEXT_SCOPE,
    )

    assert (
        registry.require_execution_registrar(
            "shared", scope=INSTANCE_CONTRIBUTION_OWNER
        )
        is instance_registrar
    )
    assert (
        registry.require_execution_registrar("shared", scope=_CONTEXT_SCOPE)
        is context_registrar
    )


def test_plugin_ui_resolver_binds_current_browser_driver_once() -> None:
    dispatcher = VFSDispatcher()
    browser_driver = _BrowserDashboardRegistrar()
    resolver = _PluginUiResolver()
    registry = RuntimeDriverRegistry(dispatcher, browser_driver=browser_driver)

    registry.bind_plugin_ui_resolver(resolver)  # type: ignore[arg-type]
    registry.install_execution_registrar(
        browser_driver,  # type: ignore[arg-type]
        owner=_INSTANCE_OWNER,
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )

    assert browser_driver.resolvers == [resolver]


def test_plugin_ui_resolver_binds_future_browser_driver_once() -> None:
    dispatcher = VFSDispatcher()
    browser_driver = _BrowserDashboardRegistrar()
    resolver = _PluginUiResolver()
    registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)

    registry.bind_plugin_ui_resolver(resolver)  # type: ignore[arg-type]
    registry.install_execution_registrar(
        browser_driver,  # type: ignore[arg-type]
        owner=_INSTANCE_OWNER,
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )

    assert browser_driver.resolvers == [resolver]


def test_a_declaration_scopes_an_operation_that_states_no_module() -> None:
    """A declaration supplies only missing registration modules."""

    dispatcher = _RecordingDispatcher()
    registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    registry.install_execution_registrar(
        _Registrar(
            (
                kernel_op(
                    "email.send",
                    _first_provider,
                    ceiling=SyscallCeiling.INLINE,
                ),
                kernel_op(
                    "work.create",
                    _second_provider,
                    module="work",
                    ceiling=SyscallCeiling.INLINE,
                ),
            )
        ),
        owner=_INSTANCE_OWNER,
        scope=INSTANCE_CONTRIBUTION_OWNER,
        module="comms.email",
    )

    scoped = {
        registration.name: registration.module for registration in dispatcher.registered
    }

    assert scoped == {"email.send": "comms.email", "work.create": "work"}


def test_a_registrar_without_asynchronous_shutdown_publishes_no_operations() -> None:
    """Publication waits until the driver can be stopped."""

    dispatcher = _RecordingDispatcher()
    registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)

    class _NoShutdown:
        def ops(self) -> tuple[KernelOperationRegistration, ...]:
            return (_below_instance_op("package.touch"),)

    registrar = _NoShutdown()

    with pytest.raises(ValueError, match="asynchronous shutdown"):
        registry.install_execution_registrar(
            registrar,
            owner=_CONTEXT_OWNER,
            scope=_CONTEXT_SCOPE,
            module="package",
        )

    assert dispatcher.registered == []
    assert registry.release_owner(_CONTEXT_OWNER) is None


@pytest.mark.anyio
async def test_one_stuck_driver_does_not_skip_the_drivers_after_it() -> None:
    """A timed-out driver release still lets the next driver release."""

    class _Driver:
        def __init__(self, name: str, *, stuck: bool) -> None:
            self._name = name
            self._stuck = stuck
            self.released = False

        def ops(self) -> tuple[KernelOperationRegistration, ...]:
            return (_below_instance_op(f"package.{self._name}"),)

        async def shutdown(self) -> None:
            return None

        async def open_context(self, context_id: ContextId) -> None:
            del context_id

        async def release_context(self, context_id: ContextId) -> None:
            del context_id
            self.released = True
            if self._stuck:
                await anyio.sleep_forever()

    stuck = _Driver("stuck", stuck=True)
    healthy = _Driver("healthy", stuck=False)
    registry = RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None)
    for driver, owner in ((stuck, "context:stuck"), (healthy, "context:healthy")):
        registry.install_execution_registrar(
            driver,
            owner=owner,
            scope=_CONTEXT_SCOPE,
            module="package",
        )

    with (
        anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS),
        pytest.raises(RuntimeError, match="one or more registrars"),
    ):
        await registry.release_context(
            ContextId("context-1"),
            allowance=lambda: 0.05,
        )

    assert stuck.released
    assert healthy.released


class _SessionRegistrar(_Registrar):
    """A driver that holds one session of one Context."""

    held_handle_types = frozenset({"named_session"})

    def __init__(self, owner: ContextId) -> None:
        super().__init__((_below_instance_op("named"),))
        self._owner = owner
        self._sessions = [
            HeldResource(handle_type="named_session", identity=(("id", name),))
            for name in ("refuses", "closes")
        ]

    def holds(self, _identity: object, *, context_id: ContextId) -> bool:
        return context_id == self._owner

    def recorded_end(self, _identity: object, *, context_id: ContextId) -> None:
        return None

    def held_by(self, *, context_id: ContextId) -> tuple[HeldResource, ...]:
        return tuple(self._sessions) if context_id == self._owner else ()

    async def release_held(
        self, resource: HeldResource, *, context_id: ContextId
    ) -> None:
        assert context_id == self._owner
        if resource.identity == (("id", "refuses"),):
            raise OSError("The session did not end")
        self._sessions.remove(resource)


@pytest.mark.anyio
async def test_a_session_that_cannot_close_does_not_keep_the_others_open() -> None:
    owner = ContextId("context-1")
    driver = _SessionRegistrar(owner)
    registry = RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None)
    registry.install_execution_registrar(
        driver, owner=_CONTEXT_OWNER, scope=_CONTEXT_SCOPE
    )
    await registry.close_sessions(ContextId("context-2"))
    assert len(driver.held_by(context_id=owner)) == 2
    await registry.close_sessions(owner)
    (left,) = driver.held_by(context_id=owner)
    assert left.identity == (("id", "refuses"),)


def test_a_registry_says_whose_sessions_its_drivers_hold() -> None:
    owner = ContextId("context-1")
    registry = RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None)
    registry.install_execution_registrar(
        _Registrar(
            (
                kernel_op(
                    "plain",
                    _first_provider,
                    ceiling=SyscallCeiling.INLINE,
                ),
            )
        ),
        owner=_INSTANCE_OWNER,
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )
    assert not registry.holds_sessions(owner)
    registry.install_execution_registrar(
        _SessionRegistrar(owner), owner=_CONTEXT_OWNER, scope=_CONTEXT_SCOPE
    )
    assert registry.holds_sessions(owner)
    assert not registry.holds_sessions(ContextId("context-2"))
