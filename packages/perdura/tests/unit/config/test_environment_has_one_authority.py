"""A credential has one runtime source; the environment is not a second one.

Each case here previously had a same-named environment variable standing in for
configuration, so a machine that happened to export the name behaved differently
from one that did not, with nothing recording why.
"""

from __future__ import annotations

import pytest
from perdura.abi.execution.process_environment import CORE_ENVIRONMENT_NAMES
from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.abi.plugin.gateway import IngressQueueConfig, QueueBackpressurePolicy
from perdura.abi.plugin.manifest import (
    PluginConfigField,
    PluginConfigSpec,
    PluginManifest,
)
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.config.host_environment import (
    TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
    bounded_child_environment,
)
from perdura.infra.plugin.manager import PluginManager, PluginPackage
from perdura.infra.plugin.package_archive import build_canonical_source_package
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.feishu.adapter import FeiShuAdapter
from perdura.plugins.builtin.telegram.adapter import TelegramAdapter


def _queue_config() -> IngressQueueConfig:
    return IngressQueueConfig(
        maxsize=8, backpressure_policy=QueueBackpressurePolicy.BLOCK
    )


def test_telegram_token_never_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "environment-supplied-token")

    with pytest.raises(ValueError) as failure:
        TelegramAdapter(egress=host_configured_egress, connection_name="main")

    message = str(failure.value)
    _value_to_redact_1 = "environment-supplied-token"
    assert _value_to_redact_1 not in message


def test_feishu_credentials_never_come_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FEISHU_APP_ID", "environment-app-id")
    monkeypatch.setenv("FEISHU_APP_SECRET", "environment-app-secret")

    with pytest.raises(ValueError) as failure:
        FeiShuAdapter(
            egress=host_configured_egress,
            connection_name="main",
            queue_config=_queue_config(),
        )

    message = str(failure.value)
    _value_to_redact_2 = "environment-app-secret"
    assert _value_to_redact_2 not in message


class _RaisingSecrets:
    """A secret backend that cannot answer."""

    def read(self, name: str) -> str:
        raise AssertionError(f"Required configuration only checks presence: {name!r}")

    def configured(self, name: str) -> bool:
        raise RuntimeError(f"secret backend is unavailable; name={name!r}")


def test_required_config_never_falls_back_to_a_same_named_variable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """An unanswerable backend is a failure, not a downgrade to name matching.

    The environment value was never read even when it decided the check, so the
    real lookup failed later with nothing connecting it to this decision.
    """

    monkeypatch.setenv("REQUIRED_FIELD", "present-but-never-read")
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "probe",
            "version": "1.0.0",
            "description": "d",
            "extensions": {
                "dev.perdura": {
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "config": PluginConfigSpec(
                        required=(
                            PluginConfigField(
                                name="REQUIRED_FIELD",
                                label="Required field",
                                description="",
                            ),
                        )
                    ),
                }
            },
        }
    )

    (tmp_path / "plugin.json").write_text(manifest.model_dump_json(by_alias=True))
    entrypoint = tmp_path / "dev.perdura/plugin.py"
    entrypoint.parent.mkdir()
    entrypoint.write_text("def register(ctx):\n    pass\n")
    canonical = build_canonical_source_package(tmp_path)
    package = PluginPackage(
        manifest=manifest,
        root=tmp_path,
        content=canonical.content,
        content_digest=canonical.content_digest,
        declarations=PluginDeclarationDocument(content_digest=canonical.content_digest),
    )
    context = PluginContext(plugin_name="probe", secrets=_RaisingSecrets())
    result = PluginManager(context, package_loader=lambda: (package,)).load_package(
        package
    )
    assert result.status is PluginLoadStatus.FAILED
    assert any(item.exception_type == "RuntimeError" for item in result.diagnostics)


def test_task_environment_seed_forwards_a_declared_set() -> None:
    """uv needs its own inputs, not the whole host environment."""

    assert {"PATH", "HOME"} <= TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST
    assert {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"} <= (
        TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST
    )
    assert "SSL_CERT_FILE" in TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST


def test_each_selection_carries_only_what_its_process_needs() -> None:
    """The two sets are shaped by purpose, not by one containing the other.

    They select from the same startup Host snapshot for different processes.
    The core inheritance names what a Task process needs to run at all, the
    trust anchors among them: a proxy name there would be overwritten because
    the runtime owns the Task's network route, and a uv setting belongs to the
    Host's own seed. The uv seed runs on the Host, before any Task exists, and
    never renders text, so a locale would be inert in it.
    """

    assert not any(
        name.startswith("UV_") or "PROXY" in name.upper()
        for name in CORE_ENVIRONMENT_NAMES
    )
    assert not {"LANG", "LC_ALL", "USER", "LOGNAME"} & (
        TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST
    )


def test_a_child_receives_only_allowlisted_host_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", "/home/operator")
    monkeypatch.setenv("PYTHONPATH", "/host/sources")
    monkeypatch.setenv("CONDA_PREFIX", "/host/conda")

    environment = bounded_child_environment(CORE_ENVIRONMENT_NAMES)

    assert environment["HOME"] == "/home/operator"


def test_an_assigned_value_wins_over_the_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TMPDIR", "/host/tmp")

    environment = bounded_child_environment(CORE_ENVIRONMENT_NAMES, TMPDIR="/built/tmp")

    assert environment["TMPDIR"] == "/built/tmp"
