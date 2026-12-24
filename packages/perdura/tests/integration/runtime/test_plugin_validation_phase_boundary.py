"""A validation child is waited for while it works, and refused when it stops."""

from __future__ import annotations

import json
import multiprocessing
import os
import signal
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from perdura.app.plugin_host.validation.model import (
    RuleId,
    RuleSeverity,
    ValidationTarget,
)
from perdura.infra.plugin import validation_sandbox
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.infra.plugin.validator import validate_plugin, validate_plugin_declarations

pytestmark = [
    pytest.mark.contract_family("runtime.plugins"),
    pytest.mark.no_dashboard_release_input,
]


def _declaration_case(tmp_path: Path, source: str) -> ValidationTarget:
    root = tmp_path / "package"
    extension = root / "dev.perdura"
    extension.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "declaration-check",
                "version": "1.0.0",
                "description": "Closure check",
                "extensions": {
                    "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
                },
            }
        ),
        encoding="utf-8",
    )
    (extension / "plugin.py").write_text(source, encoding="utf-8")
    return ValidationTarget(plugin_dir=root)


@pytest.mark.parametrize(
    "source",
    [
        """from types import SimpleNamespace
from perdura.abi.plugin.declaration_document import PluginToolSurfaceDocument
from perdura.abi.plugin.declarations import (
    PluginModuleHandleFactoryDeclaration,
)
from perdura.abi.plugin.sandbox_bindings import (
    CallableBindingSpec,
)
def undeclared():
    return None
def surface(ctx):
    return SimpleNamespace(undeclared=undeclared)
def register(ctx):
    ctx.declare_tool_surface(PluginToolSurfaceDocument(module='demo', module_handle_factories=(
        PluginModuleHandleFactoryDeclaration(module_name='demo', factory=CallableBindingSpec(
            module='dev.perdura/plugin.py', callable='surface')),)))
""",
        """from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.specification import ToolCallKind, ToolReturnKind, ToolTier, ToolGist
from perdura.abi.plugin.declaration_document import PluginToolSurfaceDocument
from perdura.abi.plugin.declarations import tool_class_spec
class Demo(Tool):
    contract = tool_contract(name='ping', description='Ping', signature='demo.ping() -> dict',
        tier=ToolTier.SIGNED, call_kind=ToolCallKind.LOCAL, return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE, result_authority=MessageAuthority.RUNTIME)
    def __call__(self):
        return {}
def register(ctx):
    spec = tool_class_spec(Demo).model_copy(update={
        'module': 'dev.perdura/plugin.py', 'cls': 'Demo', 'is_async': True})
    ctx.declare_tool_surface(PluginToolSurfaceDocument(module='demo', tools=(spec,)))
""",
    ],
    ids=["undeclared-factory-callable", "false-coroutine-metadata"],
)
def test_admission_refuses_a_callable_surface_that_disagrees_with_its_document(
    tmp_path: Path, source: str
) -> None:
    target = _declaration_case(tmp_path, source)
    digest = build_canonical_plugin_package(target.plugin_dir).content_digest
    result = validate_plugin_declarations(target, content_digest=digest)
    assert any(item.severity is RuleSeverity.ERROR for item in result.violations)
    assert result.declarations is None


# A short stall window, so a register() can outlast it several times over in a
# test; only the waiting parent reads it.
_STALL_WINDOW_S = 2.0
_COMPUTE_SECONDS = 3 * _STALL_WINDOW_S


def _phase_probe(tmp_path: Path, register_body: str) -> ValidationTarget:
    plugin = tmp_path / "plugin"
    extension = plugin / "dev.perdura"
    extension.mkdir(parents=True)
    (plugin / "plugin.json").write_text(
        '{"$schema":"https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",'
        '"name":"phase-probe","version":"1.0.0","description":"Phase probe",'
        '"extensions":{"dev.perdura":'
        '{"entrypoint":"dev.perdura/plugin.py:register",'
        '"config":{"required":[{"name":"TOKEN"}]}}}}',
        encoding="utf-8",
    )
    (extension / "plugin.py").write_text(
        "import time\n\ndef register(ctx):\n" + register_body, encoding="utf-8"
    )
    return ValidationTarget(plugin_dir=plugin)


def test_a_register_that_keeps_computing_outlasts_the_stall_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow register() that is still working is admitted, however long it takes.

    It computes for several stall windows, so any wall bound of that size
    would refuse it; it is waited for because its CPU keeps moving.
    """

    monkeypatch.setattr(
        validation_sandbox,
        "time",
        SimpleNamespace(monotonic=lambda: time.monotonic() * 15),
    )
    target = _phase_probe(
        tmp_path,
        f"    end = time.monotonic() + {_COMPUTE_SECONDS}\n"
        "    while time.monotonic() < end:\n"
        "        sum(range(10000))\n",
    )

    assert validate_plugin(target) == ()


def test_a_register_that_uses_no_cpu_is_refused_after_the_stall_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        validation_sandbox,
        "time",
        SimpleNamespace(monotonic=lambda: time.monotonic() * 15),
    )
    target = _phase_probe(tmp_path, "    time.sleep(3600)\n")

    findings = validate_plugin(target)

    assert len(findings) == 1
    assert findings[0].severity is RuleSeverity.ERROR
    assert findings[0].rule_id is RuleId.SURFACE_REGISTER_RAISED
    # A person reads what did not finish, why it was stopped and what to change.
    remediation = findings[0].remediation
    assert "register() for entrypoint" in remediation.problem
    assert "did not complete: it used no CPU for 30s" in remediation.problem
    assert "return promptly without blocking" in remediation.fix


def _exit_before_ready(*args: object) -> None:
    del args
    os.kill(os.getpid(), signal.SIGKILL)


@pytest.mark.parametrize("before_ready", [False, True])
def test_a_dead_validation_child_reports_its_exit_without_a_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before_ready: bool
) -> None:
    source = (
        "def register(ctx):\n    pass\n"
        if before_ready
        else "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n"
    )
    target = _declaration_case(tmp_path, source)
    if before_ready:
        context = multiprocessing.get_context("spawn")

        class StartupExitContext:
            def Pipe(self, *args, **kwargs):
                return context.Pipe(*args, **kwargs)

            def Process(self, *, target, args):
                return context.Process(target=_exit_before_ready, args=args)

        monkeypatch.setattr(
            multiprocessing, "get_context", lambda _kind: StartupExitContext()
        )
    result = validate_plugin(target)
    assert len(result) == 1
    assert result[0].severity is RuleSeverity.ERROR
    assert result[0].rule_id is RuleId.SURFACE_REGISTER_RAISED
