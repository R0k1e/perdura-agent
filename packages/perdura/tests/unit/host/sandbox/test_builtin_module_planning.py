"""Multi-level module name folding for sandbox namespace injection.

A tool registered under a dotted module name (e.g. "runtime.settings") must be
injected under its first path segment ("runtime") with the remaining segments
folded into the in-module tool key ("settings.read"), so the existing dotted
tool-name nesting in ``Module`` resolves the full ``runtime.settings.read``
path. This pins that fold so the injection mechanism keeps supporting
multi-level modules.
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Protocol, runtime_checkable

import pytest
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.sandbox_bindings import (
    BuiltinModuleSpec,
    CallableBindingSpec,
    ToolClassSpec,
)
from perdura.abi.tool.specification import (
    ToolCallKind,
    ToolEffect,
    ToolGist,
    ToolReturnKind,
    ToolSpec,
    ToolTier,
)
from perdura.infra.runtime.sandbox.bootstrap_commands import (
    build_module_obj,
    instantiate_tool_from_spec,
    load_inline_tool,
    plan_builtin_modules,
)
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import SandboxCtxBus
from perdura.primitive.identities import (
    ContextId,
    PluginContentDigest,
    PluginName,
    RunId,
)
from pydantic import ValidationError


class _StubTool:
    def __init__(self, name: str) -> None:
        self.spec = ToolSpec(
            name=name,
            description=f"stub {name}",
            tier=ToolTier.NAMED,
            signature=f"{name}() -> None",
            call_kind=ToolCallKind.LOCAL,
            return_kind=ToolReturnKind.NONE,
            gist=ToolGist.VALUE,
            # A planning fixture that only names a callable: it changes nothing.
            effect=ToolEffect.OBSERVE,
            result_authority=MessageAuthority.RUNTIME,
        )

    async def __call__(self) -> None:
        return None


def _make_dynamic_im_handle(_ctx: object) -> object:
    setup_namespace = SimpleNamespace(begin=object(), state=object(), cancel=object())
    return SimpleNamespace(
        weixin=SimpleNamespace(connect=object(), setup=setup_namespace)
    )


def _spec(
    module_name: str, *, factory: CallableBindingSpec | None = None
) -> BuiltinModuleSpec:
    return BuiltinModuleSpec(module_name=module_name, module_handle_factory=factory)


def _entries_by_module(plans: list[object]) -> dict[str, dict[str, object]]:
    return {plan.short_name: dict(plan.entries) for plan in plans}


def test_callable_binding_declaration_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        CallableBindingSpec.model_validate(
            {"module": "pkg.mod", "callable": "build", "legacy": True}
        )


def test_dotted_module_folds_tail_into_tool_key() -> None:
    groups = {
        "runtime.settings": [_StubTool("read"), _StubTool("schema")],
    }
    specs = {"runtime.settings": _spec("runtime.settings")}

    plans = plan_builtin_modules(groups, specs)

    by_module = _entries_by_module(plans)
    assert set(by_module) == {"runtime"}
    assert set(by_module["runtime"]) == {"settings.read", "settings.schema"}


def test_single_segment_module_keeps_tool_name_verbatim() -> None:
    groups = {
        "task": [_StubTool("create"), _StubTool("work.get")],
        "model": [_StubTool("run")],
    }
    specs = {"task": _spec("task"), "model": _spec("model")}

    by_module = _entries_by_module(plan_builtin_modules(groups, specs))

    assert set(by_module["task"]) == {"create", "work.get"}
    assert set(by_module["model"]) == {"run"}


def test_deep_module_name_folds_all_intermediate_segments() -> None:
    groups = {"a.b.c": [_StubTool("x")]}
    specs = {"a.b.c": _spec("a.b.c")}

    by_module = _entries_by_module(plan_builtin_modules(groups, specs))

    assert set(by_module) == {"a"}
    assert set(by_module["a"]) == {"b.c.x"}


def test_modules_sharing_a_top_segment_merge_into_one_namespace() -> None:
    groups = {
        "runtime.settings": [_StubTool("read")],
        "runtime.audit": [_StubTool("tail")],
    }
    specs = {
        "runtime.settings": _spec("runtime.settings"),
        "runtime.audit": _spec("runtime.audit"),
    }

    by_module = _entries_by_module(plan_builtin_modules(groups, specs))

    assert set(by_module) == {"runtime"}
    assert set(by_module["runtime"]) == {"settings.read", "audit.tail"}


def test_nested_module_cannot_own_a_module_handle_factory() -> None:
    factory = CallableBindingSpec(module="pkg.mod", callable="make")
    groups = {"runtime.settings": [_StubTool("read")]}
    specs = {"runtime.settings": _spec("runtime.settings", factory=factory)}

    try:
        plan_builtin_modules(groups, specs)
    except ValueError as exc:
        assert "runtime.settings" in str(exc)
        return
    raise AssertionError("expected ValueError for nested module_handle_factory")


def test_build_module_obj_prefers_dynamic_namespace_over_folded_static_child() -> None:
    [plan] = plan_builtin_modules(
        {
            "im": [
                _StubTool("list_connections"),
                _StubTool("weixin.connect"),
                _StubTool("weixin.debug"),
                _StubTool("telegram.connect"),
            ]
        },
        {
            "im": _spec(
                "im",
                factory=CallableBindingSpec(
                    module=__name__,
                    callable="_make_dynamic_im_handle",
                ),
            )
        },
    )

    module = build_module_obj(
        SandboxProcessContext(
            context_id=ContextId("sandbox-context"),
            run_id=RunId("sandbox-run"),
            patch={},
            workdir=".",
            runtime_identity="task-1",
        ),
        plan,
    )

    weixin_namespace = module.weixin
    assert hasattr(weixin_namespace, "connect")
    assert hasattr(weixin_namespace, "setup")
    assert not hasattr(weixin_namespace, "debug")
    assert callable(module.list_connections)
    assert callable(module.telegram.connect)


def test_module_handle_factory_resolves_from_its_package_root(tmp_path: Path) -> None:
    source = "from types import SimpleNamespace\ndef build(ctx):\n    return SimpleNamespace(answer=42)\n"
    (tmp_path / "factory.py").write_text(source, encoding="utf-8")
    package = PluginModulePackage(
        name=PluginName("sandbox-factory"),
        content_digest=PluginContentDigest(sha256(source.encode()).hexdigest()),
        root=tmp_path,
    )
    module = build_module_obj(
        SandboxProcessContext(
            context_id=ContextId("package-context"),
            run_id=RunId("package-run"),
            patch={},
            workdir=str(tmp_path),
            runtime_identity="package-runtime",
        ),
        plan_builtin_modules(
            {"probe": []},
            {
                "probe": _spec(
                    "probe",
                    factory=CallableBindingSpec(
                        module="factory",
                        callable="build",
                        package=package,
                    ),
                )
            },
        )[0],
    )
    assert module.answer == 42


@runtime_checkable
class _IntTool(Protocol):
    def __call__(self, value: int) -> int: ...


def _package_tool(tmp_path: Path) -> tuple[PluginModulePackage, ToolSpec]:
    contract = _StubTool("answer").spec.model_copy(
        update={
            "return_kind": ToolReturnKind.VALUE,
            "signature": "probe.answer(value: int) -> int",
        }
    )
    source = (
        "from perdura.abi.tool.specification import ToolSpec\n"
        "class SourceTool:\n"
        f"    spec = ToolSpec.model_validate_json({contract.model_dump_json()!r})\n"
        "    def setup(self, ctx):\n        self.context = ctx\n"
        "    def __call__(self, value):\n        return value + 1\n"
    )
    (tmp_path / "runtime.py").write_text(source, encoding="utf-8")
    return PluginModulePackage(
        name=PluginName("sandbox-runtime-tool"),
        content_digest=PluginContentDigest(sha256(source.encode()).hexdigest()),
        root=tmp_path,
    ), contract


def test_tool_class_resolves_from_its_admitted_package(tmp_path: Path) -> None:
    package, contract = _package_tool(tmp_path)
    context = SandboxProcessContext(
        context_id=ContextId("tool-context"),
        run_id=RunId("tool-run"),
        patch={},
        workdir=str(tmp_path),
        runtime_identity="tool-runtime",
    )
    tool = instantiate_tool_from_spec(
        ToolClassSpec(
            module="runtime",
            cls="SourceTool",
            package=package,
            contract=contract,
            is_async=False,
            pass_context=False,
        ),
        bus=SandboxCtxBus(context),
    )
    assert isinstance(tool, _IntTool)
    assert tool(3) == 4


def test_inline_tool_resolves_its_bound_package(tmp_path: Path) -> None:
    package, _contract = _package_tool(tmp_path)
    context = SandboxProcessContext(
        context_id=ContextId("inline-context"),
        run_id=RunId("inline-run"),
        patch={},
        workdir=str(tmp_path),
        runtime_identity="inline-runtime",
    )
    name, tool = load_inline_tool(
        {
            "name": "answer",
            "module": "runtime",
            "cls": "SourceTool",
            "package": package.model_dump(mode="json"),
        },
        ctx=context,
    )
    assert name == "answer"
    assert isinstance(tool, _IntTool)
    assert tool(8) == 9
