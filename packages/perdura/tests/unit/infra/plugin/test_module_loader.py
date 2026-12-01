"""Package references resolve completed modules through one process owner."""

from __future__ import annotations

import hashlib
import sys
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from types import ModuleType
from typing import Protocol, runtime_checkable

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.infra.plugin.module_loader import (
    PLUGIN_MODULE_LOADER,
    PluginModuleLoader,
)
from perdura.primitive.identities import PluginContentDigest, PluginName
from pydantic import BaseModel


@runtime_checkable
class _Answer(Protocol):
    def __call__(self) -> int: ...


def _package(root: Path, files: dict[str, str]) -> PluginModulePackage:
    for member, source in files.items():
        path = root / member
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    digest = hashlib.sha256(str(root).encode())
    for name, source in sorted(files.items()):
        digest.update(name.encode())
        digest.update(source.encode())
    return PluginModulePackage(
        name=PluginName("loader-probe"),
        content_digest=PluginContentDigest(digest.hexdigest()),
        root=root,
    )


def test_concurrent_references_receive_one_completed_module(tmp_path: Path) -> None:
    gate_name = "_perdura_test_loader_gate_" + tmp_path.name.replace("-", "_")
    gate = ModuleType(gate_name)
    entered = threading.Event()
    release = threading.Event()
    gate.__dict__.update(entered=entered, release=release, executions=[])
    sys.modules[gate_name] = gate
    package = _package(
        tmp_path,
        {
            "service.py": f"import {gate_name} as gate\n"
            "gate.executions.append(__name__)\n"
            "gate.entered.set()\n"
            f"if not gate.release.wait({RUNTIME_OBSERVATION_BUDGET_SECONDS}):\n"
            "    raise RuntimeError('test did not release module')\n"
            "READY = True\n"
        },
    )
    try:
        with ThreadPoolExecutor(max_workers=16) as pool:
            first = pool.submit(PLUGIN_MODULE_LOADER.load_module, package, "service")
            try:
                assert entered.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
                others = [
                    pool.submit(PLUGIN_MODULE_LOADER.load_module, package, "service")
                    for _ in range(15)
                ]
                module_name = gate.__dict__["executions"][0]
                assert sys.modules.get(module_name) is None
            finally:
                release.set()
            modules = [first.result(), *(one.result() for one in others)]
        assert all(module is modules[0] for module in modules)
        assert all(module.__dict__["READY"] is True for module in modules)
        assert len(gate.__dict__["executions"]) == 1
    finally:
        sys.modules.pop(gate_name, None)


def test_failed_execution_is_unpublished_and_later_use_retries(tmp_path: Path) -> None:
    gate_name = "_perdura_test_loader_retry_" + tmp_path.name.replace("-", "_")
    gate = ModuleType(gate_name)
    gate.__dict__.update(attempts=[])
    sys.modules[gate_name] = gate
    package = _package(
        tmp_path,
        {
            "service.py": f"import {gate_name} as gate\n"
            "gate.attempts.append(__name__)\n"
            "if len(gate.attempts) == 1:\n"
            "    raise RuntimeError('first attempt failed')\n"
            "VALUE = 7\n"
        },
    )
    try:
        with pytest.raises(RuntimeError, match="first attempt failed"):
            PLUGIN_MODULE_LOADER.resolve(package, "service:VALUE")
        failed_name = gate.__dict__["attempts"][0]
        assert sys.modules.get(failed_name) is None
        assert PLUGIN_MODULE_LOADER.resolve(package, "service:VALUE") == 7
        assert len(gate.__dict__["attempts"]) == 2
    finally:
        sys.modules.pop(gate_name, None)


def test_completed_module_models_resolve_their_own_later_annotations(
    tmp_path: Path,
) -> None:
    package = _package(
        tmp_path,
        {
            "models.py": "from __future__ import annotations\nfrom enum import StrEnum\nfrom pydantic import BaseModel\nclass Projection(BaseModel):\n    status: Status\nclass Status(StrEnum):\n    READY = 'ready'\n"
        },
    )
    module = PLUGIN_MODULE_LOADER.load_module(package, "models")
    model = module.__dict__["Projection"]
    assert isinstance(model, type) and issubclass(model, BaseModel)
    assert model.model_fields["status"].annotation is module.__dict__["Status"]
    assert model.model_validate({"status": "ready"}).model_dump(mode="json") == {
        "status": "ready"
    }


