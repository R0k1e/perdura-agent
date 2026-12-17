"""SandboxProcess bootstrap — entry point for the isolated Python subprocess.

Protocol (DEALER/ROUTER + PUSH/PULL):

  Commands ← main process (DEALER socket, identity=task_id, connects to ROUTER):
    {"type": "exec", "seq": 1, "submission_kind": "agent_step", "code": "..."}
    {"type": "syscall_result", "operation_id": "operation-2", "kind": "succeeded", ...}
    {"type": "load_tools", "tools": [...], "_seq": "..."}
    {"type": "unload_tools", "names": [...], "_seq": "..."}

  Events → main process (PUSH socket, connects to PULL, two-frame multipart):
    [task_id_bytes, {"type": "exec_result", "seq": 1, "exit": "normal", ...}]
    [task_id_bytes, {"type": "exec_result", "seq": 1, "exit": "finish", "payload_shm_uid": "..."}]
    [task_id_bytes, {"type": "exec_result", "seq": 1, "exit": "failure", "reason": "..."}]
    [task_id_bytes, {"type": "syscall_request", "operation_id": "operation-2", ...}]
    [task_id_bytes, {"type": "load_ok", "_seq": "..."}]
    [task_id_bytes, {"type": "unload_ok", "_seq": "..."}]

Startup:
  Parent sets env vars PERDURA_ZMQ_CMD_PORT, PERDURA_ZMQ_EVT_PORT,
  PERDURA_PATCH_CONFIG_PATH (JSON file path), PERDURA_TASK_ID before spawning.
  Subprocess connects PUSH to PULL (evt_port),
  connects DEALER (identity=task_id) to ROUTER (cmd_port),
  sends {"type": "zmq_connected"} via DEALER so ROUTER learns the identity,
  initializes the runtime, sends {"type": "sandbox_ready"}, then enters main loop.
"""

from __future__ import annotations

import asyncio
import builtins
import ctypes
import ctypes.util
import datetime
import importlib
import inspect
import json
import os
import queue as _stdlib_queue
import sys
import threading as _threading
import time
import types as _types
from collections.abc import Awaitable, Callable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import (
    Any,  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    ClassVar,
    NoReturn,
)

import zmq
import zmq.asyncio as zmq_asyncio
from loguru import logger
from perdura.abi.execution.namespace import VariableMemoryItem
from perdura.abi.execution.process_boundary import (
    LandlockApplicationOutcome,
    ProcessBoundaryGuarantee,
)
from perdura.abi.execution.run_failure import RunFailed
from perdura.abi.execution.sandbox import (
    ProcessMode,
)
from perdura.abi.execution.syscall import AGENT_OPERATION_FAILURES
from perdura.abi.json import (
    JsonObject,
    JsonValue,
    validate_json_object_projection,
    validate_json_value,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneCheckpointOmission,
    AgentDataPlaneFunction,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneVariable,
)
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMemoryHit,
    MailboxItemKind,
    agent_visible_gist,
    is_tool_result_envelope,
    mailbox_item_kind,
)
from perdura.abi.plugin.sandbox_bindings import (
    ToolClassSpec,
    parse_builtin_module_specs,
    parse_tool_class_specs,
)
from perdura.abi.temporal import render_iso_timestamp
from perdura.abi.tool.async_result import HandleNotReady, InteractionDeliveryFailed
from perdura.abi.tool.handle import (
    BaseHandle,
    project_local_handle_state,
    restore_handle_states,
)
from perdura.abi.tool.specification import ToolSpec
from perdura.infra.config.host_environment import (
    COVERAGE_PROCESS_START_ENV,
    PERDURA_BLOB_NAMESPACE_ENV,
    PERDURA_BOOT_REQUESTED_AT_NS_ENV,
    PERDURA_PATCH_CONFIG_PATH_ENV,
    PERDURA_RUNTIME_IDENTITY_ENV,
    PERDURA_ZMQ_CMD_ADDR_ENV,
    PERDURA_ZMQ_EVT_ADDR_ENV,
)
from perdura.infra.runtime.sandbox.agent_step_refusal import (
    NotAvailableInAStep,
    refusing_getattr,
)
from perdura.infra.runtime.sandbox.bootstrap_builtins import (
    BoundSyncToolMethod,
    BoundToolMethod,
    invoke_visible_tool_async,
    invoke_visible_tool_sync,
    require_synchronous_tool_performs_nothing,
    tool_contract_payload,
)
from perdura.infra.runtime.sandbox.bootstrap_commands import (
    DeferredTool,
    build_module_obj,
    build_tool_maps,
    build_tools,
    dispatch_command,
    plan_builtin_modules,
    resolve_sandbox_reference,
)
from perdura.infra.runtime.sandbox.core_dump import install_core_dump_signal_handlers
from perdura.infra.runtime.sandbox.exec_flow import ToolMaps, _AssertionMarker
from perdura.infra.runtime.sandbox.function_provenance import (
    ObservedFunction,
    StampedFunction,
    function_body_fingerprint,
    stamp_function_provenance,
)
from perdura.infra.runtime.sandbox.isolated_bootstrap import activate_task_environment
from perdura.infra.runtime.sandbox.patches import (
    install_patches,
    install_pdeathsig,
    install_rlimits,
    install_sandbox_restrictions,
)
from perdura.infra.runtime.sandbox.process_logging import (
    configure_sandbox_process_logging,
)
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.python_value import (
    materialize_python_arguments,
    materialize_return_contract,
)
from perdura.infra.runtime.sandbox.syscall_bus import (
    SandboxCtxBus,
)
from perdura.infra.runtime.sandbox.work_item_namespace import (
    last_public_name_of_open_item,
    merge_pending_cancel,
    mint_for_handle,
    public_work_item_ids,
)
from perdura.infra.runtime.sandbox.zmq_heartbeat import heartbeat_for
from perdura.kernel.execution.handle_introspection import (
    handle_lifecycle_kind,
    is_handle_value,
)
from perdura.kernel.execution.handle_registry import resolve_declared_handle_class
from perdura.kernel.execution.namespace_generation import (
    HandleStateAssignment,
    NamespaceHandleBinding,
    NamespacePath,
    RestoredHandleBinding,
    render_namespace_path,
)
from perdura.kernel.execution.namespace_state import (
    CodeRuntimePreparation,
    MailboxTimeline,
    RuntimeMailboxHandleType,
    RuntimeMailboxItem,
    RuntimeMailboxReplyHandle,
    RuntimeUserMailboxReplyHandle,
    StepAgentHandle,
    StepDashboardHandle,
    StepMailboxBodyBinding,
    StepParentChannelHandle,
    StepRuntimeBinding,
    StepRuntimeMailboxHandleBinding,
    StepRuntimePreparation,
    StepRuntimeWorkItemBinding,
)
from perdura.kernel.execution.namespace_value_graph import (
    DETACHED_HANDLES_ROOT,
    ValueGraphDump,
    ValueGraphEncoding,
    complete_value_graph,
    encode_names,
)
from perdura.kernel.execution.observation_render import build_value_excerpt
from perdura.kernel.execution.value_fingerprint import value_fingerprint
from perdura.kernel.execution.variable_memory import (
    build_memory_report,
    estimate_object_size,
    estimate_render_bytes,
    is_mutable_like,
    is_oversized_resident_variable,
    should_skip_memory_deep_scan,
)
from perdura.kernel.security_config import SecurityConfig
from perdura.primitive.identities import ContextId, RunId, StepId, StepSeq


def _identity_items(
    identity: dict[str, object],
) -> tuple[tuple[str, JsonValue], ...]:
    values: list[tuple[str, JsonValue]] = []
    for key, value in sorted(identity.items()):
        normalized = validate_json_value(
            value,
            location=f"bootstrap._identity_items[{key!r}]",
        )
        values.append((str(key), normalized))
    return tuple(values)


# Type-boundary rationale: the agent namespace is an externally supplied runtime schema whose
# values are intentionally open at the sandbox execution boundary.
type SandboxNamespaceValue = Any

_MODULE_IMPORT_STARTED_AT = time.monotonic()

# Fallback defaults when a minimal or historical ctx.patch lacks the pin keys
# (e.g. a test fixture built before this pair existed). Production always
# populates both from SecurityConfig via process_env.build_patch_config, so
# this mirrors -- rather than replaces -- that single authority.
_DEFAULT_SECURITY_CONFIG = SecurityConfig()


def _build_dashboard_handle(
    preparation: StepRuntimePreparation,
) -> StepDashboardHandle:
    dashboard = preparation.dashboard
    handle_class = resolve_declared_handle_class("UserChannelHandle")
    handle = handle_class.model_validate(
        {
            "channel_id": dashboard.channel_id,
            "owner_context_id": dashboard.owner_context_id,
        }
    )
    if not isinstance(handle, StepDashboardHandle):
        raise TypeError(
            "_build_dashboard_handle: resolved handle lacks dashboard "
            f"identity contract; handle_type={type(handle).__qualname__!r}"
        )
    return handle


def _build_packages_handle(preparation: StepRuntimePreparation) -> BaseHandle:
    """``me.packages``: the PackagesHandle over this Context's environment."""

    handle = resolve_declared_handle_class("PackagesHandle").model_validate(
        {"context_id": preparation.context_id}
    )
    if not isinstance(handle, BaseHandle):
        raise TypeError("Declared PackagesHandle is not a Handle")
    return handle


def _build_context_handle(preparation: StepRuntimePreparation) -> StepAgentHandle:
    handle_class = resolve_declared_handle_class("AgentHandle")
    handle = handle_class.model_validate(
        {
            "context_id": preparation.context_id,
            "goal": preparation.context.goal,
        }
    )
    if not isinstance(handle, StepAgentHandle):
        raise TypeError("Declared AgentHandle lacks its native Context identity")
    handle._bind_goal(
        materialize_python_arguments(preparation.arguments),
        materialize_return_contract(preparation.signature_return_contract),
        preparation.context.opened_message_id,
    )
    return handle


def _build_parent_channel_handle(
    preparation: StepRuntimePreparation,
) -> StepParentChannelHandle | None:
    binding = preparation.parent
    if binding is None:
        return None
    handle_class = resolve_declared_handle_class("ChannelHandle")
    handle = handle_class.model_validate(
        {
            "channel_id": str(binding.channel_id),
            "owner_context_id": binding.owner_context_id,
        }
    )
    if not isinstance(handle, StepParentChannelHandle):
        raise TypeError(
            "Declared ChannelHandle lacks its native parent Channel identity"
        )
    return handle


def _build_step_work_item_handle(
    binding: StepRuntimeWorkItemBinding,
) -> BaseHandle:
    """Reconstruct one registered handle from a typed Step binding."""

    handle_class = resolve_declared_handle_class(binding.handle_type)
    handle = handle_class.model_validate(binding.object_data())
    if not isinstance(handle, BaseHandle):
        raise TypeError(
            "_build_step_work_item_handle: resolved handle is not a BaseHandle; "
            f"public_name={binding.public_name!r} handle_type={binding.handle_type!r} "
            f"actual={type(handle).__name__!r}"
        )
    return handle


@dataclass(frozen=True, slots=True, repr=False)
class _RuntimeMailboxItem:
    visible: AgentVisibleMessage
    full_text: str | None = field(default=None, kw_only=True)

    def __repr__(self) -> str:
        kind = mailbox_item_kind(self.visible.meta.name).value
        return f"<{kind} name={str(self.visible.meta.name)!r} gist={self.gist!r}>"

    def _envelope(self) -> JsonObject:
        if self.full_text is None or "text" not in self.visible.data:
            return self.visible.data
        data = dict(self.visible.data)
        data["text"] = self.full_text
        return data

    @property
    def meta(self) -> JsonObject:
        """Identity/causality fields as a JSON object, same access as gist."""

        return self.visible.meta.model_dump(mode="json")

    @property
    def gist(self) -> JsonValue:
        return agent_visible_gist(self._envelope())

    @property
    def tool(self) -> str | None:
        envelope = self._envelope()
        if not is_tool_result_envelope(envelope):
            return None
        name = envelope.get("tool")
        return name if isinstance(name, str) else None

    @property
    def error(self) -> str | None:
        envelope = self._envelope()
        if not is_tool_result_envelope(envelope):
            return None
        failure = envelope.get("error")
        return failure if isinstance(failure, str) else None

    @property
    def guide(self) -> tuple[str, ...]:
        return self.visible.guide

    @property
    def memory(self) -> tuple[AgentVisibleMessageMemoryHit, ...]:
        return self.visible.memory

    def __getattr__(self, name: str) -> NoReturn:
        """Refuse a reply-capability member on a runtime record, naming it.

        Only a communication Message from a Channel carries reply capability;
        its classes declare the members and this base never does, so the
        refusal fires exactly where the capability is absent and `hasattr`
        stays false.
        """

        if name in _REPLY_CAPABILITY_MEMBERS:
            raise AttributeError(
                f"{name!r} needs a message; this mailbox item is a record, "
                f"name={self.visible.meta.name!r}"
            )
        raise AttributeError(
            f"{type(self).__name__!r} object has no attribute {name!r}"
        )


