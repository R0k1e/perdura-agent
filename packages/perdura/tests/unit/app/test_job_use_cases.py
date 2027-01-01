"""Current Context opening replaces the retired Job provisioning façade.

Context provisioning, exact Run start/cancel, lifecycle and metadata behavior are
covered by ``test_context_provisioning``, ``test_run_use_case``,
``test_context_lifecycle_use_cases`` and ``test_context_metadata_use_cases``.
This module keeps the migrated no-default-greeting Work contract at the current
Context opening boundary.
"""

from pathlib import Path

import pytest
from helpers.lived_context import open_lived_context
from perdura.kernel.context.rows import MESSAGE, WORK_ITEM

pytestmark = pytest.mark.anyio


async def test_context_opening_creates_no_default_greeting_work_item(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        assert await context.read(lambda rows: rows.all(WORK_ITEM)) == ()
        assert await context.read(lambda rows: rows.all(MESSAGE)) == ()
    finally:
        await context.close()
