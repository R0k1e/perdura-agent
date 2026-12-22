from __future__ import annotations

import asyncio
import builtins
import difflib
import importlib
import inspect
import resource
import symtable
import threading
import warnings
from collections.abc import Callable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Protocol, TypeGuard, runtime_checkable

import greenback
from loguru import logger
from perdura.abi.execution.canonical_code import canonicalize_agent_code
from perdura.abi.execution.current_context import (
    set_sandbox_ctx as bind_sandbox_context,
)
from perdura.abi.execution.namespace import ITaskExecutionNamespace
from perdura.abi.execution.sandbox import ISandboxCtx, ToolRuntime
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.abi.plugin.sandbox_bindings import (
    BuiltinModuleSpec,
    CallableBindingSpec,
    ToolClassSpec,
    parse_builtin_module_specs,
    parse_callable_binding_spec,
)
from perdura.abi.tool.specification import ToolSpec
from perdura.abi.tool.submitted_handle import bind_declared_handle_loader
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.runtime.sandbox.blob_store import read_shm
from perdura.infra.runtime.sandbox.bootstrap_builtins import (
    Module,
    invoke_visible_tool_async,
)
from perdura.infra.runtime.sandbox.code_run_flow import (
    cancel_code_run,
    start_code_run,
)
from perdura.infra.runtime.sandbox.code_run_protocol import (
    CODE_RUN_CANCEL,
    CODE_RUN_RESULT,
    CODE_RUN_START,
)
from perdura.infra.runtime.sandbox.exec_flow import (
    emit_escaped_failure,
    exec_step_flow,
)
from perdura.infra.runtime.sandbox.exec_output import shm_put_raw_impl
from perdura.infra.runtime.sandbox.function_provenance import ToolMaps
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import (
    SandboxCtxBus,
    write_msg,
)
from perdura.infra.runtime.sandbox.zmq_heartbeat import LIVENESS_PROBE_MESSAGE_TYPE
from perdura.kernel.execution.handle_registry import (
    HANDLE_CLASS_REGISTRY,
    load_declared_handle_class,
)
from perdura.kernel.execution.namespace_generation import (
    HandleStateAssignment,
    NamespaceGenerationAvailability,
    NamespaceGenerationPayload,
    NamespacePath,
    NamespaceRestorePayload,
    NamespaceSizeContribution,
    NamespaceValueGraphUnavailableReason,
    UnavailableNamespaceValueGraph,
    load_namespace,
)
from perdura.kernel.execution.namespace_state import (
    CodeRuntimePreparation,
    StepRuntimePreparation,
)
from perdura.kernel.execution.namespace_transport import encode_generation
from perdura.kernel.execution.namespace_value_graph import (
    ValueGraphSerializationFailed,
    load_value_graph,
)

_NAMESPACE_GENERATION_PURPOSE = "namespace_generation"


if TYPE_CHECKING:
    from perdura.abi.notice.agent_context import AgentDataPlaneNamespaceObservation
    from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace


def _is_namespace_dict(
    ns: ITaskExecutionNamespace,
) -> TypeGuard[TaskExecutionNamespace]:
    return isinstance(ns, dict)


def _require_namespace_dict(ns: ITaskExecutionNamespace) -> TaskExecutionNamespace:
    if _is_namespace_dict(ns):
        return ns
    raise TypeError(
        "sandbox bootstrap expected TaskExecutionNamespace dict runtime; "
        f"got {type(ns).__name__}"
    )


def _schedule_exec_step(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    ns: ITaskExecutionNamespace,
    tool_maps: ToolMaps,
    loop: asyncio.AbstractEventLoop,
) -> None:
    current = ctx.exec_task
    if current is not None and not current.done():
        raise RuntimeError(
            "sandbox bootstrap received overlapping exec commands; "
            f"context_id={ctx.context_id!r} run_id={ctx.run_id!r} "
            f"submission_token={msg.get('submission_token')!r}"
        )
    ctx.exec_result_sent = False
    task = loop.create_task(
        greenback.with_portal_run(
            exec_step_flow, msg, _require_namespace_dict(ns), ctx, tool_maps
        ),
        name=f"sandbox-exec:{msg.get('submission_token', 'unknown')}",
    )
    ctx.exec_task = task

    def _release_exec_task(completed: asyncio.Task[None]) -> None:
        if ctx.exec_task is completed:
            ctx.exec_task = None
        if completed.cancelled():
            return
        error = completed.exception()
        if error is not None:
            if not ctx.exec_result_sent:
                raw_seq = msg.get("seq")
                emit_escaped_failure(
                    ctx, seq=raw_seq if type(raw_seq) is int else 0, error=error
                )
            logger.opt(exception=error).error(
                "[sandbox.exec] owned asyncio task failed | context_id={} | run_id={} | submission_token={} | "
                "type={} | error={}",
                ctx.context_id,
                ctx.run_id,
                msg.get("submission_token"),
                type(error).__name__,
                error,
            )

    task.add_done_callback(_release_exec_task)


def _dispatch_liveness_probe(
    _msg: dict[str, Any],
    _ctx: SandboxProcessContext,
    _ns: ITaskExecutionNamespace,
    _tool_maps: ToolMaps,
    _loop: asyncio.AbstractEventLoop,
) -> None:
    """Do nothing, by contract.

    The host asks whether this peer is still addressable by sending; libzmq
    answers, not this loop, which by construction is blocked when the question
    is worth asking. Draining the frame here must therefore have no effect and
    must never fail -- the probe is over long before it arrives.
    """


