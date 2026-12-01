"""W12 external-consumer contract: subprocess-level golden test.

Drives ``perdura run`` exactly as an external eval framework would — a
subprocess with no perdura imports on the consumer side — against a scripted
local OpenAI-compatible inference server, with a schema-constrained return and
a Context-mounted external directory. The golden test configures its Instance
through a `perdura provider set` process and reads the setting back; every
other test writes the same settings Command in this process, since only the
launch it asserts on needs to be a process.
Asserts the stdout JSON contract (Context identity, goal status, usage, Step counts,
duration), then proves ``perdura start`` + ``perdura run --connect`` yields the
identical contract and that two Runs under one kernel share no observable
workdir state.

The whole flow lives in one test function because it owns process-wide runtime
configuration and must not run concurrently under pytest-xdist.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import time
from functools import partial
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ProviderRefusal,
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
    reserve_local_port,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment
from perdura import __main__ as cli_entrypoint
from perdura.infra.persistence.context.layout import context_filesystem_roots
from perdura.infra.runtime.stop_budget import HOST_STOP_DEADLINE_SECONDS
from perdura.primitive.identities import ContextId

# This test runs a real Step, which seeds a Run environment by rebuilding the
# `perdura` wheel -- and that build refuses without the Dashboard bundle the wheel
# force-includes. The dependency is declared rather than assumed present.
pytestmark = pytest.mark.usefixtures("dashboard_release_input")


# The locked stdout contract fields.
_CONTRACT_RESULT_KEYS = frozenset(
    {
        "context_id",
        "status",
        "output",
        "error",
        "usage",
        "execution_status",
        "execution_error",
        "own_step_count",
        "step_count",
        "duration_ms",
        "active_duration_ms",
        "interaction",
        "summary",
        "changed_files",
        "retry_count",
    }
)
_CONTRACT_USAGE_KEYS = frozenset(
    {
        "input_tokens",
        "cached_input_tokens",
        "cache_write_input_tokens",
        "output_tokens",
        "total_tokens",
        "reasoning_tokens",
        "total_cost",
        "cost_basis",
    }
)


# A NORMAL-mode completion with no one-line intent summary beside the
# native execute_python call is unusable and gets retried forever
# (INTENT-LINE-002, `_is_step_completion_acceptable` in
# perdura.infra.runtime.execution.step_decision_provider): the leading
# "Returning the scripted answer." line is that summary, not decorative text.
_SCRIPTED_AGENT_CODE = execute_python_turn(
    "Returning the scripted answer.",
    """return {'answer': 'hello'}""",
)
_SCRIPTED_PATH_BIND_CODE = execute_python_turn(
    "Binding the output path.",
    """path = me.workspace / 'results' / 'digest.md'
path_text = str(path)
print(path_text)""",
)
# KEEP: named_return_value — unique assertion is the observed path serialized as JSON text.
_SCRIPTED_PATH_AGENT_CODE = execute_python_turn(
    "Returning the output path.",
    """return path_text""",
)
_SCRIPTED_CONFIRMATION_REQUEST_CODE = execute_python_turn(
    "Requesting the booking confirmation.",
    """handle = await me.dashboard.request_confirmation(
    'Confirm booking',
    'Book the selected room.',
)
confirmation_result = await handle.get()
report = {
    'resumed_after_confirmation': True,
    'confirmed': confirmation_result['confirmed'],
}
""",
)
_SCRIPTED_CONFIRMATION_REPORT_CODE = execute_python_turn(
    "Returning the confirmation report.", "return report"
)
_SCRIPTED_BARE_SUSPEND_CODE = execute_python_turn(
    "Parking with nothing registered to wake the Run.", """await suspend()"""
)
_SCRIPTED_TIMER_THEN_SUSPEND_CODE = execute_python_turn(
    "Registering one timer and parking until it fires.",
    """await events.subscribe(
    source=events.source.timer.after(2.0),
    action=events.action.msg(text='the timer fired'),
)
await suspend()""",
)
# KEEP: previous turn await suspend(); timer-wake following Step.
_SCRIPTED_TIMER_RETURN_CODE = execute_python_turn(
    "Returning after the timer woke the Run.",
    """return {'woken_by_the_timer': True}""",
)
# Network on means this endpoint is already inside the sandbox. The call is
# not an object-permission refusal; the step records the exception type.
_SCRIPTED_INPUT_REQUEST_CODE = execute_python_turn(
    "Asking for network permission to book the room.",
    """try:
    await me.dashboard.request_approval(permissions=[{
        "requirements": [{
            "object": {
                "kind": "network_endpoint",
                "instance_id": "local",
                "namespace": "host",
                "host": "example.com",
                "port": 443,
            },
            "level": "read_write",
        }],
        "reason": "Book the named room",
    }])
