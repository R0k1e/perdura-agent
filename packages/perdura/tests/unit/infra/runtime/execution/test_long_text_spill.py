from __future__ import annotations

import json
from pathlib import Path

import pytest
from perdura.abi.execution.long_text import LONG_TEXT_KEY, parse_long_text_marker
from perdura.infra.runtime.execution.long_text_spill import (
    UNAVAILABLE_LONG_TEXT_KEY,
    resolve_json_value,
    spill_json_value,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
    python_value_dir,
)
from perdura.kernel.execution.long_text import collect_long_text_refs
from perdura.kernel.execution.python_value import PythonValueSlot
from perdura.primitive.identities import OccurredAt
from perdura.primitive.text import (
    MAILBOX_ITEM_TEXT_CHAR_LIMIT,
    OBSERVATION_TEXT_CHAR_LIMIT,
)


def _repository(tmp_path: Path) -> FilesystemPythonValueRepository:
    return FilesystemPythonValueRepository(tmp_path)


def test_spill_replaces_a_string_over_the_bound_with_a_marker(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)
    text = "x" * (OBSERVATION_TEXT_CHAR_LIMIT + 1)
    spilled = spill_json_value(
        {"stdout": text, "exit_code": 0},
        repository=repository,
        created_at=OccurredAt(1.0),
    )

    assert isinstance(spilled, dict)
    assert spilled["exit_code"] == 0
    marker = parse_long_text_marker(spilled["stdout"])
    assert marker is not None
    assert marker.long_text.total_characters == len(text)
    assert len(marker.long_text.display) > MAILBOX_ITEM_TEXT_CHAR_LIMIT
    assert repository.read_text(marker.long_text.ref) == text


def test_spill_leaves_a_string_at_the_bound_inline(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    text = "y" * OBSERVATION_TEXT_CHAR_LIMIT
    spilled = spill_json_value(
        text,
        repository=repository,
        created_at=OccurredAt(1.0),
    )

    assert spilled == text
    assert collect_long_text_refs(spilled) == ()


def test_the_same_string_is_one_object(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    text = "z" * (OBSERVATION_TEXT_CHAR_LIMIT + 1)
    first = spill_json_value(text, repository=repository, created_at=OccurredAt(1.0))
    second = spill_json_value(
        {"again": text},
        repository=repository,
        created_at=OccurredAt(2.0),
    )

    first_marker = parse_long_text_marker(first)
    second_marker = parse_long_text_marker(second["again"])
    assert first_marker is not None
    assert second_marker is not None
    assert first_marker.long_text.ref == second_marker.long_text.ref
    assert collect_long_text_refs({"a": first, "b": second}) == (
        first_marker.long_text.ref,
    )


def test_spill_refuses_an_object_that_already_holds_the_reserved_key(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path)

    with pytest.raises(ValueError, match="reserved key"):
        spill_json_value(
            {LONG_TEXT_KEY: "agent authored"},
            repository=repository,
            created_at=OccurredAt(1.0),
        )


def test_spill_leaves_an_existing_marker_in_place(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    text = "w" * (OBSERVATION_TEXT_CHAR_LIMIT + 1)
    spilled = spill_json_value(text, repository=repository, created_at=OccurredAt(1.0))

    assert (
        spill_json_value(
            spilled,
            repository=repository,
            created_at=OccurredAt(3.0),
        )
        == spilled
    )


def test_resolve_returns_the_whole_string(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    text = "v" * (OBSERVATION_TEXT_CHAR_LIMIT + 1)
    spilled = spill_json_value(
        {"stdout": text, "exit_code": 0},
        repository=repository,
        created_at=OccurredAt(1.0),
    )

    assert resolve_json_value(spilled, repository=repository) == {
        "stdout": text,
        "exit_code": 0,
    }


def test_resolve_leaves_an_inline_string_unchanged(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    inline = "short"
    assert resolve_json_value(inline, repository=repository) == inline
    long_inline = "u" * (OBSERVATION_TEXT_CHAR_LIMIT + 1)
    assert resolve_json_value(long_inline, repository=repository) == long_inline


def test_resolve_states_an_unavailable_body(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    text = "t" * (OBSERVATION_TEXT_CHAR_LIMIT + 1)
    spilled = spill_json_value(text, repository=repository, created_at=OccurredAt(1.0))
    marker = parse_long_text_marker(spilled)
    assert marker is not None
    repository.prune(frozenset())

    resolved = resolve_json_value(spilled, repository=repository)

    assert isinstance(resolved, dict)
    unavailable = resolved[UNAVAILABLE_LONG_TEXT_KEY]
    assert isinstance(unavailable, dict)
    assert unavailable["display"] == marker.long_text.display
    assert unavailable["total_characters"] == len(text)
    reason = unavailable["reason"]
    assert isinstance(reason, str)
    assert "PythonValueUnavailable" in reason


def test_a_content_hash_identity_uses_the_long_text_slot(tmp_path: Path) -> None:
    repository = _repository(tmp_path)
    text = "s" * (OBSERVATION_TEXT_CHAR_LIMIT + 1)
    spilled = spill_json_value(text, repository=repository, created_at=OccurredAt(1.0))
    marker = parse_long_text_marker(spilled)
    assert marker is not None
    manifest = json.loads(
        (python_value_dir(tmp_path, marker.long_text.ref) / "manifest.json").read_text(
            encoding="utf-8"
        )
    )

    assert manifest["slot"] == PythonValueSlot.LONG_TEXT.value
    assert manifest["producer"]["kind"] == "text_content"