@dataclass(frozen=True, slots=True, repr=False)
class _RuntimeMailboxMessage(_RuntimeMailboxItem):
    """A communication item: its reply Handle's reply, messages, and thread.

    The item declares each method it exposes, so its surface is the same for
    every communication item rather than whatever its Handle happens to carry.
    """

    handle: RuntimeMailboxReplyHandle

    @property
    def reply(self) -> Callable[..., Awaitable[object]]:
        return self.handle.reply

    @property
    def messages(self) -> Callable[..., Awaitable[object]]:
        return self.handle.messages

    @property
    def thread(self) -> Callable[..., Awaitable[object]]:
        return self.handle.thread


@dataclass(frozen=True, slots=True)
class _RuntimeUserMailboxMessage(_RuntimeMailboxMessage):
    """A user-channel communication item: it also asks typed interactions."""

    handle: RuntimeUserMailboxReplyHandle

    @property
    def request_approval(self) -> Callable[..., Awaitable[object]]:
        return self.handle.request_approval

    @property
    def request_confirmation(self) -> Callable[..., Awaitable[object]]:
        return self.handle.request_confirmation

    @property
    def request_input(self) -> Callable[..., Awaitable[object]]:
        return self.handle.request_input

    @property
    def request_secret(self) -> Callable[..., Awaitable[object]]:
        return self.handle.request_secret

    @property
    def request_choice(self) -> Callable[..., Awaitable[object]]:
        return self.handle.request_choice

    @property
    def request_choices(self) -> Callable[..., Awaitable[object]]:
        return self.handle.request_choices


_REPLY_CAPABILITY_MEMBERS = frozenset(
    name
    for item_class in (_RuntimeMailboxMessage, _RuntimeUserMailboxMessage)
    for name, member in vars(item_class).items()
    if isinstance(member, property)
)


def _bind_runtime_mailbox_messages(
    messages: tuple[AgentVisibleMessage, ...],
    step: StepSeq,
    bindings: tuple[StepRuntimeMailboxHandleBinding, ...],
    body_bindings: tuple[StepMailboxBodyBinding, ...] = (),
) -> tuple[RuntimeMailboxItem, ...]:
    """Bind private reply Handles without changing the pure visible projection.

    The runtime capability is rebuilt from private canonical bindings, so
    restoration and first execution expose identical behavior without
    persisting a Handle field.
    """

    communication_ids = frozenset(
        message.meta.message_id
        for message in messages
        if mailbox_item_kind(message.meta.name) is MailboxItemKind.MESSAGE
    )
    step_bindings = tuple(binding for binding in bindings if binding.step == step)
    body_by_message_id = {
        binding.message_id: binding.text
        for binding in body_bindings
        if binding.step == step
    }
    binding_by_message_id = {binding.message_id: binding for binding in step_bindings}
    bound_ids = frozenset(binding_by_message_id)
    if bound_ids != communication_ids:
        raise ValueError(
            "bootstrap.py:_bind_runtime_mailbox_messages: private binding cardinality "
            f"does not match communication projection; step={int(step)!r} "
            f"missing={sorted(communication_ids - bound_ids)!r} "
            f"extra={sorted(bound_ids - communication_ids)!r}"
        )
    rebound: list[RuntimeMailboxItem] = []
    for message in messages:
        if mailbox_item_kind(message.meta.name) is MailboxItemKind.RECORD:
            rebound.append(
                _RuntimeMailboxItem(
                    visible=message,
                    full_text=body_by_message_id.get(message.meta.message_id),
                )
            )
            continue
        binding = binding_by_message_id.get(message.meta.message_id)
        if binding is None:
            raise ValueError(
                "bootstrap.py:_bind_runtime_mailbox_messages: communication Message "
                "requires one private canonical binding; "
                f"message_id={message.meta.message_id!r}"
            )
        resolved_handle_class = resolve_declared_handle_class(
            "UserChannelReplyHandle"
            if binding.handle_type is RuntimeMailboxHandleType.USER_CHANNEL_REPLY
            else "ChannelReplyHandle"
        )
        handle = resolved_handle_class.model_validate(
            {
                "channel_id": str(binding.channel_id),
                "owner_context_id": str(binding.owner_context_id),
                "reply_to_message_id": str(binding.reply_to_message_id),
            }
        )
        full_text = body_by_message_id.get(message.meta.message_id)
        if binding.handle_type is RuntimeMailboxHandleType.USER_CHANNEL_REPLY:
            if not isinstance(handle, RuntimeUserMailboxReplyHandle):
                raise TypeError(
                    "bootstrap.py:_bind_runtime_mailbox_messages: resolved handle "
                    "is not RuntimeUserMailboxReplyHandle; "
                    f"actual={type(handle).__qualname__!r}"
                )
            rebound.append(
                _RuntimeUserMailboxMessage(
                    visible=message, handle=handle, full_text=full_text
                )
            )
            continue
        if not isinstance(handle, RuntimeMailboxReplyHandle):
            raise TypeError(
                "bootstrap.py:_bind_runtime_mailbox_messages: resolved handle is "
                f"not RuntimeMailboxReplyHandle; actual={type(handle).__qualname__!r}"
            )
        rebound.append(
            _RuntimeMailboxMessage(visible=message, handle=handle, full_text=full_text)
        )
    return tuple(rebound)


def _start_coverage_when_requested(environment: Mapping[str, str]) -> None:
    """Start coverage only when the Host forwarded a coverage configuration."""
    if COVERAGE_PROCESS_START_ENV not in environment:
        return
    startup = getattr(importlib.import_module("coverage"), "process_startup", None)
    if not callable(startup):
        raise TypeError("coverage.process_startup is not callable")
    startup()


_start_coverage_when_requested(os.environ)


class PublicNameKind(StrEnum):
    VARIABLE = "variable"
    HANDLE = "handle"
    MODULE = "module"
    TOOL = "tool"
    RUNTIME = "runtime"


@dataclass(frozen=True)
class RegisteredPublicName:
    name: str
    value: object
    public: bool
    durable: bool
    kind: PublicNameKind


class SandboxNameRegistry:
    def __init__(self) -> None:
        self._entries: dict[str, RegisteredPublicName] = {}

    def register(
        self,
        *,
        name: str,
        value: object,
        public: bool,
        durable: bool,
        kind: PublicNameKind,
    ) -> None:
        self._entries[name] = RegisteredPublicName(
            name=name,
            value=value,
            public=public,
            durable=durable,
            kind=kind,
        )

    def remove(self, name: str) -> None:
        self._entries.pop(name, None)

    def resolve_public(self, name: str) -> object | None:
        entry = self._entries.get(name)
        if entry is None or not entry.public:
            return None
        return entry.value

    def public_name_set(self) -> set[str]:
        return {name for name, entry in self._entries.items() if entry.public}

    def public_name_list(self) -> list[str]:
        return sorted(self.public_name_set())

    def durable_name_set(self) -> set[str]:
        return {name for name, entry in self._entries.items() if entry.durable}


_MISSING_KERNEL_MEMBER = object()


def _classify_public_name(
    name: str,
    value: object,
    *,
    from_kernel: bool,
) -> tuple[bool, bool, PublicNameKind]:
    if name in {
        "__builtins__",
        "_FinishSignal",
        "_ReturnNotTakenSignal",
        "__track_line__",
        "__mailbox_getitem__",
        "completed_task",
    }:
        return False, False, PublicNameKind.RUNTIME
    if from_kernel and name.startswith("_"):
        return False, False, PublicNameKind.RUNTIME
    if from_kernel and name == "me":
        return True, False, PublicNameKind.RUNTIME
    if isinstance(value, type) and issubclass(value, BaseException):
        return True, False, PublicNameKind.RUNTIME
    if getattr(value, "_is_module", False):
        return True, False, PublicNameKind.MODULE
    if from_kernel and callable(value) and not name.startswith("_"):
        return True, False, PublicNameKind.TOOL
    if is_handle_value(value):
        return True, True, PublicNameKind.HANDLE
    return True, True, PublicNameKind.VARIABLE


def _public_names_from_locals(locals_ns: object) -> list[str] | None:
    public_name_list = getattr(locals_ns, "public_name_list", None)
    if not callable(public_name_list):
        return None
    names = public_name_list()
    if not isinstance(names, list):
        return None
    return [name for name in names if isinstance(name, str)]


@dataclass(frozen=True, slots=True)
class _BoundHandle:
    """One Handle a public path reaches, with the type its observation states."""

    public_path: str
    handle_type: str
    handle: BaseHandle


@dataclass(frozen=True, slots=True)
class DurableValueGraph:
    """One dump's value graph, the Handles it found and each name's digest.

    ``content_digests`` names every value the dump encoded whole on its own,
    by the digest of that encoding; the generation's observation reuses the
    summaries taken under the same digest.
    """

    dump: ValueGraphDump
    durable_handle_pairs: list[tuple[NamespacePath, BaseHandle]]
    content_digests: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class _VariableSummary:
    """What a Variable row says of one value, under that value's content digest.

    ``excerpt`` is bounded by ``value_limit``; a summary seeded from a
    restored generation carries only the fingerprint, which no limit bounds.
    """

    content_digest: str
    value_type: str
    fingerprint: str
    excerpt: str | None
    value_limit: int | None


def _handle_identity_key(handle_type: str, identity: JsonObject) -> str:
    """One comparable key for a Handle type and identity."""

    return json.dumps([handle_type, identity], sort_keys=True)


def _container_bound_handles(
    public_path: str,
    value: list[object] | tuple[object, ...] | dict[object, object],
) -> list[_BoundHandle]:
    """Handles held one level inside a list, tuple, or mapping value.

    A Handle bound directly under a public name is observed by
    ``observe_data_plane``'s own top-level branch. This covers the sibling
    case ``first_contact_disclosure.toml`` (MBX-011) also requires: a Handle
    held inside a list, tuple, or dict bound to a public name -- the exact
    subscript the Agent would use to reach it (``profiles[0]``,
    ``profiles["email"]``) becomes its ``public_path``. Only the immediate
    elements are inspected; a container nested inside this one is a
    separately declared gap, not this function's concern.
    """

    key_element_pairs: list[tuple[object, object]] = (
        list(value.items()) if isinstance(value, dict) else list(enumerate(value))
    )
    return [
        _BoundHandle(
            public_path=f"{public_path}[{key!r}]",
            handle_type=type(element).__name__,
            handle=element,
        )
        for key, element in key_element_pairs
        if is_handle_value(element)
    ]


def _is_flat_handle_container(
    value: list[object] | tuple[object, ...] | dict[object, object],
) -> bool:
    """Whether every direct element/value of *value* is itself a Handle.

    Structural and type-level only -- never what state a Handle found inside
    is in or whether it was released, which is a question about that one
    instance and unrelated to whether the container's own shape is flat;
    mixing the two would let a lifecycle fact silently change what counts as
    "flat". Matches the semantics of the same-named check on the
    ``[Variables]`` side (``observation_render``'s own flat-container check):
    every direct element/value satisfies ``is_handle_value``. Called from
    ``observe_data_plane`` only, to
    stamp ``AgentDataPlaneNamespaceObservation.flat_handle_container_public_paths``
    -- never from ``_container_bound_handles`` above, whose own
    per-element ``[Handles]`` extraction this decision leaves unchanged.
    """

    elements = value.values() if isinstance(value, dict) else value
    return all(is_handle_value(element) for element in elements)