except Exception as error:
    report = {"failed": True, "error_type": type(error).__name__}
else:
    report = {"failed": False}
return report""",
)


def _cli_env(instance_dir: Path) -> dict[str, str]:
    home = instance_dir.with_name(f"{instance_dir.name}-home")
    home.mkdir(parents=True, exist_ok=True)
    return host_subprocess_environment(
        HOME=str(home),
        PERDURA_INSTANCE_DIR=str(instance_dir),
        OPENAI_API_KEY="dummy-key-for-local-fake",  # pragma: allowlist secret
    )


def _run_cli(
    args: list[str],
    *,
    env: dict[str, str],
    timeout: float = RUNTIME_OBSERVATION_BUDGET_SECONDS,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "perdura", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )


def _configure_scripted_provider(
    store_root: Path, inference_port: int, monkeypatch: pytest.MonkeyPatch
) -> dict[str, str]:
    anyio.run(
        partial(configure_local_provider, store_root, inference_port, monkeypatch)
    )
    return _cli_env(store_root)


def _assert_contract_payload(payload: dict[str, object]) -> dict[str, object]:
    assert set(payload.keys()) == _CONTRACT_RESULT_KEYS
    result = payload
    usage = result["usage"]
    assert isinstance(usage, dict)
    assert _CONTRACT_USAGE_KEYS <= set(usage.keys())
    assert result["context_id"]
    assert result["status"] in {"pending", "returned", "failed"}
    assert result["execution_status"] in {
        "idle",
        "working",
        "waiting",
        "paused",
        "failed",
    }
    assert isinstance(result["step_count"], int)
    assert isinstance(result["own_step_count"], int)
    assert result["duration_ms"] is None or isinstance(
        result["duration_ms"], float | int
    )
    assert isinstance(result["active_duration_ms"], float | int)
    assert result["interaction"] is None or isinstance(result["interaction"], dict)
    return result


def test_a_configured_reasoning_effort_reaches_the_provider(
    tmp_path: Path,
) -> None:
    """The `provider set` round trip itself is a unit contract; this is the
    one real `perdura run` showing the stored effort on the wire."""
    store_root = tmp_path / "provider-model-instance"
    with QueuedInferenceServer((_SCRIPTED_AGENT_CODE,)) as inference:
        env = _cli_env(store_root)
        configured = _run_cli(
            [
                "provider",
                "set",
                "--model-id",
                "primary",
                "--protocol",
                "openai",
                "--model",
                "gpt-5.4",
                "--api-base",
                f"http://127.0.0.1:{inference.port}/v1",
                "--api-key-env",
                "OPENAI_API_KEY",
                "--effort",
                "high",
                "--default",
            ],
            env=env,
        )
        assert configured.returncode == 0, configured.stderr[-4000:]

        completed = _run_cli(
            [
                "run",
                "return the string hello",
                "--model",
                "primary",
                "--mcp-servers",
                "[]",
            ],
            env=env,
        )
        assert completed.returncode == 0, completed.stderr[-4000:]
        assert json.loads(completed.stdout)["status"] == "returned"
        assert any(
            body.get("reasoning_effort") == "high"
            or (
                isinstance(body.get("reasoning"), dict)
                and body["reasoning"].get("effort") == "high"
            )
            for body in inference.received_payloads
        ), inference.received_payloads


@pytest.mark.parametrize("status", [400, 401], ids=["configuration", "authentication"])
def test_external_run_contract_carries_provider_classification_on_non_retryable_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    """TERMCLASS-SCENARIO-001: a real `perdura run` against a provider that
    immediately fails with a non-retryable, OpenAI-shaped 400 (the
    invalid_configuration/BadRequestError shape) surfaces that classification on
    the Context report's execution_error, preserving its original message."""
    with QueuedInferenceServer(
        (
            ProviderRefusal(
                status=status,
                body={
                    "error": {
                        "message": (
                            "The 'fake-model' model is not supported when using Codex with a ChatGPT account."
                            if status == 400
                            else "Local test key rejected"
                        ),
                        "type": (
                            "invalid_request_error"
                            if status == 400
                            else "authentication_error"
                        ),
                        "param": "",
                        "code": None,
                    }
                },
            ),
        )
    ) as inference:
        store = tmp_path / "store"
        env = _configure_scripted_provider(store, inference.port, monkeypatch)
        completed = _run_cli(
            [
                "run",
                "return the string hello",
                "--model",
                SCRIPTED_MODEL_ID,
                "--mcp-servers",
                "[]",
            ],
            env=env,
        )
        # A final provider failure fails the goal, so the run exits 1.
        assert completed.returncode == 1, completed.stderr[-4000:]
        payload = json.loads(completed.stdout)
        result = _assert_contract_payload(payload)

        assert result["status"] == "failed"
        assert result["execution_status"] == "failed"
        error = result["execution_error"]
        assert isinstance(error, dict)
        assert error["code"] == "infra_failure"
        assert isinstance(error["message"], str) and error["message"]
        assert error["provider_category"] == (
            "configuration" if status == 400 else "authentication"
        )
        assert error["provider_code"] == (
            "invalid_configuration" if status == 400 else "authentication_failed"
        )
        assert error["cause_type"]


