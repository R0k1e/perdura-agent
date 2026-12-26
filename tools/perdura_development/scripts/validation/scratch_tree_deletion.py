"""Reclaim a test run's disposable scratch trees without making a test wait.

A test's scratch tree holds its instance, and so the copy-on-write clones of
every Task environment it materialized: tens of thousands of inodes each.
Removing one is seconds of metadata work, which a test's teardown used to wait
for. Here a teardown only renames its tree into this worker's pending directory,
on the same filesystem, and one background thread removes pending trees in a
child process, so the removal holds neither the caller nor the worker's GIL.

Usage stays bounded: a tree counts against the backlog from its rename until
its removal finishes, and a caller that finds the backlog full removes its own
tree before returning. `drain` removes everything still pending, so a worker
ends with nothing left behind for its scratch root's owner.

Only the two places that own a test's scratch lifetime call this: the root
conftest's `tmp_path` and the integration conftest's `module_temp_root`.
"""

from __future__ import annotations

import itertools
import os
import sys
import threading
from collections import deque
from collections.abc import Callable
from pathlib import Path

TreeRemover = Callable[[Path], None]

# Long enough to name the test; a socket path below the tree has little room.
_TREE_NAME_CHARACTERS = 31

_REMOVE_TREE_PROGRAM = (
    "import os, shutil, sys\n"
    "for directory, _, _ in os.walk(sys.argv[1]):\n"
    "    try:\n"
    "        os.chmod(directory, os.lstat(directory).st_mode | 0o700)\n"
    "    except OSError:\n"
    "        pass\n"
    "shutil.rmtree(sys.argv[1], ignore_errors=True)"
)

# Every primitive the deleter touches is bound once, at import. It removes one
# test's tree while later tests run, and a test that replaces `os.lstat`,
# `os.waitpid`, `os.open`, `subprocess.run` or `sys.executable` for the code it
# exercises must not also replace how an earlier tree is removed. That is also
# why the child is started with `posix_spawn`, whose redirections happen in
# the child, rather than `subprocess`, whose Python code looks `os` up per call.
_PYTHON = sys.executable
_LSTAT = os.lstat
_RENAME = os.rename
_SPAWN = os.posix_spawn
_WAITPID = os.waitpid
_EXIT_CODE = os.waitstatus_to_exitcode
_QUIET = (
    (os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0),
    (os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0),
    (os.POSIX_SPAWN_OPEN, 2, os.devnull, os.O_WRONLY, 0),
)


def _lexists(path: Path) -> bool:
    try:
        _LSTAT(path)
    except OSError:
        return False
    return True


def remove_tree_in_child_process(tree: Path) -> None:
    """Remove `tree` best-effort, as pytest's own teardown did, off this GIL.

    `shutil.rmtree` rather than `rm -rf`: on APFS it removed the same
    environment clone in less than half the time. An isolated interpreter
    with an empty environment reads nothing from the host.

    The wait has no deadline of its own: the child only unlinks a local tree,
    so a wait that never ends is a hung filesystem, and the gate's per-job
    ceiling already bounds and reports that.
    """

    arguments = (_PYTHON, "-I", "-S", "-c", _REMOVE_TREE_PROGRAM, os.fspath(tree))
    child = _SPAWN(_PYTHON, arguments, {}, file_actions=_QUIET)
    _, status = _WAITPID(child, 0)
    exit_code = _EXIT_CODE(status)
    if exit_code != 0:
        raise ChildProcessError(
            "scratch_tree_deletion.remove_tree_in_child_process: the removal "
            f"child failed; exit_code={exit_code} tree={os.fspath(tree)!r}"
        )


def reclaims_test_tree(*, retention_policy: str, call_passed: bool) -> bool:
    """Whether pytest's `tmp_path` removes a test's tree at its teardown.

    Only `failed` removes anything at teardown, and only when the call phase
    passed; a test whose call never ran counts as passed. `all` and `none`
    decide which whole sessions survive, not which test trees do.
    """

    return retention_policy == "failed" and call_passed


