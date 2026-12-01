"""Content-addressed bytecode for repository modules.

A fresh checkout has no ``__pycache__``, so the first import rewrites every
assertion. Unchanged repository sources reuse the rewritten bytecode stored
under the validation cache and store what the run writes. Third-party trees
are not read or written. Assertion rewriting stays enabled.
"""

from __future__ import annotations

import hashlib
import os
import sys
from importlib.metadata import version
from pathlib import Path

from validation_cache import validation_cache_root

_SOURCE_ROOTS = ("packages", "apps", "tools")
_SOURCE_FILES = ("conftest.py",)


def _namespace() -> str:
    """Python and pytest versions, so a runner upgrade does not reuse old bytecode."""

    return (
        f"py{sys.version_info.major}.{sys.version_info.minor}-pytest{version('pytest')}"
    )


def _cache_dir(repository: Path) -> Path:
    return validation_cache_root(repository) / "repository-bytecode" / _namespace()


def _is_repository_source(relative: str) -> bool:
    if relative in _SOURCE_FILES:
        return True
    return any(
        relative == root or relative.startswith(f"{root}/") for root in _SOURCE_ROOTS
    )


def _relative(repository: Path, path: Path) -> str | None:
    try:
        relative = path.resolve().relative_to(repository.resolve()).as_posix()
    except ValueError:
        return None
    if _is_repository_source(relative):
        return relative
    return None


def _source_hash(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def _blob(cache: Path, relative: str, source_hash: str, pyc_name: str) -> Path:
    key = hashlib.sha256(f"{relative}\0{source_hash}\0{pyc_name}".encode()).hexdigest()
    return cache / key[:2] / key


def _atomic_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    data = source.read_bytes()
    temporary.write_bytes(data)
    temporary.replace(destination)


_SKIPPED_DIRECTORIES = {
    "__pycache__",
    ".venv",
    "node_modules",
    "site-packages",
}


def _repository_python_files(repository: Path) -> list[Path]:
    files: list[Path] = []
    for name in _SOURCE_FILES:
        candidate = repository / name
        if candidate.is_file() and not candidate.is_symlink():
            files.append(candidate)
    for root_name in _SOURCE_ROOTS:
        root = repository / root_name
        if not root.is_dir():
            continue
        for directory, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                name
                for name in dirnames
                if name not in _SKIPPED_DIRECTORIES and not name.startswith(".")
            ]
            for filename in filenames:
                if not filename.endswith(".py"):
                    continue
                path = Path(directory) / filename
                if path.is_symlink():
                    continue
                files.append(path)
    return files


def restore_repository_bytecode(repository: Path) -> int:
    """Copy cached bytecode for unchanged sources into this checkout.

    Returns how many files were restored. A missing cache restores nothing.
    """

    cache = _cache_dir(repository)
    if not cache.is_dir():
        return 0
    restored = 0
    for source in _repository_python_files(repository):
        relative = _relative(repository, source)
        if relative is None:
            continue
        try:
            source_hash = _source_hash(source)
        except OSError:
            continue
        cache_parent = source.parent / "__pycache__"
        stem = source.stem
        # The blob name is not known until a previous store recorded it. The
        # cache directory is content-addressed, so each candidate pyc name
        # this interpreter or the assertion rewriter writes is looked up
        # directly.
        for pyc_name in _candidate_pyc_names(stem):
            blob = _blob(cache, relative, source_hash, pyc_name)
            if not blob.is_file():
                continue
            cache_parent.mkdir(parents=True, exist_ok=True)
            destination = cache_parent / pyc_name
            try:
                if (
                    destination.is_file()
                    and destination.read_bytes() == blob.read_bytes()
                ):
                    restored += 1
                    continue
                _atomic_copy(blob, destination)
            except OSError:
                continue
            restored += 1
    return restored


def store_repository_bytecode(repository: Path) -> int:
    """Store repository bytecode this checkout wrote. Returns how many blobs."""

    cache = _cache_dir(repository)
    stored = 0
    for source in _repository_python_files(repository):
        relative = _relative(repository, source)
        if relative is None:
            continue
        cache_parent = source.parent / "__pycache__"
        if not cache_parent.is_dir():
            continue
        try:
            source_hash = _source_hash(source)
        except OSError:
            continue
        stem = source.stem
        for pyc in cache_parent.glob(f"{stem}.*.pyc"):
            if pyc.is_symlink() or not pyc.is_file():
                continue
            blob = _blob(cache, relative, source_hash, pyc.name)
            try:
                if blob.is_file() and blob.read_bytes() == pyc.read_bytes():
                    continue
                _atomic_copy(pyc, blob)
            except OSError:
                continue
            stored += 1
    return stored


def _candidate_pyc_names(stem: str) -> tuple[str, ...]:
    """Bytecode names this interpreter and the assertion rewriter write.

    The rewriter keeps its own suffix so a rewritten file is not reused as an
    ordinary import, and a later collection finds that same file.
    """

    tag = sys.implementation.cache_tag or (
        f"cpython-{sys.version_info.major}{sys.version_info.minor}"
    )
    rewriter = f"{tag}-pytest-{version('pytest')}"
    return (
        f"{stem}.{tag}.pyc",
        f"{stem}.{tag}.opt-1.pyc",
        f"{stem}.{tag}.opt-2.pyc",
        f"{stem}.{rewriter}.pyc",
    )
