"""Real-boundary coverage for `perdura settings get`/`settings set`.

APPEND-005: `settings get` prints the effective instance settings as one versioned JSON
object on stdout; `settings set` builds one `InstanceSettingsPatch` from
exactly the options given, submits it through the same `ChangeInstanceSettings`
path the Dashboard route uses, and prints the settings as they stand
afterwards, in the same shape `get` prints. Neither command reimplements a
bound, a default, or the patch validator.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import anyio
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment


async def _run_settings_cli(*args: str, instance_root: Path) -> tuple[int, str, str]:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        completed = await anyio.run_process(
            [
                sys.executable,
                "-m",
                "perdura",
                "--instance",
                str(instance_root),
                "settings",
                *args,
            ],
            env=subprocess_environment(),
            check=False,
        )
    return (
        completed.returncode,
        completed.stdout.decode("utf-8"),
        completed.stderr.decode("utf-8"),
    )


def test_set_then_get_round_trips(tmp_path: Path) -> None:
    """`set_then_get_round_trips`: `set` prints 40, `get` reads back 40, and
    no other field changed from its default."""

    instance_root = tmp_path / "instance"

    async def scenario() -> tuple[
        tuple[int, str, str], tuple[int, str, str], tuple[int, str, str]
    ]:
        get_before = await _run_settings_cli("get", instance_root=instance_root)
        set_result = await _run_settings_cli(
            "set",
            "--observation-window-ceiling",
            "40",
            instance_root=instance_root,
        )
        get_after = await _run_settings_cli("get", instance_root=instance_root)
        return get_before, set_result, get_after

    (
        (before_code, before_out, _before_err),
        (set_code, set_out, set_err),
        (after_code, after_out, _after_err),
    ) = anyio.run(scenario)

    assert before_code == 0, before_out
    before_settings = json.loads(before_out)
    assert set_code == 0, set_err
    # stderr may carry ordinary host-startup progress/diagnostics (loguru
    # INFO lines); the negative_contract forbids the *settings object* or an
    # error diagnostic on stdout, not all stderr output.
    set_settings = json.loads(set_out)
    assert set_settings["observation_window_ceiling"] == 40
    assert after_code == 0, after_out
    after_settings = json.loads(after_out)
    assert after_settings["observation_window_ceiling"] == 40
    assert after_settings == set_settings
    assert "observation_window_ceiling" in after_settings["explicit_fields"]

    # No other field moved from its pre-set value. `explicit_fields` is
    # expected to change: it is the bookkeeping record of which fields were
    # ever explicitly set, and `observation_window_ceiling` now belongs to it.
    unrelated_fields = set(before_settings) - {
        "observation_window_ceiling",
        "explicit_fields",
    }
    for field_name in unrelated_fields:
        assert after_settings[field_name] == before_settings[field_name], field_name


def test_capture_policy_is_persisted_before_resident_start(tmp_path: Path) -> None:
    instance_root = tmp_path / "instance"

    async def scenario() -> tuple[tuple[int, str, str], tuple[int, str, str]]:
        written = await _run_settings_cli(
            "set",
            "--no-trace-enabled",
            "--retention-max-traces",
            "1",
            "--retention-max-diagnostics",
            "800",
            "--no-evaluation-preset",
            instance_root=instance_root,
        )
        return written, await _run_settings_cli("get", instance_root=instance_root)

    written, read = anyio.run(scenario)
    assert written[0] == 0, written[2]
    assert read[0] == 0, read[2]
    settings = json.loads(read[1])
    assert settings == json.loads(written[1])
    assert settings["trace_enabled"] is False
    assert settings["retention_max_traces"] == 1
    assert settings["retention_max_diagnostics"] == 800
    assert settings["evaluation_preset"] is False
    assert tuple(instance_root.glob("traces.db*")) == ()


def test_set_states_fields_of_every_settings_section(tmp_path: Path) -> None:
    """One patch carries a profile, a notification and an execution field."""

    instance_root = tmp_path / "instance"

    async def scenario() -> tuple[tuple[int, str, str], tuple[int, str, str]]:
        set_result = await _run_settings_cli(
            "set",
            "--user-timezone",
            "Asia/Tokyo",
            "--interaction-sound-enabled",
            "--seed",
            "7",
            "--retry",
            json.dumps({"max_attempts": 4}),
            instance_root=instance_root,
        )
        get_after = await _run_settings_cli("get", instance_root=instance_root)
        return set_result, get_after

    (set_code, set_out, set_err), (after_code, after_out, _after_err) = anyio.run(
        scenario
    )

    assert set_code == 0, set_err
    assert after_code == 0, after_out
    after_settings = json.loads(after_out)
    assert after_settings == json.loads(set_out)
    assert after_settings["user_timezone"] == "Asia/Tokyo"
    # There is no Agent language setting: replies and names follow the person.
    assert "locale" not in after_settings
    assert after_settings["interaction_sound_enabled"] is True
    assert after_settings["seed"] == 7
    assert after_settings["retry"]["max_attempts"] == 4
    assert {
        "user_timezone",
        "interaction_sound_enabled",
        "seed",
        "retry",
    } <= set(after_settings["explicit_fields"])


def test_subagents_enabled_round_trips_through_settings_set(tmp_path: Path) -> None:
    instance_root = tmp_path / "instance"

    async def scenario() -> tuple[tuple[int, str, str], tuple[int, str, str]]:
        written = await _run_settings_cli(
            "set",
            "--no-subagents-enabled",
            instance_root=instance_root,
        )
        return written, await _run_settings_cli("get", instance_root=instance_root)

    written, read = anyio.run(scenario)
    assert written[0] == 0, written[2]
    assert read[0] == 0, read[2]
    settings = json.loads(read[1])
    assert settings == json.loads(written[1])
    assert settings["subagents_enabled"] is False
    assert "subagents_enabled" in settings["explicit_fields"]


def test_an_empty_patch_is_refused(tmp_path: Path) -> None:
    """`an_empty_patch_is_refused`: no field option is refused by the
    existing `InstanceSettingsPatch` validator, non-zero exit, no settings
    object on stdout."""

    instance_root = tmp_path / "instance"

    exit_code, stdout, stderr = anyio.run(
        lambda: _run_settings_cli("set", instance_root=instance_root)
    )

    assert exit_code != 0
    assert stdout.strip() == ""
    assert "expected a non-empty change" in stderr


def test_a_bound_is_enforced_once(tmp_path: Path) -> None:
    """`a_bound_is_enforced_once`: a value the existing `InstanceSettingsPatch`
    validator refuses (its own `Field(ge=0)` bound on
    `observation_window_ceiling`) is refused without the command adding a
    check of its own; non-zero exit, no settings object on stdout.

    Deviation on record (`the-prompt-only-appends` ledger,
    `ceiling-window-bound-not-enforced-at-write-time`): no validator anywhere
    in the `ChangeInstanceSettings` write path currently compares
    `observation_window_ceiling` against `observation_window` -- that
    invariant is deliberately deferred to run time
    (`InstanceSettingsState`'s own comment). This test exercises the bound
    that *is* real and genuinely reused: the field's own non-negative
    constraint.
    """

    instance_root = tmp_path / "instance"

    exit_code, stdout, stderr = anyio.run(
        lambda: _run_settings_cli(
            "set",
            "--observation-window-ceiling",
            "-1",
            instance_root=instance_root,
        )
    )

    assert exit_code != 0
    assert stdout.strip() == ""
    assert "observation_window_ceiling" in stderr
