"""Behavior: one policy decides what every Perdura-launched process inherits.

Before this there were three builders reading ``os.environ`` live, each with
its own name list, so a Shell child and the Python sandbox of the same Task
could disagree about what the Host environment was. These cases state the
composition contract itself: what a policy selects, what a caller may never
supply, what the runtime always wins, and that the Host process environment is
never touched while any of it happens.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from perdura.abi.execution.process_environment import (
    HOST_ONLY_ENVIRONMENT_NAMES,
    OUTBOUND_TLS_DIRECTORY_ENV_NAME,
    OUTBOUND_TLS_ENV_NAMES,
    OUTBOUND_TLS_FILE_ENV_NAMES,
    PERDURA_EGRESS_TOKEN_ENV,
    RUNTIME_OWNED_ENVIRONMENT_NAMES,
    EnvironmentBoundaryError,
    EnvironmentFilter,
    EnvironmentFilterAction,
    EnvironmentInheritance,
    EnvironmentNameOwner,
    EnvironmentValue,
    HostExecutionPolicy,
    HostFilesystemMode,
    capture_host_execution_snapshot,
    classify_environment_name,
    compose_task_process_environment,
    select_inherited_environment,
)
from perdura.kernel.config import RuntimeConfig
from pydantic import ValidationError

_HOST = {
    "PATH": "/host/bin",
    "HOME": "/home/user",
    "LC_CTYPE": "UTF-8",
    "SAMPLE": "host",
    "EXISTING_API_TOKEN": "authenticated-cli-token",
    "AWS_PROFILE": "default",
    "AWS_REGION": "eu-west-1",
}


def _snapshot(**overrides: str):
    return capture_host_execution_snapshot({**_HOST, **overrides})


def test_the_default_policy_names_no_directory_and_no_registry() -> None:
    """A Host CLI resolves from the Host environment, not from a folder list."""

    policy = HostExecutionPolicy()

    assert policy.inherit is EnvironmentInheritance.CORE
    assert policy.filters == ()
    assert policy.set == ()
    assert policy.host_filesystem is HostFilesystemMode.PLATFORM_MAXIMUM


def test_the_default_policy_forwards_only_the_declared_names() -> None:
    selected = select_inherited_environment(_snapshot(), HostExecutionPolicy())

    assert selected == {
        "PATH": "/host/bin",
        "HOME": "/home/user",
        "LC_CTYPE": "UTF-8",
    }


def test_no_inheritance_starts_empty() -> None:
    selected = select_inherited_environment(
        _snapshot(),
        HostExecutionPolicy(inherit=EnvironmentInheritance.NONE),
    )

    assert selected == {}


def test_a_host_name_reaches_a_task_only_when_an_operator_includes_it() -> None:
    snapshot = capture_host_execution_snapshot(
        {
            "DATABASE_URL": "postgres://user:password@db/app",  # pragma: allowlist secret
            "NAMED_TOKEN": "host-secret",
            "PATH": "/host/bin",
            "SSH_AUTH_SOCK": "/agent.sock",
        }
    )

    composed = compose_task_process_environment(
        snapshot=snapshot,
        policy=HostExecutionPolicy(
            filters=(
                EnvironmentFilter(
                    pattern="NAMED_TOKEN", action=EnvironmentFilterAction.INCLUDE
                ),
            )
        ),
        runtime={PERDURA_EGRESS_TOKEN_ENV: "egress"},
        secrets={"BOUND_API_KEY": "bound"},  # pragma: allowlist secret
    )

    assert composed == {
        "NAMED_TOKEN": "host-secret",
        "PATH": "/host/bin",
        "BOUND_API_KEY": "bound",  # pragma: allowlist secret
        PERDURA_EGRESS_TOKEN_ENV: "egress",
    }


def test_filter_globs_are_case_insensitive_and_support_star_and_question() -> None:
    """`*` spans any run of characters and `?` stands for exactly one.

    `SAMPLE?` keeping `SAMPLE` is the assertion that distinguishes the two: a
    filter that dropped both would be treating `?` as `*`, which would silently
    widen every operator's exclusion.
    """

    selected = select_inherited_environment(
        _snapshot(SAMPLE1="host"),
        HostExecutionPolicy(
            filters=(
                EnvironmentFilter(
                    pattern="aws_*", action=EnvironmentFilterAction.INCLUDE
                ),
                EnvironmentFilter(
                    pattern="SAMPLE?", action=EnvironmentFilterAction.INCLUDE
                ),
            )
        ),
    )

    assert {"AWS_PROFILE", "AWS_REGION", "SAMPLE1"} <= set(selected)
    assert "SAMPLE" not in selected


def test_excludes_apply_before_includes() -> None:
    selected = select_inherited_environment(
        _snapshot(),
        HostExecutionPolicy(
            filters=(
                EnvironmentFilter(
                    pattern="AWS_*", action=EnvironmentFilterAction.EXCLUDE
                ),
                EnvironmentFilter(
                    pattern="AWS_REGION", action=EnvironmentFilterAction.INCLUDE
                ),
            )
        ),
    )

    assert selected["AWS_REGION"] == "eu-west-1"


def test_an_include_filter_admits_a_name_no_inheritance_started_with() -> None:
    """`none` names where selection starts, not what a filter may reach."""

    selected = select_inherited_environment(
        _snapshot(),
        HostExecutionPolicy(
            inherit=EnvironmentInheritance.NONE,
            filters=(
                EnvironmentFilter(
                    pattern="AWS_*", action=EnvironmentFilterAction.INCLUDE
                ),
            ),
        ),
    )

    assert set(selected) == {"AWS_PROFILE", "AWS_REGION"}


def test_explicit_values_apply_after_inheritance_and_filters() -> None:
    selected = select_inherited_environment(
        _snapshot(),
        HostExecutionPolicy(
            filters=(
                EnvironmentFilter(
                    pattern="PATH", action=EnvironmentFilterAction.EXCLUDE
                ),
            ),
            set=(EnvironmentValue(name="PATH", value="/policy/bin"),),
        ),
    )

    assert selected["PATH"] == "/policy/bin"


def test_duplicate_case_insensitive_names_are_rejected() -> None:
    with pytest.raises(ValueError) as failure:
        HostExecutionPolicy(
            set=(
                EnvironmentValue(name="EXAMPLE_FLAG", value="1"),
                EnvironmentValue(name="example_flag", value="2"),
            )
        )

    assert "duplicate case-insensitive name" in str(failure.value)


def test_duplicate_case_insensitive_patterns_are_rejected() -> None:
    with pytest.raises(ValueError) as failure:
        HostExecutionPolicy(
            filters=(
                EnvironmentFilter(
                    pattern="AWS_*", action=EnvironmentFilterAction.EXCLUDE
                ),
                EnvironmentFilter(
                    pattern="aws_*", action=EnvironmentFilterAction.INCLUDE
                ),
            )
        )

    assert "duplicate case-insensitive pattern" in str(failure.value)


@pytest.mark.parametrize("name", sorted(HOST_ONLY_ENVIRONMENT_NAMES))
def test_host_only_control_names_never_reach_a_child(name: str) -> None:
    snapshot = capture_host_execution_snapshot(
        {name: "host-value", "PATH": "/host/bin"}
    )

    composed = compose_task_process_environment(
        snapshot=snapshot,
        policy=HostExecutionPolicy(),
        runtime={},
    )

    assert name not in composed
    assert classify_environment_name(name) is EnvironmentNameOwner.HOST_ONLY


@pytest.mark.parametrize("name", sorted(RUNTIME_OWNED_ENVIRONMENT_NAMES))
def test_runtime_owned_names_are_never_inherited_from_the_host(name: str) -> None:
    snapshot = capture_host_execution_snapshot(
        {name: "host-value", "PATH": "/host/bin"}
    )

    composed = compose_task_process_environment(
        snapshot=snapshot,
        policy=HostExecutionPolicy(),
        runtime={},
    )

    assert name not in composed
    assert classify_environment_name(name) is EnvironmentNameOwner.RUNTIME_OWNED


def test_the_resolved_log_level_comes_from_the_runtime_not_the_caller() -> None:
    composed = compose_task_process_environment(
        snapshot=capture_host_execution_snapshot({"PERDURA_LOG_LEVEL": "not-a-level"}),
        policy=HostExecutionPolicy(),
        runtime={"PERDURA_LOG_LEVEL": "INFO"},
    )

    assert composed["PERDURA_LOG_LEVEL"] == "INFO"


@pytest.mark.parametrize(
    "source",
    ["job_dotenv", "task_dotenv", "invocation", "secrets"],
)
@pytest.mark.parametrize(
    "name",
    [
        "PERDURA_ZMQ_CMD_ADDR",
        "PERDURA_ZMQ_EVT_ADDR",
        "PERDURA_PATCH_CONFIG_PATH",
        "PERDURA_RUNTIME_IDENTITY",
        "PERDURA_BOOT_REQUESTED_AT_NS",
        "PERDURA_EGRESS_TOKEN",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ],
)
def test_a_caller_may_not_override_a_runtime_owned_name(
    source: str,
    name: str,
) -> None:
    """The attempt fails before spawn; it is neither ignored nor obeyed."""

    with pytest.raises(EnvironmentBoundaryError) as failure:
        compose_task_process_environment(
            snapshot=_snapshot(),
            policy=HostExecutionPolicy(),
            runtime={name: "runtime-owned"},
            **{source: {name: "caller-supplied"}},
        )

    message = str(failure.value)
    assert name in message
    assert source.replace("_dotenv", " .env").replace(
        "invocation", "invocation env"
    ) in (message)


def test_precedence_is_the_declared_total_order(tmp_path: Path) -> None:
    composed = compose_task_process_environment(
        snapshot=_snapshot(),
        policy=HostExecutionPolicy(),
        job_dotenv={"SAMPLE": "job", "ONLY_JOB": "job"},
        task_dotenv={"SAMPLE": "task", "ONLY_TASK": "task"},
        invocation={"SAMPLE": "invocation"},
        secrets={"API_TOKEN": "resolved-plaintext"},
        runtime={"PERDURA_RUNTIME_IDENTITY": "task-review-r42"},
    )

    assert composed["SAMPLE"] == "invocation"
    assert composed["ONLY_JOB"] == "job"
    assert composed["ONLY_TASK"] == "task"
    assert composed["API_TOKEN"] == "resolved-plaintext"
    assert composed["PERDURA_RUNTIME_IDENTITY"] == "task-review-r42"


def test_resolved_secrets_outrank_the_invocation_environment() -> None:
    composed = compose_task_process_environment(
        snapshot=_snapshot(),
        policy=HostExecutionPolicy(),
        invocation={"API_TOKEN": "plaintext-from-argv"},
        secrets={"API_TOKEN": "resolved-from-backend"},
        runtime={},
    )

    assert composed["API_TOKEN"] == "resolved-from-backend"


def test_composition_never_mutates_the_host_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PERDURA_COMPOSE_PROBE", raising=False)
    before = dict(os.environ)

    composed = compose_task_process_environment(
        snapshot=_snapshot(),
        policy=HostExecutionPolicy(),
        invocation={"PERDURA_COMPOSE_PROBE": "child-only"},
        runtime={"PERDURA_RUNTIME_IDENTITY": "task-1"},
    )

    assert composed["PERDURA_COMPOSE_PROBE"] == "child-only"
    assert dict(os.environ) == before


class TestComposableTlsTrust:
    """The seven trust names are process input, never Perdura control names."""

    def test_every_trust_name_is_ordinary_caller_data(self) -> None:
        assert set(OUTBOUND_TLS_ENV_NAMES) == {
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "REQUESTS_CA_BUNDLE",
            "CURL_CA_BUNDLE",
            "RUSTLS_ROOT_CERTS_FILE",
            "NODE_EXTRA_CA_CERTS",
            "GIT_SSL_CAINFO",
        }
        for name in OUTBOUND_TLS_ENV_NAMES:
            assert classify_environment_name(name) is EnvironmentNameOwner.CALLER

    def test_a_child_private_ca_reaches_only_the_child(self, tmp_path: Path) -> None:
        certificate = tmp_path / "private_cli_ca.pem"
        certificate.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
        directory = tmp_path / "private_cli_ca_directory"
        directory.mkdir()
        invocation = {
            **{name: str(certificate) for name in OUTBOUND_TLS_FILE_ENV_NAMES},
            OUTBOUND_TLS_DIRECTORY_ENV_NAME: str(directory),
        }
        host_before = dict(os.environ)

        composed = compose_task_process_environment(
            snapshot=_snapshot(),
            policy=HostExecutionPolicy(),
            invocation=invocation,
            runtime={},
        )

        for name, value in invocation.items():
            assert composed[name] == value
        assert dict(os.environ) == host_before

    @pytest.mark.parametrize("name", OUTBOUND_TLS_FILE_ENV_NAMES)
    def test_a_file_trust_variable_that_is_not_a_file_fails_before_spawn(
        self,
        name: str,
        tmp_path: Path,
    ) -> None:
        directory = tmp_path / "not-a-file"
        directory.mkdir()

        with pytest.raises(EnvironmentBoundaryError) as failure:
            compose_task_process_environment(
                snapshot=_snapshot(),
                policy=HostExecutionPolicy(),
                invocation={name: str(directory)},
                runtime={},
            )

        assert name in str(failure.value)

    def test_a_missing_trust_file_fails_before_spawn(self, tmp_path: Path) -> None:
        with pytest.raises(EnvironmentBoundaryError):
            compose_task_process_environment(
                snapshot=_snapshot(),
                policy=HostExecutionPolicy(),
                invocation={"SSL_CERT_FILE": str(tmp_path / "absent.pem")},
                runtime={},
            )

    def test_ssl_cert_dir_must_remain_a_directory(self, tmp_path: Path) -> None:
        certificate = tmp_path / "ca.pem"
        certificate.write_text("x", encoding="utf-8")

        with pytest.raises(EnvironmentBoundaryError) as failure:
            compose_task_process_environment(
                snapshot=_snapshot(),
                policy=HostExecutionPolicy(),
                invocation={OUTBOUND_TLS_DIRECTORY_ENV_NAME: str(certificate)},
                runtime={},
            )

        assert OUTBOUND_TLS_DIRECTORY_ENV_NAME in str(failure.value)


# TLS trust names are excluded from the generated snapshot: they carry
# filesystem paths this composition validates on their own terms, which the
# reserved-name property says nothing about.
_NAME_ALPHABET = st.text(
    alphabet=st.characters(
        whitelist_categories=("Lu", "Ll", "Nd"), whitelist_characters="_"
    ),
    min_size=1,
    max_size=12,
).filter(lambda value: "=" not in value and value not in OUTBOUND_TLS_ENV_NAMES)


@given(
    host=st.dictionaries(_NAME_ALPHABET, st.text(max_size=8), max_size=8),
    inherit=st.sampled_from(list(EnvironmentInheritance)),
)
@settings(deadline=None, max_examples=100)
def test_a_composed_environment_never_carries_a_reserved_name(
    host: dict[str, str],
    inherit: EnvironmentInheritance,
) -> None:
    """No snapshot, whatever it holds, can hand a child a reserved name."""

    composed = compose_task_process_environment(
        snapshot=capture_host_execution_snapshot(host),
        policy=HostExecutionPolicy(inherit=inherit),
        runtime={},
    )

    assert not (set(composed) & (HOST_ONLY_ENVIRONMENT_NAMES))
    assert not (set(composed) & RUNTIME_OWNED_ENVIRONMENT_NAMES)


@given(
    host=st.dictionaries(_NAME_ALPHABET, st.text(max_size=8), max_size=8),
    runtime_value=st.text(max_size=8),
)
@settings(deadline=None, max_examples=100)
def test_the_runtime_layer_always_wins(
    host: dict[str, str],
    runtime_value: str,
) -> None:
    composed = compose_task_process_environment(
        snapshot=capture_host_execution_snapshot(host),
        policy=HostExecutionPolicy(),
        runtime={"PERDURA_RUNTIME_IDENTITY": runtime_value},
    )

    assert composed["PERDURA_RUNTIME_IDENTITY"] == runtime_value


def test_the_policy_validates_from_the_shape_an_operator_writes() -> None:
    """The configuration file carries this block; it has to parse as written."""

    runtime = RuntimeConfig.model_validate(
        {
            "step_execution": {"runtime_operation_timeout_seconds": 60},
            "security": {
                "host_execution": {
                    "inherit": "core",
                    "filters": [
                        {"pattern": "AWS_*", "action": "exclude"},
                        {"pattern": "AWS_REGION", "action": "include"},
                    ],
                    "set": [{"name": "EXAMPLE_FLAG", "value": "1"}],
                    "host_filesystem": "runtime_minimal",
                }
            },
        }
    )

    policy = runtime.security.host_execution
    assert policy.inherit is EnvironmentInheritance.CORE
    assert policy.host_filesystem is HostFilesystemMode.RUNTIME_MINIMAL
    assert [item.action for item in policy.filters] == [
        EnvironmentFilterAction.EXCLUDE,
        EnvironmentFilterAction.INCLUDE,
    ]
    assert policy.set == (EnvironmentValue(name="EXAMPLE_FLAG", value="1"),)


def test_an_unknown_host_execution_field_is_refused() -> None:
    with pytest.raises(ValidationError):
        RuntimeConfig.model_validate(
            {
                "step_execution": {"runtime_operation_timeout_seconds": 60},
                "security": {"host_execution": {"ignore_default_excludes": True}},
            }
        )
