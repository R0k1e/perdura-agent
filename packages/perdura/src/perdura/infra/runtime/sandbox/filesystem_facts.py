"""The reader one sandbox profile derivation reads the filesystem through.

A compiled execution profile is a function of its inputs and of what the
filesystem said while it was derived: where a path resolves to, whether it
exists, is a directory, a file or a symbolic link, what a link names, which
entries a directory holds and whether a file is executable. Every function on
the derivation path receives one `FilesystemFacts` and has no other filesystem
access: the reader answers each question and records the answer, so a later
acquisition can ask the filesystem the same questions and reuse the profile
only when every answer is unchanged.
"""

from __future__ import annotations

import os
from pathlib import Path

type _Answer = str | bool | tuple[str, ...]


def _ask(question: str, path: Path) -> _Answer:
    match question:
        case "resolve":
            return str(path.resolve())
        case "exists":
            return path.exists()
        case "is_dir":
            return path.is_dir()
        case "is_file":
            return path.is_file()
        case "is_symlink":
            return path.is_symlink()
        case "readlink":
            return str(path.readlink())
        case "entries":
            return tuple(sorted(entry.name for entry in path.iterdir()))
        case "executable":
            return os.access(path, os.X_OK)
    raise ValueError(f"Unknown filesystem question: {question!r}")


class FilesystemFacts:
    """Read the filesystem for one derivation and record every answer."""

    def __init__(self) -> None:
        self._answers: dict[tuple[str, str], _Answer] = {}
        self._consistent = True

    def _read[T: _Answer](self, question: str, path: Path, answer: T) -> T:
        previous = self._answers.setdefault((question, str(path)), answer)
        if previous != answer:
            # The filesystem changed under the derivation itself; the result
            # describes no single state and is not kept.
            self._consistent = False
        return answer

    def resolved(self, path: Path | str) -> Path:
        target = Path(path)
        return Path(self._read("resolve", target, str(target.resolve())))

    def exists(self, path: Path | str) -> bool:
        target = Path(path)
        return self._read("exists", target, target.exists())

    def is_dir(self, path: Path | str) -> bool:
        target = Path(path)
        return self._read("is_dir", target, target.is_dir())

    def is_file(self, path: Path | str) -> bool:
        target = Path(path)
        return self._read("is_file", target, target.is_file())

    def is_symlink(self, path: Path | str) -> bool:
        target = Path(path)
        return self._read("is_symlink", target, target.is_symlink())

    def readlink(self, path: Path | str) -> Path:
        target = Path(path)
        return Path(self._read("readlink", target, str(target.readlink())))

    def entries(self, path: Path | str) -> tuple[Path, ...]:
        directory = Path(path)
        names = self._read(
            "entries",
            directory,
            tuple(sorted(entry.name for entry in directory.iterdir())),
        )
        return tuple(directory / name for name in names)

    def executable(self, path: Path | str) -> bool:
        target = Path(path)
        return self._read("executable", target, os.access(target, os.X_OK))

    @property
    def consistent(self) -> bool:
        return self._consistent

    def hold(self) -> bool:
        """Whether the filesystem still gives every answer this reader recorded."""

        if not self._consistent:
            return False
        for (question, path), answer in self._answers.items():
            try:
                if _ask(question, Path(path)) != answer:
                    return False
            except OSError:
                return False
        return True


__all__ = ["FilesystemFacts"]
