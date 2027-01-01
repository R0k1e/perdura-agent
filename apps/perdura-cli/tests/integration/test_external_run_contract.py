"""W12 external-consumer contract: subprocess-level golden test.

Drives ``perdura run`` exactly as an external eval framework would — a
subprocess with no perdura imports on the consumer side — against a scripted
local OpenAI-compatible inference server. The golden test configures its
Instance through a `perdura provider set` process and reads the setting back.
Asserts the stdout JSON contract (the one result of the ended run),
then proves ``perdura start`` + ``perdura run --connect`` yields the identical
contract and that two workspaces under one kernel share no observable workdir
state.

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
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_context_completion,
)
from helpers.http_app import open_test_http_client
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ProviderRefusal,
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
    reserve_local_port,
    return_expression,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment
from perdura import __main__ as cli_entrypoint
from perdura.infra.persistence.context.layout import context_filesystem_roots
from perdura.infra.runtime.stop_budget import HOST_STOP_DEADLINE_SECONDS
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

# This test runs a real Step, which seeds a Run environment by rebuilding the
# `perdura` wheel -- and that build refuses without the Dashboard bundle the wheel
# force-includes. The dependency is declared rather than assumed present.
pytestmark = pytest.mark.usefixtures("dashboard_release_input")

# The locked stdout contract fields: the one result.
_CONTRACT_RESULT_KEYS = frozenset(
    {
        "context_id",
        "outcome",
        "answer",
        "error",
        "question",
        "remaining",
        "summary",
        "missing_delegates",
        "own_usage",
        "usage",
        "model_calls",
        "own_code_run_count",
        "code_run_count",
        "duration_ms",
        "active_duration_ms",
        "retry_count",
        "changed_files",
    }
)

# The scripted model reply: one code call that writes its report and returns.
_SCRIPTED_AGENT_CODE = execute_python_turn(
    "Returning the scripted answer.",
    "report = {'answer': 'hello'}\n" + written_report_return(),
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


def _assert_contract_payload(stdout: str) -> dict[str, object]:
    """The one result `perdura run` prints, parsed whole."""

    payload = json.loads(stdout)
    assert isinstance(payload, dict)
    assert set(payload) == _CONTRACT_RESULT_KEYS
    assert (payload["outcome"], payload["answer"]) == ("completed", "4"), payload
    assert payload["error"] is None
    assert payload["question"] is None
    assert payload["remaining"] == []
    return payload


async def _complete_one_run(store_root: Path, task: str) -> RunOutcome:
    async with open_test_http_client(store_root) as client:
        created = await client.contexts.create(
            ContextCreateRequest(
                instructions=task,
                spec=ContextCreateSpec(model_id="primary", mcp_servers=[]),
            ),
            idempotency_key=IdempotencyKey("reasoning-effort"),
        )
        assert isinstance(created, Success), created
        completed = await wait_for_context_completion(
            client, ContextId(str(created.unwrap().context_id))
        )
    assert isinstance(completed, Success), completed
    return completed.unwrap()


def test_a_configured_reasoning_effort_reaches_the_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The `provider set` round trip itself is a unit contract; this is the
    one real Run showing the effort a `provider set` process stored on the
    wire."""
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

        monkeypatch.setenv("OPENAI_API_KEY", env["OPENAI_API_KEY"])
        outcome = anyio.run(_complete_one_run, store_root, "return the string hello")
        assert outcome.status is RunOutcomeStatus.RETURNED, outcome.error
        assert any(
            body.get("reasoning_effort") == "high"
            or (
                isinstance(body.get("reasoning"), dict)
                and body["reasoning"].get("effort") == "high"
            )
            for body in inference.received_payloads
        ), inference.received_payloads


def test_provider_test_with_no_model_named_tests_the_configured_default(
    tmp_path: Path,
) -> None:
    env = _cli_env(tmp_path / "default-model-instance")
    with QueuedInferenceServer(("default ready",)) as inference:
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
                "--default",
            ],
            env=env,
        )
        assert configured.returncode == 0, configured.stderr[-4000:]
        tested = _run_cli(["provider", "test"], env=env)
        requests = inference.received_payloads

    assert tested.returncode == 0, tested.stdout + tested.stderr[-4000:]
    payload = json.loads(tested.stdout)
    assert payload["ok"] is True
    assert [request["model"] for request in requests] == ["gpt-5.4"]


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

    answer_return = execute_python_turn(
        "Sending the arithmetic answer.",
        "await me.dashboard.send('4')\n" + return_expression("None"),
    )
    with QueuedInferenceServer(
        (answer_return, answer_return, answer_return)
    ) as inference:
        # ── One-shot golden run: the result and Context mount. ──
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
        one_shot_result = _assert_contract_payload(completed.stdout)

        # External-consumer litmus: mounted bytes remain externally owned and
        # are never copied beneath the Run workdir.
        run_workdir = context_filesystem_roots(
            one_shot_store,
            ContextId(str(one_shot_result["context_id"])),
        ).workspace
        assert not (run_workdir / "marker.txt").exists()
        assert (seed_dir / "marker.txt").read_text(encoding="utf-8") == "seed marker\n"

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
            connected_result = _assert_contract_payload(connected.stdout)

            # Identical contract across transports: same field set; only the
            # created workspace's identities differ.
            assert set(connected_result.keys()) == set(one_shot_result.keys())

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
            second_result = _assert_contract_payload(second.stdout)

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


pytestmark = pytestmark