def _dispatch_syscall_result(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    _ns: ITaskExecutionNamespace,
    _tool_maps: ToolMaps,
    _loop: asyncio.AbstractEventLoop,
) -> None:
    handle_syscall_result(msg, ctx)


def _dispatch_load_tools_inline(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    ns: ITaskExecutionNamespace,
    tool_maps: ToolMaps,
    _loop: asyncio.AbstractEventLoop,
) -> None:
    handle_load_tools_inline(msg, _require_namespace_dict(ns), ctx, tool_maps)


def _dispatch_unload_tools_inline(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    ns: ITaskExecutionNamespace,
    tool_maps: ToolMaps,
    _loop: asyncio.AbstractEventLoop,
) -> None:
    handle_unload_tools_inline(msg, _require_namespace_dict(ns), ctx, tool_maps)


def _dispatch_exec_module(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    ns: ITaskExecutionNamespace,
    tool_maps: ToolMaps,
    _loop: asyncio.AbstractEventLoop,
) -> None:
    handle_exec_module(msg, _require_namespace_dict(ns), ctx, tool_maps)


def _installed_file_size_limit() -> int | None:
    """The largest object this process can create, or None when unlimited."""

    soft, _hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    return None if soft == resource.RLIM_INFINITY else int(soft)


def _largest_in_band_contributors(
    shares: Mapping[str, int], size_bytes: int, limit_bytes: int
) -> tuple[NamespaceSizeContribution, ...]:
    """The fewest largest names whose in-band bytes take the skeleton over the limit."""

    contributors: list[NamespaceSizeContribution] = []
    remaining = size_bytes
    for name, share in sorted(shares.items(), key=lambda item: (-item[1], item[0])):
        if remaining <= limit_bytes or share <= 0:
            break
        contributors.append(
            NamespaceSizeContribution(public_path=name, size_bytes=share)
        )
        remaining -= share
    return tuple(contributors)


def _unavailable_generation(
    unavailable: UnavailableNamespaceValueGraph,
    *,
    namespace: TaskExecutionNamespace,
    ctx: SandboxProcessContext,
) -> NamespaceGenerationPayload:
    return NamespaceGenerationPayload(
        availability=NamespaceGenerationAvailability.UNAVAILABLE,
        unavailable=unavailable,
        handle_bindings=namespace.handle_bindings(),
        observation=_observe_for_generation(namespace, ctx),
    )


def _observe_for_generation(
    namespace: TaskExecutionNamespace,
    ctx: SandboxProcessContext,
    content_digests: Mapping[str, str] | None = None,
) -> AgentDataPlaneNamespaceObservation:
    return namespace.observe_data_plane(
        step_id=ctx.current_step_id or ctx.last_settled_code_run,
        value_limit=int(ctx.patch["max_var_value_len"]),
        hard_limit_bytes=int(ctx.patch["variable_memory_hard_limit_bytes"]),
        top_n=int(ctx.patch["variable_memory_top_n"]),
        content_digests=content_digests,
    )


@dataclass(frozen=True, slots=True)
class _HandedOverBuffer:
    """One out-of-band buffer of a dump: its digest, its size and its segment.

    A buffer the Host already holds under the same digest is named by that
    digest alone and crosses no segment.
    """

    sha256: str
    size: int
    shm_uid: str | None

    def message(self) -> dict[str, str | int | None]:
        return {"sha256": self.sha256, "size": self.size, "shm_uid": self.shm_uid}


def _hand_over_generation(
    namespace: TaskExecutionNamespace,
    ctx: SandboxProcessContext,
    held_buffers: AbstractSet[str],
) -> tuple[str, tuple[_HandedOverBuffer, ...]]:
    """Dump the namespace and hand it over: the envelope uid and the buffers.

    ``held_buffers`` are the digests of the buffers the Host can take over
    from the generation before; a buffer with one of them crosses no segment.
    Every value-related failure is an unavailable generation, never an error
    reply: a graph that cannot be pickled outside every name, an envelope over
    the file-size limit, and a segment that cannot be created. A value that
    cannot be pickled and a buffer over the limit only omit the names that
    reach them. Segments created before a failure stay
    tracked by the Host, which releases every one the reply does not name.
    """

    limit_bytes = _installed_file_size_limit()
    try:
        durable = namespace.durable_value_graph(object_limit_bytes=limit_bytes)
    except ValueGraphSerializationFailed as failure:
        unavailable = UnavailableNamespaceValueGraph(
            reason=NamespaceValueGraphUnavailableReason.SERIALIZATION_FAILED,
            summary=f"ordinary value/function graph serialization failed: {failure}",
        )
        envelope = encode_generation(
            _unavailable_generation(unavailable, namespace=namespace, ctx=ctx)
        )
        return shm_put_raw_impl(
            ctx, envelope, purpose=_NAMESPACE_GENERATION_PURPOSE
        ), ()
    dumped = durable.dump
    envelope = encode_generation(
        NamespaceGenerationPayload(
            availability=NamespaceGenerationAvailability.AVAILABLE,
            value_graph=dumped.skeleton,
            handle_bindings=namespace.handle_bindings(durable.durable_handle_pairs),
            observation=_observe_for_generation(
                namespace, ctx, durable.content_digests
            ),
        )
    )
    if limit_bytes is not None and len(envelope) > limit_bytes:
        unavailable = UnavailableNamespaceValueGraph(
            reason=NamespaceValueGraphUnavailableReason.OVER_FILE_SIZE_LIMIT,
            summary=(
                f"the value graph's in-band part is {len(envelope)} bytes, over "
                f"the sandbox file-size limit of {limit_bytes} bytes"
            ),
            contributors=_largest_in_band_contributors(
                dumped.in_band_shares, len(envelope), limit_bytes
            ),
            limit_bytes=limit_bytes,
        )
        envelope = encode_generation(
            _unavailable_generation(unavailable, namespace=namespace, ctx=ctx)
        )
        return shm_put_raw_impl(
            ctx, envelope, purpose=_NAMESPACE_GENERATION_PURPOSE
        ), ()
    handed_over: list[_HandedOverBuffer] = []
    try:
        for buffer in dumped.buffers:
            digest = sha256(buffer.view).hexdigest()
            handed_over.append(
                _HandedOverBuffer(
                    sha256=digest,
                    size=buffer.view.nbytes,
                    shm_uid=None
                    if digest in held_buffers
                    else shm_put_raw_impl(
                        ctx, buffer.view, purpose=_NAMESPACE_GENERATION_PURPOSE
                    ),
                )
            )
        envelope_uid = shm_put_raw_impl(
            ctx, envelope, purpose=_NAMESPACE_GENERATION_PURPOSE
        )
    except OSError as error:
        failed = (
            dumped.buffers[len(handed_over)]
            if len(handed_over) < len(dumped.buffers)
            else None
        )
        unavailable = UnavailableNamespaceValueGraph(
            reason=NamespaceValueGraphUnavailableReason.TRANSPORT_FAILED,
            summary=f"a namespace segment could not be created: {error}",
            contributors=(
                ()
                if failed is None
                else (
                    NamespaceSizeContribution(
                        public_path=failed.public_path, size_bytes=failed.view.nbytes
                    ),
                )
            ),
            limit_bytes=limit_bytes,
        )
        envelope = encode_generation(
            _unavailable_generation(unavailable, namespace=namespace, ctx=ctx)
        )
        return shm_put_raw_impl(
            ctx, envelope, purpose=_NAMESPACE_GENERATION_PURPOSE
        ), ()
    return envelope_uid, tuple(handed_over)