@dataclass(frozen=True, slots=True)
class _HandleWalkVisit:
    """One value still to inspect, with the path the Agent would use to reach it."""

    value: object
    path: NamespacePath


@dataclass(frozen=True, slots=True)
class _HandleWalkLeave:
    """Marks the walk leaving a container: it is no longer on the current path."""

    container_id: int


def _handle_walk_children(value: object, path: NamespacePath) -> list[_HandleWalkVisit]:
    """The direct children the handle walk descends into, in container order.

    A ``Mapping`` contributes each ``(key, item)`` under ``(*path, key)``; a
    ``list``/``tuple`` (excluding ``str``/``bytes``/``bytearray``, which are
    never containers a Handle could sit inside) contributes each
    ``(index, item)`` under ``(*path, index)``. Anything else is a leaf.
    """

    if isinstance(value, Mapping):
        # A namespace path segment names a dict key or a list/tuple index; a
        # Mapping keyed by anything else has no representable path, so a
        # Handle under such a key is out of this walk's reach.
        return [
            _HandleWalkVisit(value=item, path=(*path, key))
            for key, item in value.items()
            if isinstance(key, (str, int))
        ]
    if isinstance(value, (list, tuple)) and not isinstance(
        value, (str, bytes, bytearray)
    ):
        return [
            _HandleWalkVisit(value=item, path=(*path, index))
            for index, item in enumerate(value)
        ]
    return []


def _detached_handle_key(path: NamespacePath) -> str:
    """The original rendered path a detached Handle is reachable under."""

    if path[0] == DETACHED_HANDLES_ROOT and len(path) == 2:
        original_path = path[1]
        if not isinstance(original_path, str):
            raise TypeError(
                "location=infra.runtime.sandbox.bootstrap._detached_handle_key; "
                "reason=a detached Handle path names its original rendered path; "
                f"actual={type(original_path).__name__!r}"
            )
        return original_path
    return render_namespace_path(path)


def _iter_handle_bindings(
    value: object,
    path: NamespacePath,
    *,
    enclosing_container_ids: frozenset[int],
) -> list[tuple[NamespacePath, BaseHandle]]:
    """Every Handle reachable from *value* at any depth, each with its path.

    The extraction walk: a Handle yields itself; a container descends into every child
    ``_handle_walk_children`` names, in order. This is independent from
    ``observation_render._iter_handle_values``, the display layer's own
    one-level, read-only walk behind ``[Handles]`` -- a different
    responsibility.

    The walk is an explicit depth-first stack, so no nesting depth reaches the
    interpreter recursion limit. A container already on the current path from
    the root is a back-edge -- Agent code can build one (``g = globals()``,
    ``items.append(items)``) -- and is not entered again; a container reached
    along two different acyclic paths is still reported at both.
    *enclosing_container_ids* names the containers that already enclose
    *value* itself (the Task namespace, when *value* is one of its bindings),
    so a value bound back to its own enclosing namespace yields nothing.
    """

    pairs: list[tuple[NamespacePath, BaseHandle]] = []
    containers_on_path: set[int] = set(enclosing_container_ids)
    pending: list[_HandleWalkVisit | _HandleWalkLeave] = [
        _HandleWalkVisit(value=value, path=path)
    ]
    while pending:
        entry = pending.pop()
        if isinstance(entry, _HandleWalkLeave):
            containers_on_path.discard(entry.container_id)
            continue
        if is_handle_value(entry.value):
            pairs.append((entry.path, entry.value))
            continue
        children = _handle_walk_children(entry.value, entry.path)
        if not children:
            continue
        container_id = id(entry.value)
        if container_id in containers_on_path:
            continue
        containers_on_path.add(container_id)
        pending.append(_HandleWalkLeave(container_id=container_id))
        pending.extend(reversed(children))
    return pairs


