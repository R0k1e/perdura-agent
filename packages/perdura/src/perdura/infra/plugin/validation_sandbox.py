"""One isolated Plugin admission run producing findings and inert declarations."""

from __future__ import annotations

import inspect
import multiprocessing
import time
import traceback
from collections.abc import Iterator
from enum import StrEnum
from multiprocessing.connection import Connection
from multiprocessing.connection import wait as wait_for_connections
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import Protocol, runtime_checkable

import psutil
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.abi.plugin.declarations import (
    PluginUiSurfaceDeclaration,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.abi.plugin.port import validate_ui_port_references
from perdura.abi.plugin.sandbox_bindings import (
    CallableBindingSpec,
    ClassBindingSpec,
    ToolClassSpec,
)
from perdura.abi.tool.definition import Tool
from perdura.app.plugin_host.declaration_document import PluginDeclarationCollector
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.tool_contract_binder import (
    handle_class_spec,
    validated_tool_class_spec,
)
from perdura.app.plugin_host.validation.model import (
    PluginValidationResult,
    Remediation,
    RuleId,
    RuleSeverity,
    ValidationTarget,
    Violation,
)
from perdura.infra.plugin.message_declarations import capture_message_declarations
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.primitive.identities import PluginContentDigest, PluginName
from pydantic import BaseModel, ValidationError

# A validation child is waited for by its own CPU progress, not by a wall
# clock: a cold import on a contended machine runs slowly but keeps using CPU.
# It is refused when it has used no CPU for the stall window -- blocked,
# sleeping or deadlocked -- or once a phase has spent the CPU budget.
_STALL_WINDOW_S = 30.0
_CPU_BUDGET_S = 120.0
_PROGRESS_POLL_S = 0.5
_REAP_GRACE_S = 5.0


class _WorkerPhase(StrEnum):
    READY = "ready"


def run_sandbox_checks(
    target: ValidationTarget,
    manifest: PluginManifest,
    *,
    content_digest: PluginContentDigest,
) -> PluginValidationResult:
    """Validate and capture declarations after a distinct bounded child startup."""
    allowed = (
        None
        if target.allowed_surfaces is None
        else tuple(sorted(target.allowed_surfaces))
    )
    # A clean interpreter and anonymous pipes avoid a forkserver's TMPDIR-bound
    # Unix socket without inheriting the Host's threads or event loop.
    mp_context = multiprocessing.get_context("spawn")
    ready_reader, ready_sender = mp_context.Pipe(duplex=False)
    result_reader, result_sender = mp_context.Pipe(duplex=False)
    process: BaseProcess = mp_context.Process(
        target=_sandbox_worker,
        args=(
            str(target.plugin_dir),
            manifest,
            content_digest,
            allowed,
            tuple(sorted(target.existing_tools)),
            ready_sender,
            result_sender,
        ),
    )
    try:
        process.start()
        ready_sender.close()
        result_sender.close()
        ready_readable, startup_stop = _wait_while_working(ready_reader, process)
        if startup_stop is not None:
            return PluginValidationResult(
                violations=(
                    _startup_timeout_violation(manifest.entrypoint, startup_stop),
                )
            )
        if not ready_readable:
            return PluginValidationResult(
                violations=(
                    _transport_violation(
                        str(manifest.entrypoint),
                        "child exited before acknowledging readiness",
                    ),
                )
            )
        ready: object = ready_reader.recv()
        if ready != _WorkerPhase.READY:
            return PluginValidationResult(
                violations=(
                    _transport_violation(
                        str(manifest.entrypoint), "child did not acknowledge readiness"
                    ),
                )
            )
        result_readable, register_stop = _wait_while_working(result_reader, process)
        if register_stop is not None:
            return PluginValidationResult(
                violations=(
                    _timeout_violation(str(manifest.entrypoint), register_stop),
                )
            )
        if not result_readable:
            return PluginValidationResult(
                violations=(
                    _transport_violation(
                        str(manifest.entrypoint),
                        "child exited without a validation result",
                    ),
                )
            )
        payload: object = result_reader.recv()
        if not isinstance(payload, str):
            return PluginValidationResult(
                violations=(
                    _transport_violation(
                        str(manifest.entrypoint), "child returned a non-JSON result"
                    ),
                )
            )
        return PluginValidationResult.model_validate_json(payload)
    except (EOFError, OSError, ValidationError) as exc:
        return PluginValidationResult(
            violations=(
                _transport_violation(
                    str(manifest.entrypoint),
                    str(exc)
                    or "child exited without completing the validation protocol",
                ),
            )
        )
    finally:
        if process.pid is not None:
            _reap(process)
        else:
            process.close()
        ready_reader.close()
        ready_sender.close()
        result_reader.close()
        result_sender.close()


def _cpu_seconds(child: psutil.Process) -> float | None:
    """The CPU the child has used so far, or None once it is gone."""
    try:
        times = child.cpu_times()
    except psutil.NoSuchProcess:
        return None
    return times.user + times.system


def _wait_while_working(
    reader: Connection, process: BaseProcess
) -> tuple[bool, str | None]:
    """Wait for the reader or the child's exit while the child keeps using CPU.

    Returns whether the reader became readable, and why the wait stopped
    without it: no CPU used for the stall window, or the phase's CPU budget
    spent. Neither, with an unreadable reader, means the child exited.
    """
    if process.pid is None:
        raise RuntimeError("validation child has no process id")
    child = psutil.Process(process.pid)
    started = _cpu_seconds(child)
    used = started
    moved_at = time.monotonic()
    while True:
        ready = wait_for_connections(
            (reader, process.sentinel), timeout=_PROGRESS_POLL_S
        )
        if ready:
            return reader in ready, None
        current = _cpu_seconds(child)
        if current is None or started is None or used is None:
            # Exited between two polls: its sentinel answers the next wait.
            continue
        now = time.monotonic()
        if current - started >= _CPU_BUDGET_S:
            return False, f"used its {_CPU_BUDGET_S:g} CPU seconds"
        if current > used:
            used = current
            moved_at = now
        elif now - moved_at >= _STALL_WINDOW_S:
            return False, f"used no CPU for {_STALL_WINDOW_S:g}s"


def _reap(process: BaseProcess) -> None:
    """Join the acquired child, escalating when it ignores termination."""
    process.join(timeout=_REAP_GRACE_S)
    if process.is_alive():
        process.terminate()
        process.join(timeout=_REAP_GRACE_S)
    if process.is_alive():
        process.kill()
        process.join(timeout=_REAP_GRACE_S)
    if not process.is_alive():
        process.close()


def _sandbox_worker(
    plugin_dir: str,
    manifest: PluginManifest,
    content_digest: PluginContentDigest,
    allowed: tuple[str, ...] | None,
    existing_tools: tuple[str, ...],
    ready_sender: Connection,
    result_sender: Connection,
) -> None:
    ready_sender.send(_WorkerPhase.READY)
    ready_sender.close()
    try:
        result = _collect_declarations(
            plugin_dir, manifest, content_digest, allowed, existing_tools
        )
        payload = result.model_dump_json()
    except BaseException as exc:
        result = PluginValidationResult(
            violations=(_register_failure(exc, plugin_dir),)
        )
        payload = result.model_dump_json()
    result_sender.send(payload)
    result_sender.close()


def _collect_declarations(
    plugin_dir: str,
    manifest: PluginManifest,
    content_digest: PluginContentDigest,
    allowed: tuple[str, ...] | None,
    existing_tools: tuple[str, ...],
) -> PluginValidationResult:
    package = PluginModulePackage(
        name=PluginName(manifest.name),
        content_digest=content_digest,
        root=Path(plugin_dir),
    )
    entrypoint = manifest.entrypoint
    module = None
    if entrypoint is not None:
        module_name, function_name = entrypoint.split(":", 1)
        module = PLUGIN_MODULE_LOADER.load_module(package, module_name)
    collector = PluginDeclarationCollector(
        content_digest=content_digest,
        plugin_name=manifest.name,
        package=package,
        registration_module=module,
    )
    if module is not None:
        register = getattr(module, function_name, None)
        if not callable(register):
            return PluginValidationResult(
                violations=(_not_callable(module_name, function_name),)
            )
        register(collector)
    if manifest.ui is not None:
        collector.declare_ui_surface(PluginUiSurfaceDeclaration(view=manifest.ui))
    definitions = ()
    presentations = ()
    if manifest.definitions:
        definitions, presentations = capture_message_declarations(
            package,
            module="dev.perdura/plugin.py",
            scope=MessageScope.CONTEXT,
        )
        expected = tuple(
            (definition.name, definition.schema_version)
            for definition in manifest.definitions
        )
        actual = tuple(
            (definition.name, definition.schema_version) for definition in definitions
        )
        if actual != expected:
            raise ValueError(
                f"Message definitions differ from manifest refs: expected={expected!r} actual={actual!r}"
            )
    document = collector.document(
        message_definitions=definitions, message_presentations=presentations
    )
    violations: list[Violation] = []
    provided = document.provided_surfaces()
    if allowed is not None:
        for surface in sorted(provided.difference(allowed)):
            violations.append(_not_allowed(surface))
    registry = PluginRegistry()
    try:
        for declaration in document.tools:
            for handle in declaration.handles:
                registry.register_handle_spec(
                    handle, owner=manifest.name, declaring_module=declaration.module
                )
            for tool in declaration.tools:
                registry.register_tool_spec(
                    tool, owner=manifest.name, module=declaration.module
                )
        registry.validate_contract_references()
    except (ValueError, TypeError) as exc:
        violations.append(_dangling_reference(exc, plugin_dir))
    if manifest.ui is not None:
        try:
            validate_ui_port_references(
                name=manifest.name,
                requires_host_bridge=manifest.ui.requires_host_bridge,
                requested_ports=manifest.ui.ports,
                declared_ports=tuple(
                    port for declaration in document.ports for port in declaration.ports
                ),
            )
        except ValueError as exc:
            violations.append(_ui_ports_failure(exc))
    for tool_name in sorted(
        frozenset(
            spec.qualified_name for spec in registry.iter_tool_specs()
        ).intersection(existing_tools)
    ):
        violations.append(_tool_conflict(tool_name))
    for reference in _references(document):
        try:
            resolved = PLUGIN_MODULE_LOADER.resolve(package, reference)
            if not callable(resolved):
                raise ValueError(
                    f"Plugin reference is not callable: {reference.as_string()!r}"
                )
        except (ImportError, AttributeError, ValueError) as exc:
            violations.append(
                _declaration_invalid(
                    ValueError(f"Plugin reference {reference.as_string()!r}: {exc}"),
                    plugin_dir,
                )
            )
    try:
        _validate_document_contracts(document, package)
        _validate_module_factories(document, package)
    except (ValueError, TypeError, ImportError, AttributeError) as exc:
        violations.append(_dangling_reference(exc, plugin_dir))
    passive = manifest.ui is not None or bool(
        manifest.config.required or manifest.config.optional
    )
    if not provided and not passive and entrypoint is not None:
        violations.append(_no_surface(manifest.name))
    return PluginValidationResult(
        violations=tuple(violations),
        declarations=None
        if any(item.severity is RuleSeverity.ERROR for item in violations)
        else document,
    )


def _validate_document_contracts(
    document: PluginDeclarationDocument, package: PluginModulePackage
) -> None:
    expected = PluginDeclarationCollector(
        content_digest=package.content_digest, plugin_name=package.name, package=package
    )
    for surface in document.tools:
        tools = []
        handles = []
        for declaration in surface.tools:
            implementation = PLUGIN_MODULE_LOADER.resolve(
                package,
                PluginCallableReference(
                    module=declaration.module, attribute=declaration.cls
                ),
            )
            if not isinstance(implementation, type) or not issubclass(
                implementation, Tool
            ):
                raise TypeError(
                    f"Tool binding {declaration.module}:{declaration.cls} must resolve to a Tool class"
                )
            actual = validated_tool_class_spec(implementation, module=surface.module)
            tools.append(
                declaration.model_copy(
                    update={
                        "contract": actual.contract,
                        "is_async": actual.is_async,
                        "pass_context": actual.pass_context,
                    }
                )
            )
        for declaration in surface.handles:
            binding = declaration.binding
            implementation = PLUGIN_MODULE_LOADER.resolve(
                package,
                PluginCallableReference(module=binding.module, attribute=binding.cls),
            )
            if not isinstance(implementation, type):
                raise TypeError(
                    f"Handle binding {binding.module}:{binding.cls} must resolve to a class"
                )
            actual_handle = handle_class_spec(implementation)
            handles.append(
                declaration.model_copy(
                    update={
                        "contract": actual_handle.contract,
                        "abi_identity": actual_handle.abi_identity,
                    }
                )
            )
        expected.declare_tool_surface(
            surface.model_copy(
                update={"tools": tuple(tools), "handles": tuple(handles)}
            )
        )
    validated = expected.document()
    if validated.tools != document.tools:
        raise ValueError(
            "Tool or Handle declaration metadata disagrees with its implementation contract"
        )


class _ModuleSurfaceValidationCtx:
    def __init__(self, *, module_name: str, owner: str) -> None:
        self.task_id = f"admission-validation:{owner}:{module_name}"

    async def sys_call(self, op: str, args: dict[str, object] | None = None) -> object:
        raise RuntimeError(
            f"Module surface validation cannot execute syscalls: op={op!r} args={args!r}"
        )


@runtime_checkable
class _ModuleHandleFactory(Protocol):
    def __call__(self, ctx: _ModuleSurfaceValidationCtx, /) -> object: ...


def _validate_module_factories(
    document: PluginDeclarationDocument, package: PluginModulePackage
) -> None:
    handle_methods = {
        f"{handle.contract.handle_type}.{method.name}"
        for surface in document.tools
        for handle in surface.handles
        for method in handle.contract.methods
    }
    for surface in document.tools:
        for declaration in surface.module_handle_factories:
            factory = PLUGIN_MODULE_LOADER.resolve(
                package,
                PluginCallableReference(
                    module=declaration.factory.module,
                    attribute=declaration.factory.callable,
                ),
            )
            if not isinstance(factory, _ModuleHandleFactory):
                raise ValueError(
                    f"Module factory {declaration.module_name!r} is not callable"
                )
            value = factory(
                _ModuleSurfaceValidationCtx(
                    module_name=declaration.module_name, owner=package.name
                )
            )
            _validate_module_namespace_value(
                value,
                path=declaration.module_name,
                handle_methods=handle_methods,
                seen=set(),
            )


def _validate_module_namespace_value(
    value: object, *, path: str, handle_methods: set[str], seen: set[int]
) -> None:
    if isinstance(value, Tool) or (isinstance(value, type) and issubclass(value, Tool)):
        return
    if callable(value):
        qualname = getattr(value, "__qualname__", "")
        if not inspect.isclass(value) and qualname in handle_methods:
            return
        raise ValueError(
            f"Public callable at {path!r} must be a registered Tool or Handle method"
        )
    if value is None or isinstance(
        value,
        (
            bool,
            int,
            float,
            complex,
            str,
            bytes,
            tuple,
            list,
            dict,
            set,
            frozenset,
            Path,
        ),
    ):
        return
    if id(value) in seen:
        return
    seen.add(id(value))
    for name in sorted(name for name in dir(value) if not name.startswith("_")):
        _validate_module_namespace_value(
            getattr(value, name),
            path=f"{path}.{name}",
            handle_methods=handle_methods,
            seen=seen,
        )


def _references(value: object) -> Iterator[PluginCallableReference]:
    if isinstance(value, PluginCallableReference):
        yield value
    elif isinstance(value, (ClassBindingSpec, ToolClassSpec)):
        yield PluginCallableReference(module=value.module, attribute=value.cls)
        for field in type(value).model_fields:
            if field not in {"module", "cls"}:
                yield from _references(getattr(value, field))
    elif isinstance(value, CallableBindingSpec):
        yield PluginCallableReference(module=value.module, attribute=value.callable)
    elif isinstance(value, BaseModel):
        for field in type(value).model_fields:
            yield from _references(getattr(value, field))
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from _references(item)


def _startup_timeout_violation(entrypoint: str | None, stop: str) -> Violation:
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.SURFACE_REGISTER_RAISED,
        remediation=Remediation(
            problem=f"Validation child for {entrypoint!r} did not become ready: it {stop}",
            fix="Inspect child interpreter startup and process availability before retrying validation",
            location=str(entrypoint),
        ),
    )


