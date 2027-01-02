from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from helpers.subprocess_environment import subprocess_environment

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_REPO_ROOT = Path(__file__).resolve().parents[6]
_SMOKE_MODULE = json.dumps(
    (_REPO_ROOT / "apps/dashboard-desktop/scripts/build-desktop-release.mjs").as_posix()
)
_EVALUATE = f"""
import {{ smokeStartupReadiness }} from {_SMOKE_MODULE};
const health = JSON.parse(process.env.SMOKE_HEALTH);
const responseOk = process.env.SMOKE_OK === "true";
try {{
  const result = smokeStartupReadiness(health, responseOk);
  process.stdout.write(JSON.stringify({{ ok: true, result }}));
}} catch (error) {{
  process.stdout.write(JSON.stringify({{
    ok: false,
    error: String(error instanceof Error ? error.message : error),
  }}));
}}
"""

_JUDGE = f"""
import {{ knownAnswerVerdict }} from {_SMOKE_MODULE};
try {{
  const result = knownAnswerVerdict(JSON.parse(process.env.SMOKE_RESULT), "release-model");
  process.stdout.write(JSON.stringify({{ ok: true, result }}));
}} catch (error) {{
  process.stdout.write(JSON.stringify({{ ok: false, error: error.message }}));
}}
"""

_STARTUP_FAILED_AGGREGATE = {
    "profile": "startup",
    "status": "failed",
    "items": [
        {"id": "runtime.phase", "status": "ok"},
        {"id": "model.config", "status": "failed"},
    ],
}


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        raise RuntimeError("node is required to evaluate smokeStartupReadiness")
    return node


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The Node module evaluates the checked-in smoke-readiness pure function over JSON health fixtures; it does not start npm, a browser or an installer.",
)
def _evaluate(health: object, response_ok: bool) -> dict[str, object]:
    completed = subprocess.run(  # noqa: S603
        [_node(), "--input-type=module", "-e", _EVALUATE],
        check=True,
        capture_output=True,
        text=True,
        env=subprocess_environment(
            SMOKE_HEALTH=json.dumps(health),
            SMOKE_OK="true" if response_ok else "false",
        ),
    )
    return json.loads(completed.stdout)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The Node module judges a JSON run result with the checked-in pure function; it starts no Runtime, browser or installer.",
)
def _judge(result: object) -> dict[str, object]:
    completed = subprocess.run(  # noqa: S603
        [_node(), "--input-type=module", "-e", _JUDGE],
        check=True,
        capture_output=True,
        text=True,
        env=subprocess_environment(SMOKE_RESULT=json.dumps(result)),
    )
    return json.loads(completed.stdout)


def test_a_completed_run_that_answers_42_is_release_evidence() -> None:
    verdict = _judge({"outcome": "completed", "answer": "42", "error": None})

    assert verdict == {
        "ok": True,
        "result": {"model": "release-model", "outcome": "completed", "answer": "42"},
    }


@pytest.mark.parametrize(
    "result",
    (
        {"outcome": "completed", "answer": "41", "error": None},
        {"outcome": "completed", "answer": None, "error": None},
        {"outcome": "failed", "answer": "42", "error": "the model refused"},
        {"status": "returned", "output": 42},
        None,
    ),
    ids=("wrong-answer", "no-answer", "failed-run", "retired-fields", "no-result"),
)
def test_any_other_run_result_is_refused(result: object) -> None:
    assert _judge(result)["ok"] is False


def test_a_blank_instance_passes_when_runtime_phase_is_ok() -> None:
    verdict = _evaluate(_STARTUP_FAILED_AGGREGATE, True)

    assert verdict["ok"] is True
    assert verdict["result"] == {"profile": "startup", "runtime_phase": "ok"}


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Node prunes a synthetic Runtime tree under pytest's temporary directory.",
)
def test_runtime_pruning_keeps_files_in_retained_wheel_records(tmp_path: Path) -> None:
    stdlib = tmp_path / "python" / "lib" / "python3.13"
    site = stdlib / "site-packages"
    package_file = site / "certifi" / "tests" / "__init__.py"
    package_file.parent.mkdir(parents=True)
    package_file.write_bytes(b"")
    record = site / "certifi-1.0.dist-info" / "RECORD"
    record.parent.mkdir()
    installed = "certifi/tests/__init__.py,,0\n"
    record.write_text(installed, encoding="utf-8")
    stdlib_test = stdlib / "test" / "test_fixture.py"
    stdlib_test.parent.mkdir()
    stdlib_test.write_bytes(b"")

    subprocess.run(  # noqa: S603
        [
            _node(),
            "--input-type=module",
            "-e",
            f"import {{ pruneRuntimeTree }} from {_SMOKE_MODULE}; "
            "await pruneRuntimeTree(process.argv[1]);",
            str(tmp_path),
        ],
        check=True,
        capture_output=True,
        env=subprocess_environment(),
    )

    assert record.read_text(encoding="utf-8") == installed
    assert package_file.read_bytes() == b""
    assert not stdlib_test.exists()


@pytest.mark.parametrize(
    "health, response_ok",
    (
        ({"profile": "startup", "status": "failed", "items": []}, True),
        (
            {
                "profile": "startup",
                "status": "ok",
                "items": [{"id": "runtime.phase", "status": "failed"}],
            },
            True,
        ),
        (
            {
                "status": "ok",
                "items": [{"id": "runtime.phase", "status": "ok"}],
            },
            True,
        ),
        (
            {
                "profile": "startup",
                "status": "ok",
                "items": {"id": "runtime.phase", "status": "ok"},
            },
            True,
        ),
        (_STARTUP_FAILED_AGGREGATE, False),
    ),
)
def test_smoke_readiness_fails_without_a_ready_runtime_phase(
    health: object,
    response_ok: bool,
) -> None:
    verdict = _evaluate(health, response_ok)

    assert verdict["ok"] is False
    assert isinstance(verdict["error"], str)
    assert verdict["error"]
