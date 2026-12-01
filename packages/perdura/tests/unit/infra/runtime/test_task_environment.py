from __future__ import annotations

import json
import sys
from pathlib import Path

import anyio
import pytest
from helpers.subprocess_environment import subprocess_environment
from helpers.task_environment import ensure_task_environment
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.execution.task_environment import (
    InstalledDistributionTaskEnvironmentSeed,
    TaskEnvironmentSeedIdentity,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    SharedTaskEnvironmentCache,
)
from perdura.infra.runtime.sandbox.process_launch import find_venv_python
from perdura.primitive.identities import ContextId

from packages.perdura.tests.unit.infra.runtime.test_task_environment_shared_cache_mechanism import (
    recorded_environment_failure,
)


def _kernel_pth_files(runtime_root: Path) -> tuple[Path, ...]:
    site_root = runtime_root / ".venv" / "lib"
    if not site_root.is_dir():
        return ()
    return tuple(
        candidate
        for library_root in site_root.iterdir()
        for candidate in (library_root / "site-packages" / "_perdura_kernel.pth",)
        if candidate.is_file()
    )


_HOST_IMPORT_PATH_ENV = "PYTHONPATH"


@pytest.mark.environment_install
async def test_task_environment_creates_one_reusable_uv_venv(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    task_environment_cache: SharedTaskEnvironmentCache,
) -> None:
    runtime_root = tmp_path / "tasks" / "task-1"
    workdir = tmp_path / "task-1" / "workdir"
    shared_dir = tmp_path / "shared"

    registry = await ensure_task_environment(
        runtime_root=runtime_root,
        context_id=ContextId("task-1"),
        shared_dir=shared_dir,
        shared_cache=task_environment_cache,
        runner=process_registry,
    )

    venv_python = find_venv_python(runtime_root)
    assert venv_python is not None
    first_inode = venv_python.stat().st_ino
    pth_files = _kernel_pth_files(runtime_root)
    assert pth_files == ()
    sealed = (await registry.require_python_runtime_source()).site_packages
    probe = await anyio.run_process(
        (
            str(venv_python),
            "-c",
            "import json, sys; from pathlib import Path; "
            "import perdura.infra.runtime.sandbox.bootstrap as bootstrap; "
            "print(json.dumps([str(Path(bootstrap.__file__).resolve()), sys.prefix]))",
        ),
        env=subprocess_environment(PYTHONPATH=str(sealed)),
        check=True,
    )
    imported, prefix = json.loads(probe.stdout.decode("utf-8", errors="strict"))
    assert Path(imported).is_relative_to(sealed.resolve())
    assert Path(prefix).resolve() == (runtime_root / ".venv").resolve()

    await ensure_task_environment(
        runtime_root=runtime_root,
        context_id=ContextId("task-1"),
        shared_dir=shared_dir,
        shared_cache=task_environment_cache,
        runner=process_registry,
    )

    reused_python = find_venv_python(runtime_root)
    assert reused_python is not None
    assert reused_python.stat().st_ino == first_inode
    assert shared_dir.is_dir()
    assert not (workdir / ".venv").exists()
    assert not (workdir / "workspace").exists()


def _install_distribution(
    site: Path,
    name: str,
    *,
    files: tuple[str, ...],
    requires: tuple[str, ...] = (),
    outside: tuple[str, ...] = (),
) -> None:
    """Write one installed distribution as a wheel installer leaves it."""

    metadata = site / f"{name.replace('-', '_')}-1.0.0.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text(
        f"Metadata-Version: 2.4\nName: {name}\nVersion: 1.0.0\n"
        + "".join(f"Requires-Dist: {requirement}\n" for requirement in requires),
        encoding="utf-8",
    )
    for relative in files:
        path = site / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text(f"# {name}\n", encoding="utf-8")
    recorded = (
        *files,
        *outside,
        f"{metadata.name}/METADATA",
        f"{metadata.name}/RECORD",
    )
    (metadata / "RECORD").write_text(
        "".join(f"{relative},,\n" for relative in recorded), encoding="utf-8"
    )