def _dispatch_dump_current_task_namespace(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    ns: ITaskExecutionNamespace,
    _tool_maps: ToolMaps,
    _loop: asyncio.AbstractEventLoop,
) -> None:
    seq_key = msg.get("_seq")
    try:
        held_buffers = msg.get("held_buffers", [])
        if not isinstance(held_buffers, list) or not all(
            isinstance(digest, str) for digest in held_buffers
        ):
            raise TypeError(
                "dump_current_task_namespace requires held_buffers to be a list "
                "of digests"
            )
        namespace_shm_uid, buffers = _hand_over_generation(
            _require_namespace_dict(ns),
            ctx,
            frozenset(digest for digest in held_buffers if isinstance(digest, str)),
        )
        write_msg(
            ctx,
            {
                "type": "dump_current_task_namespace_ok",
                "_seq": seq_key,
                "namespace_shm_uid": namespace_shm_uid,
                "buffers": [buffer.message() for buffer in buffers],
            },
        )
    except Exception as exc:
        write_msg(
            ctx,
            {
                "type": "dump_current_task_namespace_error",
                "_seq": seq_key,
                "error": str(exc),
            },
        )


def _dispatch_restore_current_task_namespace(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    ns: ITaskExecutionNamespace,
    _tool_maps: ToolMaps,
    _loop: asyncio.AbstractEventLoop,
) -> None:
    seq_key = msg.get("_seq")
    try:
        namespace = _require_namespace_dict(ns)
        namespace_shm_uid = msg.get("namespace_shm_uid")
        if not isinstance(namespace_shm_uid, str) or namespace_shm_uid == "":
            raise ValueError(
                "restore_current_task_namespace requires namespace_shm_uid"
            )
        encoded_namespace = read_shm(namespace_shm_uid, namespace=ctx.blob_namespace)
        if not isinstance(encoded_namespace, bytes):
            raise TypeError("namespace generation SHM payload must contain bytes")
        loaded_restore = load_namespace(encoded_namespace)
        del encoded_namespace
        restore = NamespaceRestorePayload.model_validate(loaded_restore)
        # Build every Handle before any namespace write so a namespace is never
        # left holding a prefix of its Handles. The value graph places each
        # nested Handle while it loads, and a nested LOGICAL_VIEW Handle,
        # which Handle recovery drops, loads as `None` at its exact position.
        handles = namespace.build_restored_handles(restore.handles)
        if restore.value_graph is None:
            namespace.restore_durable_items({})
            placed_paths: frozenset[NamespacePath] = frozenset()
        else:
            # Each buffer is copied into memory of its own, so a restored
            # array behaves as one restored from an in-band pickle.
            restored = load_value_graph(
                restore.value_graph,
                buffers=[bytearray(buffer) for buffer in restore.value_graph_buffers],
                current_namespace=namespace,
                restored_handles=dict(handles),
            )
            namespace.restore_durable_items(restored.items)
            placed_paths = restored.placed_paths
        namespace.install_restored_handles(handles, placed_paths=placed_paths)
        namespace.seed_function_provenance(restore.previous_functions)
        namespace.seed_variable_provenance(restore.previous_variables)
        write_msg(
            ctx,
            {"type": "restore_current_task_namespace_ok", "_seq": seq_key},
        )
    except Exception as exc:
        write_msg(
            ctx,
            {
                "type": "restore_current_task_namespace_error",
                "_seq": seq_key,
                "error": str(exc),
            },
        )


