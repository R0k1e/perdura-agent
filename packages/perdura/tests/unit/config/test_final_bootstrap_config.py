from __future__ import annotations

from pathlib import Path

import perdura.infra.config.bootstrap_reader as bootstrap_reader
import pytest
from helpers.config_service import (
    build_test_bootstrap_config,
    build_test_runtime_config,
)
from omegaconf import OmegaConf
from perdura.app.config.configuration_authority import validate_mapping_against_model
from perdura.app.config.experiment import ExperimentConfig
from perdura.app.config.final_bootstrap import (
    FinalBootstrapConfig,
    FinalRuntimeBootstrapConfig,
    project_runtime_wiring_config,
)
from perdura.app.config.provider_app_registry import ProviderAppConfigRegistry
from perdura.infra.config.bootstrap_reader import (
    read_final_bootstrap_config,
    read_merged_final_bootstrap_config,
)
from perdura.kernel.config import (
    RuntimeConfig,
    SecurityConfig,
    default_syscall_limits,
)
from perdura.kernel.instance.settings_models import InstanceSettingsState
from pydantic import ValidationError


def _set_attribute(target: object, attribute: str, value: object) -> None:
    setattr(target, attribute, value)


def _provider_registry() -> ProviderAppConfigRegistry:
    registry = ProviderAppConfigRegistry()
    registry.close()
    return registry


def _mapping_for_path(path: str) -> dict[str, object]:
    nested: object = True
    for segment in reversed(path.split(".")):
        nested = {segment: nested}
    if not isinstance(nested, dict):
        raise ValueError(
            "test_final_bootstrap_config._mapping_for_path: expected mapping; "
            f"path={path!r} nested={nested!r}"
        )
    return nested


def test_default_syscall_limits_leave_search_quota_to_the_upstream_provider() -> None:
    limits = default_syscall_limits()

    assert limits["shell"].rate == 0


def test_final_bootstrap_config_is_frozen_and_rejects_unknown_top_level() -> None:
    config = build_test_bootstrap_config()

    with pytest.raises(ValidationError):
        _set_attribute(config, "strategy_kind", "react")
    with pytest.raises(ValidationError, match="extra_forbidden"):
        FinalBootstrapConfig.model_validate({"unknown": True})