@pytest.mark.anyio
async def test_installed_distribution_seed_copies_the_sandbox_runtime_closure_only(
    tmp_path: Path,
) -> None:
    """The group's members and what they need come along; the Host's other packages stay."""

    site = tmp_path / "installed"
    requirements = "perdura/assets/sandbox-runtime-requirements.txt"
    _install_distribution(
        site,
        "perdura",
        files=("perdura/__init__.py", "perdura/host.py", requirements),
        requires=("perdura-abi==1.0.0", "playwright"),
    )
    (site / requirements).write_text(
        "alpha[fast]>=1\nlinux-only ; sys_platform == 'no-such-platform'\n",
        encoding="utf-8",
    )
    _install_distribution(site, "perdura-abi", files=("perdura/abi/__init__.py",))
    _install_distribution(
        site,
        "alpha",
        files=("alpha/__init__.py",),
        requires=("beta", "gamma ; extra == 'fast'", "delta ; extra == 'slow'"),
        outside=("../../../bin/alpha",),
    )
    for name in ("beta", "gamma", "delta", "playwright"):
        _install_distribution(site, name, files=(f"{name}/__init__.py",))
    # The venv tool's own hook belongs to no distribution and is never copied.
    (site / "_virtualenv.pth").write_text("import _virtualenv\n", encoding="utf-8")
    environment_root = tmp_path / "task-environment"
    python_version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    target = environment_root / "lib" / python_version / "site-packages"
    target.mkdir(parents=True)

    await InstalledDistributionTaskEnvironmentSeed((site,))(
        environment_root, uv_cache=tmp_path / "uv-cache"
    )

    copied = {path.name for path in target.iterdir() if path.suffix != ".dist-info"}
    assert copied == {"perdura", "alpha", "beta", "gamma"}
    assert (target / "perdura" / "abi" / "__init__.py").is_file()
    assert (target / "perdura" / "host.py").is_file()
    assert (target / "alpha-1.0.0.dist-info" / "RECORD").is_file()
    assert not (environment_root / "bin" / "alpha").exists()


@pytest.mark.anyio
async def test_installed_distribution_seed_identity_tracks_recorded_package_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "installed"
    (source / "perdura").mkdir(parents=True)
    (source / "perdura" / "__init__.py").write_text("VALUE = 'one'\n", encoding="utf-8")
    (source / "perdura" / "abi").mkdir()
    (source / "perdura" / "abi" / "__init__.py").write_text(
        "VALUE = 'abi-one'\n", encoding="utf-8"
    )
    perdura_metadata = source / "perdura-1.0.0.dist-info"
    perdura_metadata.mkdir()
    (perdura_metadata / "METADATA").write_text(
        "Name: perdura\nVersion: 1.0.0\n", encoding="utf-8"
    )
    (perdura_metadata / "RECORD").write_text(
        "perdura/__init__.py,,\n"
        "perdura-1.0.0.dist-info/METADATA,,\n"
        "perdura-1.0.0.dist-info/RECORD,,\n",
        encoding="utf-8",
    )
    abi_metadata = source / "perdura_abi-1.0.0.dist-info"
    abi_metadata.mkdir()
    (abi_metadata / "METADATA").write_text(
        "Name: perdura-abi\nVersion: 1.0.0\n", encoding="utf-8"
    )
    (abi_metadata / "RECORD").write_text(
        "perdura/abi/__init__.py,,\n"
        "perdura_abi-1.0.0.dist-info/METADATA,,\n"
        "perdura_abi-1.0.0.dist-info/RECORD,,\n",
        encoding="utf-8",
    )

    first_seed = InstalledDistributionTaskEnvironmentSeed((source,))
    first_identity = await first_seed.identity()
    (source / "perdura" / "__init__.py").write_text("VALUE = 'two'\n", encoding="utf-8")
    same_process_identity = await InstalledDistributionTaskEnvironmentSeed(
        (source,)
    ).identity()
    # A later process computes the identity again from what is on disk.
    completed = await anyio.run_process(
        (
            sys.executable,
            "-c",
            "import asyncio, sys; from pathlib import Path; "
            "from perdura.infra.runtime.execution.task_environment import InstalledDistributionTaskEnvironmentSeed; "
            "print(asyncio.run(InstalledDistributionTaskEnvironmentSeed((Path(sys.argv[1]),)).identity()).model_dump_json())",
            str(source),
        ),
        env=subprocess_environment(),
    )
    later_process_identity = TaskEnvironmentSeedIdentity.model_validate_json(
        completed.stdout
    )

    assert same_process_identity == first_identity
    assert first_identity.perdura != later_process_identity.perdura
    assert first_identity.perdura_abi == later_process_identity.perdura_abi


