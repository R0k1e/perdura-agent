"""Public-boundary tests for unified show pages and observations."""

from __future__ import annotations

import pytest
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
)
from perdura.abi.notice.message_transform import (
    AgentViewContext,
)
from perdura.abi.plugin.file_shown import FileShownFact
from perdura.abi.plugin.observation_shown import OBSERVATION_SHOWN, ObservationShownFact
from perdura.kernel.execution.observation_show_transform import (
    ObservationShownPresentation,
)


@pytest.mark.parametrize("field", ["source_path", "resource_id", "resource_path"])
@pytest.mark.parametrize("invalid", [None, ""])
def test_a_committed_file_show_requires_resource_provenance(
    field: str, invalid: str | None
) -> None:
    payload = {
        "path": "/w/report.png",
        "filename": "report.png",
        "media_type": "image/png",
        "sha256": "0" * 64,
        "page": 1,
        "page_count": 1,
        "source_path": "/w/report.png",
        "resource_id": "resource:shown",
        "resource_path": "/resources/report.png",
    }
    if invalid is None:
        payload.pop(field)
    else:
        payload[field] = invalid
    with pytest.raises(ValueError, match=field):
        FileShownFact.model_validate(payload)


def test_a_value_show_projects_only_the_recorded_character_range() -> None:
    source = "one\ntwo\nthird"
    fact = ObservationShownFact(
        text=source, offset=4, limit=6, total=len(source), truncated=True, next_offset=8
    )
    message = Message.model_construct(
        meta=MessageMeta.model_construct(name=OBSERVATION_SHOWN), data=fact
    )
    projection = ObservationShownPresentation()(message, AgentViewContext())
    assert projection.data["text"] == source[4:8]
