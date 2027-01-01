from __future__ import annotations

import logging
import os
from pathlib import Path
from zipfile import ZipFile

import anyio
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from loguru import logger
from opentelemetry import trace
from opentelemetry.trace import (
    NonRecordingSpan,
    SpanContext,
    TraceFlags,
    TraceState,
    use_span,
)
from perdura.cli.composition.startup import apply_debug_env
from perdura.cli.process_logging import (
    HOST_LOG_RELATIVE_PATH,
    HostProcessLoggingPolicy,
    configure_process_logging,
)
from perdura.infra.diagnostics.bundle import (
    build_diagnostic_bundle,
    write_diagnostic_bundle,
)
from perdura.infra.runtime.sandbox.process_ipc import stderr_logger
from perdura.primitive.identities import ContextId, RunId
from perdura.primitive.logging import LogLevel, severity_rank

from packages.perdura.tests.unit.host.diagnostics.diagnostic_bundle_fixtures import (
    seed_message_log,
)


class _SandboxStderr:
    def __init__(self, lines: tuple[bytes, ...]) -> None:
        self._lines = iter((*lines, b""))

    async def readline(self) -> bytes:
        return next(self._lines)


class _SandboxBootstrap:
    def __init__(self, stderr: _SandboxStderr) -> None:
        self.stderr = stderr


class _SandboxProcessProbe:
    def __init__(self, *, run_id: str, pid: int, lines: tuple[bytes, ...]) -> None:
        self._bootstrap = _SandboxBootstrap(_SandboxStderr(lines))
        self._stderr_lines: list[str] = []
        self._runtime_identity = "context-3:" + run_id + ":1"
        self._context_id = ContextId("context-3")
        self._run_id = RunId(run_id)
        self.pid = pid


def test_cli_process_logging_uses_default_level_for_invalid_configuration(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PERDURA_LOG_LEVEL", "invalid-level")

    configure_process_logging()
    capfd.readouterr()
    logger.debug("cli-default-debug-probe")
    logger.info("cli-default-info-probe")
    captured = capfd.readouterr()

    assert "cli-default-info-probe" in captured.err


def test_debug_flag_projects_onto_the_one_process_log_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PERDURA_LOG_LEVEL", raising=False)

    apply_debug_env(True)

    assert os.environ["PERDURA_LOG_LEVEL"] == LogLevel.DEBUG


def test_absent_debug_flag_preserves_the_configured_log_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERDURA_LOG_LEVEL", "WARNING")

    apply_debug_env(False)

    assert os.environ["PERDURA_LOG_LEVEL"] == LogLevel.WARNING


@pytest.mark.parametrize("debug", [True, False])
def test_startup_sequence_admits_product_debug_only_under_the_flag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    debug: bool,
) -> None:
    monkeypatch.delenv("PERDURA_LOG_LEVEL", raising=False)

    # The exact pair of calls the start command performs, in order.
    apply_debug_env(debug)
    configure_process_logging(instance_dir=tmp_path)

    logger.debug("startup-product-debug")
    logger.info("startup-product-info")
    logging.getLogger("aiosqlite").debug("startup-dependency-debug")
    logger.complete()

    persisted = (tmp_path / HOST_LOG_RELATIVE_PATH).read_text(encoding="utf-8")
    assert ("startup-product-debug" in persisted) is debug
    assert "startup-product-info" in persisted


