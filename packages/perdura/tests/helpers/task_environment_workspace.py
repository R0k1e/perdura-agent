"""One synthetic uv workspace that seeds a real Task environment in seconds.

The production seed builds this repository's own `perdura` and `perdura-abi`
wheels, which costs hundreds of megabytes and seconds per build -- the cost the
shared-environment cache exists to stop paying per test. A regression that has
to count real builds cannot afford to pay that cost once per participant, so
this helper writes a workspace with the same shape (two uv workspace members, a
`cache-keys` declaration keyed on the same build-fingerprint environment
variables production passes, and a `perdura.infra.runtime.sandbox.bootstrap`
module for the seed's own import probe to find) and a PEP 517 backend that
records every wheel build it performs.

It is a helper rather than a fixture in one test module because two regressions
now depend on it: the uv-cache-boundary coverage that proves an unchanged
workspace rebuilds no wheel, and the shared-cache coverage that proves an
unchanged identity builds no environment.
"""

from __future__ import annotations

import shlex
import shutil
from dataclasses import dataclass
from pathlib import Path

import anyio

from helpers.subprocess_environment import subprocess_environment

PERDURA_CACHE_KEY = "PERDURA_TASK_ENVIRONMENT_PERDURA_BUILD_FINGERPRINT"
PERDURA_ABI_CACHE_KEY = "PERDURA_TASK_ENVIRONMENT_PERDURA_ABI_BUILD_FINGERPRINT"
PERDURA_PROFILE_CACHE_KEY = "PERDURA_TASK_ENVIRONMENT_PERDURA_BUILD_PROFILE"


@dataclass(frozen=True)
class FixtureWorkspace:
    """The three roots a caller asserts against after writing the workspace."""

    root: Path
    perdura_root: Path
    abi_root: Path


def _backend_source(distribution: str, package_path: str, requirement: str) -> str:
    dependency_line = f"Requires-Dist: {requirement}\n" if requirement else ""
    return f'''"""Minimal PEP 517 backend used by the real uv cache regression."""

from __future__ import annotations

from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

NAME = {distribution!r}
WHEEL_NAME = NAME.replace("-", "_")
VERSION = "0.1.0"
PACKAGE_PATH = {package_path!r}
DEPENDENCY_LINE = {dependency_line!r}


def _dist_info() -> str:
    return f"{{WHEEL_NAME}}-{{VERSION}}.dist-info"


def _metadata() -> bytes:
    return (
        "Metadata-Version: 2.1\\n"
        f"Name: {{NAME}}\\n"
        f"Version: {{VERSION}}\\n"
        f"Requires-Python: >=3.13\\n"
        + DEPENDENCY_LINE
        + "\\n"
    ).encode("utf-8")


def _wheel() -> bytes:
    return (
        "Wheel-Version: 1.0\\n"
        "Generator: perdura-cache-regression\\n"
        "Root-Is-Purelib: true\\n"
        "Tag: py3-none-any\\n\\n"
    ).encode("utf-8")


def _record_build() -> None:
    path = Path(__file__).with_name("build-count.txt")
    previous = int(path.read_text(encoding="utf-8")) if path.is_file() else 0
    path.write_text(str(previous + 1), encoding="utf-8")


def prepare_metadata_for_build_wheel(
    metadata_directory: str,
    config_settings: dict[str, object] | None = None,
) -> str:
    directory = Path(metadata_directory) / _dist_info()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "METADATA").write_bytes(_metadata())
    (directory / "WHEEL").write_bytes(_wheel())
    return directory.name


def build_wheel(
    wheel_directory: str,
    config_settings: dict[str, object] | None = None,
    metadata_directory: str | None = None,
) -> str:
    _record_build()
    filename = f"{{WHEEL_NAME}}-{{VERSION}}-py3-none-any.whl"
    destination = Path(wheel_directory) / filename
    dist_info = _dist_info()
    with ZipFile(destination, "w", compression=ZIP_DEFLATED) as archive:
        source_package = Path("src") / PACKAGE_PATH.split("/", 1)[0]
        for source in sorted(path for path in source_package.rglob("*") if path.is_file()):
            archive.write(source, source.relative_to("src").as_posix())
        archive.writestr(f"{{dist_info}}/METADATA", _metadata())
        archive.writestr(f"{{dist_info}}/WHEEL", _wheel())
        archive.writestr(f"{{dist_info}}/RECORD", "")
    return filename
'''


