from __future__ import annotations

from perdura.infra.config.host_environment import (
    HOST_ENVIRONMENT_CONTRACT,
    OUTBOUND_TLS_ENV_NAMES,
    PERDURA_ENV_PREFIX,
    TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
    HostEnvironmentBoundary,
    declared_perdura_environment_names,
    observe_host_environment,
)


def test_every_declared_variable_names_one_owning_boundary() -> None:
    names = [variable.name for variable in HOST_ENVIRONMENT_CONTRACT]

    assert len(names) == len(set(names)), "a variable is declared more than once"
    assert all(variable.purpose.strip() for variable in HOST_ENVIRONMENT_CONTRACT)
    assert {variable.boundary for variable in HOST_ENVIRONMENT_CONTRACT} <= set(
        HostEnvironmentBoundary
    )


def test_instance_selection_and_process_logging_names_are_declared() -> None:
    owned = declared_perdura_environment_names()

    assert "PERDURA_INSTANCE_DIR" in owned
    assert "PERDURA_LOG_LEVEL" in owned
    assert "PERDURA_LOOP_WATCHDOG_STALL_SECONDS" in owned
    assert all(name.startswith(PERDURA_ENV_PREFIX) for name in owned)


def test_task_build_profile_is_declared_as_a_seed_owned_name() -> None:
    declared = {variable.name: variable for variable in HOST_ENVIRONMENT_CONTRACT}

    profile = declared["PERDURA_TASK_ENVIRONMENT_PERDURA_BUILD_PROFILE"]
    assert profile.boundary is HostEnvironmentBoundary.TASK_ENVIRONMENT_SEED
    assert profile.name not in TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST


def test_observation_reports_declared_names_with_their_boundary() -> None:
    observation = observe_host_environment(
        {"PERDURA_INSTANCE_DIR": "/tmp/instance", "PATH": "/usr/bin", "UNRELATED": "x"}
    )

    reported = {
        variable.name: variable.boundary for variable in observation.declared_present
    }
    assert (
        reported["PERDURA_INSTANCE_DIR"] is HostEnvironmentBoundary.INSTANCE_SELECTION
    )
    assert reported["PATH"] is HostEnvironmentBoundary.SANDBOX_FORWARDED
    assert observation.undeclared_perdura_names == ()


def test_observation_reports_an_outbound_tls_trust_override() -> None:
    observation = observe_host_environment(
        {"SSL_CERT_FILE": "/run/private_ca.pem", "SSL_CERT_DIR": "   "}
    )

    assert [
        (override.name, override.path)
        for override in observation.outbound_tls_overrides
    ] == [("SSL_CERT_FILE", "/run/private_ca.pem")]


def test_every_outbound_tls_name_is_observable() -> None:
    observation = observe_host_environment(
        {name: f"/run/{name.lower()}" for name in OUTBOUND_TLS_ENV_NAMES}
    )

    assert (
        tuple(override.name for override in observation.outbound_tls_overrides)
        == OUTBOUND_TLS_ENV_NAMES
    )


def test_a_misspelled_declared_name_is_reported_as_undeclared() -> None:
    """The report is what makes a typo visible; it is not a verdict.

    The PERDURA_ prefix is a repository-wide namespace — CI report paths,
    secret-catalog keys, and test probes all use it — so an undeclared name is
    surfaced rather than refused.
    """

    observation = observe_host_environment(
        {
            "PERDURA_INSTANCE_DIRECTORY": "/tmp/instance",
            "PERDURA_INSTANCE_DIR": "/tmp/ok",
        }
    )

    assert observation.undeclared_perdura_names == ("PERDURA_INSTANCE_DIRECTORY",)
    assert [variable.name for variable in observation.declared_present] == [
        "PERDURA_INSTANCE_DIR"
    ]


def test_an_unrelated_prefix_is_never_reported() -> None:
    observation = observe_host_environment(
        {"MYAPP_TOKEN": "x", "SSL_CERT_FILE": "/run/private_ca.pem"}
    )

    assert observation.undeclared_perdura_names == ()
