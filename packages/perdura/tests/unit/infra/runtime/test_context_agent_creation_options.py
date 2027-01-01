"""Opening a workspace admits its folder and model before anything is asked."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import ContextCreateOptions
from perdura.app.workspace_folder import WorkspaceFolderPolicy, WorkspaceFolderRefused
from perdura.infra.runtime.context_agent_creation import ContextAgentCreation


def _creation(tmp_path: Path) -> ContextAgentCreation:
    return ContextAgentCreation(
        access=MagicMock(),
        configurations=MagicMock(),
        provisioning=MagicMock(),
        directory=MagicMock(),
        folders=WorkspaceFolderPolicy(
            instance_root=tmp_path / "instance",
            protected_storage_roots=tuple,
            host_home=tmp_path / "home",
        ),
        models=lambda: ("fake-model", "second-model"),
    )


def _request(**options: str) -> ContextCreateOptions:
    return ContextCreateOptions(instructions="Tidy the project.", **options)


def test_a_folder_is_admitted_resolved(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    link = tmp_path / "link"
    link.symlink_to(project)
    admitted = _creation(tmp_path).admit_options(
        _request(folder=str(link)), ContextHostOperation.OPEN
    )
    assert admitted == str(project.resolve())


@pytest.mark.parametrize("name", ["absent", "instance"])
def test_a_refused_folder_is_refused_with_its_reason(tmp_path: Path, name: str) -> None:
    (tmp_path / "instance").mkdir()
    with pytest.raises(WorkspaceFolderRefused) as refused:
        _creation(tmp_path).admit_options(
            _request(folder=str(tmp_path / name)), ContextHostOperation.OPEN
        )
    assert refused.value.reason.value == {"absent": "missing"}.get(name, name)


def test_an_unknown_model_is_refused_with_the_configured_ids(tmp_path: Path) -> None:
    with pytest.raises(ValueError) as refused:
        _creation(tmp_path).admit_options(
            _request(model_id="no-such-model"), ContextHostOperation.OPEN
        )
    assert "fake-model" in str(refused.value)
    assert "second-model" in str(refused.value)


def test_a_configured_model_without_a_folder_admits_no_folder(tmp_path: Path) -> None:
    assert (
        _creation(tmp_path).admit_options(
            _request(model_id="second-model"), ContextHostOperation.OPEN
        )
        is None
    )


@pytest.mark.parametrize(
    "option", [{"folder": "/projects"}, {"model_id": "fake-model"}]
)
def test_a_child_takes_neither_a_folder_nor_a_model(
    tmp_path: Path, option: dict[str, str]
) -> None:
    with pytest.raises(ValueError):
        _creation(tmp_path).admit_options(
            _request(**option), ContextHostOperation.CREATE
        )
