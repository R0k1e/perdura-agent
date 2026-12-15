"""First-time operator contracts through the actual CLI entrypoint."""

from __future__ import annotations

import io
import json
import shlex
import shutil
from functools import partial
from zipfile import ZipFile

import anyio
import pytest
from helpers.subprocess_environment import host_subprocess_environment
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from perdura import __main__ as cli_entrypoint
from perdura.app.update_models import GuidedUpgradePlan, ProductUpdateSummary
from perdura.cli import app as cli
from perdura.cli.composition import update as cli_update
from perdura.cli.version_switch import SourceCheckout
from perdura.contracts.update_surface import ProductUpdateStatus
from perdura.infra.setup import runtime_checks
from perdura.infra.setup.playwright_runtime_probe import (
    PlaywrightProbeResult,
    PlaywrightProbeStatus,
    SubprocessPlaywrightRuntimeProbe,
)
from perdura.infra.telemetry.capture import resolve_trace_database_path
from perdura.infra.telemetry.sqlite_span_exporter import SQLiteSpanExporter
from perdura.primitive.identities import ContextId, RunId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


def test_global_diagnose_retains_host_and_context_spans(tmp_path, capsys):
    instance = tmp_path / "instance"
    instance.mkdir()
    provider = TracerProvider()
    provider.add_span_processor(
        SimpleSpanProcessor(
            SQLiteSpanExporter(
                resolve_trace_database_path(instance), retention_max_traces=10
            )
        )
    )
    tracer = provider.get_tracer("walkthrough")
    for name, attributes in (
        ("host.start", {}),
        (
            "context.step",
            {"perdura.context_id": "context-1", "perdura.run_id": "run-1"},
        ),
    ):
        with tracer.start_as_current_span(name, attributes=attributes):
            pass
    provider.shutdown()
    output = tmp_path / "diagnose.zip"
    assert (
        cli_entrypoint.main(
            ["--instance", str(instance), "export", "diagnose", "--output", str(output)]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"output": str(output)}
    with ZipFile(output) as archive:
        spans = [json.loads(line) for line in archive.read("spans.jsonl").splitlines()]
    by_name = {span["name"]: span for span in spans}
    assert set(by_name) == {"host.start", "context.step"}
    assert by_name["host.start"]["context_id"] is None
    assert by_name["host.start"]["run_id"] is None
    assert by_name["context.step"]["context_id"] == ContextId("context-1")
    assert by_name["context.step"]["run_id"] == RunId("run-1")


@pytest.mark.parametrize(
    "answer,interactive", [("", False), ("y\n", False), ("n\n", True)]
)
def test_update_without_consent_is_structured_cancellation(
    tmp_path, monkeypatch, capsys, answer, interactive
):
    repo, git = _checkout(tmp_path)
    head = _head(git)
    plan = _plan(tmp_path, repo, pull_moves=True, marker=tmp_path / "reinstalled")
    summary = ProductUpdateSummary(
        current_product_version="1.0.0",
        current_backend_version="1.0.0",
        latest_product_version="2.0.0",
        status=ProductUpdateStatus.AVAILABLE,
        detail="Test update available",
        guided_upgrade=GuidedUpgradePlan(
            title="Upgrade",
            summary="Test",
            steps=("Update",),
            primary_command=None,
            primary_url=None,
        ),
    )
    monkeypatch.setattr(
        cli_update, "build_cli_product_update_summary", lambda **kwargs: summary
    )
    monkeypatch.setattr(cli, "resolve_cli_update_plan", lambda: plan)
    stdin = io.StringIO(answer)
    monkeypatch.setattr(stdin, "isatty", lambda: interactive)
    monkeypatch.setattr("sys.stdin", stdin)
    assert cli_entrypoint.main(["update"]) == 1
    cancelled = json.loads(capsys.readouterr().err)
    assert cancelled["status"] == "cancelled"
    assert cancelled["code"] == "update_cancelled"
    assert _head(git) == head
    assert not (tmp_path / "reinstalled").exists()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="This fixture initializes and commits only a temporary source checkout with synthetic identity; it does not run an installer or acquire dependencies.",
)
def _checkout(tmp_path):
    repo = tmp_path / "checkout"
    git = ("git", "-C", str(repo))
    anyio.run(
        partial(
            anyio.run_process,
            ("git", "init", "-q", str(repo)),
            env=host_subprocess_environment(),
        )
    )
    anyio.run(
        partial(
            anyio.run_process,
            (
                *git,
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.invalid",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "base",
            ),
            env=host_subprocess_environment(),
        )
    )
    return repo, git


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed command reads HEAD from the temporary fixture repository; its tuple argument carries only that local checkout selection.",
)
def _head(git):
    completed = anyio.run(
        partial(
            anyio.run_process,
            (*git, "rev-parse", "HEAD"),
            env=host_subprocess_environment(),
        )
    )
    return completed.stdout.decode().strip()