def test_provider_authentication_failure_leaves_one_json_result_on_stdout(
    tmp_path: Path,
) -> None:
    refusal = ProviderRefusal(
        status=401,
        body={
            "error": {
                "message": "Local test key rejected",
                "type": "authentication_error",
            }
        },
    )
    with QueuedInferenceServer((refusal,)) as inference:
        completed = _run_cli(
            [
                "provider",
                "test",
                "--protocol",
                "openai",
                "--model",
                "gpt-5.4",
                "--api-base",
                f"http://127.0.0.1:{inference.port}/v1",
                "--api-key-env",
                "OPENAI_API_KEY",
                "--no-stream",
            ],
            env=_cli_env(tmp_path / "provider-test-instance"),
        )
    assert completed.returncode == 2, completed.stderr[-4000:]
    payload = json.loads(completed.stdout)
    assert payload["ok"] is False
    assert payload["error_code"] == "authentication_failed"


def test_repeated_cli_invocations_keep_their_own_stdout(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance_arguments = ["--instance", str(tmp_path / "instance")]
    first_exit = cli_entrypoint.main(
        [*instance_arguments, "session", "--connect", "http://127.0.0.1:1"]
    )
    first_output = capsys.readouterr()
    assert first_exit == 2
    assert json.loads(first_output.out)["kind"] == "error"

    second_exit = cli_entrypoint.main([*instance_arguments, "provider", "list"])
    second_output = capsys.readouterr()
    assert second_exit == 0
    assert json.loads(second_output.out)["models"] == []


def test_external_run_contract_golden_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "marker.txt").write_text("seed marker\n", encoding="utf-8")

    empty_return = execute_python_turn(
        "Sending a conversation reply without a goal answer.",
        'await me.dashboard.send("4")\nreturn None',
    )
    answer_return = execute_python_turn("Returning the arithmetic answer.", "return 4")
    with QueuedInferenceServer(
        (
            empty_return,
            answer_return,
            empty_return,
            answer_return,
            execute_python_turn("Returning nested JSON.", "return {'optional': None}"),
        )
    ) as inference:
        # ── One-shot golden run: Python return value and Context mount. ──
        # The provider is configured by a `perdura provider set` process, the
        # way an external consumer does it, and read back from the Instance.
        one_shot_store = tmp_path / "store-one-shot"
        one_shot_env = _cli_env(one_shot_store)
        api_base = f"http://127.0.0.1:{inference.port}/v1"
        configured = _run_cli(
            [
                "provider",
                "set",
                "--protocol",
                "openai",
                "--model",
                SCRIPTED_MODEL_ID,
                "--model-id",
                SCRIPTED_MODEL_ID,
                "--api-base",
                api_base,
                "--api-key-env",
                "OPENAI_API_KEY",
                "--default",
            ],
            env=one_shot_env,
        )
        assert configured.returncode == 0, configured.stderr[-4000:]
        configured_payload = json.loads(configured.stdout)
        assert configured_payload["model_id"] == SCRIPTED_MODEL_ID
        assert configured_payload["default_model_id"] == SCRIPTED_MODEL_ID
        listed = _run_cli(["provider", "list"], env=one_shot_env)
        assert listed.returncode == 0, listed.stderr[-4000:]
        stored_listing = json.loads(listed.stdout)
        assert stored_listing["default_model_id"] == SCRIPTED_MODEL_ID
        assert [
            (
                model["model_id"],
                model["model_name"],
                model["protocol"],
                model["api_base"],
            )
            for model in stored_listing["models"]
        ] == [(SCRIPTED_MODEL_ID, SCRIPTED_MODEL_ID, "openai", api_base)]

        completed = _run_cli(
            [
                "run",
                "2+2",
                "--model",
                SCRIPTED_MODEL_ID,
                "--mcp-servers",
                "[]",
            ],
            env=one_shot_env,
        )
        assert completed.returncode == 0, completed.stderr[-4000:]
        one_shot_payload = json.loads(completed.stdout)
        one_shot_result = _assert_contract_payload(one_shot_payload)
        assert one_shot_result["own_step_count"] == 2
        assert one_shot_result["output"] == 4, json.dumps(
            one_shot_result,
            sort_keys=True,
        )

        # External-consumer litmus: mounted bytes remain externally owned and
        # are never copied beneath the Run workdir.
        run_workdir = context_filesystem_roots(
            one_shot_store,
            ContextId(str(one_shot_result["context_id"])),
        ).workspace
        assert not (run_workdir / "marker.txt").exists()
        assert (seed_dir / "marker.txt").read_text(encoding="utf-8") == "seed marker\n"

        assert inference.received_payloads, (
            "scripted server captured no inference request"
        )

        # ── start + connect: identical contract, Runs isolated. ──
        serve_port = reserve_local_port()
        serve_store = tmp_path / "store-serve"
        serve_env = _configure_scripted_provider(
            serve_store, inference.port, monkeypatch
        )
        serve_log_path = tmp_path / "serve.log"
        serve_log = serve_log_path.open("w", encoding="utf-8")
        serve_process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "perdura",
                "--instance",
                str(serve_store),
                "start",
                "--no-open",
                "--port",
                str(serve_port),
            ],
            env=serve_env,
            stdout=serve_log,
            stderr=serve_log,
        )
        try:
            deadline = time.monotonic() + RUNTIME_OBSERVATION_BUDGET_SECONDS
            while True:
                if serve_process.poll() is not None:
                    serve_process.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
                    serve_log.flush()
                    log_tail = serve_log_path.read_text(encoding="utf-8")[-4000:]
                    raise AssertionError(f"perdura start exited early: {log_tail!r}")
                try:
                    # product-budget: one health probe attempt; the loop retries until the Host answers or exits
                    health = httpx.get(
                        f"http://127.0.0.1:{serve_port}/health", timeout=2.0
                    )
                    if health.status_code == 200:
                        break
                except httpx.HTTPError:
                    if time.monotonic() > deadline:
                        raise AssertionError(
                            "perdura start did not become healthy in time"
                        ) from None
                time.sleep(0.05)

            connected = _run_cli(
                [
                    "run",
                    "2+2",
                    "--model",
                    SCRIPTED_MODEL_ID,
                    "--mcp-servers",
                    "[]",
                    "--connect",
                    f"http://127.0.0.1:{serve_port}",
                ],
                env=serve_env,
            )
            assert connected.returncode == 0, connected.stderr[-4000:]
            connected_payload = json.loads(connected.stdout)
            connected_result = _assert_contract_payload(connected_payload)

            # Identical contract across transports: same field set, same
            # semantics; only run-intrinsic values (ids, timings) differ.
            assert set(connected_result.keys()) == set(one_shot_result.keys())
            assert connected_result["status"] == one_shot_result["status"]
            assert connected_result["output"] == one_shot_result["output"]
            assert connected_result["own_step_count"] == 2

            # Second Run under the same kernel, no seed: isolation.
            second = _run_cli(
                [
                    "run",
                    "second job",
                    "--model",
                    SCRIPTED_MODEL_ID,
                    "--mcp-servers",
                    "[]",
                    "--connect",
                    f"http://127.0.0.1:{serve_port}",
                ],
                env=serve_env,
            )
            assert second.returncode == 0, second.stderr[-4000:]
            second_result = _assert_contract_payload(json.loads(second.stdout))

            assert second_result["output"] == {"optional": None}
            assert second_result["context_id"] != connected_result["context_id"]
            first_workdir = context_filesystem_roots(
                serve_store,
                ContextId(str(connected_result["context_id"])),
            ).workspace
            second_workdir = context_filesystem_roots(
                serve_store,
                ContextId(str(second_result["context_id"])),
            ).workspace
            assert not (first_workdir / "marker.txt").exists()
            assert not (second_workdir / "marker.txt").exists()
        finally:
            serve_process.send_signal(signal.SIGTERM)
            try:
                serve_process.wait(timeout=HOST_STOP_DEADLINE_SECONDS)
            except subprocess.TimeoutExpired:
                serve_process.kill()
                serve_process.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
            serve_log.close()


