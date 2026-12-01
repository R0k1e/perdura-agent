"""Observed, sealed-owner Python sources; stamps are not atomic exec leases."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class _FileStamp:
    device: int
    inode: int
    mode: int
    size: int
    modified_ns: int
    changed_ns: int

    @classmethod
    def read(cls, path: Path) -> _FileStamp:
        value = path.lstat()
        directory = stat.S_ISDIR(value.st_mode)
        return cls(
            value.st_dev,
            value.st_ino,
            value.st_mode,
            0 if directory else value.st_size,
            0 if directory else value.st_mtime_ns,
            0 if directory else value.st_ctime_ns,
        )

    @property
    def fingerprint(self) -> tuple[int, ...]:
        return (
            self.device,
            self.inode,
            self.mode,
            self.size,
            self.modified_ns,
            self.changed_ns,
        )


@dataclass(frozen=True)
class _ObservedPath:
    path: Path
    stamp: _FileStamp
    link: str | None

    def require_current(self) -> None:
        stamp = _FileStamp.read(self.path)
        link = os.readlink(self.path) if stat.S_ISLNK(stamp.mode) else None
        if stamp != self.stamp or link != self.link:
            raise RuntimeError("Sealed Python source changed after observation")


def _observe(path: Path, observations: dict[Path, _ObservedPath]) -> Path:
    """Observe the complete owner-selected chain, including directory links."""
    path = path.absolute()
    current = Path(path.anchor)
    pending = list(path.parts[1:])
    links = 0
    while pending:
        part = pending.pop(0)
        if part == ".":
            continue
        if part == "..":
            current = current.parent
            continue
        candidate = current / part
        stamp = _FileStamp.read(candidate)
        link = os.readlink(candidate) if stat.S_ISLNK(stamp.mode) else None
        observation = _ObservedPath(candidate, stamp, link)
        previous = observations.setdefault(candidate, observation)
        if previous != observation:
            raise RuntimeError("Sealed Python source changed during observation")
        if link is None:
            current = candidate
            continue
        links += 1
        if links > 64:
            raise RuntimeError("Sealed Python source has a cyclic interpreter chain")
        target = Path(link)
        if target.is_absolute():
            current = Path(target.anchor)
            pending = [*target.parts[1:], *pending]
        else:
            pending = [*target.parts, *pending]
    return current


@dataclass(frozen=True)
class PythonRuntimeSource:
    """A source selected by SealedRuntime, never by a Task environment path.

    Every consumer rechecks observations before use. There is no held exec FD
    here. The shared cache keeps an accepted entry's path stable for the
    runtime that holds its reader lease, so a later import through that path
    still names the same tree.
    """

    launcher: Path
    site_packages: Path
    support_roots: tuple[Path, ...]
    seed_identity: tuple[str, str]
    _observations: tuple[_ObservedPath, ...] = field(repr=False)
    _configuration: tuple[Path, bytes] = field(repr=False)
    _manifest: tuple[Path, bytes] | None = field(repr=False)

    @property
    def fingerprint(self) -> tuple[int, ...]:
        return tuple(
            part
            for observed in self._observations
            for part in observed.stamp.fingerprint
        )

    def require_current(self) -> None:
        try:
            for observation in self._observations:
                observation.require_current()
            for path, expected in (
                self._configuration,
                *((self._manifest,) if self._manifest else ()),
            ):
                if path.read_bytes() != expected:
                    raise RuntimeError(
                        "Sealed Python configuration changed after observation"
                    )
        except OSError as error:
            raise RuntimeError("Sealed Python source is no longer available") from error


def capture_python_runtime_source(
    *,
    entry: Path,
    site_packages: Path,
    seed_identity: tuple[str, str],
    host_launcher: Path,
    host_support_roots: tuple[Path, ...],
) -> PythonRuntimeSource:
    """Capture actual sealed and Host-selected identities before any probe.

    The Host build explicitly chooses its own launcher for uv. Matching the
    sealed binary and pyvenv home against that source is required; merely
    resolving a Task-provided symlink is never evidence for this function.
    """
    entry = entry.absolute()
    if entry.is_symlink():
        raise RuntimeError("A sealed Python entry cannot be a symbolic link")
    observations: dict[Path, _ObservedPath] = {}
    host_binary = _observe(host_launcher, observations)
    launcher = entry / "bin" / "python"
    binary = _observe(launcher, observations)
    host_stamp = _FileStamp.read(host_binary)
    binary_stamp = _FileStamp.read(binary)
    if not stat.S_ISREG(binary_stamp.mode) or (
        binary_stamp.device,
        binary_stamp.inode,
    ) != (host_stamp.device, host_stamp.inode):
        raise RuntimeError(
            "Sealed Python does not use the Host-selected base interpreter"
        )
    configuration = entry / "pyvenv.cfg"
    if configuration.is_symlink():
        raise RuntimeError("Sealed Python configuration cannot be a symbolic link")
    _observe(configuration, observations)
    raw_configuration = configuration.read_bytes()
    values: dict[str, str] = {}
    for line in raw_configuration.decode("utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values[key.strip().lower()] = value.strip()
    home = values.get("home")
    if home is None or not Path(home).is_absolute():
        raise RuntimeError("Sealed Python has no concrete base home")
    home_directory = _observe(Path(home), observations)
    expected_home = host_binary.parent.stat()
    actual_home = home_directory.stat()
    if (actual_home.st_dev, actual_home.st_ino) != (
        expected_home.st_dev,
        expected_home.st_ino,
    ):
        raise RuntimeError("Sealed Python configuration names another base home")
    for name in ("executable", "base-executable"):
        if value := values.get(name):
            declared = _observe(Path(value), observations)
            declared_stamp = _FileStamp.read(declared)
            if (declared_stamp.device, declared_stamp.inode) != (
                host_stamp.device,
                host_stamp.inode,
            ):
                raise RuntimeError(
                    "Sealed Python configuration names another interpreter"
                )
    actual_site = _observe(site_packages, observations)
    if not actual_site.is_relative_to(entry):
        raise RuntimeError("Sealed Python imports leave the selected entry")
    roots = [entry, host_binary]
    for root in host_support_roots:
        roots.extend((root.absolute(), _observe(root, observations)))
    manifest = entry / "_perdura_seed.json"
    manifest_value = None
    if manifest.exists():
        if manifest.is_symlink():
            raise RuntimeError("Sealed Python manifest cannot be a symbolic link")
        _observe(manifest, observations)
        manifest_value = (manifest, manifest.read_bytes())
    source = PythonRuntimeSource(
        launcher=launcher,
        site_packages=actual_site,
        support_roots=tuple(dict.fromkeys(roots)),
        seed_identity=seed_identity,
        _observations=tuple(observations.values()),
        _configuration=(configuration, raw_configuration),
        _manifest=manifest_value,
    )
    source.require_current()
    return source


__all__ = ["PythonRuntimeSource", "capture_python_runtime_source"]
