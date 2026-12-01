"""Observation-only support bundle collector behavior."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from diagnostic_bundle_fixtures import seed_message_log
from perdura.infra.diagnostics.diagnostic_bundle_observability import (
    collect_diagnostic_bundle_observability,
)


def test_observability_probes_the_message_log_only(tmp_path: Path) -> None:
    store_root = tmp_path / "instance"
    seed_message_log(store_root, context_id="job-1", run_id="task-1")

    result = collect_diagnostic_bundle_observability(
        store_root=store_root,
        context_id="job-1",
        run_id="task-1",
        generated_at=datetime.now(UTC),
    )

    files = {file.relative_path: file.content for file in result.files}
    health = json.loads(files["observability/db-health.json"])
    assert health["message_log"]["tables"] == [{"name": "message_log", "row_count": 3}]
