"""Implementation interfaces use the admitted package loader, with no own cache."""

from __future__ import annotations

import cProfile
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from hashlib import sha256
from pathlib import Path
from types import FrameType, ModuleType
from typing import Protocol, runtime_checkable
from unittest.mock import Mock

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.implementation import (
    PluginImplementationLoadError,
    PluginImplementationReference,
)
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.app.plugin_host.implementation import PluginImplementations
from perdura.app.secret_reads import with_secrets
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.feishu.provider import (
    FEISHU_LIVE_ADAPTER,
    build_provider_spec,
)
from perdura.primitive.identities import PluginContentDigest, PluginName


@runtime_checkable
class _Greeter(Protocol):
    def greet(self, name: str) -> str: ...


def _reference(module: str) -> PluginImplementationReference[_Greeter]:
    return PluginImplementationReference(
        plugin=PluginName("resolution-probe"), module=module, interface=_Greeter
    )


def _package(root: Path, sources: dict[str, str]) -> PluginModulePackage:
    digest = sha256()
    for name, source in sorted(sources.items()):
        (root / f"{name}.py").write_text(source, encoding="utf-8")
        digest.update(name.encode())
        digest.update(source.encode())
    return PluginModulePackage(
        name=PluginName("resolution-probe"),
        content_digest=PluginContentDigest(digest.hexdigest()),
        root=root,
    )


def _counted_source(root: Path) -> str:
    marker = root / "imports"
    return (
        "from pathlib import Path\n"
        f"with Path({str(marker)!r}).open('a') as marker:\n"
        "    marker.write('imported\\n')\n"
        "def greet(name):\n"
        "    return f'hello {name}'\n"
    )


def test_concurrent_scoped_adapters_join_the_same_package_module(
    tmp_path: Path,
) -> None:
    package = _package(tmp_path, {"greeter": _counted_source(tmp_path)})
    first = PluginImplementations(module_loader=PLUGIN_MODULE_LOADER.load_module)
    second = PluginImplementations(module_loader=PLUGIN_MODULE_LOADER.load_module)
    adapters = (first.for_package(package), second.for_package(package))
    reference = _reference("greeter")

    with ThreadPoolExecutor(max_workers=8) as pool:
        resolved = list(
            pool.map(lambda index: adapters[index % 2].resolve(reference), range(16))
        )

    assert {id(one) for one in resolved} == {id(resolved[0])}
    assert resolved[0].greet("host") == "hello host"
    assert (tmp_path / "imports").read_text().splitlines() == ["imported"]


def test_an_inflight_package_does_not_block_an_unrelated_module(tmp_path: Path) -> None:
    package = _package(
        tmp_path,
        {
            "held": _counted_source(tmp_path),
            "independent": "def greet(name): return name",
        },
    )
    started = threading.Event()
    release = threading.Event()

    def load(package: PluginModulePackage, module: str) -> ModuleType:
        if module == "held":
            started.set()
            if not release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise RuntimeError("an unrelated module did not make progress")
        return PLUGIN_MODULE_LOADER.load_module(package, module)

    adapter = PluginImplementations(module_loader=load).for_package(package)
    with ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(adapter.resolve, _reference("held"))
        try:
            assert started.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
            assert adapter.resolve(_reference("independent")).greet("next") == "next"
        finally:
            release.set()
        assert pending.result().greet("first") == "hello first"


@pytest.mark.anyio
async def test_an_attempt_on_the_event_loop_lets_a_thread_load_its_module(
    tmp_path: Path,
) -> None:
    package = _package(
        tmp_path,
        {
            "greeter": _counted_source(tmp_path),
            "broken": "raise RuntimeError('controlled import failure')\n",
        },
    )
    executed_on: dict[str, int] = {}

    def load(package: PluginModulePackage, module: str) -> ModuleType:
        executed_on.setdefault(module, threading.get_ident())
        return PLUGIN_MODULE_LOADER.load_module(package, module)

    adapter = PluginImplementations(module_loader=load).for_package(package)
    greeter = await with_secrets(partial(adapter.resolve, _reference("greeter")))
    assert greeter.greet("host") == "hello host"
    with pytest.raises(PluginImplementationLoadError, match="controlled import"):
        await with_secrets(partial(adapter.resolve, _reference("broken")))
    assert threading.get_ident() not in executed_on.values()
    # Code that nothing can begin again loads it itself.
    assert adapter.resolve(_reference("greeter")) is greeter
    assert (tmp_path / "imports").read_text().splitlines() == ["imported"]