@pytest.mark.anyio
async def test_installed_distribution_seed_rejects_host_path_metadata(
    tmp_path: Path,
) -> None:
    source = tmp_path / "installed"
    requirements = "perdura/assets/sandbox-runtime-requirements.txt"
    _install_distribution(
        source,
        "perdura",
        files=("perdura/__init__.py", requirements, "host-source.pth"),
    )
    (source / requirements).write_text("", encoding="utf-8")
    _install_distribution(source, "perdura-abi", files=("perdura/abi/__init__.py",))
    (source / "host-source.pth").write_text(
        "/srv/example/project/packages/perdura/src\n",
        encoding="utf-8",
    )
    environment_root = tmp_path / "task-environment"
    python_version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    (environment_root / "lib" / python_version / "site-packages").mkdir(parents=True)

    seed = InstalledDistributionTaskEnvironmentSeed((source,))
    with pytest.raises(ValueError, match=r"external \.pth is forbidden"):
        await seed(environment_root, uv_cache=tmp_path / "uv-cache")


@pytest.mark.environment_install
async def test_task_environment_judges_itself_not_the_host_import_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_registry: ProcessRegistry,
    task_environment_cache: SharedTaskEnvironmentCache,
) -> None:
    """A host import path naming another checkout cannot change the verdict."""
    foreign_checkout = tmp_path / "foreign" / "src"
    (foreign_checkout / "perdura" / "infra" / "runtime" / "sandbox").mkdir(parents=True)
    for package in (
        "perdura",
        "perdura/infra",
        "perdura/infra/runtime",
        "perdura/infra/runtime/sandbox",
    ):
        (foreign_checkout / package / "__init__.py").write_text("", encoding="utf-8")
    (
        foreign_checkout / "perdura" / "infra" / "runtime" / "sandbox" / "bootstrap.py"
    ).write_text("", encoding="utf-8")
    monkeypatch.setenv(_HOST_IMPORT_PATH_ENV, str(foreign_checkout))

    runtime_root = tmp_path / "tasks" / "task-1"
    await ensure_task_environment(
        runtime_root=runtime_root,
        context_id=ContextId("task-1"),
        shared_dir=tmp_path / "shared",
        shared_cache=task_environment_cache,
        runner=process_registry,
    )

    venv_python = find_venv_python(runtime_root)
    assert venv_python is not None
    assert not _kernel_pth_files(runtime_root)


@pytest.mark.anyio
async def test_a_failing_child_reports_the_end_of_its_stderr_not_the_start(
    tmp_path: Path,
) -> None:
    remediation = "run: npm --prefix apps/dashboard-web run build"
    noisy = ('  File "frame.py", line 1\n' * 400 + remediation).encode()
    failure = await recorded_environment_failure(tmp_path, noisy)
    assert repr(noisy.decode()[-4000:]) in str(failure)
    assert repr(noisy.decode()) not in str(failure)


@pytest.mark.anyio
async def test_a_short_stderr_is_reported_whole(tmp_path: Path) -> None:
    failure = await recorded_environment_failure(tmp_path, b"uv: command not found")
    assert repr("uv: command not found") in str(failure)


@pytest.mark.anyio
async def test_hosts_of_one_process_compute_one_seed_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "installed"
    for name, package in (("perdura", "perdura"), ("perdura-abi", "perdura/abi")):
        package_root = source / package
        package_root.mkdir(parents=True, exist_ok=True)
        (package_root / "__init__.py").write_text("VALUE = 1\n")
        metadata = source / (name.replace("-", "_") + "-1.0.0.dist-info")
        metadata.mkdir()
        (metadata / "METADATA").write_text(f"Name: {name}\nVersion: 1.0.0\n")
        (metadata / "RECORD").write_text(f"{package}/__init__.py,,\n")
    computed = []
    original = Path.read_bytes

    def read(path):
        if path.is_relative_to(source):
            computed.append(path)
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    first = await InstalledDistributionTaskEnvironmentSeed((source,)).identity()
    first_reads = len(computed)
    assert first_reads > 0
    second = await InstalledDistributionTaskEnvironmentSeed((source,)).identity()
    assert first == second
    assert len(computed) == first_reads