def test_unresolved_module_model_is_unpublished_and_retryable(tmp_path: Path) -> None:
    gate_name = "_perdura_test_model_retry_" + tmp_path.name.replace("-", "_")
    gate = ModuleType(gate_name)
    gate.__dict__["attempts"] = []
    sys.modules[gate_name] = gate
    package = _package(
        tmp_path,
        {
            "models.py": f"from __future__ import annotations\nimport {gate_name} as gate\nfrom pydantic import BaseModel\ngate.attempts.append(__name__)\nif len(gate.attempts) > 1:\n    Later = str\nclass Projection(BaseModel):\n    value: Later\n"
        },
    )
    try:
        with pytest.raises(NameError, match="Later"):
            PLUGIN_MODULE_LOADER.load_module(package, "models")
        assert sys.modules.get(gate.__dict__["attempts"][0]) is None
        module = PLUGIN_MODULE_LOADER.load_module(package, "models")
        model = module.__dict__["Projection"]
        assert isinstance(model, type) and issubclass(model, BaseModel)
        assert model.model_validate({"value": "ready"}).model_dump() == {
            "value": "ready"
        }
        assert len(gate.__dict__["attempts"]) == 2
    finally:
        sys.modules.pop(gate_name, None)


def test_concurrent_callers_share_a_failed_attempt_then_later_demand_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate_name = "_perdura_test_failed_join_" + tmp_path.name.replace("-", "_")
    gate = ModuleType(gate_name)
    entered = threading.Event()
    release = threading.Event()
    gate.__dict__.update(entered=entered, release=release, attempts=[])
    sys.modules[gate_name] = gate
    package = _package(
        tmp_path,
        {
            "service.py": f"import {gate_name} as gate\n"
            "gate.attempts.append(__name__)\n"
            "if len(gate.attempts) == 1:\n"
            "    gate.entered.set()\n"
            f"    if not gate.release.wait({RUNTIME_OBSERVATION_BUDGET_SECONDS}):\n"
            "        raise RuntimeError('test did not release failed import')\n"
            "    raise RuntimeError('shared failure')\n"
            "VALUE = 9\n"
        },
    )
    joined = threading.Event()
    joining: set[int] = set()
    join_lock = threading.Lock()
    original_result = Future.result

    def gated_result(self, timeout=None):
        if not self.done():
            with join_lock:
                joining.add(threading.get_ident())
                if len(joining) == 15:
                    joined.set()
        return original_result(self, timeout=timeout)

    monkeypatch.setattr(Future, "result", gated_result)
    try:
        with ThreadPoolExecutor(max_workers=16) as pool:
            first = pool.submit(PLUGIN_MODULE_LOADER.load_module, package, "service")
            try:
                assert entered.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
                others = [
                    pool.submit(PLUGIN_MODULE_LOADER.load_module, package, "service")
                    for _ in range(15)
                ]
                assert joined.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
            finally:
                release.set()
            failures = [first.exception(), *(one.exception() for one in others)]
        assert isinstance(failures[0], RuntimeError)
        assert all(error is failures[0] for error in failures)
        assert len(gate.__dict__["attempts"]) == 1
        assert PLUGIN_MODULE_LOADER.resolve(package, "service:VALUE") == 9
        assert len(gate.__dict__["attempts"]) == 2
    finally:
        sys.modules.pop(gate_name, None)


def test_cyclic_imports_fail_without_leaving_a_partial_module(tmp_path: Path) -> None:
    package = _package(
        tmp_path,
        {
            "first.py": "from .second import READY\nREADY = True\n",
            "second.py": "from .first import READY\nREADY = True\n",
        },
    )
    with pytest.raises(ImportError, match="Circular Plugin import"):
        PLUGIN_MODULE_LOADER.load_module(package, "first")
    namespace = f"_perdura_plugin_{package.content_digest}"
    assert sys.modules.get(f"{namespace}.first") is None
    assert sys.modules.get(f"{namespace}.second") is None


def test_concurrent_cyclic_imports_fail_instead_of_waiting_on_each_other(
    tmp_path: Path,
) -> None:
    gate_name = "_perdura_test_loader_cycle_" + tmp_path.name.replace("-", "_")
    gate = ModuleType(gate_name)
    gate.__dict__.update(first=threading.Event(), second=threading.Event())
    sys.modules[gate_name] = gate
    package = _package(
        tmp_path,
        {
            "first.py": f"import {gate_name} as gate\n"
            "gate.first.set()\n"
            f"if not gate.second.wait({RUNTIME_OBSERVATION_BUDGET_SECONDS}):\n    raise RuntimeError('second module did not enter')\n"
            "from .second import READY\nREADY = True\n",
            "second.py": f"import {gate_name} as gate\n"
            "gate.second.set()\n"
            f"if not gate.first.wait({RUNTIME_OBSERVATION_BUDGET_SECONDS}):\n    raise RuntimeError('first module did not enter')\n"
            "from .first import READY\nREADY = True\n",
        },
    )
    failures: list[BaseException] = []
    failure_lock = threading.Lock()

    def load(name: str) -> None:
        try:
            PLUGIN_MODULE_LOADER.load_module(package, name)
        except BaseException as error:
            with failure_lock:
                failures.append(error)

    threads = [
        threading.Thread(target=load, args=(name,), daemon=True)
        for name in ("first", "second")
    ]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        assert all(not thread.is_alive() for thread in threads)
        assert len(failures) == 2
        assert all(isinstance(error, ImportError) for error in failures)
    finally:
        sys.modules.pop(gate_name, None)