def _plugin_location(exc: BaseException, plugin_dir: str) -> str:
    frames = traceback.extract_tb(exc.__traceback__)
    for frame in reversed(frames):
        if frame.filename.startswith(plugin_dir):
            return f"{frame.filename}:{frame.lineno}"
    if frames:
        last = frames[-1]
        return f"{last.filename}:{last.lineno}"
    return "register"


def _register_failure(exc: BaseException, plugin_dir: str) -> Violation:
    if isinstance(exc, ValidationError):
        return _declaration_invalid(exc, plugin_dir)
    return _register_raised(exc, plugin_dir)


def _register_raised(exc: BaseException, plugin_dir: str) -> Violation:
    location = _plugin_location(exc, plugin_dir)
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.SURFACE_REGISTER_RAISED,
        remediation=Remediation(
            problem=(f"register() raised {type(exc).__name__}: {exc} at {location}"),
            fix=(
                f"Handle the {type(exc).__name__} condition at {location} so "
                "register(ctx) completes"
            ),
            location=location,
        ),
    )


def _declaration_invalid(exc: BaseException, plugin_dir: str) -> Violation:
    location = _plugin_location(exc, plugin_dir)
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.SURFACE_DECLARATION_INVALID,
        remediation=Remediation(
            problem=(
                f"a surface declaration failed schema validation at {location}: {exc}"
            ),
            fix=f"Correct the invalid declaration field at {location}",
            location=location,
        ),
    )


