"""One Step that installs local wheels into its Agent environment.

A test that needs a third-party library in a Task only as scaffolding installs
it from local wheels: each wheel is repacked from the distribution this test
interpreter already has, so the install needs no package index. The Task
interpreter runs on the same Host Python, so the repacked native wheels match it.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.metadata
import re
import zipfile
from collections.abc import Sequence
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from helpers.queued_inference import ExecutePythonTurn, execute_python_turn

# Installer bookkeeping that a wheel does not carry.
_INSTALLER_RECORDS = frozenset(
    {"INSTALLER", "REQUESTED", "RECORD", "direct_url.json", "uv_cache.json"}
)


def install_wheels_and_wait_turn(wheels: Sequence[Path]) -> ExecutePythonTurn:
    """One Step that installs local wheels in order and parks on the last one.

    The earlier installs complete inside the Step and leave no name behind; the
    last one stays bound to `installing` while the Run parks on it.
    """

    *earlier, last = (str(wheel) for wheel in wheels)
    code = "".join(
        f"earlier = await me.packages.install({wheel!r})\n"
        "await earlier.get()\n"
        "del earlier\n"
        for wheel in earlier
    )
    return execute_python_turn(
        f"Installing {Path(last).name} and waiting for it.",
        code + f"installing = await me.packages.install({last!r})\nawait suspend()",
    )


def _record_digest(data: bytes) -> str:
    encoded = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode("ascii")
    return "sha256=" + encoded.rstrip("=")


def _compressed_tag(wheel_metadata: str) -> str:
    tags = [
        line.split(":", 1)[1].strip()
        for line in wheel_metadata.splitlines()
        if line.startswith("Tag:")
    ]
    parts = [tag.split("-") for tag in tags]
    return "-".join(
        ".".join(dict.fromkeys(part[index] for part in parts)) for index in range(3)
    )


def _repack(distribution: importlib.metadata.Distribution, directory: Path) -> Path:
    wheel_metadata = distribution.read_text("WHEEL")
    if wheel_metadata is None:
        raise ValueError(f"{distribution.name} carries no WHEEL metadata")
    members: dict[str, bytes] = {}
    dist_info = ""
    for path in distribution.files or ():
        if path.parts[0] == ".." or path.suffix == ".pyc":
            continue
        if path.parts[0].endswith(".dist-info"):
            dist_info = path.parts[0]
            if path.name in _INSTALLER_RECORDS and len(path.parts) == 2:
                continue
        members[path.as_posix()] = Path(
            str(distribution.locate_file(path))
        ).read_bytes()
    if not dist_info:
        raise ValueError(f"{distribution.name} lists no dist-info directory")
    record = [
        f"{name},{_record_digest(data)},{len(data)}" for name, data in members.items()
    ]
    record.append(f"{dist_info}/RECORD,,")
    members[f"{dist_info}/RECORD"] = ("\n".join(record) + "\n").encode("utf-8")
    name = re.sub(r"[-_.]+", "_", distribution.name).lower()
    wheel = (
        directory
        / f"{name}-{distribution.version}-{_compressed_tag(wheel_metadata)}.whl"
    )
    with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_STORED) as archive:
        for member, data in members.items():
            archive.writestr(member, data)
    return wheel


class LocalDistributionWheels:
    """Wheels repacked from this interpreter's installed distributions."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._built: dict[str, Path] = {}

    def closure(self, name: str) -> tuple[Path, ...]:
        """The wheels of `name` and its runtime dependencies, dependencies first."""

        ordered: list[Path] = []
        visited: set[str] = set()

        def visit(requirement: str) -> None:
            key = canonicalize_name(requirement)
            if key in visited:
                return
            visited.add(key)
            distribution = importlib.metadata.distribution(key)
            for raw in distribution.requires or ():
                dependency = Requirement(raw)
                if dependency.marker is None or dependency.marker.evaluate(
                    {"extra": ""}
                ):
                    visit(dependency.name)
            if key not in self._built:
                self._built[key] = _repack(distribution, self._directory)
            ordered.append(self._built[key])

        visit(name)
        return tuple(ordered)


__all__ = [
    "LocalDistributionWheels",
    "install_wheels_and_wait_turn",
]
