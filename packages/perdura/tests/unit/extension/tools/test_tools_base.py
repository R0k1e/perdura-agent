"""Behavior tests for the Tool base class and its declarative contracts.

Covers perdura.abi.tool.definition (Tool, tool_contract) and the execution-route
rules perdura.abi.tool.specification enforces on tool and handle-method specs.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    HandleMethodExecutorKind,
    HandleMethodSpec,
    ToolCallKind,
    ToolEffect,
    ToolGist,
    ToolReturnKind,
    ToolSpec,
    ToolTier,
    handle_method_contract,
)
from pydantic import ValidationError

# ── Tool defaults ──────────────────────────────────────────────────────────────


class _ConcreteToolWithSig(Tool):
    """Minimal concrete Tool for testing."""

    contract = tool_contract(
        name="mytool",
        description="does stuff",
        signature="mytool(x: int) -> str",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def __call__(
        self, **kwargs: object
    ) -> (
        str
    ):  # Type-boundary rationale: overriding open-typed base; narrowing to str is valid
        return "ok"


class _FakeSandboxCtx(ISandboxCtx):
    """Minimal ISandboxCtx implementation for setup() no-op test.

    Explicitly subclasses the Protocol so ty recognises it as a nominal subtype.
    """

    current_output_buf = None
    namespace_ref = None

    @property
    def task_id(self) -> str:
        return ""

    @property
    def private(self) -> str:
        return ".perdura"

    async def sys_call(self, op: str, args: dict | None = None) -> object:
        return None

    def register_grounded_write_grant(self, *, path: str, sha256: str) -> None:
        del path, sha256


class TestToolDefaults:
    def test_tb07_setup_is_noop_by_default(self):
        """TB-07: setup() is a no-op (does not raise)."""
        tool = _ConcreteToolWithSig()
        tool.setup(_FakeSandboxCtx())  # must not raise


# ── CallableExecutionSpec route rules ──────────────────────────────────────────


class TestCallableExecutionSpec:
    def test_kernel_call_requires_non_empty_op_set(self):
        """KERNEL_CALL execution must name at least one kernel op."""
        with pytest.raises(ValidationError, match="requires a non-empty kernel_ops"):
            CallableExecutionSpec(kind=CallableExecutionKind.KERNEL_CALL)

    def test_kernel_call_accepts_single_op(self):
        """KERNEL_CALL execution stores its declared kernel op set."""
        spec = CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"plugin_port_call"}),
        )
        assert spec.kernel_ops == frozenset({"plugin_port_call"})

    def test_kernel_call_accepts_multiple_ops(self):
        """KERNEL_CALL execution keeps every op a callable may dispatch to."""
        spec = CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"task_fork", "task_publish"}),
        )
        assert spec.kernel_ops == frozenset({"task_fork", "task_publish"})

    def test_kernel_call_rejects_empty_member(self):
        """KERNEL_CALL execution rejects an empty op name in the set."""
        with pytest.raises(ValidationError, match="members must"):
            CallableExecutionSpec(
                kind=CallableExecutionKind.KERNEL_CALL,
                kernel_ops=frozenset({"task_fork", ""}),
            )

    def test_pure_constructor_forbids_ops(self):
        """PURE_CONSTRUCTOR execution must not declare any kernel op."""
        with pytest.raises(ValidationError, match="must not declare"):
            CallableExecutionSpec(
                kind=CallableExecutionKind.PURE_CONSTRUCTOR,
                kernel_ops=frozenset({"plugin_port_call"}),
            )

    def test_pure_constructor_without_op_is_valid(self):
        """PURE_CONSTRUCTOR execution without a kernel op is legal."""
        spec = CallableExecutionSpec(kind=CallableExecutionKind.PURE_CONSTRUCTOR)
        assert spec.kernel_ops == frozenset()

    @given(
        ops=st.frozensets(
            st.text(min_size=1).filter(lambda name: name.strip() != ""),
            min_size=1,
            max_size=5,
        )
    )
    def test_kernel_call_round_trips_any_non_empty_op_set(self, ops):
        """Any non-empty set of non-empty op names is a legal KERNEL_CALL route."""
        spec = CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=ops,
        )
        assert spec.kernel_ops == ops

    @given(
        ops=st.frozensets(st.text(min_size=1), min_size=0, max_size=5),
    )
    def test_pure_constructor_rejects_any_non_empty_op_set(self, ops):
        """PURE_CONSTRUCTOR is valid iff it declares no kernel op."""
        if ops:
            with pytest.raises(ValidationError, match="must not declare"):
                CallableExecutionSpec(
                    kind=CallableExecutionKind.PURE_CONSTRUCTOR,
                    kernel_ops=ops,
                )
            return
        spec = CallableExecutionSpec(
            kind=CallableExecutionKind.PURE_CONSTRUCTOR,
            kernel_ops=ops,
        )
        assert spec.kernel_ops == frozenset()


# ── ToolSpec carrier enforcement of PURE_CONSTRUCTOR constraints ───────────────


def _pure_constructor_tool_contract(
    *,
    return_kind: ToolReturnKind = ToolReturnKind.VALUE,
    handle_type: str = "",
):
    return tool_contract(
        name="after",
        description="build an event source spec",
        signature="after(seconds: float) -> object",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=return_kind,
        gist=ToolGist.VALUE,
        handle_type=handle_type,
        execution=CallableExecutionSpec(kind=CallableExecutionKind.PURE_CONSTRUCTOR),
        result_authority=MessageAuthority.RUNTIME,
    )


class TestToolSpecExecution:
    def test_removed_concurrency_declaration_is_rejected(self):
        removed_field = "concurrent" + "_safe"
        payload = {
            "name": "removed",
            "description": "removed",
            "tier": ToolTier.NAMED,
            "signature": "removed() -> None",
            "call_kind": ToolCallKind.LOCAL,
            "return_kind": ToolReturnKind.NONE,
            removed_field: True,
        }
        with pytest.raises(ValidationError):
            ToolSpec.model_validate(payload)
        with pytest.raises(TypeError):
            tool_contract(
                **{
                    "name": "removed",
                    "description": "removed",
                    "signature": "removed() -> None",
                    "tier": ToolTier.NAMED,
                    "call_kind": ToolCallKind.LOCAL,
                    "return_kind": ToolReturnKind.NONE,
                    removed_field: True,
                },
                result_authority=MessageAuthority.RUNTIME,
            )

    def test_execution_defaults_to_none(self):
        """Unmigrated tools carry no execution route yet."""
        spec = tool_contract(
            name="legacy",
            description="does stuff",
            signature="legacy() -> object",
            tier=ToolTier.NAMED,
            call_kind=ToolCallKind.SYSCALL,
            return_kind=ToolReturnKind.VALUE,
            gist=ToolGist.VALUE,
            result_authority=MessageAuthority.RUNTIME,
        )
        assert spec.execution is None

    def test_kernel_call_execution_is_preserved(self):
        """A KERNEL_CALL execution route round-trips onto the tool spec."""
        spec = tool_contract(
            name="register",
            description="register a per-job UI",
            signature="register() -> object",
            tier=ToolTier.NAMED,
            call_kind=ToolCallKind.SYSCALL,
            return_kind=ToolReturnKind.VALUE,
            gist=ToolGist.VALUE,
            execution=CallableExecutionSpec(
                kind=CallableExecutionKind.KERNEL_CALL,
                kernel_ops=frozenset({"plugin_port_call"}),
            ),
            result_authority=MessageAuthority.RUNTIME,
        )
        assert spec.execution is not None
        assert spec.execution.kernel_ops == frozenset({"plugin_port_call"})

    def test_pure_constructor_tool_is_valid(self):
        """A side-effect-free value constructor passes carrier validation."""
        spec = _pure_constructor_tool_contract()
        assert spec.execution is not None
        assert spec.execution.kind is CallableExecutionKind.PURE_CONSTRUCTOR

    def test_pure_constructor_rejects_non_value_return(self):
        """PURE_CONSTRUCTOR tools must return a plain value."""
        with pytest.raises(ValidationError, match="must return"):
            _pure_constructor_tool_contract(
                return_kind=ToolReturnKind.HANDLE,
                handle_type="EventHandle",
            )


# ── HandleMethodSpec canonical execution accessor ──────────────────────────────


class TestHandleMethodExecution:
    def test_kernel_call_method_exposes_execution(self):
        """A KERNEL_CALL handle method resolves to a KERNEL_CALL execution spec."""
        method = handle_method_contract(
            "close",
            description="close the handle",
            signature="async def close() -> None",
            executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
            return_kind=ToolReturnKind.NONE,
            gist=ToolGist.VALUE,
            kernel_ops=frozenset({"example_tool.close"}),
            result_authority=MessageAuthority.RUNTIME,
        )
        assert method.execution == CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"example_tool.close"}),
        )

    def test_python_handler_can_declare_multiple_kernel_dependencies(self):
        method = handle_method_contract(
            "send",
            description="send through a durable channel",
            signature="async def send(text: str) -> dict[str, object]",
            executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
            return_kind=ToolReturnKind.VALUE,
            gist=ToolGist.VALUE,
            kernel_ops=frozenset(
                {"communication.channel.send", "communication.channel.messages"}
            ),
            result_authority=MessageAuthority.RUNTIME,
        )

        assert method.execution == CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset(
                {"communication.channel.send", "communication.channel.messages"}
            ),
        )


# ── ToolSpec / HandleMethodSpec effect marker ───────────────────────────────────


class TestEffectMarker:
    def test_tool_spec_effect_defaults_to_mutate(self):
        """MUTATE is the safe default: an unmarked tool must be absent from
        an observation-only context, never dangerously present there."""
        spec = tool_contract(
            name="legacy",
            description="does stuff",
            signature="legacy() -> object",
            tier=ToolTier.NAMED,
            call_kind=ToolCallKind.SYSCALL,
            return_kind=ToolReturnKind.VALUE,
            gist=ToolGist.VALUE,
            result_authority=MessageAuthority.RUNTIME,
        )
        assert spec.effect is ToolEffect.MUTATE

    def test_tool_spec_accepts_observe_effect(self):
        spec = ToolSpec(
            name="probe",
            description="observe world state",
            tier=ToolTier.NAMED,
            signature="probe() -> object",
            call_kind=ToolCallKind.SYSCALL,
            return_kind=ToolReturnKind.VALUE,
            gist=ToolGist.VALUE,
            effect=ToolEffect.OBSERVE,
            result_authority=MessageAuthority.RUNTIME,
        )
        assert spec.effect is ToolEffect.OBSERVE

    def test_handle_method_spec_effect_defaults_to_mutate(self):
        method = handle_method_contract(
            "close",
            description="close the handle",
            signature="async def close() -> None",
            executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
            return_kind=ToolReturnKind.NONE,
            gist=ToolGist.VALUE,
            kernel_ops=frozenset({"example_tool.close"}),
            result_authority=MessageAuthority.RUNTIME,
        )
        assert method.effect is ToolEffect.MUTATE

    def test_handle_method_spec_accepts_observe_effect(self):
        method = HandleMethodSpec(
            name="peek",
            description="observe current state",
            signature="async def peek() -> object",
            executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
            return_kind=ToolReturnKind.VALUE,
            gist=ToolGist.VALUE,
            effect=ToolEffect.OBSERVE,
            result_authority=MessageAuthority.RUNTIME,
        )
        assert method.effect is ToolEffect.OBSERVE