def write_fixture_workspace(root: Path) -> FixtureWorkspace:
    """Write one lockable two-member uv workspace below ``root``."""

    packages = root / "packages"
    perdura_root = packages / "perdura"
    abi_root = packages / "perdura-abi"
    (perdura_root / "src" / "perdura").mkdir(parents=True)
    (perdura_root / "src" / "perdura" / "infra" / "runtime" / "sandbox").mkdir(
        parents=True
    )
    (abi_root / "src" / "perdura" / "abi").mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        """[project]
name = "cache-regression-root"
version = "0.0.0"
requires-python = ">=3.13"
dependencies = []

[tool.uv]
package = false

[tool.uv.workspace]
members = ["packages/perdura", "packages/perdura-abi"]
""",
        encoding="utf-8",
    )
    perdura_root.joinpath("pyproject.toml").write_text(
        f"""[project]
name = "perdura"
version = "0.1.0"
requires-python = ">=3.13"
dependencies = ["perdura-abi==0.1.0"]

[dependency-groups]
sandbox-runtime = []

[build-system]
requires = []
build-backend = "backend"
backend-path = ["."]

[tool.uv]
package = true
cache-keys = [{{ file = "pyproject.toml" }}, {{ file = "backend.py" }},
{{ env = "{PERDURA_CACHE_KEY}" }}, {{ env = "{PERDURA_PROFILE_CACHE_KEY}" }}]
[tool.uv.sources]
perdura-abi = {{ workspace = true }}
""",
        encoding="utf-8",
    )
    abi_root.joinpath("pyproject.toml").write_text(
        f"""[project]
name = "perdura-abi"
version = "0.1.0"
requires-python = ">=3.13"
dependencies = []

[build-system]
requires = []
build-backend = "backend"
backend-path = ["."]

[tool.uv]
package = true
cache-keys = [{{ file = "pyproject.toml" }}, {{ file = "backend.py" }},
{{ env = "{PERDURA_ABI_CACHE_KEY}" }}]
""",
        encoding="utf-8",
    )
    perdura_root.joinpath("backend.py").write_text(
        _backend_source("perdura", "perdura/__init__.py", "perdura-abi==0.1.0"),
        encoding="utf-8",
    )
    abi_root.joinpath("backend.py").write_text(
        _backend_source("perdura-abi", "perdura/abi/__init__.py", ""),
        encoding="utf-8",
    )
    perdura_root.joinpath("src/perdura/__init__.py").write_text(
        "VALUE = 'perdura'\n", encoding="utf-8"
    )
    for package in (
        "perdura/infra",
        "perdura/infra/runtime",
        "perdura/infra/runtime/sandbox",
    ):
        perdura_root.joinpath("src", package, "__init__.py").write_text(
            "", encoding="utf-8"
        )
    perdura_root.joinpath("src/perdura/infra/runtime/sandbox/bootstrap.py").write_text(
        "VALUE = 'bootstrap'\n", encoding="utf-8"
    )
    abi_root.joinpath("src/perdura/abi/__init__.py").write_text(
        "VALUE = 'perdura-abi'\n", encoding="utf-8"
    )
    return FixtureWorkspace(
        root=root,
        perdura_root=perdura_root,
        abi_root=abi_root,
    )


async def run_uv_lock(root: Path) -> None:
    """Resolve the fixture workspace so the seed can run `uv sync --frozen`."""

    await anyio.run_process(
        ("uv", "lock", "--project", str(root)),
        env=subprocess_environment(also_forwarding=("UV_CACHE_DIR",)),
        check=True,
    )


async def create_venv(root: Path) -> None:
    """Create one bare venv the seed can populate."""

    await anyio.run_process(
        ("uv", "venv", str(root)),
        env=subprocess_environment(also_forwarding=("UV_CACHE_DIR",)),
        check=True,
    )


def build_uv_wrapper(directory: Path, log_path: Path) -> Path:
    """Install a PATH-shadowing `uv` that appends every invocation to a log.

    Counting log lines is what makes "no real uv invocation occurred" an
    observation rather than an inference from elapsed time.
    """

    real_uv = shutil.which("uv")
    if real_uv is None:
        raise RuntimeError("task_environment_workspace: uv is not on PATH")
    wrapper = directory / "uv"
    wrapper.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log_path))}\n"
        f'exec {shlex.quote(real_uv)} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


def build_counts(*roots: Path) -> tuple[int, ...]:
    """Return how many wheels each workspace member's backend has built."""

    return tuple(
        int((root / "build-count.txt").read_text(encoding="utf-8"))
        if (root / "build-count.txt").is_file()
        else 0
        for root in roots
    )


__all__ = [
    "PERDURA_ABI_CACHE_KEY",
    "PERDURA_CACHE_KEY",
    "PERDURA_PROFILE_CACHE_KEY",
    "FixtureWorkspace",
    "build_counts",
    "build_uv_wrapper",
    "create_venv",
    "run_uv_lock",
    "write_fixture_workspace",
]
