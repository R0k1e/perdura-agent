from __future__ import annotations

import faulthandler
import math
import sys
from contextlib import closing, nullcontext
from pathlib import Path
from threading import Event

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from perdura.abi.runtime_diagnostics import (
    RUNTIME_DIAGNOSTIC_SUMMARY_MAX_CHARS,
    RuntimeDiagnosticCode,
)
from perdura.infra.diagnostics.loop_watchdog import (
    LoopWatchdog,
    install_faulthandler,
)
from perdura.infra.telemetry.runtime_diagnostics import SQLiteRuntimeDiagnosticStore
from perdura.kernel.context.loop_attribution import loop_work_of
from perdura.primitive.identities import ContextId


def _watchdog(*, stall: float = 0.05) -> LoopWatchdog:
    return LoopWatchdog(location="test", stall_seconds=stall)


def test_rejects_non_finite_or_non_positive_threshold() -> None:
    with pytest.raises(ValueError):
        LoopWatchdog(location="test", stall_seconds=0)
    with pytest.raises(ValueError):
        LoopWatchdog(location="test", stall_seconds=math.nan)
    with pytest.raises(ValueError):
        LoopWatchdog(location="test", stall_seconds=math.inf)
    with pytest.raises(ValueError):
        LoopWatchdog(location=" ", stall_seconds=1)


def test_start_and_stop_before_first_heartbeat_are_bounded() -> None:
    watchdog = _watchdog()
    watchdog.start()
    watchdog.stop()


def test_first_heartbeat_arms_the_running_monitor() -> None:
    watchdog = _watchdog()
    watchdog.start()
    assert watchdog.beat() is True
    watchdog.stop()


def test_restart_requires_a_new_first_heartbeat() -> None:
    watchdog = _watchdog()
    watchdog.start()
    watchdog.stop()
    watchdog.start()
    assert watchdog.beat() is True
    watchdog.stop()


def test_heartbeat_after_stop_is_rejected() -> None:
    watchdog = _watchdog()
    watchdog.start()
    watchdog.stop()
    assert watchdog.beat() is False


def test_from_environment_reads_threshold_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERDURA_LOOP_WATCHDOG_STALL_SECONDS", "12.5")
    watchdog = LoopWatchdog.from_environment(location="host")
    watchdog.start()
    try:
        assert watchdog.beat() is True
    finally:
        watchdog.stop()


def test_from_environment_rejects_invalid_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERDURA_LOOP_WATCHDOG_STALL_SECONDS", "-1")
    with pytest.raises(ValueError):
        LoopWatchdog.from_environment(location="host")

    monkeypatch.setenv("PERDURA_LOOP_WATCHDOG_STALL_SECONDS", "nan")
    with pytest.raises(ValueError):
        LoopWatchdog.from_environment(location="host")


def test_install_faulthandler_enables_dumps() -> None:
    install_faulthandler()
    assert faulthandler.is_enabled()


def test_install_faulthandler_is_a_noop_without_a_real_descriptor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _NoFileno:
        def fileno(self) -> int:
            raise OSError("no descriptor")

    monkeypatch.setattr(sys, "__stderr__", _NoFileno())
    # Must degrade gracefully — the in-process CLI entry runs under Python-level
    # stderr capture, where faulthandler.register would otherwise raise.
    install_faulthandler()


def test_stalled_thread_stack_is_written_to_log_and_diagnostics(tmp_path: Path) -> None:
    log_path = tmp_path / "host.log"
    logged = Event()

    def blocked_host_call() -> bool:
        return logged.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)

    log_sink = logger.add(log_path, format="{message}", level="ERROR")
    notification = logger.add(
        lambda message: logged.set(),
        level="ERROR",
        filter=lambda record: record["name"] == LoopWatchdog.__module__,
    )
    try:
        with closing(
            SQLiteRuntimeDiagnosticStore(
                tmp_path / "runtime-diagnostics.db", retention_max_records=5
            )
        ) as diagnostics:
            watchdog = LoopWatchdog(
                location="test", stall_seconds=1.0, diagnostic_sink=diagnostics
            )
            watchdog.start()
            try:
                assert watchdog.beat()
                assert blocked_host_call()
            finally:
                watchdog.stop()
            records = diagnostics.list_records()
    finally:
        logger.remove(notification)
        logger.remove(log_sink)

    (record,) = records
    assert record.code is RuntimeDiagnosticCode.HOST_HEARTBEAT_OVERDUE
    assert blocked_host_call.__name__ in record.summary
    assert len(record.summary) <= RUNTIME_DIAGNOSTIC_SUMMARY_MAX_CHARS
    logged_text = log_path.read_text(encoding="utf-8")
    assert blocked_host_call.__name__ in logged_text
    assert len(logged_text) <= 33_000


def _fields(message: str) -> dict[str, str]:
    head = message.split("\n", 1)[0]
    return dict(
        item.split("=", 1) for item in head.replace(";", " ").split() if "=" in item
    )


def _stall(context_id: ContextId | None) -> dict[str, dict[str, str]]:
    """Hold the loop past the threshold, beat again, and return what was logged."""

    stall_seconds = 0.2
    records: dict[str, dict[str, str]] = {}
    overdue = Event()
    recovered = Event()

    def collect(message) -> None:
        text = message.record["message"]
        if "heartbeat deadline missed;" in text:
            records["overdue"] = _fields(text)
            overdue.set()
        elif "heartbeat recovered;" in text:
            records["recovered"] = _fields(text)
            recovered.set()

    async def stall_the_loop() -> None:
        watchdog = LoopWatchdog(location="test", stall_seconds=stall_seconds)
        watchdog.start()
        try:
            assert watchdog.beat()
            with nullcontext() if context_id is None else loop_work_of(context_id):
                assert overdue.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
            assert watchdog.beat()
            assert await anyio.to_thread.run_sync(
                recovered.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        finally:
            watchdog.stop()

    sink = logger.add(
        collect,
        level="WARNING",
        filter=lambda record: record["name"] == LoopWatchdog.__module__,
    )
    try:
        anyio.run(stall_the_loop)
    finally:
        logger.remove(sink)
    assert float(records["recovered"]["stalled_seconds"]) >= stall_seconds
    return records


def test_a_recovered_stall_states_how_long_the_loop_was_held() -> None:
    records = _stall(None)

    assert float(records["recovered"]["stalled_seconds"]) >= float(
        records["overdue"]["lag_seconds"]
    )
    assert "context_id" not in records["overdue"]
    assert "context_id" not in records["recovered"]


def test_a_stall_names_the_context_whose_work_holds_the_loop() -> None:
    records = _stall(ContextId("context-held"))

    assert records["overdue"]["context_id"] == "context-held"
    assert records["recovered"]["context_id"] == "context-held"