def _dispatch_observe_data_plane_namespace(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    ns: ITaskExecutionNamespace,
    _tool_maps: ToolMaps,
    _loop: asyncio.AbstractEventLoop,
) -> None:
    seq_key = msg.get("_seq")
    try:
        value_limit = msg.get("value_limit")
        if not isinstance(value_limit, int):
            raise TypeError("observe_data_plane_namespace requires integer value_limit")
        observation = _require_namespace_dict(ns).observe_data_plane(
            step_id=ctx.current_step_id,
            value_limit=value_limit,
            hard_limit_bytes=int(ctx.patch["variable_memory_hard_limit_bytes"]),
            top_n=int(ctx.patch["variable_memory_top_n"]),
        )
        write_msg(
            ctx,
            {
                "type": "observe_data_plane_namespace_ok",
                "_seq": seq_key,
                "observation": observation.model_dump(mode="json"),
            },
        )
    except Exception as exc:
        write_msg(
            ctx,
            {
                "type": "observe_data_plane_namespace_error",
                "_seq": seq_key,
                "error": str(exc),
            },
        )


def _dispatch_prepare_step_runtime(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    ns: ITaskExecutionNamespace,
    _tool_maps: ToolMaps,
    _loop: asyncio.AbstractEventLoop,
) -> None:
    seq_key = msg.get("_seq")
    try:
        preparation_shm_uid = msg.get("preparation_shm_uid")
        if not isinstance(preparation_shm_uid, str) or not preparation_shm_uid:
            raise TypeError(
                "prepare_step_runtime requires non-empty preparation_shm_uid"
            )
        encoded_preparation = read_shm(
            preparation_shm_uid, namespace=ctx.blob_namespace
        )
        if not isinstance(encoded_preparation, bytes):
            raise TypeError("step preparation SHM payload must contain bytes")
        decoded_preparation = load_namespace(encoded_preparation)
        if not isinstance(decoded_preparation, dict):
            raise TypeError("step preparation payload must decode to a dict")
        preparation = decoded_preparation.get("preparation")
        if not isinstance(preparation, StepRuntimePreparation):
            raise TypeError(
                "step preparation payload requires StepRuntimePreparation; "
                f"actual_type={type(preparation).__name__!r}"
            )
        ctx.configure_grounded_write_grants(preparation.grounded_write_grants)
        ctx.configure_active_work_items(preparation.active_work_item_ids)
        namespace = _require_namespace_dict(ns)
        namespace.prepare_step_runtime(preparation)
        observation = namespace.observe_data_plane(
            step_id=ctx.current_step_id,
            value_limit=int(ctx.patch["max_var_value_len"]),
            hard_limit_bytes=int(ctx.patch["variable_memory_hard_limit_bytes"]),
            top_n=int(ctx.patch["variable_memory_top_n"]),
        )
        write_msg(
            ctx,
            {
                "type": "prepare_step_runtime_ok",
                "_seq": seq_key,
                "observation": observation.model_dump(mode="json"),
            },
        )
    except Exception as exc:
        write_msg(
            ctx,
            {
                "type": "prepare_step_runtime_error",
                "_seq": seq_key,
                "error": str(exc),
            },
        )


def _dispatch_apply_handle_states(
    msg: Mapping[str, object],
    ctx: SandboxProcessContext,
    ns: ITaskExecutionNamespace,
    _tool_maps: ToolMaps,
    _loop: asyncio.AbstractEventLoop,
) -> None:
    """Set the states the host resolved for this Step on every bound Handle."""

    seq_key = msg.get("_seq")
    try:
        raw_assignments = msg.get("assignments")
        if not isinstance(raw_assignments, list):
            raise TypeError(
                "apply_handle_states requires a list of assignments; "
                f"actual_type={type(raw_assignments).__name__!r}"
            )
        assignments = tuple(
            HandleStateAssignment.model_validate(assignment)
            for assignment in raw_assignments
        )
        _require_namespace_dict(ns).apply_handle_states(assignments)
        write_msg(ctx, {"type": "apply_handle_states_ok", "_seq": seq_key})
    except Exception as exc:
        write_msg(
            ctx,
            {
                "type": "apply_handle_states_error",
                "_seq": seq_key,
                "error": str(exc),
            },
        )


def _dispatch_prepare_code_runtime(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    ns: ITaskExecutionNamespace,
    _tool_maps: ToolMaps,
    _loop: asyncio.AbstractEventLoop,
) -> None:
    seq_key = msg.get("_seq")
    try:
        preparation_shm_uid = msg.get("preparation_shm_uid")
        if not isinstance(preparation_shm_uid, str) or not preparation_shm_uid:
            raise TypeError(
                "prepare_code_runtime requires non-empty preparation_shm_uid"
            )
        encoded_preparation = read_shm(
            preparation_shm_uid, namespace=ctx.blob_namespace
        )
        if not isinstance(encoded_preparation, bytes):
            raise TypeError("Code preparation SHM payload must contain bytes")
        decoded_preparation = load_namespace(encoded_preparation)
        if not isinstance(decoded_preparation, dict):
            raise TypeError("Code preparation payload must decode to a dict")
        preparation = decoded_preparation.get("preparation")
        if not isinstance(preparation, CodeRuntimePreparation):
            raise TypeError(
                "Code preparation payload requires CodeRuntimePreparation; "
                f"actual_type={type(preparation).__name__!r}"
            )
        ctx.disable_grounded_write_authority()
        _require_namespace_dict(ns).prepare_code_runtime(preparation)
        write_msg(
            ctx,
            {"type": "prepare_code_runtime_ok", "_seq": seq_key},
        )
    except Exception as exc:
        write_msg(
            ctx,
            {
                "type": "prepare_code_runtime_error",
                "_seq": seq_key,
                "error": str(exc),
            },
        )


