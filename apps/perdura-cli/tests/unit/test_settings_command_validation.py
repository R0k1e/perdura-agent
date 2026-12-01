"""Fast mock-boundary coverage for `perdura settings set`'s early validation.

Companion to the real-CLI-boundary coverage in
`apps/perdura-cli/tests/integration/test_settings_command.py`: these tests
prove that a refused patch (an empty one, or one violating an existing
`InstanceSettingsPatch` Field bound) never opens the application store at
all -- the validation happens purely against the options given, before any
`ApplicationServicesFactory.open` call, so no settings authority is
duplicated and no store I/O happens for a request that cannot succeed.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import typer
from perdura.app.config.scoped_settings import (
    INSTANCE_SETTINGS_PLANE_FIELDS,
    instance_settings_scoped_patch_from_fields,
)
from perdura.cli.commands.settings import run_settings_set, settings_app
from perdura.cli.context import (
    CliCompositionReference,
    CliDependencies,
    CliProviderDependencies,
)
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)

_TEST_INSTANCE_ROOT = Path("/tmp/perdura-settings-command-test-instance")


class _UnusedCompositions:
    def resolve[Composition](
        self, reference: CliCompositionReference[Composition]
    ) -> Composition:
        raise AssertionError(
            f"CliDependencies: unused composition {reference.module}.{reference.attribute}"
        )


def _unused_provider_dependencies() -> CliProviderDependencies:
    raise AssertionError("build_provider_dependencies: unused by settings")


class _UnusedRemoteClientFactory:
    def connect(
        self, base_url: str, *, token_file: Path | None, instance_root: Path
    ) -> object:
        raise AssertionError("remote_client_factory.connect: unused by settings")


class _OpenNeverCalled:
    """An `ApplicationServicesFactory` double that fails the test if the
    store is ever opened, proving a refused patch is rejected first."""

    def open(
        self,
        *,
        config: object,
        store_root: Path,
        shutdown_deadline: float,
        backend_server_state: object,
    ) -> object:
        raise AssertionError(
            "application_factory.open: must not be called for a refused patch"
        )

    def open_settings_command(self, *, config: object, store_root: Path) -> object:
        raise AssertionError("open_settings_command: unused by settings set")


def _cli_dependencies(factory: _OpenNeverCalled) -> CliDependencies:
    return CliDependencies(
        build_provider_dependencies=_unused_provider_dependencies,
        application_factory=factory,
        store_root=_TEST_INSTANCE_ROOT,
        instance_explicit=False,
        remote_client_factory=_UnusedRemoteClientFactory(),
        backend_server_state=build_local_only_backend_server_state(),
        compositions=_UnusedCompositions(),
    )


def _run(**fields: object) -> int:
    return run_settings_set(fields, dependencies=_cli_dependencies(_OpenNeverCalled()))


def test_an_empty_patch_is_refused_before_opening_the_store(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = _run()

    assert exit_code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "expected a non-empty change" in captured.err


def test_a_field_bound_violation_is_refused_before_opening_the_store(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The command reuses `InstanceSettingsPatch`'s own `Field(ge=0)` bound
    on `observation_window_ceiling` and adds no check of its own."""

    exit_code = _run(observation_window_ceiling=-1)

    assert exit_code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "observation_window_ceiling" in captured.err


def _set_command_options() -> set[str]:
    [set_command] = [
        command
        for command in typer.main.get_command(settings_app).commands.values()
        if command.name == "set"
    ]
    return {parameter.name for parameter in set_command.params if parameter.name}


def test_set_takes_one_option_per_field_the_settings_plane_writes() -> None:
    assert _set_command_options() == set(INSTANCE_SETTINGS_PLANE_FIELDS)


def test_a_field_the_settings_plane_does_not_write_is_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = _run(permission_bypass=True)

    assert exit_code == 2
    assert capsys.readouterr().out == ""


def test_a_json_valued_option_that_is_not_json_is_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = _run(retry="not json")

    assert exit_code == 2
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("field", "value", "section"),
    [
        ("user_timezone", "Asia/Tokyo", "profile"),
        ("default_model_id", "demo", "models"),
        ("interaction_sound_enabled", True, "notifications"),
        ("seed", 7, "execution"),
        ("sandbox", "workspace-write", "execution"),
        ("subagents_enabled", False, "execution"),
    ],
)
def test_each_field_is_placed_in_the_section_that_carries_it(
    field: str, value: object, section: str
) -> None:
    patch = instance_settings_scoped_patch_from_fields({field: value})

    stated = patch.model_dump(mode="json", exclude_none=True)
    assert list(stated) == [section]
    assert list(stated[section]) == [field]


pytestmark = pytest.mark.contract_family("cli.public")