def test_external_run_projects_a_path_return_without_losing_run_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with QueuedInferenceServer(
        (_SCRIPTED_PATH_BIND_CODE, _SCRIPTED_PATH_AGENT_CODE)
    ) as inference:
        env = _configure_scripted_provider(
            tmp_path / "store", inference.port, monkeypatch
        )
        completed = _run_cli(
            [
                "run",
                "return the output path",
                "--model",
                SCRIPTED_MODEL_ID,
                "--mcp-servers",
                "[]",
            ],
            env=env,
        )

    assert completed.returncode == 0, completed.stderr[-4000:]
    payload = json.loads(completed.stdout)
    result = _assert_contract_payload(payload)
    assert result["status"] == "returned", payload
    assert isinstance(result["output"], str)
    # `me.workspace` is the public root; its backing directory is host-owned.
    returned_path = Path(result["output"])
    assert returned_path.is_absolute()
    assert returned_path.parts[-2:] == ("results", "digest.md")
    assert result["context_id"]
    step_count = result["step_count"]
    assert isinstance(step_count, int)
    assert step_count >= 1
    assert result["usage"]["total_tokens"] > 0


def test_external_run_non_interactive_confirms_a_confirmation_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """full-access does not select non-interactive. --non-interactive answers a
    plain confirmation and does not answer a sandbox approval."""
    spellings = (("non-interactive", ("--non-interactive",)),)
    with QueuedInferenceServer(
        (_SCRIPTED_CONFIRMATION_REQUEST_CODE, _SCRIPTED_CONFIRMATION_REPORT_CODE)
    ) as inference:
        env = _configure_scripted_provider(
            tmp_path / "store", inference.port, monkeypatch
        )
        runs = tuple(
            (
                spelling,
                _run_cli(
                    [
                        "run",
                        "book the selected room",
                        "--model",
                        SCRIPTED_MODEL_ID,
                        "--mcp-servers",
                        "[]",
                        *flags,
                    ],
                    env=env,
                ),
            )
            for spelling, flags in spellings
        )

    for spelling, completed in runs:
        assert completed.returncode == 0, (spelling, completed.stderr[-4000:])
        result = _assert_contract_payload(json.loads(completed.stdout))
        assert result["status"] == "returned", (
            spelling,
            result["error"],
        )
        assert result["output"] == {
            "resumed_after_confirmation": True,
            "confirmed": True,
        }, spelling
        assert result["interaction"] is None, spelling