def test_failed_module_and_interface_errors_name_the_requested_package(
    tmp_path: Path,
) -> None:
    package = _package(
        tmp_path,
        {
            "broken": "raise ModuleNotFoundError(\"No module named 'absent_sdk'\")",
            "mismatched": "VALUE = 1",
            "working": _counted_source(tmp_path),
        },
    )
    adapter = PluginImplementations(
        module_loader=PLUGIN_MODULE_LOADER.load_module
    ).for_package(package)

    with pytest.raises(PluginImplementationLoadError) as failure:
        adapter.resolve(_reference("broken"))
    assert failure.value.plugin == package.name
    assert failure.value.module == "broken"
    assert failure.value.cause == "ModuleNotFoundError: No module named 'absent_sdk'"
    with pytest.raises(PluginImplementationLoadError) as mismatch:
        adapter.resolve(_reference("mismatched"))
    assert mismatch.value.module == "mismatched"
    assert adapter.resolve(_reference("working")).greet("next") == "hello next"


def test_a_reference_cannot_select_another_package_or_an_unbound_loader(
    tmp_path: Path,
) -> None:
    package = _package(tmp_path, {"greeter": _counted_source(tmp_path)})
    reference = _reference("greeter")
    with pytest.raises(PluginImplementationLoadError, match="bound package"):
        PluginImplementations().resolve(reference)
    wrong = package.model_copy(update={"name": PluginName("another-package")})
    with pytest.raises(PluginImplementationLoadError, match="another package"):
        PluginImplementations(
            module_loader=PLUGIN_MODULE_LOADER.load_module
        ).for_package(wrong).resolve(reference)


@pytest.mark.asyncio
async def test_a_gateway_whose_implementation_cannot_load_fails_that_use(
    tmp_path: Path,
) -> None:
    def unavailable(package: PluginModulePackage, module: str) -> ModuleType:
        del package, module
        raise ModuleNotFoundError("No module named 'absent_sdk'")

    package = PluginModulePackage(
        name=PluginName("feishu"),
        content_digest=PluginContentDigest(sha256(b"unavailable-adapter").hexdigest()),
        root=tmp_path,
    )
    spec = build_provider_spec(
        host_configured_egress,
        PluginImplementations(module_loader=unavailable).for_package(package),
    )
    verify = spec.verify_connectivity
    assert verify is not None

    with pytest.raises(PluginImplementationLoadError) as failure:
        await verify({"app_id": "cli_app", "app_secret": "app-secret"})

    assert failure.value.plugin == "feishu"
    assert failure.value.module == FEISHU_LIVE_ADAPTER.module


def test_failed_import_preserves_an_unrelated_concurrent_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    barrier = ModuleType("resolution_cleanup_barrier")
    barrier.started = threading.Event()
    barrier.release = threading.Event()
    monkeypatch.setitem(sys.modules, barrier.__name__, barrier)
    package = _package(
        tmp_path,
        {
            "broken": "import resolution_cleanup_barrier as barrier\nbarrier.started.set()\nbarrier.release.wait()\nraise RuntimeError('controlled failure')\n",
            "independent": _counted_source(tmp_path),
        },
    )
    adapter = PluginImplementations(
        module_loader=PLUGIN_MODULE_LOADER.load_module
    ).for_package(package)
    with ThreadPoolExecutor(max_workers=1) as pool:
        failed = pool.submit(adapter.resolve, _reference("broken"))
        try:
            assert barrier.started.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
            successful = adapter.resolve(_reference("independent"))
        finally:
            barrier.release.set()
        with pytest.raises(PluginImplementationLoadError):
            failed.result()
    assert sys.modules[successful.__name__] is successful


