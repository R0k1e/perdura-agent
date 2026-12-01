from __future__ import annotations

from pathlib import Path

from perdura.app.application_boundary import ValidationBoundaryError
from perdura.cli.local_im_profile import LocalIMProfileInput, load_local_im_profile
from returns.result import Failure, Success


def test_a_valid_descriptor_resolves_to_a_run_im_profile(tmp_path: Path) -> None:
    descriptor_path = tmp_path / "telegram-profile.json"
    descriptor_path.write_text('{"chat_id": "123"}', encoding="utf-8")

    result = load_local_im_profile(
        LocalIMProfileInput(
            platform="telegram",
            name="ops",
            descriptor_path=str(descriptor_path),
        )
    )

    assert isinstance(result, Success)
    profile = result.unwrap()
    assert profile.platform == "telegram"
    assert profile.name == "ops"
    assert profile.fields == {"chat_id": "123"}


def test_a_missing_descriptor_file_is_a_validation_failure(tmp_path: Path) -> None:
    result = load_local_im_profile(
        LocalIMProfileInput(
            platform="telegram",
            descriptor_path=str(tmp_path / "missing.json"),
        )
    )

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ValidationBoundaryError)


def test_a_malformed_descriptor_file_is_a_validation_failure(tmp_path: Path) -> None:
    descriptor_path = tmp_path / "broken.json"
    descriptor_path.write_text("not json", encoding="utf-8")

    result = load_local_im_profile(
        LocalIMProfileInput(
            platform="telegram",
            descriptor_path=str(descriptor_path),
        )
    )

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ValidationBoundaryError)


def test_profile_fields_must_be_non_blank_after_normalization() -> None:
    try:
        LocalIMProfileInput(platform="  ", descriptor_path="./profile.json")
    except ValueError as error:
        assert "non-blank" in str(error)
    else:
        raise AssertionError("blank platform must be rejected")
