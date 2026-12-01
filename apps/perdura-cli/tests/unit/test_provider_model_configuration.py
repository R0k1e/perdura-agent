"""`perdura provider set` and `perdura provider list` as one settings round trip.

Each command runs through the CLI entry point in this process against a
temporary Instance; nothing here starts a Host. Whether a configured setting
reaches the provider on the wire is shown by a real `perdura run` in the
external-run integration contract.
"""

from __future__ import annotations

import json
from functools import partial
from pathlib import Path

import anyio
import pytest
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ScriptedModel,
    configure_local_provider,
    reserve_local_port,
)
from perdura import __main__ as cli_entrypoint
from perdura.abi.plugin.provider import ReasoningEffort

_API_KEY_ENV = "OPENAI_API_KEY"  # pragma: allowlist secret
_API_KEY = "provider-model-configuration-key"  # pragma: allowlist secret


def _provider_list_stdout(
    instance_root: Path, capsys: pytest.CaptureFixture[str]
) -> str:
    capsys.readouterr()
    exit_code = cli_entrypoint.main(
        ["--instance", str(instance_root), "provider", "list"]
    )
    captured = capsys.readouterr()
    assert exit_code == 0, captured.out
    return captured.out


def _provider_set(
    instance_root: Path,
    arguments: list[str],
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, str]:
    capsys.readouterr()
    exit_code = cli_entrypoint.main(
        ["--instance", str(instance_root), "provider", "set", *arguments]
    )
    return exit_code, capsys.readouterr().out


def test_provider_set_and_list_round_trip_the_complete_model_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance_root = tmp_path / "provider-model-instance"
    api_base = f"http://127.0.0.1:{reserve_local_port()}/v1"
    monkeypatch.setenv(_API_KEY_ENV, _API_KEY)

    exit_code, stdout = _provider_set(
        instance_root,
        [
            "--model-id",
            "primary",
            "--protocol",
            "openai",
            "--model",
            "gpt-5.4",
            "--api-base",
            api_base,
            "--api-key-env",
            _API_KEY_ENV,
            "--effort",
            "high",
            "--context-window",
            "400000",
            "--input-price-per-1m",
            "2.5",
            "--output-price-per-1m",
            "15",
            "--stream",
            "--args",
            '{"max_tokens":8192}',
            "--default",
        ],
        capsys,
    )
    assert exit_code == 0, stdout

    listed = _provider_list_stdout(instance_root, capsys)
    listing = json.loads(listed)
    assert listing["default_model_id"] == "primary"
    assert listing["models"] == [
        {
            "model_id": "primary",
            "model_name": "gpt-5.4",
            "protocol": "openai",
            "api_base": api_base,
            "api_key_ref": "PERDURA_MODEL_PRIMARY_API_KEY",  # pragma: allowlist secret
            "stream": True,
            "context_window": 400000,
            "input_price_per_1m": 2.5,
            "output_price_per_1m": 15.0,
            "args": {"max_tokens": 8192},
            "reasoning_effort": "high",
            "supports_image_input": None,
            "supports_pdf_input": None,
            "supports_audio_input": None,
            "supports_video_input": None,
        }
    ]
    api_key_must_stay_out_of_the_listing = _API_KEY
    assert api_key_must_stay_out_of_the_listing not in listed


def test_provider_set_rejects_an_invalid_model_entry_with_exit_code_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance_root = tmp_path / "invalid-provider-model-instance"
    monkeypatch.setenv(_API_KEY_ENV, _API_KEY)
    exit_code, stdout = _provider_set(
        instance_root,
        [
            "--model-id",
            "primary",
            "--protocol",
            "openai",
            "--model",
            "gpt-5.4",
            "--api-base",
            f"http://127.0.0.1:{reserve_local_port()}/v1",
            "--api-key-env",
            _API_KEY_ENV,
            "--default",
        ],
        capsys,
    )
    assert exit_code == 0, stdout

    invalid_arguments = (
        ["--model-id", "primary", "--effort", "turbo"],
        ["--model-id", "missing-provider", "--model", "gpt-5.4"],
        ["--model-id", "missing-model", "--protocol", "openai"],
        [
            "--model-id",
            "missing-credential",
            "--protocol",
            "openai",
            "--model",
            "gpt-5.4",
        ],
        ["--model-id", "primary", "--protocol", "nvidia"],
        ["--model-id", "primary", "--context-window", "-1"],
        ["--model-id", "primary", "--input-price-per-1m", "-0.1"],
    )
    rejections = tuple(
        _provider_set(instance_root, arguments, capsys)
        for arguments in invalid_arguments
    )
    for arguments, (rejected_exit_code, rejected_stdout) in zip(
        invalid_arguments, rejections, strict=True
    ):
        assert rejected_exit_code == 2, (arguments, rejected_stdout)

    # An unknown effort is refused naming every effort the option accepts.
    effort_rejection = json.loads(rejections[0][1])
    assert effort_rejection["error"] == "PROVIDER_SETUP_ERROR"
    unnamed_efforts = tuple(
        effort.value
        for effort in ReasoningEffort
        if effort.value not in effort_rejection["message"]
    )
    assert unnamed_efforts == ()

    unchanged_listing = json.loads(_provider_list_stdout(instance_root, capsys))
    assert len(unchanged_listing["models"]) == 1


@pytest.mark.parametrize("stream", [None, True, False])
def test_configure_local_provider_writes_what_provider_set_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stream: bool | None,
) -> None:
    """The in-process scripted-provider setup is the `provider set` Command.

    Both Instances are read back through `provider list`, so the comparison
    covers what a later `perdura run` resolves, not how either side wrote it.
    The command is given the endpoint the helper addresses for this `stream`.
    """
    inference_port = reserve_local_port()
    api_base = ScriptedModel(stream=stream).entry(inference_port).api_base
    helper_instance = tmp_path / "helper-instance"
    command_instance = tmp_path / "command-instance"

    anyio.run(
        partial(
            configure_local_provider,
            helper_instance,
            inference_port,
            monkeypatch,
            stream=stream,
        )
    )
    exit_code, stdout = _provider_set(
        command_instance,
        [
            "--protocol",
            "openai",
            "--model",
            SCRIPTED_MODEL_ID,
            "--model-id",
            SCRIPTED_MODEL_ID,
            "--api-base",
            api_base,
            "--api-key-env",
            _API_KEY_ENV,
            "--default",
            *(() if stream is None else ("--stream" if stream else "--no-stream",)),
        ],
        capsys,
    )
    assert exit_code == 0, stdout

    helper_listing = json.loads(_provider_list_stdout(helper_instance, capsys))
    command_listing = json.loads(_provider_list_stdout(command_instance, capsys))
    assert helper_listing["default_model_id"] == SCRIPTED_MODEL_ID
    assert helper_listing == command_listing