def test_configured_debug_level_admits_product_debug_records(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PERDURA_LOG_LEVEL", "DEBUG")

    configure_process_logging()
    capfd.readouterr()
    logger.debug("cli-debug-probe")

    assert "cli-debug-probe" in capfd.readouterr().err


def test_dependency_debug_flood_never_reaches_the_host_log(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PERDURA_LOG_LEVEL", "DEBUG")
    configure_process_logging(instance_dir=tmp_path)
    capfd.readouterr()
    dependency = logging.getLogger("aiosqlite")

    for sequence in range(50):
        dependency.debug("executing dependency-flood-probe-%s", sequence)
    logger.debug("product-debug-probe")
    logger.complete()

    persisted = (tmp_path / HOST_LOG_RELATIVE_PATH).read_text(encoding="utf-8")
    assert dependency.isEnabledFor(logging.DEBUG) is False
    assert "product-debug-probe" in persisted


def test_dependency_failure_is_admitted_with_its_real_source(
    tmp_path: Path,
) -> None:
    configure_process_logging(instance_dir=tmp_path)

    logging.getLogger("aiosqlite").warning("dependency-warning-probe")
    logger.complete()

    persisted = (tmp_path / HOST_LOG_RELATIVE_PATH).read_text(encoding="utf-8")
    admitted = next(
        line for line in persisted.splitlines() if "dependency-warning-probe" in line
    )
    assert "aiosqlite:" in admitted


def test_native_and_intercepted_records_both_carry_a_true_source(
    tmp_path: Path,
) -> None:
    configure_process_logging(instance_dir=tmp_path)

    logger.error("native-source-probe")
    logging.getLogger("uvicorn.error").error("intercepted-source-probe")
    logger.complete()

    persisted = (tmp_path / HOST_LOG_RELATIVE_PATH).read_text(encoding="utf-8")
    native = next(
        line for line in persisted.splitlines() if "native-source-probe" in line
    )
    intercepted = next(
        line for line in persisted.splitlines() if "intercepted-source-probe" in line
    )
    assert (
        f"{__name__}:test_native_and_intercepted_records_both_carry_a_true_source:"
        in native
    )
    assert "uvicorn.error:" in intercepted


@settings(
    suppress_health_check=[HealthCheck.function_scoped_fixture],
    max_examples=60,
)
@given(
    app_level=st.sampled_from(tuple(LogLevel)),
    dependency_level=st.sampled_from(tuple(LogLevel)),
    record_level=st.sampled_from(tuple(LogLevel)),
    from_product=st.booleans(),
)
def test_admission_is_decided_by_the_floor_owning_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    app_level: LogLevel,
    dependency_level: LogLevel,
    record_level: LogLevel,
    from_product: bool,
) -> None:
    monkeypatch.setenv("PERDURA_LOG_LEVEL", app_level.value)
    configure_process_logging(
        policy=HostProcessLoggingPolicy(dependency_level=dependency_level)
    )
    capfd.readouterr()
    probe = "namespace-admission-probe"

    if from_product:
        logger.log(record_level.value, probe)
        floor = app_level
    else:
        logging.getLogger("aiosqlite").log(severity_rank(record_level), probe)
        floor = dependency_level

    admitted = probe in capfd.readouterr().err
    assert admitted is (severity_rank(record_level) >= severity_rank(floor))


def test_dependency_floor_is_configurable_without_a_per_logger_exception(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("PERDURA_LOG_LEVEL", "DEBUG")
    configure_process_logging(
        instance_dir=tmp_path,
        policy=HostProcessLoggingPolicy(dependency_level=LogLevel.INFO),
    )

    logging.getLogger("aiosqlite").info("dependency-info-probe")
    logging.getLogger("aiosqlite").debug("dependency-debug-probe")
    logger.complete()

    persisted = (tmp_path / HOST_LOG_RELATIVE_PATH).read_text(encoding="utf-8")
    assert "dependency-info-probe" in persisted


def test_process_logging_persists_loguru_and_standard_traceback(
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    configure_process_logging(
        instance_dir=tmp_path,
        policy=HostProcessLoggingPolicy(
            rotation="1 MB",
            retention=2,
            compression="zip",
        ),
    )
    capfd.readouterr()
    logger.info("persistent-loguru-probe")
    try:
        raise RuntimeError("persistent-standard-traceback")
    except RuntimeError:
        logging.getLogger("uvicorn.error").exception("asgi-probe")
    logger.complete()

    captured = capfd.readouterr()
    persisted = (tmp_path / HOST_LOG_RELATIVE_PATH).read_text(encoding="utf-8")
    assert "persistent-loguru-probe" in captured.err
    assert "persistent-loguru-probe" in persisted
    assert "asgi-probe" in persisted
    assert "RuntimeError: persistent-standard-traceback" in persisted


def test_process_logging_rotation_and_retention_are_bounded(tmp_path: Path) -> None:
    policy = HostProcessLoggingPolicy(
        rotation="700 KB",
        retention=2,
        compression="zip",
    )
    configure_process_logging(instance_dir=tmp_path, policy=policy)

    payload = "rotation-probe-" + ("x" * 600_000)
    for sequence in range(4):
        logger.info("{} sequence={}", payload, sequence)
    logger.complete()

    log_dir = (tmp_path / HOST_LOG_RELATIVE_PATH).parent
    rotated = tuple(log_dir.glob("host.*.log.zip"))
    assert (tmp_path / HOST_LOG_RELATIVE_PATH).is_file()
    assert 1 <= len(rotated) <= policy.retention


def test_process_logging_sanitizes_protocol_secrets_in_message_and_traceback(
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    configure_process_logging(instance_dir=tmp_path)
    capfd.readouterr()
    signed_url = (
        "wss://example.test/connect?access_key=sentinel-access&ticket=sentinel-ticket"
    )
    try:
        raise RuntimeError(
            f"{signed_url}\nAuthorization: Bearer sentinel-authorization"
        )
    except RuntimeError:
        logging.getLogger("uvicorn.error").exception(
            "websocket failed url=%s Cookie: session=sentinel-cookie",
            signed_url,
        )
    logger.complete()

    stderr = capfd.readouterr().err
    persisted = (tmp_path / HOST_LOG_RELATIVE_PATH).read_text(encoding="utf-8")
    for output in (stderr, persisted):
        assert "RuntimeError" in output
        assert "websocket failed" in output
        _value_to_redact_1 = "sentinel-access"
        assert _value_to_redact_1 not in output
        _value_to_redact_2 = "sentinel-ticket"
        assert _value_to_redact_2 not in output
        _value_to_redact_3 = "sentinel-authorization"
        assert _value_to_redact_3 not in output
        _value_to_redact_4 = "sentinel-cookie"
        assert _value_to_redact_4 not in output


def test_process_logging_persists_canonical_correlation_fields(
    tmp_path: Path,
) -> None:
    configure_process_logging(instance_dir=tmp_path)
    span = NonRecordingSpan(
        SpanContext(
            trace_id=int("1234567890abcdef1234567890abcdef", 16),
            span_id=int("1234567890abcdef", 16),
            is_remote=False,
            trace_flags=TraceFlags(TraceFlags.SAMPLED),
            trace_state=TraceState(),
        )
    )

    with use_span(span, end_on_exit=False):
        with logger.contextualize(
            request_id="request-17",
            context_id="context-3",
            run_id="run-5",
            step_id="step-2",
            operation_id="operation-8",
        ):
            logger.error("sandbox failed")
    logger.complete()

    persisted = (tmp_path / HOST_LOG_RELATIVE_PATH).read_text(encoding="utf-8")
    assert "request_id=request-17" in persisted
    assert "trace_id=1234567890abcdef1234567890abcdef" in persisted
    assert "span_id=1234567890abcdef" in persisted
    assert "context_id=context-3" in persisted
    assert "run_id=run-5" in persisted
    assert "step_id=step-2" in persisted
    assert "operation_id=operation-8" in persisted
    assert "process_id=" in persisted
    assert "sandbox failed" in persisted


def test_process_logging_uses_one_absent_identity_representation(
    tmp_path: Path,
) -> None:
    configure_process_logging(instance_dir=tmp_path)

    logger.info("startup without correlation")
    logger.complete()

    persisted = (tmp_path / HOST_LOG_RELATIVE_PATH).read_text(encoding="utf-8")
    for field in (
        "request_id",
        "trace_id",
        "span_id",
        "context_id",
        "run_id",
        "step_id",
        "operation_id",
    ):
        assert f"{field}=-" in persisted
    assert trace.get_current_span().get_span_context().is_valid is False


def test_real_owner_log_flows_through_every_compact_diagnosis_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "diagnosis-penetration-secret"  # pragma: allowlist secret
    monkeypatch.setenv("PERDURA_DIAG_SECRET_TOKEN", secret)
    configure_process_logging(
        instance_dir=tmp_path,
        policy=HostProcessLoggingPolicy(
            rotation="1 KB",
            retention=2,
            compression="zip",
        ),
    )
    seed_message_log(tmp_path, context_id="context-3", run_id="run-5")
    seed_message_log(tmp_path, context_id="context-other", run_id="run-other")
    span = NonRecordingSpan(
        SpanContext(
            trace_id=int("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", 16),
            span_id=int("bbbbbbbbbbbbbbbb", 16),
            is_remote=False,
            trace_flags=TraceFlags(TraceFlags.SAMPLED),
            trace_state=TraceState(),
        )
    )
    with use_span(span, end_on_exit=False):
        with logger.contextualize(
            request_id="request-17",
            context_id="context-3",
            run_id="run-5",
            step_id="step-2",
            operation_id="operation-8",
        ):
            logger.info("rotation prelude {}", "x" * 2_000)
            process = _SandboxProcessProbe(
                run_id="run-5",
                pid=4312,
                lines=(
                    b"RuntimeError: sandbox failed\n",
                    f"credential={secret}\n".encode(),
                ),
            )
            anyio.run(stderr_logger, process)
    logger.complete()
    assert process._stderr_lines == [
        "RuntimeError: sandbox failed",
        f"credential={secret}",
    ]
    log_dir = (tmp_path / HOST_LOG_RELATIVE_PATH).parent
    assert tuple(log_dir.glob("host.*.log.zip"))

    selections = (
        ("global", None, None),
        ("context", "context-3", None),
        ("run", "context-3", "run-5"),
    )
    exported_logs: list[str] = []
    for name, context_id, run_id in selections:
        output = tmp_path / f"{name}.zip"
        write_diagnostic_bundle(
            build_diagnostic_bundle(
                store_root=tmp_path,
                context_id=context_id,
                run_id=run_id,
            ),
            output,
        )
        with ZipFile(output) as archive:
            assert set(archive.namelist()) == {
                "host.log",
                "manifest.json",
                "messages.jsonl",
                "runtime-evidence.json",
            }
            exported_logs.append(archive.read("host.log").decode("utf-8"))

    assert exported_logs[0] == exported_logs[1] == exported_logs[2]
    exported_log = exported_logs[2]
    for expected in (
        "request_id=request-17",
        "trace_id=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "span_id=bbbbbbbbbbbbbbbb",
        "context_id=context-3",
        "run_id=run-5",
        "step_id=step-2",
        "operation_id=operation-8",
        "sandbox_pid=4312",
        "RuntimeError: sandbox failed",
    ):
        assert expected in exported_log
    assert secret not in exported_log


def test_the_console_omits_empty_correlation_fields_and_the_log_file_keeps_them(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    configure_process_logging(instance_dir=tmp_path)
    capfd.readouterr()

    logger.info("plain line")
    with logger.contextualize(context_id="context-3"):
        logger.info("scoped line")
    logger.complete()

    console = capfd.readouterr().err
    persisted = (tmp_path / HOST_LOG_RELATIVE_PATH).read_text(encoding="utf-8")
    assert "=-" not in console
    assert "context_id=context-3" in console
    assert "process_id=" in console
    assert "request_id=-" in persisted
    assert "run_id=-" in persisted
