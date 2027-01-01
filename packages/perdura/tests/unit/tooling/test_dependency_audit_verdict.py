"""The dependency audit fails exactly for the advisories a release fixes.

The audit runs on recorded output of pip-audit and npm. Its package index is a
local transport that answers as PyPI and the npm registry do.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType

import httpx
import pytest
from perdura.abi.json import JsonObject

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_AUDIT = Path(__file__).resolve().parents[5] / ".github/ci/checks/run_pip_audit.py"
_PILLOW = "CVE-2026-137940"
_PARSE5 = "https://github.com/advisories/GHSA-wp8c-jm64-5g84"
_WRITES_ITS_REPORT = (
    "import pathlib, sys; pathlib.Path(sys.argv[-1]).write_text(sys.argv[1]); "
    "sys.exit(1)"
)
_PRINTS_ITS_REPORT = "import sys; print(sys.argv[1]); sys.exit(1)"

type Answer = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(scope="module")
def audit() -> ModuleType:
    spec = importlib.util.spec_from_file_location("run_pip_audit", _AUDIT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "summary.md"
    path.touch()
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))
    return path


def _index(answers: Mapping[str, JsonObject]) -> Answer:
    return lambda request: (
        httpx.Response(200, json=answers[str(request.url)])
        if str(request.url) in answers
        else httpx.Response(404)
    )


def _pypi(releases: Mapping[str, bool], *, yanked: str = "") -> Answer:
    """PyPI with these Pillow releases; each says whether it is affected."""

    root = "https://pypi.org/pypi/pillow"
    files: JsonObject = {
        version: [{"yanked": version == yanked, "requires_python": ">=3.11"}]
        for version in releases
    }
    answers: dict[str, JsonObject] = {f"{root}/json": {"releases": files}}
    for version, affected in releases.items():
        advisories: JsonObject = {
            "vulnerabilities": [
                {"id": "GHSA-rr9w-vmjp-9cg9", "aliases": [_PILLOW], "fixed_in": []}
            ]
            if affected
            else []
        }
        answers[f"{root}/{version}/json"] = advisories
    return _index(answers)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Replay one recorded pip-audit report through a fixed local program.",
)
def _python_status(
    audit: ModuleType, scratch: Path, answer: Answer, *, named: tuple[str, ...] = ()
) -> int:
    report = {
        "dependencies": [
            {"name": "perdura", "skip_reason": "distribution marked as editable"},
            {
                "name": "pillow",
                "version": "13.0.0",
                "vulns": [
                    {
                        "id": _PILLOW,
                        "fix_versions": list(named),
                        "aliases": ["GHSA-rr9w-vmjp-9cg9"],
                        "description": "ImageMath integer divide and modulo",
                    }
                ],
            },
        ],
        "fixes": [],
    }
    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        return audit.audit(
            (sys.executable, "-c", _WRITES_ITS_REPORT, json.dumps(report)),
            index=audit.PackageIndex(client, sleep=lambda _seconds: None),
            scratch=scratch,
            sleep=lambda _seconds: None,
        )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Replay one recorded npm audit report through a fixed local program.",
)
def _npm_status(audit: ModuleType, scratch: Path, answer: Answer) -> int:
    report = {
        "auditReportVersion": 2,
        "vulnerabilities": {
            "jsdom": {"severity": "high", "via": ["parse5"], "nodes": []},
            "parse5": {
                "name": "parse5",
                "severity": "high",
                "isDirect": False,
                "via": [
                    {
                        "source": 1253787,
                        "name": "parse5",
                        "url": _PARSE5,
                        "severity": "high",
                        "range": ">=7.0.0 <8.1.1",
                    }
                ],
                "nodes": ["node_modules/parse5"],
                "fixAvailable": True,
            },
        },
    }
    lock = scratch / "package-lock.json"
    lock.write_text(
        json.dumps(
            {"packages": {"node_modules/parse5": {"version": "8.0.1", "dev": True}}}
        )
    )
    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        return audit.audit_npm(
            (sys.executable, "-c", _PRINTS_ITS_REPORT, json.dumps(report)),
            index=audit.PackageIndex(client, sleep=lambda _seconds: None),
            sleep=lambda _seconds: None,
            lock=lock,
        )


def _npm(*versions: str) -> Answer:
    published: JsonObject = {version: {} for version in versions}
    return _index({"https://registry.npmjs.org/parse5": {"versions": published}})


def test_an_advisory_with_a_released_fix_fails_and_names_the_release(
    audit: ModuleType, tmp_path: Path, summary: Path
) -> None:
    """The release counts although the advisory itself names no fix."""

    answer = _pypi({"13.0.0": True, "13.1.0": False})

    assert _python_status(audit, tmp_path, answer) == 1
    assert "Reviewed ignore" not in summary.read_text()
    assert "13.1.0" in summary.read_text()


@pytest.mark.parametrize(
    ("named", "answer"),
    [
        pytest.param(
            (), _pypi({"2004d": False, "12.3.0": True, "13.0.0": True}), id="no fix"
        ),
        pytest.param(
            ("13.1.0",), _pypi({"13.0.0": True}), id="named but not published"
        ),
        pytest.param(
            ("13.1.0",),
            _pypi({"13.0.0": True, "13.1.0rc1": False}),
            id="only a pre-release",
        ),
        pytest.param(
            ("13.1.0",),
            _pypi({"13.0.0": True, "13.1.0": False}, yanked="13.1.0"),
            id="only a yanked release",
        ),
        pytest.param(
            (), _pypi({"13.0.0": True, "13.0.1": True}), id="newer but affected"
        ),
        pytest.param(
            (), _pypi({"12.3.0": False, "13.0.0": True}), id="only an older one is free"
        ),
    ],
)
def test_an_advisory_without_a_released_fix_warns_and_passes(
    audit: ModuleType,
    tmp_path: Path,
    summary: Path,
    named: tuple[str, ...],
    answer: Answer,
) -> None:
    assert _python_status(audit, tmp_path, answer, named=named) == 0

    warned = summary.read_text()
    assert "pillow 13.0.0" in warned
    assert _PILLOW in warned
    # Perdura's one module that imports Pillow.
    assert "plugins/builtin/file/raster_image.py" in warned
    assert "Reviewed ignore" in warned
    assert "ImageMath" in warned
    assert "Remove" in warned
    assert all(version in warned for version in named)


def test_the_lowest_of_several_fixed_releases_is_named(
    audit: ModuleType, tmp_path: Path, summary: Path
) -> None:
    answer = _pypi({"13.0.0": True, "13.0.9": True, "13.0.10": False, "14.0.0": False})

    assert _python_status(audit, tmp_path, answer, named=("13.0.10", "14.0.0")) == 1
    written = summary.read_text()
    assert "13.0.10" in written
    assert "14.0.0" not in written


def test_an_npm_advisory_is_judged_by_the_registry(
    audit: ModuleType, tmp_path: Path, summary: Path
) -> None:
    """npm's own ``fixAvailable`` does not decide."""

    assert _npm_status(audit, tmp_path, _npm("8.0.1", "8.1.0", "8.1.1-rc.1")) == 0
    warned = summary.read_text()
    assert "parse5 8.0.1" in warned
    assert _PARSE5 in warned

    assert _npm_status(audit, tmp_path, _npm("8.0.1", "8.1.1", "9.0.0")) == 1
    failed = summary.read_text().removeprefix(warned)
    assert "8.1.1" in failed
    assert "9.0.0" not in failed


def _refuses(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(_refuses, id="refused"),
        pytest.param(lambda _request: httpx.Response(503), id="service error"),
        pytest.param(lambda _request: httpx.Response(200, text="<html>"), id="no data"),
    ],
)
@pytest.mark.parametrize("judge", [_python_status, _npm_status])
def test_an_index_that_cannot_be_asked_fails_the_audit(
    audit: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    judge: Callable[[ModuleType, Path, Answer], int],
    answer: Answer,
) -> None:
    assert judge(audit, tmp_path, answer) == audit.SERVICE_UNAVAILABLE_EXIT_CODE
    assert "package index unavailable" in capsys.readouterr().err