@pytest.mark.parametrize("native_profile", (False, True))
def test_import_tracking_restores_the_callers_thread_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_profile: bool
) -> None:
    package = _package(
        tmp_path, {"broken": "raise RuntimeError('controlled failure')\n"}
    )
    adapter = PluginImplementations(
        module_loader=PLUGIN_MODULE_LOADER.load_module
    ).for_package(package)
    previous = sys.getprofile()

    def callback(frame: FrameType, event: str, value: object) -> None:
        del frame, event, value

    profiler = cProfile.Profile()
    try:
        if native_profile:
            profiler.enable()
        else:
            sys.setprofile(callback)
        installed = sys.getprofile()
        with pytest.raises(PluginImplementationLoadError):
            adapter.resolve(_reference("broken"))
        assert sys.getprofile() is installed
    finally:
        profiler.disable()
        sys.setprofile(previous)


def test_failed_import_releases_lazy_class_exports_from_preexisting_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "retry-enabled"
    package = _package(
        tmp_path,
        {
            "model": "class Marker: pass\n",
            "exports": "def __getattr__(name):\n    if name != 'Marker': raise AttributeError(name)\n    from .model import Marker\n    globals()[name] = Marker\n    return Marker\n",
            "implementation": "from .exports import Marker\nfrom pathlib import Path\nimport sys\n"
            + f"if not Path({str(marker)!r}).exists(): raise RuntimeError('controlled failure')\n"
            + "def greet(name):\n    if sys.modules[Marker.__module__].Marker is not Marker: raise RuntimeError('split class identity')\n    return f'hello {name}'\n",
        },
    )
    parent = PLUGIN_MODULE_LOADER.load_module(package, "exports")
    adapter = PluginImplementations(
        module_loader=PLUGIN_MODULE_LOADER.load_module
    ).for_package(package)
    with pytest.raises(PluginImplementationLoadError):
        adapter.resolve(_reference("implementation"))
    marker.touch()
    assert adapter.resolve(_reference("implementation")).greet("host") == "hello host"
    assert PLUGIN_MODULE_LOADER.load_module(package, "exports") is parent
    assert parent.Marker is PLUGIN_MODULE_LOADER.load_module(package, "model").Marker


def test_failed_import_preserves_existing_reexported_class_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "retry-enabled"
    package = _package(
        tmp_path,
        {
            "stable": "class Marker: pass\n",
            "alias": "from .stable import Marker\nMarker.__module__ = __name__\n",
            "implementation": "from .alias import Marker\nfrom pathlib import Path\nimport sys\n"
            + f"if not Path({str(marker)!r}).exists(): raise RuntimeError('controlled failure')\n"
            + "def greet(name):\n    if sys.modules[Marker.__module__].Marker is not Marker: raise RuntimeError('split class identity')\n    return f'hello {name}'\n",
        },
    )
    existing = PLUGIN_MODULE_LOADER.load_module(package, "stable")
    original = existing.Marker
    adapter = PluginImplementations(
        module_loader=PLUGIN_MODULE_LOADER.load_module
    ).for_package(package)
    with pytest.raises(PluginImplementationLoadError):
        adapter.resolve(_reference("implementation"))
    assert existing.Marker is original
    assert sys.modules[original.__module__].Marker is original
    marker.touch()
    assert adapter.resolve(_reference("implementation")).greet("host") == "hello host"


def test_existing_module_like_extension_objects_are_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extension = Mock(spec=ModuleType)
    monkeypatch.setitem(sys.modules, "resolution_existing_extension", extension)
    package = _package(tmp_path, {"greeter": _counted_source(tmp_path)})
    adapter = PluginImplementations(
        module_loader=PLUGIN_MODULE_LOADER.load_module
    ).for_package(package)
    assert adapter.resolve(_reference("greeter")).greet("host") == "hello host"
    assert sys.modules["resolution_existing_extension"] is extension