def _dispatch_check_code(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    ns: ITaskExecutionNamespace,
    _tool_maps: ToolMaps,
    _loop: asyncio.AbstractEventLoop,
) -> None:
    handle_check_code(msg, ns, ctx)


def _schedule_code_run(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    ns: ITaskExecutionNamespace,
    tool_maps: ToolMaps,
    loop: asyncio.AbstractEventLoop,
) -> None:
    try:
        start_code_run(msg, ctx, _require_namespace_dict(ns), tool_maps, loop)
    except Exception as exc:
        write_msg(
            ctx,
            {
                "type": CODE_RUN_RESULT,
                "submission_token": msg.get("submission_token"),
                "exit": "failed",
                "exception_type": type(exc).__name__,
                "detail": f"The CodeRun could not start: {exc}",
                "traceback": None,
                "failed_line": None,
                "decision": None,
                "value_excerpt": None,
                "value_shm_uid": None,
                "value_projection": None,
                "file_writes": [],
                "stdout_tail": "",
                "stderr_tail": "",
            },
        )


def _cancel_code_run(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    ns: ITaskExecutionNamespace,
    tool_maps: ToolMaps,
    loop: asyncio.AbstractEventLoop,
) -> None:
    cancel_code_run(msg, ctx, _require_namespace_dict(ns), tool_maps, loop)


_ASYNC_DISPATCH_HANDLERS: dict[
    str,
    Callable[
        [
            dict[str, Any],
            SandboxProcessContext,
            ITaskExecutionNamespace,
            ToolMaps,
            asyncio.AbstractEventLoop,
        ],
        None,
    ],
] = {
    "exec": _schedule_exec_step,
    CODE_RUN_START: _schedule_code_run,
    CODE_RUN_CANCEL: _cancel_code_run,
}


_SYNC_DISPATCH_HANDLERS: dict[
    str,
    Callable[
        [
            dict[str, Any],
            SandboxProcessContext,
            ITaskExecutionNamespace,
            ToolMaps,
            asyncio.AbstractEventLoop,
        ],
        None,
    ],
] = {
    LIVENESS_PROBE_MESSAGE_TYPE: _dispatch_liveness_probe,
    "syscall_result": _dispatch_syscall_result,
    "load_tools": _dispatch_load_tools_inline,
    "unload_tools": _dispatch_unload_tools_inline,
    "exec_module": _dispatch_exec_module,
    "dump_current_task_namespace": _dispatch_dump_current_task_namespace,
    "restore_current_task_namespace": _dispatch_restore_current_task_namespace,
    "observe_data_plane_namespace": _dispatch_observe_data_plane_namespace,
    "prepare_step_runtime": _dispatch_prepare_step_runtime,
    "apply_handle_states": _dispatch_apply_handle_states,
    "prepare_code_runtime": _dispatch_prepare_code_runtime,
    "check_code": _dispatch_check_code,
}


def set_sandbox_ctx(
    setter_spec: CallableBindingSpec,
    bus: SandboxCtxBus,
) -> None:
    if (
        setter_spec.package is not None
        or setter_spec.module != "perdura.abi.execution.current_context"
        or setter_spec.callable != "set_sandbox_ctx"
    ):
        raise ValueError("Sandbox context binding requires the fixed Host ABI setter")
    bind_sandbox_context(bus)


def resolve_sandbox_reference(
    package: PluginModulePackage | None, module: str, attribute: str
) -> object:
    """Resolve package code through its owner and ordinary user code normally."""

    if package is not None:
        return PLUGIN_MODULE_LOADER.resolve(
            package, PluginCallableReference(module=module, attribute=attribute)
        )
    if module.startswith(("perdura.plugins.", "_perdura_plugin_")):
        raise ValueError("A Plugin runtime binding requires its admitted package")
    resolved: object = importlib.import_module(module)
    for part in attribute.split("."):
        resolved = getattr(resolved, part)
    return resolved


@runtime_checkable
class _ToolFactory(Protocol):
    def __call__(self, **kwargs: object) -> object: ...


@runtime_checkable
class _ModuleHandleFactory(Protocol):
    def __call__(self, ctx: ISandboxCtx) -> object: ...


def tool_init_kwargs(spec: ToolClassSpec) -> dict[str, object]:
    init_kwargs: dict[str, object] = dict(spec.init_kwargs)
    runtime_values: dict[str, object] = {}
    for arg_name, binding_name in spec.runtime_kwargs.items():
        if arg_name in init_kwargs:
            continue
        if binding_name not in runtime_values:
            raise ValueError(
                f"unknown runtime binding {binding_name!r} for tool {spec.module}.{spec.cls}"
            )
        init_kwargs[arg_name] = runtime_values[binding_name]
    return init_kwargs


def instantiate_tool_from_spec(
    spec: ToolClassSpec,
    *,
    bus: SandboxCtxBus,
) -> ToolRuntime:
    tool_cls = resolve_sandbox_reference(spec.package, spec.module, spec.cls)
    if not isinstance(tool_cls, _ToolFactory):
        raise TypeError(f"Invalid tool class binding: {spec.module}:{spec.cls}")
    tool = tool_cls(**tool_init_kwargs(spec))
    if not isinstance(tool, ToolRuntime):
        raise TypeError(
            f"Tool binding did not construct a ToolRuntime: {spec.module}:{spec.cls}"
        )
    tool.setup(bus)
    return tool


