"""Unavailable filesystem sources never become successful empty directories."""

from pathlib import Path

from perdura.app.file_use_cases import BackendFileReadFailureKind
from perdura.infra.persistence.fs.backend_files import LocalBackendFileAccess
from returns.result import Failure


def test_missing_directory_is_unavailable_instead_of_empty(tmp_path: Path) -> None:
    result = LocalBackendFileAccess(instance_dir=tmp_path / "instance").list_files(
        tmp_path, "missing"
    )
    assert isinstance(result, Failure)
    assert result.failure().kind is BackendFileReadFailureKind.NOT_FOUND