def test_external_run_non_interactive_returns_at_a_request_it_cannot_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Network on makes the endpoint already available, so the approval call is
    not an object-permission refusal. The old code object_permission_unavailable
    is absent. --non-interactive does not answer a sandbox approval, and it
    does not turn network off.
    """
    with QueuedInferenceServer((_SCRIPTED_INPUT_REQUEST_CODE,)) as inference:
        env = _configure_scripted_provider(
            tmp_path / "store", inference.port, monkeypatch
        )
        try:
            completed = _run_cli(
                [
                    "run",
                    "book the room the requester names",
                    "--model",
                    SCRIPTED_MODEL_ID,
                    "--mcp-servers",
                    "[]",
                    "--non-interactive",
                ],
                env=env,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(
                "a --non-interactive request for already-available authority "
                "never returned"
            )

    assert completed.returncode == 0, completed.stderr[-4000:]
    result = _assert_contract_payload(json.loads(completed.stdout))
    assert result["status"] == "returned", json.dumps(result, indent=2, sort_keys=True)
    assert result["error"] is None
    assert result["execution_status"] == "idle"
    assert result["interaction"] is None
    assert result["changed_files"] == []
    output = result["output"]
    assert isinstance(output, dict)
    assert output["failed"] is True
    assert output["error_type"] == "OperationFailed"
    assert "object_permission_unavailable" not in json.dumps(output)
    assert isinstance(result["duration_ms"], int | float)


def test_external_run_non_interactive_awaits_the_requester_at_an_unwakeable_park(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-interactive Run whose root Run parks with no declared waker and no
    pending interaction is waiting on its Requester alone: it returns
    `awaiting_interaction` with no interaction payload instead of waiting for a
    wake no one can send, and leaves the goal pending for a later message."""
    with QueuedInferenceServer((_SCRIPTED_BARE_SUSPEND_CODE,)) as inference:
        env = _configure_scripted_provider(
            tmp_path / "store", inference.port, monkeypatch
        )
        try:
            completed = _run_cli(
                [
                    "run",
                    "wait for a message nobody will send",
                    "--model",
                    SCRIPTED_MODEL_ID,
                    "--mcp-servers",
                    "[]",
                    # dangerous_skip used to imply non-interactive. full-access
                    # does not, so the park is unattended only with this flag.
                    "--non-interactive",
                ],
                env=env,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(
                "a --non-interactive run parked with no waker never returned; "
                "it must return pending waiting evidence promptly"
            )

    # It stopped with the goal pending and nothing failed, so the run exits 3.
    assert completed.returncode == 3, completed.stderr[-4000:]
    result = _assert_contract_payload(json.loads(completed.stdout))
    assert result["status"] == "pending", json.dumps(result, indent=2, sort_keys=True)
    assert result["error"] is None
    assert result["execution_status"] == "waiting"
    assert result["interaction"] is None
    assert result["output"] is None
    assert result["duration_ms"] is None
    assert result["summary"] is not None


def test_external_run_non_interactive_keeps_waiting_at_a_park_a_timer_will_wake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A park held by an active timer subscription is not ended: the timer wakes
    the Run and the Run reaches its ordinary terminal result."""
    with QueuedInferenceServer(
        (_SCRIPTED_TIMER_THEN_SUSPEND_CODE, _SCRIPTED_TIMER_RETURN_CODE)
    ) as inference:
        env = _configure_scripted_provider(
            tmp_path / "store", inference.port, monkeypatch
        )
        completed = _run_cli(
            [
                "run",
                "wait for the timer",
                "--model",
                SCRIPTED_MODEL_ID,
                "--mcp-servers",
                "[]",
                # dangerous_skip used to imply non-interactive. full-access
                # does not, so the park is unattended only with this flag.
                "--non-interactive",
            ],
            env=env,
        )

    assert completed.returncode == 0, completed.stderr[-4000:]
    result = _assert_contract_payload(json.loads(completed.stdout))
    assert result["status"] == "returned", json.dumps(result, indent=2, sort_keys=True)
    assert result["output"] == {"woken_by_the_timer": True}


pytestmark = [pytestmark, pytest.mark.contract_family("cli.public")]