class TaskExecutionNamespace(dict):
    """Task-local execution namespace with two-layer architecture.

    Architecture (why two layers exist):
      _kernel_ns — kernel infrastructure layer: tools, built-ins, modules, and
        per-step injections such as me. These items
        are owned by the sandbox kernel and must never appear in agent-visible
        namespace snapshots, observation diffs, or memory accounting. The
        layer is the builtins scope of the Step: an Agent write to one of its
        names lands in the agent layer and shadows it there, and ``del`` of
        that variable brings the kernel binding back. Writing the kernel's own
        object back (``import web``) removes a shadow and stores nothing.
      dict (agent layer) — only items created by agent code. ns.keys() and
        ns.items() expose this layer exclusively, eliminating the need for a
        reserved_keys filter everywhere.

    Previous design used a single dict with a `reserved_keys: frozenset` passed
    through every exec path to filter framework objects. That approach required
    20+ filter expressions scattered across exec_flow.py and caused bugs when
    dict.get() (CPython-internal) bypassed Python-level __getitem__ overrides,
    making instance-attribute state (like _module_changes) invisible to callers.
    """

    def __init__(
        self,
        ctx: SandboxProcessContext,
        kernel_ns: dict[str, Any] | None = None,
    ) -> None:
        # Initialise instance attributes BEFORE super().__init__ so that
        # __setitem__ can safely reference them if called during init.
        self._ctx = ctx
        self._kernel_ns: dict[str, Any] = kernel_ns if kernel_ns is not None else {}
        self._module_changes: list[
            dict[str, Any]
        ] = []  # Type-boundary rationale: module/function change dicts cross ZMQ sandbox boundary; schema defined by sandbox protocol
        self._current_step: int = 0
        self._var_step: dict[str, int] = {}
        # The Step that last recorded an assignment to this name or an access
        # to a mutable value under it -- the exact two conditions that already
        # mark a name memory-dirty below -- read from `self._ctx.current_step_id`
        # rather than `self._current_step`, which `_var_step` already shows is
        # only a last-access mark (PROMPT-TAIL-008). Backs
        # `AgentDataPlaneVariable.last_changed_step_id`.
        self._var_changed_step: dict[str, StepId] = {}
        # The names the last value-graph dump omitted, each with the buffer
        # that was over the object limit; stamped on their Variable rows.
        self._checkpoint_omissions: dict[str, AgentDataPlaneCheckpointOmission] = {}
        # Each Variable's summary under the content digest of the value it was
        # taken from, so an unchanged value is not summarized again.
        self._variable_summaries: dict[str, _VariableSummary] = {}
        self._var_memory: dict[str, VariableMemoryItem] = {}
        self._handle_registry: dict[str, object] = {}
        self._context_handle_names: set[str] = set()
        self._pending_work_cancels: list[JsonObject] = []
        # Restored Handles whose container did not survive a runtime
        # replacement, keyed by their original rendered path; reachable as
        # `me.detached_handles` until the Agent rebinds them.
        self._detached_handles: dict[str, BaseHandle] = {}
        self._memory_total_bytes = 0
        self._last_full_memory_recompute_step = 0
        self._memory_dirty: set[str] = set()
        # Reader attribution (#16): every public name subscripted (`ns[name]`)
        # since the last `flush_memory_accounting` flush, deduplicated per
        # Step. Flushed together with memory accounting rather than tracked
        # independently, so one hook and one flush cadence serve both facts.
        # Bypasses the same CPython C-layer gap `_memory_dirty` already lives
        # with: `dict.get`/`dict.__contains__` never reach `__getitem__`, so a
        # read through those paths is not observed here either.
        self._read_step_names: set[str] = set()
        self._last_flushed_reads: frozenset[str] = frozenset()
        self._name_registry = SandboxNameRegistry()
        self._previous_functions: tuple[StampedFunction, ...] = ()
        self._function_provenance_bound = True
        super().__init__()  # agent layer starts empty
        self._install_kernel_builtins_binding()
        self._rebuild_name_registry()

    def _install_kernel_builtins_binding(self) -> None:
        builtins_obj = self._kernel_ns.get("__builtins__")
        if builtins_obj is not None:
            super().__setitem__("__builtins__", builtins_obj)

    def __setitem__(self, key: str, value: object) -> None:
        # The kernel's own object under its own name is the builtin, not a
        # variable: storing it would put a kernel object in the agent layer,
        # so it only ends a shadow.
        if value is self._kernel_ns.get(key, _MISSING_KERNEL_MEMBER):
            if dict.__contains__(self, key):
                self.__delitem__(key)
            return
        if dict.__contains__(self, key):
            previous = dict.__getitem__(self, key)
            if previous is not value:
                self._queue_last_name_work_cancel(key, previous)
        self._record_variable_write(key, value)
        super().__setitem__(key, value)

    def __getitem__(self, key: str) -> SandboxNamespaceValue:
        # Kernel plumbing (finish signal, track-line, return contract) answers
        # first so no Agent assignment redirects the runtime itself.
        if key.startswith("_") and key in self._kernel_ns:
            return self._kernel_ns[key]
        if super().__contains__(key):
            val = super().__getitem__(key)
            self._var_step[key] = self._current_step
            self._read_step_names.add(key)
            if is_mutable_like(val):
                self._memory_dirty.add(key)
                self._stamp_variable_changed(key)
            return val
        if key in self._kernel_ns:
            return self._kernel_ns[key]
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        return super().__contains__(key) or key in self._kernel_ns

    def __dir__(self) -> list[str]:
        return self.public_name_list()

    def __delitem__(self, key: str) -> None:
        # Deleting a name the agent layer shadows only drops the shadow and
        # re-exposes the kernel binding underneath; the kernel binding itself
        # is not a variable of the Agent's to delete.
        if key in self._kernel_ns and not super().__contains__(key):
            raise NameError(
                f"'{key}' is a runtime name, not a variable of yours; "
                "there is nothing to delete"
            )
        if super().__contains__(key):
            previous = dict.__getitem__(self, key)
            self._queue_last_name_work_cancel(key, previous)
            super().__delitem__(key)
        self._drop_variable_state(key)

    def get(self, key: object, default: object = None) -> object:
        if not isinstance(key, str):
            return default
        try:
            return self[key]
        except KeyError:
            return default

    def binds_kernel_name(self, name: str) -> bool:
        """Whether the runtime, not the Agent, binds ``name`` in this namespace."""
        return name in self._kernel_ns

    def shadowed_runtime_names(self) -> dict[str, object]:
        """The Agent variables that hide a runtime name, by name."""
        return {
            name: dict.__getitem__(self, name)
            for name in self._kernel_ns
            if not name.startswith("_") and dict.__contains__(self, name)
        }

    def update_kernel(self, key: str, value: object) -> None:
        """Update a mutable kernel-layer entry."""
        self._kernel_ns[key] = value
        if not dict.__contains__(self, key):
            self._register_name(key, value, from_kernel=True)

    def delete_kernel(self, key: str) -> None:
        """Remove a mutable kernel-layer entry when a per-step injection expires."""
        self._kernel_ns.pop(key, None)
        self._reregister_name(key)

    def public_name_set(self) -> set[str]:
        return self._name_registry.public_name_set()

    def public_name_list(self) -> list[str]:
        return self._name_registry.public_name_list()

    def resolve_public_name(self, name: str) -> object | None:
        return self._name_registry.resolve_public(name)

    def durable_items(self) -> dict[str, object]:
        """Return the task-owned ordinary state eligible for a generation."""
        return {
            name: super(TaskExecutionNamespace, self).__getitem__(name)
            for name in sorted(self._name_registry.durable_name_set())
            if super(TaskExecutionNamespace, self).__contains__(name)
        }

    def durable_value_items(self) -> dict[str, object]:
        """Return ordinary values and functions for the generation value graph.

        A bare top-level Handle is excluded entirely: it is exported through
        ``handle_bindings`` instead. A Handle nested inside a kept value stays
        in place here; ``durable_value_graph`` encodes it by reference.
        """

        return {
            name: value
            for name, value in self.durable_items().items()
            if not is_handle_value(value)
        }

    def _enclosing_container_ids(self) -> frozenset[int]:
        """The containers that enclose every durable binding: the namespace.

        The one namespace-root rule both the Handle binding walk and the
        ``[Handles]`` container observation read, so a name bound to the
        namespace itself (``g = globals()``) is a back-edge to the root for
        both.
        """

        return frozenset({id(self)})

    def _durable_handle_pairs(
        self, walked: AbstractSet[str] | None = None
    ) -> list[tuple[NamespacePath, BaseHandle]]:
        """Every Handle reachable from a durable name, each with its path.

        ``walked`` names the values to walk when the pickler has already
        entered every other one without meeting a Handle; a bare Handle under
        any name is still reported. ``None`` walks every value.
        """

        enclosing = self._enclosing_container_ids()
        pairs: list[tuple[NamespacePath, BaseHandle]] = []
        for public_path in sorted(self._name_registry.durable_name_set()):
            if not super().__contains__(public_path):
                continue
            value = super().__getitem__(public_path)
            if walked is not None and public_path not in walked:
                if is_handle_value(value):
                    pairs.append(((public_path,), value))
                continue
            pairs.extend(
                _iter_handle_bindings(
                    value,
                    (public_path,),
                    enclosing_container_ids=enclosing,
                )
            )
        return pairs

    def _retire_rebound_detached_handles(
        self, durable_pairs: list[tuple[NamespacePath, BaseHandle]]
    ) -> None:
        """Retire every detached Handle the Agent bound under a durable name."""

        rebound_ids = {id(handle) for _, handle in durable_pairs}
        for original_path, handle in tuple(self._detached_handles.items()):
            if id(handle) in rebound_ids:
                del self._detached_handles[original_path]

    def _handle_binding_pairs(
        self, durable_pairs: list[tuple[NamespacePath, BaseHandle]] | None
    ) -> list[tuple[NamespacePath, BaseHandle]]:
        """Durable Handles, then every still-detached Handle under its root."""

        if durable_pairs is None:
            durable_pairs = self._durable_handle_pairs()
        self._retire_rebound_detached_handles(durable_pairs)
        detached_pairs: list[tuple[NamespacePath, BaseHandle]] = [
            ((DETACHED_HANDLES_ROOT, original_path), handle)
            for original_path, handle in sorted(self._detached_handles.items())
        ]
        return durable_pairs + detached_pairs

    def handle_bindings(
        self, durable_pairs: list[tuple[NamespacePath, BaseHandle]] | None = None
    ) -> tuple[NamespaceHandleBinding, ...]:
        """Return typed public Handle identities outside the value graph.

        Finds a Handle at any depth inside a durable name's value -- not only
        a bare top-level binding -- and every detached Handle under
        ``DETACHED_HANDLES_ROOT``. ``durable_pairs`` is what a dump already
        found, so the values are not walked again.
        """

        bindings: list[NamespaceHandleBinding] = []
        for path, handle in self._handle_binding_pairs(durable_pairs):
            identity = handle.identity_data()
            if not isinstance(identity, dict):
                raise TypeError(
                    "TaskExecutionNamespace.handle_bindings: Handle identity "
                    f"must be an object; path={path!r} "
                    f"actual={type(identity).__name__!r}"
                )
            bindings.append(
                NamespaceHandleBinding(
                    public_path=render_namespace_path(path),
                    path=path,
                    handle_type=type(handle).__name__,
                    identity=_identity_items(identity),
                )
            )
        return tuple(bindings)

    def durable_value_graph(
        self, *, object_limit_bytes: int | None = None
    ) -> DurableValueGraph:
        """Encode ``durable_value_items`` for the generation value graph.

        Each value is pickled first on its own; the Handle binding walk runs
        only over the values the pickler met a Handle in or could not encode.
        The namespace itself and every nested Handle the walk reports are
        encoded by reference and resolved when the graph is restored.
        The names the dump omits -- a buffer over ``object_limit_bytes``, or
        a value that cannot be pickled -- are remembered until the next dump
        and stated on their Variable rows.
        """

        items = self.durable_value_items()
        encodings = encode_names(
            items,
            current_namespace=self,
            object_limit_bytes=object_limit_bytes,
            record_sharing=True,
        )
        durable_pairs = self._durable_handle_pairs(
            encodings.reaching_handles | encodings.omitted.keys()
        )
        nested_handle_paths: dict[int, list[NamespacePath]] = {}
        for path, handle in durable_pairs:
            if len(path) > 1:
                nested_handle_paths.setdefault(id(handle), []).append(path)
        # A function that reads `me` carries a copy of it; me.packages is a
        # Plugin Handle whose class a restoring process has not imported, so
        # the copy names it by reference and the restore leaves it unset.
        binding = self._kernel_ns.get("me")
        packages = getattr(binding, "packages", None)
        if isinstance(packages, BaseHandle):
            nested_handle_paths.setdefault(id(packages), []).append(("me", "packages"))
        self._checkpoint_omissions = {}
        dumped = complete_value_graph(
            items,
            encodings,
            ValueGraphEncoding(
                current_namespace=self,
                nested_handle_paths={
                    handle_id: tuple(paths)
                    for handle_id, paths in nested_handle_paths.items()
                },
            ),
            object_limit_bytes=object_limit_bytes,
        )
        self._checkpoint_omissions = dict(dumped.omitted)
        return DurableValueGraph(
            dump=dumped,
            durable_handle_pairs=durable_pairs,
            content_digests=encodings.digests(),
        )

    def restore_durable_items(self, items: dict[str, object]) -> None:
        """Restore ordinary values into the public namespace."""

        self.reset_from()
        for name, value in items.items():
            self[name] = value

    def build_restored_handles(
        self,
        bindings: tuple[RestoredHandleBinding, ...],
    ) -> tuple[tuple[NamespacePath, BaseHandle], ...]:
        """Build every host-resolved Handle before any of them is installed."""

        built: list[tuple[NamespacePath, BaseHandle]] = []
        for binding in bindings:
            handle_class = resolve_declared_handle_class(binding.handle_type)
            handle = handle_class.model_validate(dict(binding.data))
            if not isinstance(handle, BaseHandle):
                raise TypeError(
                    "TaskExecutionNamespace.build_restored_handles: resolved type "
                    f"is not BaseHandle; public_path={binding.public_path!r} "
                    f"handle_type={binding.handle_type!r}"
                )
            restore_handle_states(handle, binding.states)
            built.append((binding.path, handle))
        return tuple(built)

    def install_restored_handles(
        self,
        handles: tuple[tuple[NamespacePath, BaseHandle], ...],
        *,
        placed_paths: frozenset[NamespacePath],
    ) -> None:
        """Bind every built Handle the value graph did not already place.

        A single-segment path is an ordinary top-level assignment. A nested
        path the value graph placed while it loaded needs nothing more. Every
        other nested Handle -- its container is gone, or it was already
        detached -- is detached under its original rendered path, never
        dropped and never given a fabricated container.
        """

        for path, handle in handles:
            root_name = path[0]
            if not isinstance(root_name, str):
                raise TypeError(
                    "TaskExecutionNamespace.install_restored_handles: a "
                    "namespace path's first segment is always the public "
                    f"name it is bound under; actual={type(root_name).__name__!r}"
                )
            if len(path) == 1:
                self[root_name] = handle
                continue
            if path in placed_paths:
                continue
            self._detached_handles[_detached_handle_key(path)] = handle

    def prepare_step_runtime(
        self,
        preparation: StepRuntimePreparation,
    ) -> StepRuntimeBinding:
        """Install a fresh reserved me binding over the exact live namespace."""

        if (
            preparation.context_id != self._ctx.context_id
            or preparation.run_id != self._ctx.run_id
        ):
            raise ValueError(
                "Step preparation does not belong to this sandbox's Context and Run"
            )
        current_step = preparation.step
        return_contract = materialize_return_contract(preparation.return_contract)
        self._function_provenance_bound = preparation.function_provenance_bound
        self._clear_context_handles()
        dashboard = _build_dashboard_handle(preparation)
        binding = StepRuntimeBinding(
            goal=preparation.context.goal,
            endpoint_id=preparation.endpoint_id,
            step=current_step,
            workspace=preparation.workdir,
            agentdir=preparation.shared,
            userdir=preparation.user_root,
            settings=preparation.settings,
            started_at=render_iso_timestamp(
                float(preparation.started_at),
                timezone_name=preparation.settings.user_timezone,
            ),
            opened_message_id=preparation.context.opened_message_id,
            context=_build_context_handle(preparation),
            parent=_build_parent_channel_handle(preparation),
            mailbox=MailboxTimeline(
                current_step=current_step,
                snapshots={
                    historical.step: _bind_runtime_mailbox_messages(
                        historical.mailbox,
                        historical.step,
                        preparation.mailbox_handle_bindings,
                        preparation.mailbox_body_bindings,
                    )
                    for historical in preparation.historical_mailbox_snapshots
                }
                | {
                    current_step: _bind_runtime_mailbox_messages(
                        preparation.mailbox,
                        current_step,
                        preparation.mailbox_handle_bindings,
                        preparation.mailbox_body_bindings,
                    )
                },
            ),
            dashboard=dashboard,
            packages=_build_packages_handle(preparation),
            detached_handles=MappingProxyType(dict(self._detached_handles)),
        )
        self.update_kernel("me", binding)
        self.update_kernel("_return_contract", return_contract)
        self.update_kernel(
            "_return_contract_excerpt",
            None
            if return_contract is None
            else preparation.context.return_contract_excerpt,
        )
        self.update_kernel("_goal_return", preparation.goal_return)
        bound_work_item_ids = public_work_item_ids(dict(self), self._kernel_ns)
        for work_item_binding in preparation.work_item_bindings:
            handle = _build_step_work_item_handle(work_item_binding)
            item_id = str(work_item_binding.object_data().get("work_item_id") or "")
            if item_id and item_id in bound_work_item_ids:
                continue
            public_name = work_item_binding.public_name
            if (
                not public_name
                or public_name.startswith("_")
                or public_name == "me"
                or public_name in self._kernel_ns
                or public_name in self._context_handle_names
                or dict.__contains__(self, public_name)
            ):
                public_name = mint_for_handle(
                    handle,
                    agent_layer=dict(self),
                    kernel_layer=self._kernel_ns,
                )
            if not public_name or public_name.startswith("_"):
                raise ValueError(
                    "TaskExecutionNamespace.prepare_step_runtime: WorkItem binding "
                    "public_name must be a non-private name; "
                    f"actual={public_name!r} step={current_step!r}"
                )
            if public_name == "me" or public_name in self._kernel_ns:
                raise ValueError(
                    "TaskExecutionNamespace.prepare_step_runtime: WorkItem binding "
                    "collides with a kernel name; "
                    f"public_name={public_name!r} step={current_step!r}"
                )
            if public_name in self._context_handle_names:
                raise ValueError(
                    "TaskExecutionNamespace.prepare_step_runtime: duplicate WorkItem "
                    "binding public name; "
                    f"public_name={public_name!r} step={current_step!r}"
                )
            self.update_kernel(public_name, handle)
            self._context_handle_names.add(public_name)
            if item_id:
                bound_work_item_ids[item_id] = public_name
        for mcp_eager_binding in preparation.mcp_eager_handle_bindings:
            public_name = mcp_eager_binding.public_name
            if not public_name or public_name.startswith("_"):
                raise ValueError(
                    "TaskExecutionNamespace.prepare_step_runtime: eager MCP "
                    "Handle binding public_name must be a non-private name; "
                    f"actual={public_name!r} step={current_step!r}"
                )
            if public_name == "me" or public_name in self._kernel_ns:
                raise ValueError(
                    "TaskExecutionNamespace.prepare_step_runtime: eager MCP "
                    "Handle binding collides with a kernel name; "
                    f"public_name={public_name!r} step={current_step!r}"
                )
            # Unlike work_item_bindings above, this is a normal agent-layer
            # assignment (not update_kernel): the resulting MCPHandle must
            # persist across later Steps exactly like a model-constructed
            # Handle, not be rebuilt fresh into the kernel layer every Step.
            self[public_name] = _build_step_work_item_handle(mcp_eager_binding)
        return binding

    def prepare_code_runtime(self, preparation: CodeRuntimePreparation) -> None:
        """Install only initial args for one isolated Code Resource."""

        self._clear_context_handles()
        if "me" in self._kernel_ns:
            self.delete_kernel("me")
        self.update_kernel("args", materialize_python_arguments(preparation.args))
        self.update_kernel("_return_contract", None)
        self.update_kernel("_return_contract_excerpt", None)
        self.update_kernel("_goal_return", False)

    def _bound_handles(self) -> list[_BoundHandle]:
        """Every Handle a public path reaches, released or not, in listing order.

        The one walk of where a Handle can be bound: the runtime's
        ``me.dashboard`` and, for a Context with a parent Context, ``me.parent``, a
        durable name, one level inside a container bound
        to one (MBX-011, first_contact_disclosure.toml), detached under the
        detached root, and a name the runtime binds for the Step. The
        observation lists these and the per-Step state refresh reaches these,
        so neither can see a Handle the other does not.
        """

        bound: list[_BoundHandle] = []
        me = self._kernel_ns.get("me")
        if isinstance(me, StepRuntimeBinding) and is_handle_value(me.dashboard):
            bound.append(
                _BoundHandle(
                    public_path="me.dashboard",
                    handle_type="UserChannelHandle",
                    handle=me.dashboard,
                )
            )
        if isinstance(me, StepRuntimeBinding) and is_handle_value(me.parent):
            bound.append(
                _BoundHandle(
                    public_path="me.parent",
                    handle_type="ChannelHandle",
                    handle=me.parent,
                )
            )
        if isinstance(me, StepRuntimeBinding) and is_handle_value(me.context):
            bound.append(
                _BoundHandle(
                    public_path="me.context",
                    handle_type="AgentHandle",
                    handle=me.context,
                )
            )
        for public_path in sorted(self._name_registry.durable_name_set()):
            if not super().__contains__(public_path):
                continue
            value = super().__getitem__(public_path)
            if is_handle_value(value):
                bound.append(
                    _BoundHandle(
                        public_path=public_path,
                        handle_type=type(value).__name__,
                        handle=value,
                    )
                )
                continue
            if isinstance(value, (list, tuple, dict)) and (
                id(value) not in self._enclosing_container_ids()
            ):
                bound.extend(_container_bound_handles(public_path, value))
        if self._detached_handles:
            self._retire_rebound_detached_handles(self._durable_handle_pairs())
        for original_path, detached in sorted(self._detached_handles.items()):
            bound.append(
                _BoundHandle(
                    public_path=render_namespace_path(
                        (DETACHED_HANDLES_ROOT, original_path)
                    ),
                    handle_type=type(detached).__name__,
                    handle=detached,
                )
            )
        for public_path in sorted(self._context_handle_names):
            value = self._kernel_ns.get(public_path)
            if value is None or not is_handle_value(value):
                raise TypeError(
                    "TaskExecutionNamespace._bound_handles: context handle "
                    "binding is missing or invalid; "
                    f"public_name={public_path!r} actual={type(value).__name__!r}"
                )
            bound.append(
                _BoundHandle(
                    public_path=public_path,
                    handle_type=type(value).__name__,
                    handle=value,
                )
            )
        return bound

    def apply_handle_states(
        self,
        assignments: tuple[HandleStateAssignment, ...],
    ) -> None:
        """Set host-resolved states on every bound Handle each assignment names.

        Whether a Handle was released is the holder's own fact and is not
        written here.
        """

        assignments_by_key = {
            _handle_identity_key(
                assignment.handle_type, assignment.identity
            ): assignment
            for assignment in assignments
        }
        for bound in self._bound_handles():
            assignment = assignments_by_key.get(
                _handle_identity_key(
                    bound.handle_type,
                    validate_json_object_projection(
                        bound.handle.identity_data(),
                        location="TaskExecutionNamespace.apply_handle_states",
                    ),
                )
            )
            if assignment is not None:
                restore_handle_states(bound.handle, assignment.states)
                if assignment.details is not None:
                    for name, value in assignment.details.items():
                        field = type(bound.handle).model_fields.get(name)
                        if field is not None and not field.frozen:
                            # The authority's details are JSON; the Handle's
                            # field owns its type, so the value is validated
                            # into it instead of stored as the raw object.
                            type(
                                bound.handle
                            ).__pydantic_validator__.validate_assignment(
                                bound.handle, name, value
                            )

    def observe_data_plane(
        self,
        *,
        step_id: StepId | None,
        value_limit: int,
        hard_limit_bytes: int,
        top_n: int,
        content_digests: Mapping[str, str] | None = None,
    ) -> AgentDataPlaneNamespaceObservation:
        """Project functions, handles, and variables from this live namespace.

        A Variable whose value has the content digest its last summary was
        taken under keeps that summary's excerpt and fingerprint, so an
        unchanged value is not summarized again. ``content_digests`` is what a
        dump already computed; without it each value is pickled for its digest.
        """

        if value_limit < 1:
            raise ValueError(
                "TaskExecutionNamespace.observe_data_plane: value_limit must be "
                f"positive; actual={value_limit}"
            )
        # A Handle is listed for as long as it is bound: released is the one
        # fact that removes it, and no capability state does.
        handles = [
            AgentDataPlaneHandleObservation(
                public_path=bound.public_path,
                handle_type=bound.handle_type,
                lifecycle_kind=handle_lifecycle_kind(bound.handle),
                state=project_local_handle_state(bound.handle),
            )
            for bound in self._bound_handles()
            if not bound.handle.consumed
        ]
        variables: list[AgentDataPlaneVariable] = []
        flat_handle_container_public_paths: set[str] = set()
        variable_values = self._variable_values()
        if content_digests is None:
            content_digests = encode_names(
                variable_values,
                current_namespace=self,
                object_limit_bytes=None,
                record_sharing=False,
            ).digests()
        summaries: dict[str, _VariableSummary] = {}
        for public_path, value in variable_values.items():
            content_digest = content_digests.get(public_path)
            excerpt, fingerprint = self._summary_of(
                public_path,
                value,
                value_limit=value_limit,
                content_digest=content_digest,
            )
            if content_digest is not None:
                summaries[public_path] = _VariableSummary(
                    content_digest=content_digest,
                    value_type=type(value).__name__,
                    fingerprint=fingerprint,
                    excerpt=excerpt,
                    value_limit=value_limit,
                )
            # The container itself renders as an ordinary Variable; the
            # Handles among its elements are listed by `_bound_handles`.
            # Stamped here, never there: a container whose every direct
            # element is itself a Handle is "flat", read by
            # `render_handles_section` to skip rendering its per-element rows
            # -- the list of Handle observations itself is unaffected, so
            # disclosure (`handle_bindings()`/`namespace_handle_types`) and
            # recovery keep reading the exact same complete data.
            if (
                isinstance(value, (list, tuple, dict))
                and id(value) not in self._enclosing_container_ids()
                and _is_flat_handle_container(value)
            ):
                flat_handle_container_public_paths.add(public_path)
            variables.append(
                AgentDataPlaneVariable(
                    public_path=public_path,
                    value_type=type(value).__name__,
                    bounded_value_excerpt=excerpt,
                    value_fingerprint=fingerprint,
                    estimated_bytes=(
                        self._var_memory[public_path].bytes_estimate
                        if public_path in self._var_memory
                        else estimate_render_bytes(value)
                    ),
                    last_changed_step_id=self._var_changed_step.get(public_path),
                    checkpoint_omission=self._checkpoint_omissions.get(public_path),
                )
            )
        memory_report = build_memory_report(
            {
                variable.public_path: VariableMemoryItem(
                    name=variable.public_path,
                    type_name=variable.value_type,
                    bytes_estimate=variable.estimated_bytes,
                    reason=(
                        "oversized_resident"
                        if is_oversized_resident_variable(variable.estimated_bytes)
                        else "prompt_observation"
                    ),
                )
                for variable in variables
            },
            hard_limit_bytes=hard_limit_bytes,
            top_n=top_n,
        )
        self._variable_summaries = summaries
        stamped = stamp_function_provenance(
            previous=self._previous_functions,
            observed=self._observed_functions(),
            step_id=step_id,
        )
        self._previous_functions = stamped
        return AgentDataPlaneNamespaceObservation(
            functions=tuple(function.agent_function() for function in stamped),
            handles=tuple(handles),
            variables=tuple(variables),
            variable_memory_total_bytes=memory_report.total_bytes,
            read_public_paths=tuple(sorted(self._last_flushed_reads)),
            flat_handle_container_public_paths=frozenset(
                flat_handle_container_public_paths
            ),
        )

    def _variable_values(self) -> dict[str, SandboxNamespaceValue]:
        """Every value observe_data_plane renders as a Variable, by name."""

        values: dict[str, SandboxNamespaceValue] = {}
        for public_path in sorted(self._name_registry.durable_name_set()):
            if not super().__contains__(public_path):
                continue
            value = super().__getitem__(public_path)
            if inspect.isfunction(value) or is_handle_value(value):
                continue
            values[public_path] = value
        return values

    def _summary_of(
        self,
        public_path: str,
        value: object,
        *,
        value_limit: int,
        content_digest: str | None,
    ) -> tuple[str, str]:
        """The excerpt and fingerprint of one Variable, reused where unchanged.

        A summary is reused only under the content digest and type it was
        taken for, and an excerpt only for the limit it was bounded by.
        """

        known = self._variable_summaries.get(public_path)
        if (
            known is None
            or content_digest is None
            or known.content_digest != content_digest
            or known.value_type != type(value).__name__
        ):
            return build_value_excerpt(value, value_limit), value_fingerprint(value)
        excerpt = (
            known.excerpt
            if known.excerpt is not None and known.value_limit == value_limit
            else build_value_excerpt(value, value_limit)
        )
        return excerpt, known.fingerprint

    def _observed_functions(self) -> tuple[ObservedFunction, ...]:
        """Project every durable public function the live namespace now holds."""

        observed: list[ObservedFunction] = []
        for public_path in sorted(self._name_registry.durable_name_set()):
            if not super().__contains__(public_path):
                continue
            value = super().__getitem__(public_path)
            if not inspect.isfunction(value):
                continue
            observed.append(
                ObservedFunction(
                    public_path=public_path,
                    signature=str(inspect.signature(value)),
                    documentation_summary=(inspect.getdoc(value) or "").split("\n", 1)[
                        0
                    ],
                    body_fingerprint=function_body_fingerprint(value),
                    is_coroutine=inspect.iscoroutinefunction(value),
                )
            )
        return tuple(observed)

    def seed_function_provenance(
        self, functions: tuple[AgentDataPlaneFunction, ...]
    ) -> None:
        """Seed the provenance baseline from a restored generation's observation.

        Called once after a namespace restore, before the next
        ``observe_data_plane`` call, so incremental stamping resumes from the
        last persisted fact instead of treating every live function as newly
        introduced.

        The body fingerprint is not carried in the restored observation and is
        not stored twice: the restored function objects are the ones the
        pre-restart generation observed, so fingerprinting them here reproduces
        exactly what that generation compared against. A restored entry whose
        function did not come back -- the value graph was lost -- leaves the
        baseline, so the next Step that defines that name introduces it.
        """

        restored = {function.public_path: function for function in functions}
        self._previous_functions = tuple(
            StampedFunction.of(
                observed,
                created_step_id=restored[observed.public_path].created_step_id,
                last_modified_step_id=restored[
                    observed.public_path
                ].last_modified_step_id,
            )
            for observed in self._observed_functions()
            if observed.public_path in restored
        )

    def seed_variable_provenance(
        self, variables: tuple[AgentDataPlaneVariable, ...]
    ) -> None:
        """Seed the change-stamp baseline from a restored generation's observation.

        Called once after a namespace restore, before the next
        ``observe_data_plane`` call, so `last_changed_step_id` survives a
        runtime replacement instead of resetting to `None` for every restored
        name (PROMPT-TAIL-008, the same carry `seed_function_provenance`
        already performs for Functions). A restored Variable whose change
        stamp is unknown seeds no stamp for that name.
        """

        for variable in variables:
            if variable.last_changed_step_id is not None:
                self._var_changed_step[variable.public_path] = (
                    variable.last_changed_step_id
                )
        self._seed_variable_fingerprints(variables)

    def _seed_variable_fingerprints(
        self, variables: tuple[AgentDataPlaneVariable, ...]
    ) -> None:
        """Keep each restored Variable's fingerprint under its restored digest.

        A restored value is the value the generation observed, so the
        fingerprint that observation took still describes it; the excerpt is
        taken again, because the limit that bounded it may have changed.
        """

        rows = {
            variable.public_path: variable
            for variable in variables
            if variable.value_fingerprint is not None
            and variable.checkpoint_omission is None
        }
        restored = {
            public_path: value
            for public_path, value in self._variable_values().items()
            if public_path in rows
            and rows[public_path].value_type == type(value).__name__
        }
        digests = encode_names(
            restored,
            current_namespace=self,
            object_limit_bytes=None,
            record_sharing=False,
        ).digests()
        for public_path, content_digest in digests.items():
            fingerprint = rows[public_path].value_fingerprint
            if fingerprint is None:
                continue
            self._variable_summaries[public_path] = _VariableSummary(
                content_digest=content_digest,
                value_type=type(restored[public_path]).__name__,
                fingerprint=fingerprint,
                excerpt=None,
                value_limit=None,
            )

    def function_provenance(self, public_path: str) -> AgentDataPlaneFunction | None:
        """Look up the most recently observed provenance for one function.

        Backs ``man()``'s Step-reference rendering with the same fact the
        ``[Functions]`` data-plane section was built from, without a second
        observation pass. A Step whose preparation bound no provenance answers
        nothing here: `man()` then renders the function's contract and stops,
        the same rendering a function with no recorded provenance already gets
        (RETRIEVAL-001).
        """

        if not self._function_provenance_bound:
            return None
        for function in self._previous_functions:
            if function.public_path == public_path:
                return function.agent_function()
        return None

    def _queue_last_name_work_cancel(self, key: str, value: object) -> None:
        payload = last_public_name_of_open_item(
            name=key,
            value=value,
            agent_layer=dict(self),
            kernel_layer=self._kernel_ns,
        )
        if payload is None:
            return
        self._pending_work_cancels = merge_pending_cancel(
            self._pending_work_cancels, payload
        )

    def take_pending_work_item_cancels(self) -> list[JsonObject]:
        payloads = list(self._pending_work_cancels)
        self._pending_work_cancels = []
        return payloads

    def _record_variable_write(self, key: str, value: object) -> None:
        self._var_step[key] = self._current_step
        if is_handle_value(value):
            self._handle_registry[key] = value
        else:
            self._handle_registry.pop(key, None)
        self._register_name(key, value, from_kernel=False)
        self._memory_dirty.add(key)
        self._stamp_variable_changed(key)
        self._ctx._step_variable_set_count += 1
        self._ctx._step_variable_touched_names.add(key)

    def _stamp_variable_changed(self, key: str) -> None:
        """Record the current Step as this name's last-changed Step.

        Called from exactly the two places that already mark a name
        memory-dirty: an assignment (`_record_variable_write`) and a read of a
        mutable value (`__getitem__`). A read before any Step has begun
        (`self._ctx.current_step_id` still `None`) stamps nothing, which only
        happens before the sandbox's first Step ever runs.
        """

        current_step_id = self._ctx.current_step_id
        if current_step_id is not None:
            self._var_changed_step[key] = current_step_id

    def _drop_variable_state(self, key: str) -> None:
        self._handle_registry.pop(key, None)
        self._reregister_name(key)
        self._var_step.pop(key, None)
        self._var_changed_step.pop(key, None)
        self._variable_summaries.pop(key, None)
        removed = self._var_memory.pop(key, None)
        if removed is not None:
            self._memory_total_bytes = max(
                self._memory_total_bytes - removed.bytes_estimate,
                0,
            )
        self._memory_dirty.discard(key)
        self._ctx._step_variable_delete_count += 1
        self._ctx._step_variable_touched_names.add(key)

    def drain_module_changes(self) -> list[dict[str, Any]]:
        """Return and clear the accumulated module/function change list."""
        changes = list(self._module_changes)
        self._module_changes.clear()
        return changes

    def flush_memory_accounting(
        self,
        *,
        hard_limit_bytes: int,
        top_n: int,
        max_depth: int,
        max_nodes: int,
        full_recompute_interval_steps: int,
    ):
        """Flush event-driven variable memory accounting and return a report.

        The accounting is driven by variable reads/writes/deletes and a low
        frequency full recompute fallback. It never deletes kernel-owned
        variables; hard-limit enforcement is reported as a recoverable failed
        step by exec_flow.
        """
        should_full_recompute = (
            full_recompute_interval_steps > 0
            and self._current_step - self._last_full_memory_recompute_step
            >= full_recompute_interval_steps
        )
        dirty = set(self.keys()) if should_full_recompute else set(self._memory_dirty)
        if should_full_recompute:
            self._var_memory.clear()
            self._memory_total_bytes = 0
            self._last_full_memory_recompute_step = self._current_step

        for key in sorted(dirty):
            if not dict.__contains__(self, key):
                continue
            value = super().__getitem__(key)
            previous = self._var_memory.get(key)
            if should_skip_memory_deep_scan(key, value):
                size = 0
                reason = "skipped_non_user_data"
            else:
                size, reason = estimate_object_size(
                    value,
                    max_depth=max_depth,
                    max_nodes=max_nodes,
                )
            item = VariableMemoryItem(
                name=key,
                type_name=type(value).__name__,
                bytes_estimate=int(size),
                reason=reason,
            )
            if previous is not None:
                self._memory_total_bytes = max(
                    self._memory_total_bytes - previous.bytes_estimate,
                    0,
                )
            self._var_memory[key] = item
            self._memory_total_bytes += item.bytes_estimate

        self._memory_dirty.clear()
        self._last_flushed_reads = frozenset(self._read_step_names)
        self._read_step_names.clear()
        return build_memory_report(
            self._var_memory,
            hard_limit_bytes=hard_limit_bytes,
            top_n=top_n,
        )

    def reset_from(self) -> None:
        """Reset the agent layer for task switch.

        Clears all agent-visible variables; the kernel layer (_kernel_ns) is
        unchanged — tools, built-ins, and per-step injections remain accessible.
        """
        self._clear_context_handles()
        super().clear()
        self._install_kernel_builtins_binding()
        self._rebuild_name_registry()
        self._module_changes.clear()
        self._current_step = 0
        self._var_step.clear()
        self._var_changed_step.clear()
        self._checkpoint_omissions.clear()
        self._variable_summaries.clear()
        self._var_memory.clear()
        self._memory_dirty.clear()
        self._read_step_names.clear()
        self._last_flushed_reads = frozenset()
        self._handle_registry.clear()
        self._pending_work_cancels = []
        self._detached_handles.clear()
        self._memory_total_bytes = 0
        self._last_full_memory_recompute_step = 0

    def _clear_context_handles(self) -> None:
        for public_name in tuple(self._context_handle_names):
            self.delete_kernel(public_name)
        self._context_handle_names.clear()

    def _register_name(self, key: str, value: object, *, from_kernel: bool) -> None:
        public, durable, kind = _classify_public_name(
            key,
            value,
            from_kernel=from_kernel,
        )
        self._name_registry.register(
            name=key,
            value=value,
            public=public,
            durable=durable,
            kind=kind,
        )

    def _reregister_name(self, key: str) -> None:
        """Make the registry describe whichever layer now answers for ``key``."""
        self._name_registry.remove(key)
        if dict.__contains__(self, key):
            self._register_name(key, dict.__getitem__(self, key), from_kernel=False)
        elif key in self._kernel_ns:
            self._register_name(key, self._kernel_ns[key], from_kernel=True)

    def _rebuild_name_registry(self) -> None:
        self._name_registry = SandboxNameRegistry()
        for key, value in self._kernel_ns.items():
            if isinstance(key, str):
                self._register_name(key, value, from_kernel=True)
        for key, value in super().items():
            if isinstance(key, str):
                self._register_name(key, value, from_kernel=False)