def _plan(tmp_path, repo, *, pull_moves, marker):
    manifest = repo / "packages" / "perdura" / "pyproject.toml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        "[project]\nname = 'perdura'\nversion = '1.0.0'\n", encoding="utf-8"
    )
    real_git = shutil.which("git")
    bash = shutil.which("bash")
    if real_git is None or bash is None:
        raise RuntimeError("The update behavior test requires git and bash")
    pull = (
        f'exec {shlex.quote(real_git)} "$1" "$2" -c user.name=t '
        "-c user.email=t@example.invalid commit -q --allow-empty -m next"
        if pull_moves
        else "exit 0"
    )
    git = tmp_path / "git"
    git.write_text(
        "#!/usr/bin/env bash\n"
        f'if [[ "${{3:-}}" == "pull" ]]; then {pull}; fi\n'
        f'exec {shlex.quote(real_git)} "$@"\n'
    )
    git.chmod(0o755)
    installer = repo / "scripts" / "install.sh"
    installer.parent.mkdir()
    installer.write_text(f"touch {shlex.quote(str(marker))}\n")
    return cli.CliUpdatePlan(
        label="test-update",
        summary="Test update",
        checkout=SourceCheckout(root=repo, git=str(git), bash=bash),
    )


def test_an_interactive_update_runs_by_default_and_does_not_reinstall_a_current_checkout(
    tmp_path, monkeypatch, capsys
):
    repo, git = _checkout(tmp_path)
    marker = tmp_path / "reinstalled"
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / "instance"))
    plan = _plan(tmp_path, repo, pull_moves=False, marker=marker)
    summary = ProductUpdateSummary(
        current_product_version="1.0.0",
        current_backend_version="1.0.0",
        latest_product_version="2.0.0",
        status=ProductUpdateStatus.AVAILABLE,
        detail="Test update available",
        guided_upgrade=GuidedUpgradePlan(
            title="Upgrade",
            summary="Test",
            steps=("Update",),
            primary_command=None,
            primary_url=None,
        ),
    )
    monkeypatch.setattr(
        cli_update, "build_cli_product_update_summary", lambda **kwargs: summary
    )
    monkeypatch.setattr(cli, "resolve_cli_update_plan", lambda: plan)
    stdin = io.StringIO("\n")
    monkeypatch.setattr(stdin, "isatty", lambda: True)
    monkeypatch.setattr("sys.stdin", stdin)
    assert cli_entrypoint.main(["update"]) == 0
    assert marker.exists() is False


def test_status_keeps_missing_optional_browser_out_of_core_verdict(
    tmp_path, monkeypatch, capsys
):
    instance = tmp_path / "instance"
    instance.mkdir()
    retained_events = instance / "activation_events.jsonl"
    retained_events.write_bytes(b"historical local events\n")
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(instance))
    assets = tmp_path / "assets"
    (assets / "assets").mkdir(parents=True)
    (assets / "index.html").write_text("dashboard")
    (assets / "assets/app.js").write_text("export {}")
    (assets / "assets/app.css").write_text(":root {}")
    monkeypatch.setattr(
        SubprocessPlaywrightRuntimeProbe,
        "probe",
        lambda self: PlaywrightProbeResult(
            status=PlaywrightProbeStatus.FAILED,
            package_version="test",
            executable_path="",
            reason="Chromium absent",
        ),
    )
    assert runtime_checks.main(dashboard_assets_dir=assets) == 0
    capsys.readouterr()
    status = json.loads((instance / "runtime_status.json").read_bytes())
    assert status["core_installed"] is True
    assert status["status"] == "ok"
    browser = next(check for check in status["checks"] if check["name"] == "playwright")
    assert browser["status"] == "optional-unavailable"
    recorded = (instance / "runtime_status.json").read_bytes()
    assert cli_entrypoint.main(["--instance", str(instance), "status", "--json"]) == 0
    current = json.loads(capsys.readouterr().out)
    assert current["host"]["state"] == "not_held"
    assert current["sandbox"]["state"] == "unknown"
    assert (instance / "runtime_status.json").read_bytes() == recorded
    assert retained_events.read_bytes() == b"historical local events\n"


pytestmark = pytest.mark.contract_family("cli.public")
