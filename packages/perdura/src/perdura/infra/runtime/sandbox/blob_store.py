"""Remove the journals of the shared memory sandboxes once used."""

from __future__ import annotations

import shutil
from pathlib import Path


def reclaim_shared_blob_journals(root: Path) -> tuple[str, ...]:
    """Remove the journal directory an earlier release left in the Instance."""

    shutil.rmtree(root, ignore_errors=True)
    return ()
