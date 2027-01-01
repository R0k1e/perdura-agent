"""A prompt-assembly module that reads developer text is reported."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

_CHECKER = (
    Path(__file__).resolve().parents[5]
    / ".github/ci/checks/check_architecture_boundaries.py"
)
_MODULE = "packages/perdura/src/perdura/kernel/execution/agent_prompt_rendering.py"


def _checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("architecture_boundaries", _CHECKER)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the checker from {_CHECKER}")
    module = importlib.util.module_from_spec(spec)
    # Its dataclasses resolve their module through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _findings(root: Path, relative: str, source: str) -> list[str]:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    checker = _checker()
    findings = checker.agent_text_reads_no_developer_diagnostic(checker.Corpus(root))
    return [finding.path for finding in findings]


@pytest.mark.parametrize(
    "source",
    [
        "def sentence(error):\n    return error.developer.summary\n",
        "def sentence(call):\n    try:\n        call()\n    except Exception as e:\n        return str(e)\n",
        "def sentence(call):\n    try:\n        call()\n    except Exception as e:\n        return f'{e}'\n",
    ],
    ids=["developer-attribute", "str-of-exception", "f-string-of-exception"],
)
def test_a_prompt_module_reading_developer_text_is_reported(
    tmp_path: Path, source: str
) -> None:
    assert _findings(tmp_path, _MODULE, source) == [_MODULE]


def test_a_prompt_module_reading_the_agent_sentence_is_not_reported(
    tmp_path: Path,
) -> None:
    source = "def sentence(error):\n    return error.agent_sentence\n"

    assert _findings(tmp_path, _MODULE, source) == []


def test_a_module_outside_prompt_assembly_may_read_developer_text(
    tmp_path: Path,
) -> None:
    other = "packages/perdura/src/perdura/app/step_projection.py"
    source = "def summary(error):\n    return error.developer.summary\n"

    assert _findings(tmp_path, other, source) == []