def bind_top_level_tool(
    declaration: ToolClassSpec,
    ctx: SandboxProcessContext,
) -> object:
    """Wrap a top-level Tool class into a ctx-bound callable with guidance emission."""
    bus = SandboxCtxBus(ctx)
    tool = DeferredTool(declaration, bus)
    tool_call = tool.__call__
    spec = tool.spec
    tool_name = spec.name
    sig_str = spec.signature
    full_doc = spec.description or f"Call {tool_name}()"
    pass_ctx_arg = declaration.pass_context
    check_failed = _root_check_failed(declaration)
    if not inspect.iscoroutinefunction(tool_call):
        require_synchronous_tool_performs_nothing(tool_name, spec)
        return _make_top_level_sync_bound(
            ctx=ctx,
            tool_call=tool_call,
            bus=bus,
            pass_ctx_arg=pass_ctx_arg,
            spec=spec,
            tool_name=tool_name,
            sig_str=sig_str,
            full_doc=full_doc,
            check_failed=check_failed,
        )
    return _make_top_level_async_bound(
        ctx=ctx,
        tool_call=tool_call,
        bus=bus,
        pass_ctx_arg=pass_ctx_arg,
        spec=spec,
        tool_name=tool_name,
        sig_str=sig_str,
        full_doc=full_doc,
        check_failed=check_failed,
    )