class DeferredTool:
    """One sandbox's successful tool resolution, behind its admitted metadata."""

    def __init__(self, declaration: ToolClassSpec, bus: SandboxCtxBus) -> None:
        self.declaration = declaration
        self._bus = bus
        self._tool: ToolRuntime | None = None
        self._lock = threading.RLock()

    @property
    def spec(self) -> ToolSpec:
        return self.declaration.contract

    def setup(self, ctx: ISandboxCtx) -> None:
        raise RuntimeError("DeferredTool is already bound to its sandbox")

    def resolve(self) -> ToolRuntime:
        with self._lock:
            if self._tool is None:
                self._tool = instantiate_tool_from_spec(self.declaration, bus=self._bus)
            return self._tool

    @property
    def __call__(self) -> Callable[..., object]:
        return self._call_async if self.declaration.is_async else self._call_sync

    def _call_sync(self, *args: object, **kwargs: object) -> object:
        tool = self.resolve()
        if not callable(tool):
            raise TypeError(f"Tool {self.spec.name!r} is not callable")
        tool_call: Callable[..., object] = tool.__call__
        return tool_call(*args, **kwargs)

    async def _call_async(self, *args: object, **kwargs: object) -> object:
        result = self._call_sync(*args, **kwargs)
        if not inspect.isawaitable(result):
            raise TypeError(f"Async tool {self.spec.name!r} returned no awaitable")
        return await result


def build_tools(
    ctx: SandboxProcessContext,
) -> tuple[list[ToolRuntime], dict[str, list[ToolRuntime]]]:
    bus = SandboxCtxBus(ctx)
    setter_spec = parse_callable_binding_spec(
        dict(ctx.patch.get("sandbox_ctx_setter_spec") or {})
    )
    set_sandbox_ctx(setter_spec, bus)
    set_tool_invoker(invoke_visible_tool_async)
    HANDLE_CLASS_REGISTRY.bind_resolver(PLUGIN_MODULE_LOADER.resolve)
    ctx.owns_plugin_file = PLUGIN_MODULE_LOADER.owns_file
    bind_declared_handle_loader(load_declared_handle_class)
    flat: list[ToolRuntime] = []
    groups: dict[str, list[ToolRuntime]] = {}

    for module_spec in parse_builtin_module_specs(
        list(ctx.patch.get("builtin_module_specs", []))
    ):
        for handle in module_spec.handles:
            HANDLE_CLASS_REGISTRY.declare(
                handle.binding, handle.contract, abi_identity=handle.abi_identity
            )
        module_name = module_spec.module_name
        for tool_spec in module_spec.tools:
            tool = DeferredTool(tool_spec, bus)
            flat.append(tool)
            groups.setdefault(module_name, []).append(tool)
    return flat, groups


@dataclass(frozen=True)
class _BuiltinModulePlan:
    """Resolved top-level module: its in-namespace tool entries after folding.

    `entries` maps each tool to its key within the top-level module. A tool
    registered under a multi-segment module name has the segments below the top
    folded into this key, so the existing dotted-tool-name nesting in `Module`
    resolves the full path (e.g. workspace.settings.read).
    """

    short_name: str
    description: str
    module_handle_factory: CallableBindingSpec | None
    entries: tuple[tuple[str, ToolRuntime], ...]


def _filter_entries_shadowed_by_module_handle(
    entries: tuple[tuple[str, ToolRuntime], ...],
    module_handle: object | None,
) -> tuple[tuple[str, ToolRuntime], ...]:
    """Drop folded static entries owned by a dynamic module-handle namespace.

    A top-level module may expose dynamic child namespaces through
    ``module_handle`` (for example ``comms.weixin``). When the same root segment is
    also present in folded static entries (for example ``weixin.connect``), the
    runtime must keep one owner only. The dynamic namespace is authoritative, so
    all static entries below that root are removed from the injected ``Module``.
    """
    if module_handle is None:
        return entries
    dynamic_roots = {attr for attr in dir(module_handle) if not attr.startswith("_")}
    if not dynamic_roots:
        return entries
    return tuple(
        (key, tool)
        for key, tool in entries
        if key.partition(".")[0] not in dynamic_roots
    )


def plan_builtin_modules(
    module_groups: dict[str, list[ToolRuntime]],
    module_specs: dict[str, BuiltinModuleSpec],
) -> list[_BuiltinModulePlan]:
    """Fold dotted module names into nested namespaces under their first segment.

    The sandbox injects one top-level `Module` per first path segment. A tool
    registered under a multi-segment module (e.g. "workspace.settings") lands in
    the top-segment module ("workspace") with its remaining segments prepended to
    the in-module tool key ("settings.read"). `Module._nested_module` then
    resolves `workspace.settings.read` through the same mechanism that already
    serves single-segment modules with dotted tool names (e.g. work.create).
    Module-level metadata (description, handle factory) is owned only by a spec
    whose own name equals the top segment.
    """
    descriptions: dict[str, str] = {}
    factories: dict[str, CallableBindingSpec | None] = {}
    entries: dict[str, list[tuple[str, ToolRuntime]]] = {}
    for module_name, tools in module_groups.items():
        spec = module_specs.get(module_name)
        if spec is None:
            continue
        top_segment, _, sub_path = module_name.partition(".")
        entries.setdefault(top_segment, [])
        if module_name == top_segment:
            descriptions[top_segment] = spec.description
            factories[top_segment] = spec.module_handle_factory
        elif spec.module_handle_factory is not None:
            raise ValueError(
                f"nested builtin module {module_name!r} cannot declare a "
                f"module_handle_factory; only a top-segment module may own one"
            )
        key_prefix = f"{sub_path}." if sub_path else ""
        for tool in tools:
            entries[top_segment].append((f"{key_prefix}{tool.spec.name}", tool))
    return [
        _BuiltinModulePlan(
            short_name=top_segment,
            description=descriptions.get(top_segment, ""),
            module_handle_factory=factories.get(top_segment),
            entries=tuple(module_entries),
        )
        for top_segment, module_entries in entries.items()
    ]