@pytest.mark.parametrize(
    "forbidden",
    [
        {"default_model_id": "model"},
        {"models": {}},
        {"plugins": {"instances": {"demo": {"enabled": True}}}},
        {"runtime": {"unknown": True}},
    ],
    ids=("message-owned", "models", "plugin-activation", "unknown-runtime"),
)
def test_final_bootstrap_config_rejects_non_bootstrap_authorities(
    forbidden: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        FinalBootstrapConfig.model_validate(forbidden)


@pytest.mark.parametrize(
    "deleted_path",
    (
        "runtime.web_fetch_timeout",
        "runtime.max_registered_agents",
        "runtime.max_boot_envelope_agents",
        "runtime.max_concurrent_memory_init_agents",
        "runtime.max_concurrent_sandbox_spawns",
        "runtime.budget_max_child_processes",
        "runtime.budget_max_threads",
        "runtime.budget_max_open_fds",
        "runtime.budget_max_total_rss_bytes",
        "runtime.budget_warning_ratio",
        "runtime.budget_critical_ratio",
        "runtime.max_hot_agents",
        "runtime.max_concurrent_sandboxes",
        "runtime.profiling_enabled",
        "runtime.execution.max_consecutive_agent_failures",
        "runtime.execution.code_similarity_threshold",
        "runtime.profiling_sample_scheduler",
        "runtime.profiling_sample_resources",
        "runtime.scheduler_sample_interval_ms",
        "runtime.resource_sample_interval_ms",
        "runtime.max_recursion_depth",
        "runtime.max_micro_steps",
        "runtime.max_tokens",
        "runtime.max_consecutive_step_errors",
        "runtime.max_repeated_outputs",
        "runtime.repetition_window",
        "runtime.repetition_similarity_threshold",
        "runtime.failure_streak_threshold",
        "runtime.working_state_stale_threshold",
        "runtime.variable_stale_age_threshold",
        "runtime.memory_insight_prefetch_limit",
        "runtime.memory_recall_score_threshold",
        "runtime.memory_recall_search_limit_per_query",
        "runtime.memory_recall_max_hits",
        "runtime.memory_recall_graph_neighbors_per_seed",
        "runtime.memory_recall_graph_score_decay",
        "runtime.max_raw_media_blocks_per_step",
        "runtime.max_raw_media_tokens_per_step_ratio",
        "runtime.max_raw_media_tokens_per_prompt_ratio",
        "runtime.idle_unload_timeout_secs",
        "runtime.shutdown_grace_secs",
        "runtime.ingress_queues.mcp",
        "runtime.ingress_queues.gateway_connection_bridge",
        "runtime.prepare",
        "runtime.security.notes_budget_chars",
        "runtime.security.job_timeout",
        "runtime.security.max_shm_mb",
        "runtime.security.max_fd_errors",
        "runtime.security.starvation_timeout",
        "runtime.security.shell_blocklist",
        "run_recovery",
        # The maintenance cadence takes its built-in value where its twelve
        # sibling execution settings take theirs, and is changed where they are
        # changed. No configuration file names it.
        "initial_instance_maintenance_interval_steps",
    ),
)
def test_final_bootstrap_rejects_every_deleted_static_path(
    deleted_path: str,
) -> None:
    with pytest.raises(ValidationError):
        FinalBootstrapConfig.model_validate(_mapping_for_path(deleted_path))


@pytest.mark.parametrize(
    ("case_value_1", "case_value_2"),
    [
        pytest.param(
            "strategy_kind: react\nprovider_app_config:\n  openrouter:\n    url: https://example.test\n    title: Example\n    categories: test\nruntime:\n  execution:\n    runtime_operation_timeout_seconds: 30\n  security:\n    secret_backend: local\n",
            "openrouter",
            id="read_final_bootstrap_config_rejects_removed_provider_without_writeback",
        ),
        pytest.param(
            "provider_app_config:\n  missing:\n    value: nope\n",
            "missing",
            id="read_final_bootstrap_config_rejects_unknown_provider_without_writeback",
        ),
    ],
)
def test_read_final_bootstrap_config_rejects_removed_provider_without_writeback(
    tmp_path: Path, case_value_1: str, case_value_2: str
) -> None:
    path = tmp_path / "config.yml"
    path.write_text(case_value_1, encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ValueError, match=case_value_2):
        read_final_bootstrap_config(path, providers=_provider_registry())
    assert path.read_bytes() == before


def test_read_final_bootstrap_config_resolves_standard_environment_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINAL_BOOTSTRAP_URL", "https://runtime.example.test")
    path = tmp_path / "config.yml"
    path.write_text(
        'public_base_url: ${oc.env:FINAL_BOOTSTRAP_URL, ""}\n'
        "runtime:\n"
        "  execution:\n"
        "    runtime_operation_timeout_seconds: 30\n",
        encoding="utf-8",
    )

    config = read_final_bootstrap_config(path, providers=_provider_registry())

    assert config.public_base_url == "https://runtime.example.test"


def test_legacy_execution_keys_and_interpolations_read_as_canonical(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.yml"
    path.write_text(
        "runtime:\n"
        "  step_execution:\n"
        "    runtime_operation_timeout_seconds: 45\n"
        "    decision_phase_timeout_seconds: ${runtime.step_execution.runtime_operation_timeout_seconds}\n"
        "    max_steps_without_progress: 7\n"
        "    max_kernel_recovery_attempts: ${.max_steps_without_progress}\n"
        "    step_settlement_timeout_seconds: 9\n"
        "    compute_stop_grace_seconds: ${.step_settlement_timeout_seconds}\n",
        encoding="utf-8",
    )
    before = path.read_bytes()

    config = read_final_bootstrap_config(path, providers=_provider_registry())

    assert config.runtime.execution.runtime_operation_timeout_seconds == 45
    assert config.runtime.execution.decision_phase_timeout_seconds == 45
    assert config.runtime.execution.max_code_runs_without_progress == 7
    assert config.runtime.execution.max_kernel_recovery_attempts == 7
    assert config.runtime.execution.settlement_timeout_seconds == 9
    assert config.runtime.execution.compute_stop_grace_seconds == 9
    assert config.runtime.execution.cancellation_escalation_seconds == 108
    for model in (config.runtime, project_runtime_wiring_config(config).runtime):
        dumped = model.model_dump()
        assert "step_execution" not in dumped
        assert "max_steps_without_progress" not in dumped["execution"]
        assert "step_settlement_timeout_seconds" not in dumped["execution"]
        assert dumped["execution"]["max_code_runs_without_progress"] == 7
        assert dumped["execution"]["settlement_timeout_seconds"] == 9
    assert read_final_bootstrap_config(path, providers=_provider_registry()) == config
    assert path.read_bytes() == before


def test_the_removed_shared_queue_length_is_ignored(tmp_path: Path) -> None:
    """An older file still sets a length for the transport all sandboxes shared."""

    path = tmp_path / "config.yml"
    path.write_text(
        "runtime:\n"
        "  execution:\n"
        "    runtime_operation_timeout_seconds: 45\n"
        "  security:\n"
        "    sandbox_zmq_hwm: 1000\n"
        "    sandbox_silence_timeout: 12.5\n",
        encoding="utf-8",
    )

    config = read_final_bootstrap_config(path, providers=_provider_registry())

    assert config.runtime.security.sandbox_silence_timeout == 12.5
    stored = config.runtime.security.model_dump() | {"sandbox_zmq_hwm": 1000}
    assert SecurityConfig.model_validate(stored) == config.runtime.security


@pytest.mark.parametrize(
    ("base_key", "base_progress", "overlay_key", "overlay_progress"),
    (
        (
            "execution",
            "max_code_runs_without_progress",
            "step_execution",
            "max_steps_without_progress",
        ),
        (
            "step_execution",
            "max_steps_without_progress",
            "execution",
            "max_code_runs_without_progress",
        ),
        (
            "step_execution",
            "max_code_runs_without_progress",
            "execution",
            "max_steps_without_progress",
        ),
    ),
)
@pytest.mark.parametrize(
    ("base_settlement", "overlay_settlement"),
    (
        ("settlement_timeout_seconds", "step_settlement_timeout_seconds"),
        ("step_settlement_timeout_seconds", "settlement_timeout_seconds"),
    ),
)
def test_execution_key_migration_keeps_overlay_precedence(
    tmp_path: Path,
    base_key: str,
    base_progress: str,
    overlay_key: str,
    overlay_progress: str,
    base_settlement: str,
    overlay_settlement: str,
) -> None:
    base = tmp_path / "base.yml"
    overlay = tmp_path / "config.yml"
    base.write_text(
        f"runtime:\n  {base_key}:\n"
        "    runtime_operation_timeout_seconds: 40\n"
        "    decision_phase_timeout_seconds: ${runtime[step_execution][runtime_operation_timeout_seconds]}\n"
        f"    {base_progress}: 4\n"
        f"    {base_settlement}: 3\n"
        "    compute_stop_grace_seconds: ${runtime[step_execution][step_settlement_timeout_seconds]}\n"
        "    max_kernel_recovery_attempts: 2\n",
        encoding="utf-8",
    )
    overlay.write_text(
        f"runtime:\n  {overlay_key}:\n"
        "    runtime_operation_timeout_seconds: 55\n"
        f"    {overlay_progress}: 8\n"
        f"    {overlay_settlement}: 6\n",
        encoding="utf-8",
    )
    before = {path: path.read_bytes() for path in (base, overlay)}

    config = read_merged_final_bootstrap_config(
        base, overlay, providers=_provider_registry()
    )

    assert config.runtime.execution.runtime_operation_timeout_seconds == 55
    assert config.runtime.execution.decision_phase_timeout_seconds == 55
    assert config.runtime.execution.max_code_runs_without_progress == 8
    assert config.runtime.execution.max_kernel_recovery_attempts == 2
    assert config.runtime.execution.settlement_timeout_seconds == 6
    assert config.runtime.execution.compute_stop_grace_seconds == 6
    assert config.runtime.execution.cancellation_escalation_seconds == 122
    assert {path: path.read_bytes() for path in (base, overlay)} == before


@pytest.mark.parametrize(
    ("contents", "old", "new"),
    (
        (
            "runtime:\n  step_execution:\n    runtime_operation_timeout_seconds: 40\n"
            "  execution:\n    runtime_operation_timeout_seconds: 50\n",
            "runtime.step_execution",
            "runtime.execution",
        ),
        (
            "runtime:\n  step_execution:\n    runtime_operation_timeout_seconds: 40\n"
            "    max_steps_without_progress: 4\n    max_code_runs_without_progress: 8\n",
            "runtime.execution.max_steps_without_progress",
            "runtime.execution.max_code_runs_without_progress",
        ),
        (
            "runtime:\n  execution:\n    runtime_operation_timeout_seconds: 40\n"
            "    step_settlement_timeout_seconds: 5\n    settlement_timeout_seconds: 5\n",
            "runtime.execution.step_settlement_timeout_seconds",
            "runtime.execution.settlement_timeout_seconds",
        ),
    ),
)
@pytest.mark.parametrize("merged", (False, True))
def test_execution_key_migration_refuses_both_spellings_in_one_source(
    tmp_path: Path, contents: str, old: str, new: str, merged: bool
) -> None:
    path = tmp_path / "config.yml"
    path.write_text(contents, encoding="utf-8")
    before = path.read_bytes()

    with pytest.raises(
        ValueError, match="conflicting configuration spellings"
    ) as error:
        if merged:
            defaults = Path(bootstrap_reader.__file__).parents[2] / "defaults.yml"
            read_merged_final_bootstrap_config(
                defaults, path, providers=_provider_registry()
            )
        else:
            read_final_bootstrap_config(path, providers=_provider_registry())

    assert old in str(error.value)
    assert new in str(error.value)
    assert str(path) in str(error.value)
    assert path.read_bytes() == before


def test_execution_key_migration_does_not_admit_other_unknown_keys(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.yml"
    path.write_text(
        "runtime:\n  step_execution:\n    runtime_operation_timeout_seconds: 30\n"
        "    code_similarity_threshold: 0.9\n",
        encoding="utf-8",
    )
    before = path.read_bytes()

    with pytest.raises(
        ValueError, match=r"runtime\.execution\.code_similarity_threshold"
    ):
        read_final_bootstrap_config(path, providers=_provider_registry())

    assert path.read_bytes() == before


def test_typed_bootstrap_model_accepts_only_canonical_execution_names() -> None:
    with pytest.raises(ValidationError):
        FinalBootstrapConfig.model_validate(
            {"runtime": {"step_execution": {"runtime_operation_timeout_seconds": 30}}}
        )
    with pytest.raises(ValidationError):
        FinalBootstrapConfig.model_validate(
            {
                "runtime": {
                    "execution": {
                        "runtime_operation_timeout_seconds": 30,
                        "max_steps_without_progress": 3,
                    }
                }
            }
        )
    with pytest.raises(ValidationError):
        FinalBootstrapConfig.model_validate(
            {
                "runtime": {
                    "execution": {
                        "runtime_operation_timeout_seconds": 30,
                        "step_settlement_timeout_seconds": 5,
                    }
                }
            }
        )


def test_bootstrap_reader_rejects_forbidden_paths_before_resolving_values(
    tmp_path: Path,
) -> None:
    def record_resolution(value: str) -> str:
        return value

    OmegaConf.register_new_resolver(
        "bootstrap_test_probe",
        record_resolution,
        replace=True,
    )
    path = tmp_path / "config.yml"
    path.write_text(
        "default_model_id: ${bootstrap_test_probe:must-not-run}\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="default_model_id"):
        read_final_bootstrap_config(path, providers=_provider_registry())


def test_package_defaults_supply_operation_timeout() -> None:
    defaults_path = Path(bootstrap_reader.__file__).parents[2] / "defaults.yml"

    config = read_final_bootstrap_config(
        defaults_path,
        providers=_provider_registry(),
    )

    assert config.runtime.execution.runtime_operation_timeout_seconds == 60.0
    assert config.runtime.execution.decision_phase_timeout_seconds == 300.0


def test_package_defaults_escalate_after_every_phase_can_settle() -> None:
    defaults_path = Path(bootstrap_reader.__file__).parents[2] / "defaults.yml"

    execution = read_final_bootstrap_config(
        defaults_path,
        providers=_provider_registry(),
    ).runtime.execution

    assert execution.cancellation_escalation_seconds == (
        execution.decision_phase_timeout_seconds
        + execution.runtime_operation_timeout_seconds
        + execution.compute_stop_grace_seconds
        + execution.settlement_timeout_seconds
    )


def test_experiment_config_requires_an_observation_ceiling() -> None:
    with pytest.raises(ValidationError) as error:
        ExperimentConfig.model_validate({"runtime": build_test_runtime_config()})
    assert error.value.errors()[0]["loc"] == ("observation_window_ceiling",)
    assert error.value.errors()[0]["type"] == "missing"


def test_programmatic_input_produces_one_final_authority_and_disposable_wiring_view() -> (
    None
):
    final = FinalBootstrapConfig.model_validate(
        {
            "strategy_kind": "react",
            "public_base_url": "https://runtime.example.test",
            "runtime": {
                "mailbox_queue_maxsize": 7,
                "execution": {
                    "runtime_operation_timeout_seconds": 30,
                },
            },
        }
    )

    wiring = project_runtime_wiring_config(final)

    assert final.public_base_url == "https://runtime.example.test"
    assert final.runtime.mailbox_queue_maxsize == 7
    assert wiring.public_base_url == final.public_base_url
    assert wiring.runtime.mailbox_queue_maxsize == 7
    assert wiring.models == {}
    assert wiring.default_model_id == ""


def test_runtime_and_otel_sentinels_survive_the_final_projection() -> None:
    final = FinalBootstrapConfig.model_validate(
        {
            "otel": {
                "service_name": "sentinel-service",
                "exporter_type": "otlp",
                "endpoint": "http://sentinel.invalid:4317",
            },
            "runtime": {
                "residency": {
                    "max_resident_tasks": 7,
                    "namespace_generation_keep": 2,
                },
                "execution": {
                    "runtime_operation_timeout_seconds": 30,
                    "max_code_runs_without_progress": 5,
                    "max_kernel_recovery_attempts": 2,
                },
                "security": {},
            },
        }
    )

    wiring = project_runtime_wiring_config(final)

    assert final.otel.service_name == "sentinel-service"
    assert final.otel.endpoint == "http://sentinel.invalid:4317"
    assert wiring.runtime.residency.max_resident_tasks == 7
    assert wiring.runtime.residency.namespace_generation_keep == 2
    assert wiring.runtime.execution.max_code_runs_without_progress == 5
    assert wiring.runtime.execution.max_kernel_recovery_attempts == 2


def test_merged_bootstrap_reader_is_read_only_and_validates_the_merged_mapping(
    tmp_path: Path,
) -> None:
    base = tmp_path / "base.yml"
    overlay = tmp_path / "instance" / "config.yml"
    base.write_text(
        "strategy_kind: react\npublic_base_url: https://base.example.test\n",
        encoding="utf-8",
    )
    overlay.parent.mkdir()
    overlay.write_text(
        "public_base_url: https://instance.example.test\n"
        "runtime:\n"
        "  mailbox_queue_maxsize: 9\n"
        "  execution:\n"
        "    runtime_operation_timeout_seconds: 30\n",
        encoding="utf-8",
    )
    before = {path: path.read_bytes() for path in (base, overlay)}

    config = read_merged_final_bootstrap_config(
        base,
        overlay,
        providers=_provider_registry(),
    )

    assert config.public_base_url == "https://instance.example.test"
    assert config.runtime.mailbox_queue_maxsize == 9
    assert {path: path.read_bytes() for path in (base, overlay)} == before


def test_the_removed_completion_mode_is_refused_as_an_unknown_path() -> None:
    """MODE-DELETE-001: `runtime.work_completion` is not a key any more.

    A settings file that still states it is refused by the same validation
    that refuses any unknown configuration path, naming that path. Nothing
    strips, ignores or rewrites the key.
    """

    for mode in ("judged", "observed", "ungated"):
        with pytest.raises(ValueError, match=r"runtime\.work_completion"):
            validate_mapping_against_model(
                {
                    "runtime": {
                        "execution": {"runtime_operation_timeout_seconds": 30},
                        "work_completion": {"mode": mode},
                    }
                },
                model=FinalBootstrapConfig,
            )


def test_a_configuration_stating_no_completion_mode_resolves() -> None:
    """The shipped defaults carry no completion mode and resolve as before."""

    defaults_path = Path(bootstrap_reader.__file__).parents[2] / "defaults.yml"

    config = read_final_bootstrap_config(defaults_path, providers=_provider_registry())

    assert set(type(config.runtime).model_fields) == set(
        FinalRuntimeBootstrapConfig.model_fields
    )


def test_the_removed_instance_memory_toggle_is_refused(tmp_path: Path) -> None:
    defaults_path = Path(bootstrap_reader.__file__).parents[2] / "defaults.yml"
    overlay = tmp_path / "config.yml"
    overlay.write_text(
        "runtime:\n  memory:\n    instance_store_enabled: false\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match=r"runtime\.memory"):
        read_merged_final_bootstrap_config(
            defaults_path, overlay, providers=_provider_registry()
        )


def test_an_unknown_memory_setting_is_refused_as_an_unknown_path() -> None:
    with pytest.raises(ValueError, match=r"runtime\.memory\.per_job_store"):
        validate_mapping_against_model(
            {"memory": {"per_job_store": True}},
            model=RuntimeConfig,
            prefix=("runtime",),
        )


def test_the_removed_variable_memory_soft_limit_is_refused_as_an_unknown_path(
    tmp_path: Path,
) -> None:
    """An instance `config.yml` that still states the key does not start.

    It is refused by the validation that refuses any unknown configuration
    path, naming the path; nothing strips, ignores or rewrites the key.
    """

    defaults_path = Path(bootstrap_reader.__file__).parents[2] / "defaults.yml"
    overlay = tmp_path / "config.yml"
    overlay.write_text(
        "runtime:\n  security:\n    variable_memory_soft_limit_bytes: 4000000\n",
        encoding="utf-8",
    )
    before = overlay.read_bytes()

    with pytest.raises(
        ValueError, match=r"runtime\.security\.variable_memory_soft_limit_bytes"
    ):
        read_merged_final_bootstrap_config(
            defaults_path, overlay, providers=_provider_registry()
        )

    assert overlay.read_bytes() == before


def test_the_wiring_projection_uses_the_instance_observation_ceiling() -> None:
    wiring = project_runtime_wiring_config(build_test_bootstrap_config())
    assert (
        wiring.observation_window_ceiling
        == InstanceSettingsState().observation_window_ceiling
    )