def _root_check_failed(declaration: ToolClassSpec) -> type[BaseException] | None:
    binding = declaration.check_failed
    if binding is None:
        return None
    exposed = resolve_sandbox_reference(binding.package, binding.module, binding.cls)
    if not isinstance(exposed, type) or not issubclass(exposed, BaseException):
        raise TypeError(f"Invalid tool exception binding: {binding!r}")
    return exposed


def _make_top_level_sync_bound(
    *,
    ctx: SandboxProcessContext,
    tool_call: Callable[..., object],
    bus: SandboxCtxBus,
    pass_ctx_arg: bool,
    spec: ToolSpec,
    tool_name: str,
    sig_str: str,
    full_doc: str,
    check_failed: type[BaseException] | None,
) -> object:
    contract_payload = tool_contract_payload(spec)

    def _sync(*args: object, **kwargs: object) -> object:
        return invoke_visible_tool_sync(
            ctx,
            tool_name=tool_name,
            signature=sig_str,
            description=full_doc,
            contract_payload=contract_payload,
            fn=tool_call,
            call_args=(bus, *args) if pass_ctx_arg else args,
            call_kwargs=kwargs,
        )

    return BoundSyncToolMethod(
        _sync,
        name=tool_name,
        qualname=tool_name,
        doc=full_doc,
        tool_signature=sig_str,
        kernel_binding_path=(tool_name,),
        check_failed=check_failed,
    )


def _make_top_level_async_bound(
    *,
    ctx: SandboxProcessContext,
    tool_call: Callable[..., object],
    bus: SandboxCtxBus,
    pass_ctx_arg: bool,
    spec: ToolSpec,
    tool_name: str,
    sig_str: str,
    full_doc: str,
    check_failed: type[BaseException] | None,
) -> object:
    contract_payload = tool_contract_payload(spec)

    async def _async(*args: object, **kwargs: object) -> object:
        return await invoke_visible_tool_async(
            ctx,
            tool_name=tool_name,
            signature=sig_str,
            description=full_doc,
            contract_payload=contract_payload,
            fn=tool_call,
            call_args=(bus, *args) if pass_ctx_arg else args,
            call_kwargs=kwargs,
        )

    return BoundToolMethod(
        _async,
        name=tool_name,
        qualname=tool_name,
        doc=full_doc,
        tool_signature=sig_str,
        kernel_binding_path=(tool_name,),
        check_failed=check_failed,
    )


def _build_agent_time_module() -> _types.ModuleType:
    """The Agent ``time`` module: the real clock, except that ``sleep`` is refused.

    Every clock reader (``time``, ``monotonic``, ``perf_counter``, ``time_ns``,
    ...) is the stdlib's own, so a Step measures real elapsed time. ``sleep`` is
    refused with the Agent facade's one refusal, because a Step does not wait.
    """

    agent_time = _types.ModuleType("time", time.__doc__)
    agent_time.__dict__.update(
        {name: value for name, value in time.__dict__.items() if name != "sleep"}
    )
    agent_time.__dict__["__getattr__"] = refusing_getattr(
        "time", lambda name: name == "sleep"
    )
    return agent_time