def build_module_obj(
    ctx: SandboxProcessContext,
    plan: _BuiltinModulePlan,
) -> Module:
    module_handle: object | None = None
    if plan.module_handle_factory is not None:
        factory_spec = plan.module_handle_factory
        factory = resolve_sandbox_reference(
            factory_spec.package, factory_spec.module, factory_spec.callable
        )
        if not isinstance(factory, _ModuleHandleFactory):
            raise TypeError(f"Invalid module handle factory: {factory_spec!r}")
        module_handle = factory(SandboxCtxBus(ctx))
    visible_entries = _filter_entries_shadowed_by_module_handle(
        plan.entries, module_handle
    )
    tool_names = [key for key, _ in visible_entries]
    tool_descriptions = {
        key: (tool.spec.description or "") for key, tool in visible_entries
    }
    tool_signatures = {key: tool.spec.signature for key, tool in visible_entries}
    tool_instances = {key: tool for key, tool in visible_entries}
    body = plan.description or plan.short_name
    module = Module(
        ctx=ctx,
        name=f"perdura.{plan.short_name}",
        tool_names=tool_names,
        description=plan.description,
        tool_descriptions=tool_descriptions,
        tool_signatures=tool_signatures,
        short_name=plan.short_name,
        tool_instances=tool_instances,
        module_handle=module_handle,
    )
    module.__doc__ = body
    module._root_path = ""
    return module


def update_tool_maps(tool_maps: ToolMaps, tool: ToolRuntime) -> None:
    spec = tool.spec
    name = spec.name
    tool_maps.registered_names.add(name)
    signature = spec.signature
    tool_maps.signatures[name] = signature


def build_tool_maps(tools: list[ToolRuntime]) -> ToolMaps:
    tool_maps = ToolMaps()
    for tool in tools:
        update_tool_maps(tool_maps, tool)
    return tool_maps


def load_inline_tool(
    entry: dict[str, Any],
    *,
    ctx: SandboxProcessContext,
) -> tuple[str, ToolRuntime]:
    bus = SandboxCtxBus(ctx)
    name = str(entry["name"])
    module_path = str(entry["module"])
    cls_name = str(entry["cls"])
    init_kwargs = dict(entry.get("init_kwargs", {}))
    package_input = entry.get("package")
    package = (
        PluginModulePackage.model_validate(package_input)
        if package_input is not None
        else None
    )
    tool_cls = resolve_sandbox_reference(package, module_path, cls_name)
    if not isinstance(tool_cls, _ToolFactory):
        raise TypeError(f"Invalid inline tool class: {module_path}:{cls_name}")
    tool = tool_cls(**init_kwargs)
    if not isinstance(tool, ToolRuntime):
        raise TypeError(
            f"inline tool {module_path}.{cls_name} did not produce a ToolRuntime"
        )
    tool.setup(bus)
    return name, tool


def discover_exec_module_tools(
    ns: dict[str, Any],
    before_keys: set[str],
    tool_maps: ToolMaps,
) -> list[dict[str, str]]:
    new_keys = set(ns.keys()) - before_keys
    tools_info: list[dict[str, str]] = []
    for key in sorted(new_keys):
        if key.startswith("_"):
            continue
        obj = ns[key]
        if not callable(obj) or isinstance(obj, type):
            continue
        try:
            signature = f"{key}{inspect.signature(obj)}"
        except (ValueError, TypeError):
            raise TypeError(
                f"Loaded callable {key!r} must expose an inspectable signature"
            ) from None
        doc = inspect.getdoc(obj) or ""
        tool_maps.registered_names.add(key)
        tool_maps.signatures[key] = signature
        tools_info.append({"name": key, "signature": signature, "description": doc})
    return tools_info


def handle_load_tools_inline(
    msg: dict[str, Any],
    ns: dict[str, Any],
    ctx: SandboxProcessContext,
    tool_maps: ToolMaps,
) -> None:
    seq_key = msg.get("_seq")
    try:
        for entry in msg.get("tools", []):
            name, tool = load_inline_tool(entry, ctx=ctx)
            ns[name] = tool
            update_tool_maps(tool_maps, tool)
        write_msg(ctx, {"type": "load_ok", "_seq": seq_key})
    except Exception as exc:
        write_msg(ctx, {"type": "load_error", "_seq": seq_key, "error": str(exc)})


def handle_unload_tools_inline(
    msg: dict[str, Any],
    ns: dict[str, Any],
    ctx: SandboxProcessContext,
    tool_maps: ToolMaps,
) -> None:
    seq_key = msg.get("_seq")
    try:
        for name in msg.get("names", []):
            ns.pop(name, None)
            tool_maps.registered_names.discard(name)
            tool_maps.signatures.pop(name, None)
        write_msg(ctx, {"type": "unload_ok", "_seq": seq_key})
    except Exception as exc:
        write_msg(ctx, {"type": "unload_error", "_seq": seq_key, "error": str(exc)})


