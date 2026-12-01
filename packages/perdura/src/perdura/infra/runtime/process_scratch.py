"""One process scratch lease per process, as a private Instance cache entry.

A process that needs a directory for as long as it runs takes it from its own
lease, a private entry of the cache area ``process-scratch``, never from the
process temporary directory or the home directory. The lease is held for the
process's scope and removed when it exits; after any death it is reclaimed by
the Instance cache's one rule on the next open.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

from perdura.infra.runtime.instance_cache import InstanceCache

PROCESS_SCRATCH_AREA = "process-scratch"


class ProcessScratch:
    """This process's lease: directories that live as long as the process."""

    def __init__(self, lease: Path) -> None:
        self._lease = lease

    @property
    def root(self) -> Path:
        return self._lease

    def directory(self, prefix: str) -> Path:
        """Create a directory that lasts as long as this lease."""

        return Path(mkdtemp(prefix=prefix, dir=self._lease))

    @contextmanager
    def temporary_directory(self, prefix: str) -> Iterator[Path]:
        """Yield a directory removed when the block exits, or with the lease."""

        with TemporaryDirectory(prefix=prefix, dir=self._lease) as directory:
            yield Path(directory)


@contextmanager
def open_process_scratch(cache: InstanceCache) -> Iterator[ProcessScratch]:
    """Hold this process's scratch lease in `cache` for the block."""

    with cache.area(PROCESS_SCRATCH_AREA).hold_private() as lease:
        yield ProcessScratch(lease)


__all__ = ["PROCESS_SCRATCH_AREA", "ProcessScratch", "open_process_scratch"]
