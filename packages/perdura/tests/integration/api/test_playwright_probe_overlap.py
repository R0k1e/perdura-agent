"""Public readiness probes join one identity without blocking another."""

from __future__ import annotations

import subprocess
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.setup import playwright_runtime_probe as probes

pytestmark = pytest.mark.contract_family("public.api")


class _ProbeCancelled(BaseException):
    pass


@pytest.mark.parametrize("outcome", ["ok", "failed", "timeout", "cancelled"])
@pytest.mark.parametrize("same_identity", [False, True])
def test_inflight_probe_ownership_is_scoped_to_runtime_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path, same_identity: bool, outcome: str
) -> None:
    entered = threading.Event()
    release = threading.Event()
    joined = threading.Event()
    second_entered_identity = threading.Event()
    state = threading.local()
    launches: list[str] = []
    scenario = uuid4().hex
    monkeypatch.setenv("PLAYWRIGHT_TEST_SCENARIO", scenario)
    for name in ("one", "two"):
        executable = tmp_path / name / "chromium"
        executable.parent.mkdir()
        executable.write_bytes(name.encode())

    class ObservedFuture(Future):
        def result(self, timeout=None):
            if state.caller == "second":
                joined.set()
            return super().result(timeout=timeout)

    @contextmanager
    def installed_runtime():
        if state.caller == "second":
            second_entered_identity.set()
        yield SimpleNamespace(
            chromium=SimpleNamespace(
                executable_path=str(tmp_path / state.identity / "chromium")
            )
        )

    def launch(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        launches.append(state.caller)
        if state.caller == "first":
            entered.set()
            if not release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise RuntimeError("probe owner was not released")
        if outcome == "timeout":
            timeout = kwargs["timeout"]
            assert isinstance(timeout, float)
            raise subprocess.TimeoutExpired(args, timeout)
        if outcome == "cancelled":
            raise _ProbeCancelled()
        if outcome == "ok":
            result = probes.PlaywrightProbeResult(
                status=probes.PlaywrightProbeStatus.OK,
                package_version=probes.version("playwright"),
                executable_path=str(tmp_path / state.identity / "chromium"),
                reason=None,
            )
            return subprocess.CompletedProcess(args, 0, result.model_dump_json(), "")
        return subprocess.CompletedProcess(args, 1, "", "test runtime unavailable")

    def demand(
        caller: str, runtime_identity: str
    ) -> probes.PlaywrightProbeResult | subprocess.TimeoutExpired | _ProbeCancelled:
        state.caller = caller
        state.identity = runtime_identity
        try:
            return probes.SubprocessPlaywrightRuntimeProbe(reuse_success=True).probe()
        except (subprocess.TimeoutExpired, _ProbeCancelled) as error:
            return error

    def check_outcome(
        result: probes.PlaywrightProbeResult
        | subprocess.TimeoutExpired
        | _ProbeCancelled,
    ) -> None:
        # A probe child silent past the launch backstop fails the probe.
        if outcome in {"ok", "failed", "timeout"}:
            assert isinstance(result, probes.PlaywrightProbeResult)
            expected = (
                probes.PlaywrightProbeStatus.OK
                if outcome == "ok"
                else probes.PlaywrightProbeStatus.FAILED
            )
            assert result.status is expected
        else:
            assert isinstance(result, _ProbeCancelled)

    monkeypatch.setattr(probes, "sync_playwright", installed_runtime)
    monkeypatch.setattr(probes, "Future", ObservedFuture)
    monkeypatch.setattr(probes.subprocess, "run", launch)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(demand, "first", "one")
        try:
            assert entered.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS), (
                "first subprocess did not start"
            )
            second = workers.submit(demand, "second", "one" if same_identity else "two")
            assert second_entered_identity.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS), (
                "identity lookup was serialized"
            )
            if same_identity:
                assert joined.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS), (
                    "the joining caller could not inspect its attempt"
                )
            else:
                check_outcome(second.result(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS))
        finally:
            release.set()
        first_result = first.result(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        second_result = second.result(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    check_outcome(first_result)
    if same_identity:
        assert second_result is first_result
        assert launches == ["first"]
        check_outcome(demand("later", "one"))
        assert launches == (["first"] if outcome == "ok" else ["first", "later"])
    else:
        assert launches == ["first", "second"]