def _not_callable(module_name: str, function_name: str) -> Violation:
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.SURFACE_ENTRYPOINT_NOT_CALLABLE,
        remediation=Remediation(
            problem=(
                f"entrypoint {module_name}:{function_name} resolves to a "
                "non-callable attribute"
            ),
            fix=(
                f"Make {function_name} a 'def {function_name}(ctx)' function in "
                f"{module_name}"
            ),
            location=f"{module_name}:{function_name}",
        ),
    )


def _not_allowed(surface_name: str) -> Violation:
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.SURFACE_NOT_ALLOWED,
        remediation=Remediation(
            problem=(
                f"plugin declares the {surface_name!r} surface, which is outside "
                "its allowed-surfaces grant"
            ),
            fix=(
                f"Remove the {surface_name!r} surface declaration, or request a "
                "grant that permits it"
            ),
            location=f"register:{surface_name}",
        ),
    )


def _dangling_reference(exc: BaseException, plugin_dir: str) -> Violation:
    location = _plugin_location(exc, plugin_dir)
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.CONTRACT_DANGLING_REF,
        remediation=Remediation(
            problem=f"unresolved cross-handle contract reference: {exc}",
            fix=("Register the referenced handle/tool, or remove the reference to it"),
            location=location,
        ),
    )


def _ui_ports_failure(exc: ValueError) -> Violation:
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.CONTRACT_UI_PORTS,
        remediation=Remediation(
            problem=str(exc),
            fix=(
                "Declare every HOST_BRIDGE_TOKEN backend port and only those "
                "declared ports in plugin.json:extensions.dev.perdura.ui.ports"
            ),
            location="plugin.json:extensions.dev.perdura.ui.ports",
        ),
    )


