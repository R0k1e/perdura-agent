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


def test_a_blank_instance_passes_when_runtime_phase_is_ok() -> None:
    verdict = _evaluate(_STARTUP_FAILED_AGGREGATE, True)

    assert verdict["ok"] is True
    assert verdict["result"] == {"profile": "startup", "runtime_phase": "ok"}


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