def _refuse_unoffered_from_import(
    module: _types.ModuleType, fromlist: SandboxNamespaceValue
) -> None:
    """Raise a facade's own refusal for ``from <facade> import <name>``.

    Without this, CPython turns the refusal a facade ``__getattr__`` raises
    into a bare "cannot import name" ImportError.
    """

    if not isinstance(fromlist, (tuple, list)):
        return
    for member in fromlist:
        if isinstance(member, str) and member != "*" and member not in module.__dict__:
            refuse = module.__dict__.get("__getattr__")
            if callable(refuse):
                try:
                    refuse(member)
                except NotAvailableInAStep:
                    raise
                except AttributeError:
                    continue


def _build_runtime_bridge_builtins(
    ctx: SandboxProcessContext,
    system_ns: dict[str, Any],
) -> tuple[dict[str, Any], Callable[[str, _types.ModuleType | None], None]]:
    """Build sandbox builtins owned by the runtime bridge.

    Phase-5 closure note: these hooks are active runtime ownership, not
    compatibility shims. They preserve agent-visible import/dir semantics while
    routing selected lookups through sandbox-owned state.

    ``time`` is a sandbox-owned module that
    is returned directly by ``__import__`` and the real-host fall-through never
    triggers for that name, so agent code cannot reach the real ``time.sleep``
    by import.
    """
    real_import = builtins.__import__
    real_dir = builtins.dir
    namespace_binding: dict[str, _types.ModuleType | None] = {
        "time": None,
    }

    def _runtime_bridge_import(
        name: str,
        globals_: SandboxNamespaceValue = None,
        locals_: SandboxNamespaceValue = None,
        fromlist: SandboxNamespaceValue = (),
        level: int = 0,
    ) -> SandboxNamespaceValue:
        if (
            level == 0
            and ctx.patch.get("execution_mode") != "code"
            and (name == "asyncio" or name.startswith("asyncio.") or name == "_asyncio")
        ):
            # Legacy Agent Steps keep their waiting contract. Managed Code
            # uses the native loop, as imported libraries already do.
            raise NotAvailableInAStep("asyncio", "import")
        runtime_bindings = (
            system_ns if ctx.namespace_ref is None else ctx.namespace_ref._kernel_ns
        )
        if level == 0 and name in runtime_bindings:
            runtime_value = runtime_bindings[name]
            if getattr(runtime_value, "_is_module", False):
                return runtime_value
        if level == 0 and name in namespace_binding:
            bound_module = namespace_binding[name]
            if bound_module is not None:
                _refuse_unoffered_from_import(bound_module, fromlist)
                return bound_module
        try:
            return real_import(name, globals_, locals_, fromlist, level)
        except ImportError:
            importlib.invalidate_caches()
            return real_import(name, globals_, locals_, fromlist, level)

    builtins_copy = dict(builtins.__dict__)

    _DIR_SENTINEL = object()

    def _runtime_bridge_dir(obj: object = _DIR_SENTINEL) -> object:
        if obj is not _DIR_SENTINEL:
            return real_dir(obj)
        frame = sys._getframe(1)
        public_names = _public_names_from_locals(frame.f_locals)
        if public_names is not None:
            return public_names
        return real_dir()

    def _set_namespace_binding(name: str, module: _types.ModuleType | None) -> None:
        namespace_binding[name] = module

    builtins_copy["__import__"] = _runtime_bridge_import
    builtins_copy["dir"] = _runtime_bridge_dir
    return builtins_copy, _set_namespace_binding


def _inject_builtin_modules(
    ctx: SandboxProcessContext,
    module_groups: dict[str, list[Any]],
    module_specs: dict[str, Any],
    system_ns: dict[str, Any],
) -> None:
    for plan in plan_builtin_modules(module_groups, module_specs):
        system_ns[plan.short_name] = build_module_obj(ctx, plan)


def _inject_top_level_tools(
    ctx: SandboxProcessContext, system_ns: dict[str, Any]
) -> None:
    for tool_spec in parse_tool_class_specs(
        list(ctx.patch.get("top_level_tool_specs", []))
    ):
        system_ns[tool_spec.contract.name] = bind_top_level_tool(tool_spec, ctx)


def build_system_namespace(
    ctx: SandboxProcessContext,
    tools: list[
        Any
    ],  # Type-boundary rationale: tool spec/object from runtime plugin; schema defined by each plugin
    module_groups: dict[
        str, list[Any]
    ],  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
) -> dict[str, Any]:
    """Build the sandbox-lifetime system namespace template.

    Built-in modules are injected from module_groups (pkgutil-discovered).
    Top-level tools such as `man` are pre-injected standalone.
    """
    system_ns: dict[str, Any] = {"__perdura_assert__": _AssertionMarker(ctx)}
    builtins_copy, set_namespace_binding = _build_runtime_bridge_builtins(
        ctx, system_ns
    )
    system_ns["__builtins__"] = builtins_copy
    agent_time = _build_agent_time_module()
    set_namespace_binding("time", agent_time)
    system_ns["time"] = agent_time
    system_ns["datetime"] = datetime

    # A tool failure interrupts the Agent as an exception; deciding what to do
    # next is a type decision, so the exception set has to be nameable in
    # Agent-authored `except` clauses without importing a runtime module path.
    # HandleNotReady / InteractionDeliveryFailed are raised into the step from
    # Handle.get(); CheckFailed stays verify.CheckFailed; KernelError is not
    # a catch-all. RunFailed is the one type the Agent raises rather than
    # catches: as a Step's last top-level statement it ends the Task as
    # failed, and raised anywhere else it is a correctable Step failure.
    for failure_type in (
        *AGENT_OPERATION_FAILURES,
        HandleNotReady,
        InteractionDeliveryFailed,
        RunFailed,
    ):
        system_ns[failure_type.__name__] = failure_type

    # `verify` is a root primitive (`module=""`), injected with the other
    # top-level tools by `_inject_top_level_tools`. `verify.CheckFailed` is an
    # attribute of that binding, not a second module.

    builtin_specs = parse_builtin_module_specs(
        list(ctx.patch.get("builtin_module_specs", []))
    )
    builtin_module_specs = {spec.module_name: spec for spec in builtin_specs}
    _inject_builtin_modules(ctx, module_groups, builtin_module_specs, system_ns)
    _inject_top_level_tools(ctx, system_ns)

    return system_ns


async def _zmq_reader_coro(
    ctx: SandboxProcessContext,
    ns: TaskExecutionNamespace,
    tool_maps: ToolMaps,
) -> None:
    """Read JSON messages from ZMQ DEALER socket and dispatch.

    exec commands are spawned as tasks so that the reader loop can continue
    receiving messages (e.g. syscall_result) while user code is executing.
    All other messages are handled inline (they are short synchronous operations
    or future resolutions).
    """
    if ctx.cmd_dealer_socket is None:
        raise RuntimeError("ctx.cmd_dealer_socket is None in _zmq_reader")
    loop = asyncio.get_running_loop()
    while True:
        try:
            frames = await ctx.cmd_dealer_socket.recv_multipart()
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.error(f"[bootstrap] ZMQ reader crashed: {type(exc).__name__}: {exc}")
            break
        if not frames:
            continue
        try:
            msg = json.loads(frames[0])
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            # The command may be the Step the Host is waiting on, and its
            # sequence cannot be read. Ending the process is the one report
            # the Host can read at once, as a stopped sandbox, instead of at the
            # Step deadline as a timeout.
            logger.error(
                f"[bootstrap] unreadable command frame, stopping: {exc} "
                f"raw={frames[0][:200]!r}"
            )
            raise
        logger.debug(f"[bootstrap] zmq recv type={msg.get('type')!r}")
        dispatch_command(msg, ctx, ns, tool_maps, loop)


def _drop_dangerous_capabilities() -> None:
    """Drop dangerous Linux capabilities from the sandbox process via capset(2).

    Defense-in-depth layer beneath seccomp: even if a seccomp filter is
    bypassed, the process cannot escalate privileges because the kernel
    capability bits are cleared.

    Capabilities dropped:
        CAP_SYS_ADMIN   (1 << 21) — mount, unshare, perf_event_open, …
        CAP_SYS_PTRACE  (1 << 19) — ptrace any process
        CAP_NET_ADMIN   (1 << 12) — configure network interfaces / iptables
        CAP_SYS_MODULE  (1 << 16) — load / unload kernel modules
        CAP_SYS_RAWIO   (1 << 17) — raw I/O ports and /dev/mem access

    The Linux implementation calls the stable capset(2) kernel ABI through
    ctypes. Non-Linux platforms skip this Linux-only hardening step.
    """
    if sys.platform != "linux":
        return

    # Capability bit masks.
    CAP_NET_ADMIN = 1 << 12
    CAP_SYS_MODULE = 1 << 16
    CAP_SYS_RAWIO = 1 << 17
    CAP_SYS_PTRACE = 1 << 19
    CAP_SYS_ADMIN = 1 << 21
    DROP_MASK = (
        CAP_SYS_ADMIN | CAP_SYS_PTRACE | CAP_NET_ADMIN | CAP_SYS_MODULE | CAP_SYS_RAWIO
    )

    # struct __user_cap_header_struct { __u32 version; int pid; }
    # struct __user_cap_data_struct  { __u32 effective; __u32 permitted; __u32 inheritable; }
    # _LINUX_CAPABILITY_VERSION_3 = 0x20080522
    _VER3 = 0x20080522

    class _CapHeader(ctypes.Structure):
        _fields_: ClassVar[list] = [
            ("version", ctypes.c_uint32),
            ("pid", ctypes.c_int),
        ]  # ctypes metaclass requires untyped _fields_

    class _CapData(ctypes.Structure):
        _fields_: ClassVar[list] = [  # ctypes metaclass requires untyped _fields_
            ("effective", ctypes.c_uint32),
            ("permitted", ctypes.c_uint32),
            ("inheritable", ctypes.c_uint32),
        ]

    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    hdr = (_CapHeader * 1)(_CapHeader(version=_VER3, pid=0))
    data = (_CapData * 2)()

    # capget to read current capabilities.
    if libc.capget(hdr, data) != 0:
        errno = ctypes.get_errno()
        raise RuntimeError(
            f"[sandbox] capget failed errno={errno} — cannot read current capabilities before drop"
        )

    # Clear the dangerous bits from effective and permitted sets.
    # Inheritable set is left unchanged (typically already empty in containers).
    keep_mask = ~DROP_MASK & 0xFFFFFFFF
    data[0].effective &= keep_mask
    data[0].permitted &= keep_mask

    if libc.capset(hdr, data) != 0:
        errno = ctypes.get_errno()
        raise RuntimeError(
            f"[sandbox] capset failed errno={errno} — refusing to run sandbox with dangerous capabilities active"
        )
    # Verify the drop took effect by reading back the effective capabilities.
    verify_data = (_CapData * 2)()
    if libc.capget(hdr, verify_data) == 0:
        still_set = verify_data[0].effective & DROP_MASK
        if still_set:
            raise RuntimeError(
                f"[sandbox] capability drop verification failed — "
                f"effective bits still active: {still_set:#010x}"
            )
    logger.debug(
        "[sandbox] dangerous capabilities dropped (CAP_SYS_ADMIN, CAP_SYS_PTRACE, CAP_NET_ADMIN, CAP_SYS_MODULE, CAP_SYS_RAWIO)"
    )


def _install_namespaces() -> None:
    """Apply process-level security hardening after ZMQ connections are established.

    Network and PID namespace isolation belong to the process-launch bwrap
    boundary. This bootstrap-side step only drops dangerous Linux capabilities
    such as CAP_SYS_ADMIN and CAP_SYS_PTRACE.
    """
    _drop_dangerous_capabilities()