def _tool_conflict(tool_name: str) -> Violation:
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.ENABLE_TOOL_CONFLICT,
        remediation=Remediation(
            problem=(
                f"tool {tool_name!r} is already registered by another enabled "
                "plugin; enabling this plugin would collide"
            ),
            fix=(
                f"Rename the tool so {tool_name!r} is unique, or disable the "
                "plugin that already owns that name"
            ),
            location=f"register:{tool_name}",
        ),
    )


def _no_surface(plugin_name: str) -> Violation:
    return Violation(
        severity=RuleSeverity.WARNING,
        rule_id=RuleId.ENABLE_NO_SURFACE,
        remediation=Remediation(
            problem=(
                f"plugin {plugin_name!r} register() completed but contributed no "
                "surface (no tool, gateway, hook, provider, etc.)"
            ),
            fix=(
                "Declare at least one surface in register(), or remove the plugin "
                "if it is intentionally empty"
            ),
            location="register",
        ),
    )


def _timeout_violation(entrypoint: str, stop: str) -> Violation:
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.SURFACE_REGISTER_RAISED,
        remediation=Remediation(
            problem=(
                f"register() for entrypoint {entrypoint!r} did not complete: it {stop}"
            ),
            fix="Make register(ctx) return promptly without blocking I/O or waits",
            location=entrypoint,
        ),
    )


def _transport_violation(entrypoint: str, detail: str) -> Violation:
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.SURFACE_REGISTER_RAISED,
        remediation=Remediation(
            problem=(
                f"sandbox evaluation of entrypoint {entrypoint!r} failed: {detail}"
            ),
            fix="Ensure the entrypoint module imports and registers cleanly",
            location=entrypoint,
        ),
    )


__all__ = ["run_sandbox_checks"]
