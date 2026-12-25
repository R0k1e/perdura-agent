"""An operation of this repository that states no time class is reported."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

_REPOSITORY = Path(__file__).resolve().parents[5]
_CHECKER = _REPOSITORY / ".github/ci/checks/check_architecture_boundaries.py"
_BUILTIN = "packages/perdura/src/perdura/plugins/builtin/web/driver.py"
_RUNTIME = "packages/perdura/src/perdura/bootstrap/downloads.py"
_EXAMPLE = "examples/plugins/example_tool/dev.perdura/plugin.py"


@pytest.fixture(scope="module")
def checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("architecture_boundaries", _CHECKER)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the checker from {_CHECKER}")
    module = importlib.util.module_from_spec(spec)
    # Its dataclasses resolve their module through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("path", [_BUILTIN, _RUNTIME, _EXAMPLE])
@pytest.mark.parametrize(
    ("source", "reported"),
    [
        ("kernel_op('a.b', run)\n", True),
        ("host_ports.kernel_op('a.b', run)\n", True),
        ("KernelOperationRegistration(name='a.b', provider=run)\n", True),
        (
            "from perdura.abi.plugin.host_ports import kernel_op as op\n"
            "op('a.b', run)\n",
            True,
        ),
        ("kernel_op('a.b', run, ceiling=SyscallCeiling.LOCAL)\n", False),
    ],
)
def test_an_operation_without_a_class_is_reported(
    checker: ModuleType, tmp_path: Path, path: str, source: str, reported: bool
) -> None:
    file = tmp_path / path
    file.parent.mkdir(parents=True)
    file.write_text(source, encoding="utf-8")

    found = checker.operations_state_their_class(checker.Corpus(tmp_path))

    assert [finding.path for finding in found] == ([path] if reported else [])


def test_every_operation_of_this_repository_states_its_class(
    checker: ModuleType,
) -> None:
    corpus = checker.Corpus(_REPOSITORY)
    assert _BUILTIN in corpus.trees
    assert _EXAMPLE in corpus.example_plugins

    assert list(checker.operations_state_their_class(corpus)) == []
