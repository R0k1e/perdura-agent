from __future__ import annotations

from pathlib import Path

import pytest
from perdura.infra.process.managed_process import ProcessOutput
from perdura.infra.runtime.execution.task_environment import (
    PERDURA_TASK_ENVIRONMENT_BUILD_PROFILE_ENV,
    TASK_RUNTIME_BUILD_PROFILE,
    UvWorkspaceTaskEnvironmentSeed,
)


class _CapturingRunner:
    def __init__(self) -> None:
        self.commands: list[tuple[str, ...]] = []
        self.command: tuple[str, ...] | None = None
        self.environment: dict[str, str] | None = None

    async def run(
        self,
        command: tuple[str, ...],
        *,
        env: dict[str, str] | None,
        timeout: float | None,
    ) -> ProcessOutput:
        self.commands.append(command)
        self.command = command
        self.environment = env
        if command[1:2] == ("build",):
            out_dir = Path(command[command.index("--out-dir") + 1])
            out_dir.mkdir(parents=True)
            (out_dir / f"{Path(command[-1]).name}-0.1.0-py3-none-any.whl").touch()
        assert timeout is None
        return ProcessOutput(stdout=b"", stderr=b"", returncode=0)


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    (workspace / "packages/perdura/src/perdura").mkdir(parents=True)
    (workspace / "packages/perdura-abi/src/perdura").mkdir(parents=True)
    (workspace / "packages/perdura/src/perdura/__init__.py").write_text(
        "VALUE = 'perdura'\n", encoding="utf-8"
    )
    (workspace / "packages/perdura-abi/src/perdura/__init__.py").write_text(
        "VALUE = 'perdura-abi'\n", encoding="utf-8"
    )
    (workspace / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    return workspace


@pytest.mark.anyio
@pytest.mark.parametrize(
    "changed_input",
    [
        "uv.lock",
        "pyproject.toml",
        "packages/perdura/pyproject.toml",
        "packages/perdura/hatch_build.py",
        "packages/perdura-abi/pyproject.toml",
    ],
)
async def test_a_runtime_seed_changes_when_its_locked_or_build_inputs_change(
    tmp_path: Path,
    changed_input: str,
) -> None:
    first = _workspace(tmp_path / "first")
    second = _workspace(tmp_path / "second")
    path = second / changed_input
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("changed build input\n", encoding="utf-8")
    runner = _CapturingRunner()
    before = await UvWorkspaceTaskEnvironmentSeed(first, runner=runner).identity()
    after = await UvWorkspaceTaskEnvironmentSeed(second, runner=runner).identity()
    assert before != after
    assert runner.commands == []


@pytest.mark.anyio
async def test_the_abi_seed_changes_when_the_shared_build_hook_changes(
    tmp_path: Path,
) -> None:
    first = _workspace(tmp_path / "first")
    second = _workspace(tmp_path / "second")
    for workspace, text in ((first, "first hook\n"), (second, "changed hook\n")):
        (workspace / "packages/perdura/hatch_build.py").write_text(
            text, encoding="utf-8"
        )
    runner = _CapturingRunner()
    before = await UvWorkspaceTaskEnvironmentSeed(first, runner=runner).identity()
    after = await UvWorkspaceTaskEnvironmentSeed(second, runner=runner).identity()
    assert before.perdura_abi != after.perdura_abi


@pytest.mark.anyio
async def test_source_task_seed_selects_the_runtime_build_profile(
    tmp_path: Path,
) -> None:
    runner = _CapturingRunner()
    workspace = _workspace(tmp_path)
    seed = UvWorkspaceTaskEnvironmentSeed(workspace, runner=runner)

    await seed(tmp_path / "environment", uv_cache=tmp_path / "uv-cache")

    environment = tmp_path / "environment"
    assert runner.commands == [
        (
            "uv",
            "sync",
            "--active",
            "--frozen",
            "--no-editable",
            "--only-group",
            "sandbox-runtime",
            "--compile-bytecode",
            "--package",
            "perdura",
            "--project",
            str(workspace.resolve()),
        ),
        (
            "uv",
            "build",
            "--wheel",
            "--out-dir",
            runner.commands[1][4],
            str(workspace.resolve() / "packages" / "perdura-abi"),
        ),
        (
            "uv",
            "build",
            "--wheel",
            "--out-dir",
            runner.commands[2][4],
            str(workspace.resolve() / "packages" / "perdura"),
        ),
        (
            "uv",
            "pip",
            "install",
            "--no-deps",
            "--compile-bytecode",
            "--python",
            str(environment / "bin" / "python"),
            *runner.commands[3][7:],
        ),
    ]
    assert runner.environment is not None
    assert (
        runner.environment[PERDURA_TASK_ENVIRONMENT_BUILD_PROFILE_ENV]
        == TASK_RUNTIME_BUILD_PROFILE
    )


@pytest.mark.anyio
async def test_source_task_seed_overrides_an_inherited_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PERDURA_TASK_ENVIRONMENT_BUILD_PROFILE_ENV, "standard")
    runner = _CapturingRunner()
    seed = UvWorkspaceTaskEnvironmentSeed(_workspace(tmp_path), runner=runner)

    await seed(tmp_path / "environment", uv_cache=tmp_path / "uv-cache")

    assert runner.environment is not None
    assert (
        runner.environment[PERDURA_TASK_ENVIRONMENT_BUILD_PROFILE_ENV]
        == TASK_RUNTIME_BUILD_PROFILE
    )


@pytest.mark.anyio
async def test_source_task_seed_uses_the_cache_it_is_given(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An inherited uv cache location never reaches the seed's `uv sync`."""

    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "inherited-uv-cache"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "inherited-xdg-cache"))
    runner = _CapturingRunner()
    seed = UvWorkspaceTaskEnvironmentSeed(_workspace(tmp_path), runner=runner)

    await seed(tmp_path / "environment", uv_cache=tmp_path / "uv-cache")

    assert runner.environment is not None
    assert runner.environment["UV_CACHE_DIR"] == str(tmp_path / "uv-cache")