def _read_bootstrap_env() -> tuple[str, str, dict[str, Any], str, int]:
    cmd_addr = os.environ[PERDURA_ZMQ_CMD_ADDR_ENV]
    evt_addr = os.environ[PERDURA_ZMQ_EVT_ADDR_ENV]
    patch_config_path = Path(os.environ[PERDURA_PATCH_CONFIG_PATH_ENV]).resolve()
    runtime_identity = os.environ[PERDURA_RUNTIME_IDENTITY_ENV]
    if not runtime_identity.strip():
        raise ValueError("Sandbox routing identity must be nonempty")
    requested_at_ns_raw = os.environ.get(PERDURA_BOOT_REQUESTED_AT_NS_ENV, "0")
    requested_at_ns = int(requested_at_ns_raw) if requested_at_ns_raw.isdigit() else 0
    cfg_msg = json.loads(patch_config_path.read_text(encoding="utf-8"))
    if not isinstance(cfg_msg, dict):
        raise ValueError("Sandbox configuration must be an object")
    ipc_capability = cfg_msg.get("ipc_capability")
    if not isinstance(ipc_capability, str) or not ipc_capability:
        raise ValueError("Sandbox configuration requires a private IPC capability")
    context_id = cfg_msg["context_id"]
    run_id = cfg_msg["run_id"]
    if not isinstance(context_id, str) or not context_id.strip():
        raise ValueError("Sandbox configuration requires its actual Context identity")
    if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
        raise ValueError("Sandbox Run identity must be nonempty or explicitly absent")
    return cmd_addr, evt_addr, cfg_msg, runtime_identity, requested_at_ns


def _bootstrap_timing_ns(requested_at_ns: int) -> tuple[float, float, float]:
    bootstrap_entry_ms = 0.0
    if requested_at_ns > 0:
        bootstrap_entry_ms = max(0.0, (time.time_ns() - requested_at_ns) / 1_000_000.0)
    module_import_ms = max(
        0.0,
        (time.monotonic() - _MODULE_IMPORT_STARTED_AT) * 1000.0,
    )
    pre_main_ms = max(0.0, bootstrap_entry_ms - module_import_ms)
    return bootstrap_entry_ms, pre_main_ms, module_import_ms


def _build_bootstrap_boot_logger() -> Callable[[str], None]:
    # stdout=DEVNULL in process.py; write diagnostics to stderr (captured via PIPE).
    # capture real open BEFORE install_patches potentially replaces builtins.open.
    real_stderr = sys.stderr
    proc_open = open

    def _vmsize_mb() -> str:
        try:
            for line in proc_open("/proc/self/status", encoding="utf-8"):
                if line.startswith("VmSize:"):
                    return line.split()[1] + " kB"
        except Exception:
            return "?"
        return "?"

    def _boot(msg: str, level: str = "INFO") -> None:
        try:
            logger.log(level, f"[BOOT] {msg}  vmsize={_vmsize_mb()}")
        except Exception as exc:
            try:
                real_stderr.write(f"[BOOT] {msg}  vmsize={_vmsize_mb()}\n")
                real_stderr.flush()
            except Exception:
                logger.debug(f"[bootstrap] boot log write failed: {exc}")

    return _boot


def _spawn_writer_thread(
    evt_push: zmq.Socket,
) -> tuple[_stdlib_queue.SimpleQueue[list[bytes] | None], _threading.Thread]:
    write_queue: _stdlib_queue.SimpleQueue[list[bytes] | None] = (
        _stdlib_queue.SimpleQueue()
    )
    writer_thread = _threading.Thread(
        target=_zmq_writer_loop,
        args=(evt_push, write_queue),
        daemon=True,
        name="SandboxZMQWriter",
    )
    writer_thread.start()
    return write_queue, writer_thread


def _zmq_writer_loop(
    sock: zmq.Socket, q: _stdlib_queue.SimpleQueue[list[bytes] | None]
) -> None:
    while True:
        item = q.get()
        if item is None:
            break
        sock.send_multipart(item)


def _bootstrap_ipc(
    runtime_identity: str,
    cmd_addr: str,
    evt_addr: str,
    cfg_msg: dict[str, Any],
    ctx: SandboxProcessContext,
) -> tuple[
    float,
    float,
    zmq_asyncio.Socket,
    _stdlib_queue.SimpleQueue[list[bytes] | None],
    _threading.Thread,
]:
    hwm = int(cfg_msg.get("high_water_mark", 1000))
    heartbeat = heartbeat_for(float(cfg_msg["sandbox_silence_timeout"]))
    zmq_init_started_at = time.monotonic()
    sync_zmq_ctx = zmq.Context()
    evt_push = sync_zmq_ctx.socket(zmq.PUSH)
    evt_push.setsockopt(zmq.SNDHWM, hwm)
    evt_push.connect(evt_addr)

    async_zmq_ctx = zmq_asyncio.Context()
    cmd_dealer = async_zmq_ctx.socket(zmq.DEALER)
    cmd_dealer.setsockopt(zmq.SNDHWM, hwm)
    cmd_dealer.setsockopt(zmq.RCVHWM, hwm)
    cmd_dealer.setsockopt(zmq.IDENTITY, ctx.ipc_capability.encode())
    # Answered by libzmq's I/O thread, which is why the host can still tell a
    # sandbox that is merely busy from one that has stopped: this loop is
    # blocked inline in `dispatch_command` for the whole of a large namespace
    # dump, and the heartbeat is not.
    cmd_dealer.setsockopt(zmq.HEARTBEAT_IVL, heartbeat.interval_ms)
    cmd_dealer.setsockopt(zmq.HEARTBEAT_TIMEOUT, heartbeat.timeout_ms)
    zmq_init_ms = (time.monotonic() - zmq_init_started_at) * 1000.0

    dealer_connect_started_at = time.monotonic()
    cmd_dealer.connect(cmd_addr)
    dealer_connect_ms = (time.monotonic() - dealer_connect_started_at) * 1000.0

    ctx.pub_socket = evt_push
    ctx.cmd_dealer_socket = cmd_dealer

    write_queue, writer_thread = _spawn_writer_thread(evt_push)
    ctx.write_queue = write_queue

    return (
        zmq_init_ms,
        dealer_connect_ms,
        cmd_dealer,
        write_queue,
        writer_thread,
    )


async def _send_bootstrap_connected(
    *,
    cmd_dealer: zmq_asyncio.Socket,
    write_queue: _stdlib_queue.SimpleQueue[list[bytes] | None],
    runtime_identity: str,
    bootstrap_entry_ms: float,
    pre_main_ms: float,
    module_import_ms: float,
    zmq_init_ms: float,
    dealer_connect_ms: float,
) -> None:
    connection_payload = json.dumps(
        {
            "type": "zmq_connected",
            "bootstrap_entry_ms": bootstrap_entry_ms,
            "pre_main_ms": pre_main_ms,
            "module_import_ms": module_import_ms,
            "zmq_init_ms": zmq_init_ms,
            "dealer_connect_ms": dealer_connect_ms,
            "connected_send_ms": 0.0,
        },
        ensure_ascii=False,
    ).encode()
    await cmd_dealer.send_multipart([connection_payload])


async def _send_bootstrap_ready(
    *,
    cmd_dealer: zmq_asyncio.Socket,
    landlock_outcome: LandlockApplicationOutcome,
) -> None:
    ready_payload = json.dumps(
        {
            "type": "sandbox_ready",
            "ready_send_ms": 0.0,
            "landlock_outcome": landlock_outcome.value,
        },
        ensure_ascii=False,
    ).encode()
    await cmd_dealer.send_multipart([ready_payload])


def _run_bootstrap_step[BootstrapStepResult](
    label: str,
    boot: Callable[[str], None],
    action: Callable[[], BootstrapStepResult],
) -> BootstrapStepResult:
    try:
        return action()
    except Exception as exc:
        boot(f"{label} FAILED: {exc!r}")
        raise


async def _async_main() -> None:
    # Install die-with-parent before anything else so the sandbox is guaranteed
    # to exit if the kernel process dies, even during initialisation.
    install_pdeathsig()
    cmd_addr, evt_addr, cfg_msg, runtime_identity, requested_at_ns = (
        _read_bootstrap_env()
    )

    # Apply OS-level resource limits first, before any library initialisation.
    install_rlimits(cfg_msg)

    ctx = SandboxProcessContext(
        patch={},
        workdir=".",
        private_root=".",
        runtime_identity=runtime_identity,
        ipc_capability=cfg_msg["ipc_capability"],
        blob_namespace=os.environ[PERDURA_BLOB_NAMESPACE_ENV],
        context_id=ContextId(cfg_msg["context_id"]),
        run_id=None if cfg_msg["run_id"] is None else RunId(cfg_msg["run_id"]),
    )

    bootstrap_entry_ms, pre_main_ms, module_import_ms = _bootstrap_timing_ns(
        requested_at_ns
    )
    (
        zmq_init_ms,
        dealer_connect_ms,
        cmd_dealer,
        write_queue,
        writer_thread,
    ) = _bootstrap_ipc(
        runtime_identity=runtime_identity,
        cmd_addr=cmd_addr,
        evt_addr=evt_addr,
        cfg_msg=cfg_msg,
        ctx=ctx,
    )

    _boot = _build_bootstrap_boot_logger()
    await _send_bootstrap_connected(
        cmd_dealer=cmd_dealer,
        write_queue=write_queue,
        runtime_identity=runtime_identity,
        bootstrap_entry_ms=bootstrap_entry_ms,
        pre_main_ms=pre_main_ms,
        module_import_ms=module_import_ms,
        zmq_init_ms=zmq_init_ms,
        dealer_connect_ms=dealer_connect_ms,
    )

    _boot("zmq_connected sent")

    # Enter namespace isolation after ZMQ connections are established so the
    # already-connected sockets keep working while new outbound connections are blocked.
    _run_bootstrap_step("_install_namespaces", _boot, _install_namespaces)
    _boot("namespaces installed")

    _run_bootstrap_step("install_patches", _boot, lambda: install_patches(cfg_msg, ctx))
    _boot("patches installed")

    _run_bootstrap_step(
        "install_core_dump_signal_handlers",
        _boot,
        lambda: install_core_dump_signal_handlers(ctx),
    )
    _boot("core dump signal handlers installed")

    isolation_released = cfg_msg.get("isolation_released", False)
    process_mode = ProcessMode(cfg_msg.get("process_mode", ProcessMode.DENY.value))
    _run_bootstrap_step(
        "install_sandbox_restrictions",
        _boot,
        lambda: install_sandbox_restrictions(
            process_mode,
            isolation_released,
            guarantees=tuple(
                ProcessBoundaryGuarantee(value)
                for value in cfg_msg["process_boundary_guarantees"]
            ),
        ),
    )
    _boot("sandbox restrictions installed")

    _run_bootstrap_step(
        "activate_task_environment",
        _boot,
        lambda: activate_task_environment(
            os.path.join(cfg_msg["environment_root"], ".venv")
        ),
    )
    _boot("Task environment activated")

    tools, module_groups = _run_bootstrap_step(
        "_build_tools",
        _boot,
        lambda: build_tools(ctx),
    )
    _boot("tools built")

    system_ns = _run_bootstrap_step(
        "build_system_namespace",
        _boot,
        lambda: build_system_namespace(ctx, tools, module_groups),
    )
    _boot("system_ns built")
    # Validated bindings now belong to the tools and registry. The decoded
    # transport documents otherwise retain every contract a second time.
    for binding_key in (
        "builtin_module_specs",
        "top_level_tool_specs",
        "sandbox_ctx_setter_spec",
    ):
        ctx.patch.pop(binding_key, None)
        cfg_msg.pop(binding_key, None)

    ns: TaskExecutionNamespace = _run_bootstrap_step(
        "_spawn_task_namespace",
        _boot,
        lambda: TaskExecutionNamespace(
            ctx,
            kernel_ns=dict(system_ns),
        ),
    )
    _boot("task ns spawned")
    # Expose the live task execution namespace so runtime-owned bindings and
    # task-visible state can update it in place.
    ctx.namespace_ref = ns
    tool_maps = build_tool_maps(tools)

    await _send_bootstrap_ready(
        cmd_dealer=cmd_dealer,
        landlock_outcome=LandlockApplicationOutcome.NOT_APPLICABLE,
    )
    _boot("sandbox_ready sent")
    _boot("entering zmq reader loop")

    try:
        await _zmq_reader_coro(ctx, ns, tool_maps)
    finally:
        exec_task = ctx.exec_task
        if exec_task is not None:
            exec_task.cancel()
            await asyncio.gather(exec_task, return_exceptions=True)
            ctx.exec_task = None

    # Signal the ZMQ writer thread to flush and exit cleanly.
    write_queue.put(None)
    writer_thread.join(timeout=2.0)


def main() -> None:
    configure_sandbox_process_logging()
    asyncio.run(_async_main())


if __name__ == "__main__":
    main()