def test_evaluated_dataclass_and_model_fields_need_no_partial_publication(
    tmp_path: Path,
) -> None:
    package = _package(
        tmp_path,
        {
            "models.py": "from dataclasses import dataclass\n"
            "from pydantic import BaseModel\n"
            "@dataclass(frozen=True)\n"
            "class Row:\n    value: int\n"
            "class Payload(BaseModel):\n    value: int\n"
        },
    )
    module = PLUGIN_MODULE_LOADER.load_module(package, "models")
    assert module.__dict__["Row"](3).value == 3
    assert module.__dict__["Payload"](value=4).value == 4


def test_relative_modules_share_successful_dependencies(tmp_path: Path) -> None:
    package = _package(
        tmp_path,
        {
            "dev.perdura/plugin.py": "from .nested.service import answer\n",
            "nested/__init__.py": "from .service import answer\n",
            "nested/service.py": "from . import helper\ndef answer():\n    return helper.VALUE\n",
            "nested/helper.py": "VALUE = 42\n",
        },
    )
    answer = PLUGIN_MODULE_LOADER.resolve(package, "dev.perdura/plugin.py:answer")
    assert isinstance(answer, _Answer)
    assert answer() == 42
    assert answer is PLUGIN_MODULE_LOADER.resolve(package, "nested.service:answer")


def test_own_builtin_absolute_imports_use_package_bytes(tmp_path: Path) -> None:
    package = _package(
        tmp_path,
        {
            "service.py": "import perdura.plugins.builtin.loader_probe.helper as helper\nVALUE = helper.VALUE\n",
            "helper.py": "VALUE = 'immutable bytes'\n",
        },
    )
    assert PLUGIN_MODULE_LOADER.resolve(package, "service:VALUE") == "immutable bytes"


def test_shared_source_members_use_the_same_digest_owner(tmp_path: Path) -> None:
    package = _package(
        tmp_path,
        {
            "service.py": "from perdura.plugins.tool.helpers import VALUE\n",
            "perdura/plugins/tool/helpers.py": "VALUE = object()\n",
        },
    )
    value = PLUGIN_MODULE_LOADER.resolve(package, "service:VALUE")
    assert value is PLUGIN_MODULE_LOADER.resolve(
        package, "perdura.plugins.tool.helpers:VALUE"
    )


def test_package_initializer_references_share_the_package_module(
    tmp_path: Path,
) -> None:
    package = _package(tmp_path, {"__init__.py": "VALUE = object()\n"})
    root = PLUGIN_MODULE_LOADER.load_module(package, "")
    assert (
        PLUGIN_MODULE_LOADER.resolve(package, "__init__:VALUE")
        is root.__dict__["VALUE"]
    )


def test_one_digest_shares_modules_across_roots(tmp_path: Path) -> None:
    first = _package(tmp_path / "first", {"service.py": "VALUE = object()\n"})
    second = _package(
        tmp_path / "second", {"service.py": "VALUE = object()\n"}
    ).model_copy(update={"content_digest": first.content_digest})
    assert PLUGIN_MODULE_LOADER.resolve(
        first, "service:VALUE"
    ) is PLUGIN_MODULE_LOADER.resolve(second, "service:VALUE")
    assert PluginModuleLoader().resolve(
        first, "service:VALUE"
    ) is PLUGIN_MODULE_LOADER.resolve(first, "service:VALUE")


@pytest.mark.parametrize(
    "module", ["../escape.py", "/tmp/escape.py", "a..b", "a/b.py/extra", "a\\b"]
)
def test_reference_cannot_escape_the_package(tmp_path: Path, module: str) -> None:
    package = _package(tmp_path, {"service.py": "VALUE = 1\n"})
    with pytest.raises(ValueError):
        PLUGIN_MODULE_LOADER.load_module(package, module)


def test_an_absent_package_module_never_uses_an_installed_module(
    tmp_path: Path,
) -> None:
    package = _package(tmp_path, {"service.py": "VALUE = 1\n"})
    with pytest.raises(ModuleNotFoundError):
        PLUGIN_MODULE_LOADER.load_module(package, "threading")