def handle_exec_module(
    msg: dict[str, Any],
    ns: dict[str, Any],
    ctx: SandboxProcessContext,
    tool_maps: ToolMaps,
) -> None:
    seq_key = msg.get("_seq")
    module_name: str = msg.get("name", "<module>")
    code: str = msg.get("code", "")
    try:
        before_keys = set(ns.keys())
        executor = builtins.__dict__["exec"]
        if not callable(executor):
            raise TypeError("sandbox module executor is not callable")
        executor(compile(code, f"<module:{module_name}>", "exec"), ns)
        tools_info = discover_exec_module_tools(ns, before_keys, tool_maps)
        write_msg(ctx, {"type": "exec_module_ok", "_seq": seq_key, "tools": tools_info})
    except Exception as exc:
        write_msg(
            ctx, {"type": "exec_module_error", "_seq": seq_key, "error": str(exc)}
        )


@dataclass(frozen=True)
class UndefinedName:
    name: str
    scope: str
    suggestion: str | None = None


def _scope_label(table: symtable.SymbolTable) -> str:
    if table.get_type() == "module":
        return "module"
    return f"{table.get_type()} {table.get_name()}"


def _symbol_definitions(table: symtable.SymbolTable) -> set[str]:
    return {
        sym.get_name()
        for sym in table.get_symbols()
        if sym.is_assigned()
        or sym.is_imported()
        or sym.is_parameter()
        or sym.is_namespace()
    }


def _undefined_names_in_table(
    table: symtable.SymbolTable,
    known_names: set[str],
) -> list[UndefinedName]:
    current_known = set(known_names) | _symbol_definitions(table)
    undefined: list[UndefinedName] = []
    scope = _scope_label(table)
    for sym in table.get_symbols():
        name = sym.get_name()
        if (
            sym.is_referenced()
            and not sym.is_assigned()
            and not sym.is_imported()
            and not sym.is_parameter()
            and name not in current_known
        ):
            suggestion = None
            matches = difflib.get_close_matches(name, current_known, n=1, cutoff=0.84)
            underscored = f"_{name}"
            if underscored in current_known:
                suggestion = underscored
            elif matches:
                suggestion = matches[0]
            undefined.append(
                UndefinedName(name=name, scope=scope, suggestion=suggestion)
            )
    for child in table.get_children():
        undefined.extend(_undefined_names_in_table(child, current_known))
    return undefined


def check_undefined_name_details(
    code: str, known_names: set[str]
) -> list[UndefinedName]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            table = symtable.symtable(code, "<exec>", "exec")
    except SyntaxError:
        return []
    all_known = set(dir(builtins)) | known_names
    return _undefined_names_in_table(table, all_known)


def _undefined_name_error(item: UndefinedName) -> str:
    text = f"undefined name {item.name!r}"
    if item.scope != "module":
        text = f"{text} inside {item.scope}"
    if item.suggestion:
        text = f"{text}; did you mean {item.suggestion!r}"
    return text


def _undefined_name_contract_error(item: UndefinedName) -> str:
    return _undefined_name_error(item)


def check_syntax_warnings(code: str) -> list[str]:
    try:
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always", SyntaxWarning)
            symtable.symtable(code, "<exec>", "exec")
    except SyntaxError:
        return []
    return [
        f"SyntaxWarning at line {warning.lineno or 1}: {warning.message}"
        for warning in caught_warnings
        if issubclass(warning.category, SyntaxWarning)
    ]


def handle_check_code(
    msg: dict[str, Any],
    ns: ITaskExecutionNamespace,
    ctx: SandboxProcessContext,
) -> None:
    seq_key = msg.get("_seq")
    raw_code = str(msg.get("code", ""))
    code = canonicalize_agent_code(raw_code).canonical_code
    try:
        public_name_set = getattr(ns, "public_name_set", None)
        if callable(public_name_set):
            known_names = set(public_name_set())
        else:
            known_names = set(ns._kernel_ns.keys()) | {key for key, _ in ns.items()}
        raw_known_public_names = msg.get("known_public_names")
        if isinstance(raw_known_public_names, list):
            known_names.update(
                name for name in raw_known_public_names if isinstance(name, str)
            )
        undefined = check_undefined_name_details(code, known_names)
        errors = [_undefined_name_contract_error(item) for item in undefined]
        syntax_warnings = check_syntax_warnings(code)
        write_msg(
            ctx,
            {
                "type": "check_code_ok",
                "_seq": seq_key,
                "errors": errors,
                "warnings": syntax_warnings,
            },
        )
    except Exception as exc:
        write_msg(ctx, {"type": "check_code_error", "_seq": seq_key, "error": str(exc)})


def handle_syscall_result(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
) -> None:
    operation_id = str(msg.get("operation_id", ""))
    fut = ctx.pending_syscalls.get(operation_id)
    if fut is None or fut.done():
        return
    fut.set_result(msg)


def dispatch_command(
    msg: dict[str, Any],
    ctx: SandboxProcessContext,
    ns: ITaskExecutionNamespace,
    tool_maps: ToolMaps,
    loop: asyncio.AbstractEventLoop,
) -> None:
    if msg_type := str(msg.get("type")):
        async_handler = _ASYNC_DISPATCH_HANDLERS.get(msg_type)
        if async_handler is not None:
            async_handler(msg, ctx, ns, tool_maps, loop)
            return

        sync_handler = _SYNC_DISPATCH_HANDLERS.get(msg_type)
        if sync_handler is not None:
            sync_handler(msg, ctx, ns, tool_maps, loop)