class BackgroundTreeDeleter:
    """Take scratch trees off their paths now and remove them behind the caller."""

    def __init__(
        self,
        pending_root: Path,
        *,
        max_pending_trees: int,
        remove_tree: TreeRemover = remove_tree_in_child_process,
    ) -> None:
        if max_pending_trees < 1:
            raise ValueError(
                "scratch_tree_deletion.BackgroundTreeDeleter: max_pending_trees "
                f"must be at least 1; max_pending_trees={max_pending_trees}"
            )
        pending_root.mkdir(parents=True, exist_ok=False)
        self._pending_root = pending_root
        self._max_pending_trees = max_pending_trees
        self._remove_tree = remove_tree
        self._condition = threading.Condition()
        self._waiting: deque[Path] = deque()
        self._outstanding = 0
        self._draining = False
        self._failures: list[Exception] = []
        self._names = itertools.count()
        self._given = itertools.count()
        self._thread = threading.Thread(
            target=self._remove_waiting_trees,
            name="scratch-tree-deleter",
            daemon=True,
        )
        self._thread.start()

    def unused_name(self, name: str) -> str:
        """A name for a tree, `name` and a number this worker gives only once.

        A discarded tree leaves its path free, and pytest's own numbering would
        give it to the next test of the same name. What the process still holds
        under that path, such as the failed close of a store, would reach it.
        """

        number = f"-{next(self._given)}"
        return name[: _TREE_NAME_CHARACTERS - len(number)] + number

    def discard(self, tree: Path) -> bool:
        """Take `tree` off its path and return whether the path is now free.

        The tree is renamed into the pending directory and removed in the
        background. When the backlog is full, or the rename is refused, the
        caller removes the tree in place instead, exactly as it did before
        removal moved behind it.
        """

        if not _lexists(tree):
            return True
        with self._condition:
            if self._draining:
                raise RuntimeError(
                    "scratch_tree_deletion.BackgroundTreeDeleter.discard: the "
                    f"deleter was already drained; tree={os.fspath(tree)!r}"
                )
            deferred = self._outstanding < self._max_pending_trees
            if deferred:
                self._outstanding += 1
        if deferred:
            destination = self._pending_root / f"{next(self._names)}-{tree.name}"
            try:
                _RENAME(tree, destination)
            except OSError:
                self._settle_one()
            else:
                with self._condition:
                    self._waiting.append(destination)
                    self._condition.notify_all()
                return True
        self._remove_tree(tree)
        return not _lexists(tree)

    def drain(self) -> None:
        """Remove every pending tree and the pending directory, then stop.

        A tree waits here after its test has ended, so a failed removal is
        raised once, at the end, and names its tree. A test that happens to end
        next keeps its own result.
        """

        with self._condition:
            self._draining = True
            self._condition.notify_all()
        self._thread.join()
        if self._pending_root.exists():
            if any(self._pending_root.iterdir()):
                self._remove(self._pending_root)
            else:
                self._pending_root.rmdir()
        if self._failures:
            raise ExceptionGroup(
                f"{len(self._failures)} scratch tree removals failed", self._failures
            )

    def _remove_waiting_trees(self) -> None:
        while True:
            with self._condition:
                while not self._waiting and not self._draining:
                    self._condition.wait()
                if not self._waiting:
                    return
                tree = self._waiting.popleft()
            self._remove(tree)
            self._settle_one()

    def _remove(self, tree: Path) -> None:
        try:
            self._remove_tree(tree)
        except Exception as error:
            error.add_note(f"tree={os.fspath(tree)!r}")
            self._failures.append(error)

    def _settle_one(self) -> None:
        with self._condition:
            self._outstanding -= 1


__all__ = [
    "BackgroundTreeDeleter",
    "TreeRemover",
    "reclaims_test_tree",
    "remove_tree_in_child_process",
]
