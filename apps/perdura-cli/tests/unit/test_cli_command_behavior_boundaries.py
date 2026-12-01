from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from perdura import __main__ as cli_entrypoint
from perdura.app.provider_configuration import ProviderListResult
from perdura.cli.commands.provider import run_provider_test
from perdura.cli.composition import remote_access as cli_remote_access
from perdura.cli.context import CliProviderDependencies
from perdura.contracts.dashboard.backend import (
    RemoteAccessDiagnostic,
    RemoteAccessReason,
    RemoteAccessReasonKind,
    RemoteLoginPhase,
)
from perdura.contracts.dashboard.setup import ProviderTestRequest, ProviderTestResponse
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.transport.remote_access.login import RemoteLoginState
from perdura.sdk import ContextCompletionReport, UsageMetrics


@pytest.fixture
def owner_token_file(tmp_path: Path) -> Path:
    authority = InstanceApiToken(tmp_path / "operator-instance")
    authority.ensure()
    return authority.path


def _run_result() -> ContextCompletionReport:
    return ContextCompletionReport(
        context_id="context-cli",
        output={"answer": 4},
        status="returned",
        execution_status="idle",
        active_duration_ms=2.5,
        retry_count=0,
        own_step_count=1,
        step_count=1,
        duration_ms=2.5,
        usage=UsageMetrics(input_tokens=2, output_tokens=1, total_tokens=3),
    )


class _RunHttpFixture:
    def __init__(
        self,
        *,
        completion_status: int = 200,
        completion_body: bytes | None = None,
        early_completions: tuple[tuple[int, bytes], ...] = (),
    ) -> None:
        self.request_body = b""
        self.completion_reads = 0
        self._completion_status = completion_status
        self._completion_body = completion_body
        # Answers the first completion reads receive, before the steady one.
        self._early_completions = early_completions
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                outer.request_body = self.rfile.read(length)
                body = json.dumps(
                    {
                        "context_id": "context-cli",
                        "channel_id": "channel-cli",
                        "message_cursor": "message-cursor",
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                read = outer.completion_reads
                outer.completion_reads += 1
                status, body = (
                    outer._early_completions[read]
                    if read < len(outer._early_completions)
                    else (
                        outer._completion_status,
                        outer._completion_body
                        if outer._completion_body is not None
                        else _run_result().model_dump_json().encode("utf-8"),
                    )
                )
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _RunHttpFixture:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._server.shutdown()
        self._server.server_close()


def test_provider_list_and_missing_api_key_are_public_json_contracts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / "instance"))
    monkeypatch.delenv("MISSING_PROVIDER_KEY", raising=False)

    assert cli_entrypoint.main(["provider", "list"]) == 0
    provider_listing = json.loads(capsys.readouterr().out)
    provider_names = {item["name"] for item in provider_listing["providers"]}
    assert "openai" in provider_names
    assert "anthropic" in provider_names
    assert provider_listing["models"] == []
    assert provider_listing["default_model_id"] == ""

    exit_code = cli_entrypoint.main(
        [
            "provider",
            "set",
            "--protocol",
            "openai",
            "--model",
            "fixture-model",
            "--api-key-env",
            "MISSING_PROVIDER_KEY",
        ]
    )

    assert exit_code == 2
    error = json.loads(capsys.readouterr().out)
    assert error["error"] == "PROVIDER_SETUP_ERROR"
    assert "MISSING_PROVIDER_KEY" in error["message"]


def test_provider_set_effort_default_is_an_explicit_reasoning_effort_clear(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / "instance"))
    monkeypatch.setenv("FIXTURE_PROVIDER_KEY", "fixture-provider-key")
    assert (
        cli_entrypoint.main(
            [
                "provider",
                "set",
                "--protocol",
                "openai",
                "--model",
                "fixture-model",
                "--model-id",
                "primary",
                "--api-key-env",
                "FIXTURE_PROVIDER_KEY",
                "--effort",
                "high",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert cli_entrypoint.main(["provider", "list"]) == 0
    before = json.loads(capsys.readouterr().out)["models"][0]
    assert before["reasoning_effort"] == "high"
    assert (
        cli_entrypoint.main(
            ["provider", "set", "--model-id", "primary", "--effort", "default"]
        )
        == 0
    )
    capsys.readouterr()
    assert cli_entrypoint.main(["provider", "list"]) == 0
    after = json.loads(capsys.readouterr().out)["models"][0]
    assert after == {**before, "reasoning_effort": None}


def test_provider_test_cli_submits_the_complete_model_entry(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class CapturingSmokeTester:
        request: ProviderTestRequest | None = None

        async def test_provider(
            self,
            request: ProviderTestRequest,
        ) -> ProviderTestResponse:
            self.request = request
            return ProviderTestResponse(
                ok=True,
                protocol=request.model_entry.protocol,
                model=request.model_entry.model_name,
                message="Inference smoke test succeeded.",
            )

    smoke_tester = CapturingSmokeTester()
    dependencies = CliProviderDependencies(
        configuration=ProviderListResult(providers=(), default_model_id="", models=()),
        smoke_tester=smoke_tester,
    )

    exit_code = run_provider_test(
        protocol="openai-codex",
        model="gpt-6.1-sol",
        api_base="https://chatgpt.com/backend-api/codex",
        api_key_env=None,
        api_key_stdin=False,
        auth_file="/tmp/codex-auth.json",
        stream=True,
        effort="high",
        args='{"include":["reasoning.encrypted_content"],"service_tier":"priority"}',
        model_id="gpt-6.1-sol",
        dependencies=dependencies,
    )

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert smoke_tester.request is not None
    model_entry = smoke_tester.request.model_entry
    assert model_entry.model_id == "gpt-6.1-sol"
    assert model_entry.model_name == "gpt-6.1-sol"
    assert model_entry.protocol == "openai-codex"
    assert model_entry.api_base == "https://chatgpt.com/backend-api/codex"
    assert model_entry.stream is True
    assert model_entry.reasoning_effort == "high"
    assert model_entry.args == {
        "include": ["reasoning.encrypted_content"],
        "service_tier": "priority",
        "auth_file": "/tmp/codex-auth.json",
    }


def test_connected_run_emits_result_and_accepts_composed_json_flags(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    owner_token_file: Path,
) -> None:
    args_file = tmp_path / "args.json"
    args_file.write_text('{"value": 4}', encoding="utf-8")

    with _RunHttpFixture() as server:
        exit_code = cli_entrypoint.main(
            [
                "run",
                "calculate",
                "--connect",
                f"http://127.0.0.1:{server.port}",
                "--api-token-file",
                str(owner_token_file),
                "--model",
                "fixture-model",
                "--name",
                "cli-contract",
                "--goal",
                "ship the CLI contract",
                "--user-timezone",
                "Asia/Singapore",
                "--args",
                f"@{args_file}",
                "--sandbox",
                "read-only",
                "--initial-messages",
                '[{"role":"user","content":"context"}]',
                "--mcp-servers",
                "[]",
            ]
        )

    assert exit_code == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "returned"
    assert result["output"] == {"answer": 4}
    submitted = json.loads(server.request_body)
    assert submitted["goal"] == "ship the CLI contract"
    assert submitted["args"] == {"value": 4}
    assert submitted["spec"] == {
        "name": "cli-contract",
        "user_timezone": "Asia/Singapore",
        "sandbox": "read-only",
        "approval": None,
        "folder": None,
        "layer": "workspace",
        "model_id": "fixture-model",
        "interaction_mode": "interactive",
        "initial_channel_history": [],
        "initial_messages": [{"role": "user", "content": "context"}],
        "plugins": [],
        "mcp_servers": [],
        "mcp_eager_activation": True,
        "skill_eager_activation": [],
    }


def _problem_body(code: str, message: str) -> bytes:
    return json.dumps(
        {
            "detail": {
                "code": code,
                "message": message,
                "detail": None,
                "request_id": f"request-cli-{code}",
            }
        }
    ).encode("utf-8")


def _connected_run(origin: str, owner_token_file: Path) -> int:
    return cli_entrypoint.main(
        [
            "run",
            "calculate",
            "--connect",
            origin,
            "--api-token-file",
            str(owner_token_file),
            "--model",
            "fixture-model",
            "--mcp-servers",
            "[]",
        ]
    )


def test_connected_run_keeps_waiting_past_the_host_wait_deadline(
    capsys: pytest.CaptureFixture[str],
    owner_token_file: Path,
) -> None:
    """A job still working when the Host's wait deadline passes is waited for."""

    deadline_passed = (
        504,
        _problem_body(
            "timeout",
            "Context work has not reached an observable stop within the wait deadline",
        ),
    )
    with _RunHttpFixture(early_completions=(deadline_passed,) * 3) as server:
        exit_code = _connected_run(f"http://127.0.0.1:{server.port}", owner_token_file)
        reads = server.completion_reads

    assert exit_code == 0
    assert reads == 4
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "returned"
    assert result["output"] == {"answer": 4}


def test_connected_run_failure_names_the_created_context(
    capsys: pytest.CaptureFixture[str],
    owner_token_file: Path,
) -> None:
    unavailable = _problem_body("unavailable", "The Host is stopping")

    with _RunHttpFixture(completion_status=503, completion_body=unavailable) as server:
        origin = f"http://127.0.0.1:{server.port}"
        exit_code = _connected_run(origin, owner_token_file)

    assert exit_code == 2
    stderr_lines = [
        line for line in capsys.readouterr().err.splitlines() if line.startswith("{")
    ]
    failure = json.loads(stderr_lines[-1])
    completion_path = "/api/v1/contexts/context-cli/completion"
    assert failure["context_id"] == "context-cli"
    assert failure["code"] == "unavailable"
    assert failure["wait"]["context_id"] == "context-cli"
    assert failure["wait"]["path"] == completion_path
    assert failure["wait"]["wait_for_result"] is True
    assert failure["wait"]["connect"] == origin
    assert failure["read"]["context_id"] == "context-cli"
    assert failure["read"]["path"] == completion_path
    assert failure["read"]["wait_for_result"] is False
    assert failure["read"]["connect"] == origin


@pytest.mark.parametrize(
    ("case_value_1", "case_value_2", "case_value_3", "case_value_4"),
    [
        pytest.param(
            False,
            "--mcp-servers",
            "[]",
            "--no-mcp-eager-activation",
            id="explicit_no_mcp_eager_activation_wins_over_the_mcp_servers_inference",
        ),
        pytest.param(
            True,
            "--spec",
            '{"mcp_servers": []}',
            "--mcp-eager-activation",
            id="explicit_mcp_eager_activation_is_respected_without_mcp_servers",
        ),
    ],
)
def test_explicit_no_mcp_eager_activation_wins_over_the_mcp_servers_inference(
    capsys: pytest.CaptureFixture[str],
    owner_token_file: Path,
    case_value_1: bool,
    case_value_2: str,
    case_value_3: str,
    case_value_4: str,
) -> None:
    with _RunHttpFixture() as server:
        exit_code = cli_entrypoint.main(
            [
                "run",
                "calculate",
                "--connect",
                f"http://127.0.0.1:{server.port}",
                "--api-token-file",
                str(owner_token_file),
                "--model",
                "fixture-model",
                case_value_2,
                case_value_3,
                case_value_4,
            ]
        )
    assert exit_code == 0
    capsys.readouterr()
    submitted = json.loads(server.request_body)
    assert submitted["spec"]["mcp_eager_activation"] is case_value_1


def test_connected_run_rejects_im_profile_before_transport(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = cli_entrypoint.main(
        [
            "run",
            "calculate",
            "--connect",
            "http://127.0.0.1:1",
            "--model",
            "fixture-model",
            "--im-profile",
            '{"platform": "telegram", "descriptor_path": "./telegram-profile.json"}',
        ]
    )
    assert exit_code == 2
    assert "requires local operator execution" in capsys.readouterr().err


def test_connected_full_access_is_posted(
    capsys: pytest.CaptureFixture[str],
    owner_token_file: Path,
) -> None:
    """full-access is not rejected before the network call and does not imply
    non-interactive."""

    with _RunHttpFixture() as server:
        exit_code = cli_entrypoint.main(
            [
                "run",
                "calculate",
                "--connect",
                f"http://127.0.0.1:{server.port}",
                "--api-token-file",
                str(owner_token_file),
                "--model",
                "fixture-model",
                "--mcp-servers",
                "[]",
                "--sandbox",
                "full-access",
            ]
        )
    assert exit_code == 0
    capsys.readouterr()
    submitted = json.loads(server.request_body)
    assert submitted["spec"]["sandbox"] == "full-access"
    assert submitted["spec"]["interaction_mode"] == "interactive"
    assert submitted["spec"]["approval"] is None


@pytest.fixture
def _occupied_port_race(monkeypatch: pytest.MonkeyPatch):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        monkeypatch.setitem(
            globals(), "reserve_local_port", lambda: occupied.getsockname()[1]
        )
        yield


def test_permissions_flag_is_unknown_before_host_http(
    capsys: pytest.CaptureFixture[str],
    _occupied_port_race: None,
    owner_token_file: Path,
) -> None:
    """A permission-rule draft is not a creation field. --permissions is unknown."""

    with _RunHttpFixture() as server:
        exit_code = cli_entrypoint.main(
            [
                "run",
                "calculate",
                "--connect",
                f"http://127.0.0.1:{server.port}",
                "--api-token-file",
                str(owner_token_file),
                "--model",
                "fixture-model",
                "--mcp-servers",
                "[]",
                "--permissions",
                '{"rules": []}',
            ]
        )
    capsys.readouterr()
    assert exit_code == 2
    assert server.request_body == b""


@pytest.mark.parametrize("option", ("--all-file", "--all-network", "--all-tool"))
def test_retired_domain_widening_flags_have_no_http_effect(
    option: str,
    capsys: pytest.CaptureFixture[str],
    owner_token_file: Path,
) -> None:
    with _RunHttpFixture() as server:
        exit_code = cli_entrypoint.main(
            [
                "run",
                "calculate",
                "--connect",
                f"http://127.0.0.1:{server.port}",
                "--api-token-file",
                str(owner_token_file),
                "--model",
                "fixture-model",
                "--mcp-servers",
                "[]",
                option,
            ]
        )
    capsys.readouterr()
    assert exit_code == 2
    assert server.request_body == b""
    assert server.completion_reads == 0


def test_the_retired_all_http_flag_is_rejected(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with _RunHttpFixture() as server:
        exit_code = cli_entrypoint.main(
            [
                "run",
                "calculate",
                "--connect",
                f"http://127.0.0.1:{server.port}",
                "--model",
                "fixture-model",
                "--mcp-servers",
                "[]",
                "--all-http",
            ]
        )

    capsys.readouterr()
    assert exit_code != 0


def test_the_retired_memory_mount_flag_is_rejected(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--memory` was removed with the bundle abstraction, not kept and capped."""

    with _RunHttpFixture() as server:
        exit_code = cli_entrypoint.main(
            [
                "run",
                "calculate",
                "--connect",
                f"http://127.0.0.1:{server.port}",
                "--model",
                "fixture-model",
                "--mcp-servers",
                "[]",
                "--memory",
                "notes=/srv/notes:read_write",
            ]
        )

    capsys.readouterr()
    assert exit_code != 0


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--mount", "data=/srv/data:write"),
        ("--workspace", "project=/srv/project"),
    ],
)
def test_a_malformed_binding_flag_names_the_syntax_it_expected(
    flag: str,
    value: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = cli_entrypoint.main(
        [
            "run",
            "calculate",
            "--connect",
            "http://host.invalid",
            "--model",
            "fixture-model",
            "--mcp-servers",
            "[]",
            flag,
            value,
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 2
    assert captured.out == ""
    assert flag in captured.err


def test_explicit_instance_and_connected_run_fail_before_transport(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = cli_entrypoint.main(
        [
            "--instance",
            str(tmp_path / "instance"),
            "run",
            "calculate",
            "--connect",
            "http://host.invalid",
            "--model",
            "fixture-model",
            "--mcp-servers",
            "[]",
        ]
    )

    assert exit_code == 2
    assert "--instance cannot be combined with --connect" in capsys.readouterr().err


class _WorkspaceHttpFixture:
    def __init__(self) -> None:
        self.paths: list[tuple[str, str]] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.paths.append(("GET", self.path.split("?", 1)[0]))
                body = json.dumps(
                    {
                        "items": [
                            {
                                "workspace_id": "work",
                                "title": "Research",
                                "goal": "Prepare the report",
                                "revision": 2,
                                "lifecycle": "open",
                                "cursor": "cursor-2",
                            }
                        ]
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                outer.paths.append(("POST", self.path.split("?", 1)[0]))
                body = json.dumps(
                    {
                        "workspace_id": "work",
                        "revision": 3,
                        "lifecycle": "closed",
                        "cursor": "cursor-3",
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _WorkspaceHttpFixture:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._server.shutdown()
        self._server.server_close()


def test_workspace_list_and_archive_use_the_public_workspace_paths(
    capsys: pytest.CaptureFixture[str],
    owner_token_file: Path,
) -> None:
    with _WorkspaceHttpFixture() as server:
        connect = f"http://127.0.0.1:{server.port}"
        token = ["--api-token-file", str(owner_token_file)]
        assert (
            cli_entrypoint.main(["workspace", "list", "--connect", connect, *token])
            == 0
        )
        listed = json.loads(capsys.readouterr().out)
        assert listed["items"][0]["workspace_id"] == "work"
        assert (
            cli_entrypoint.main(
                [
                    "workspace",
                    "archive",
                    "work",
                    "--expected-revision",
                    "2",
                    "--connect",
                    connect,
                    *token,
                ]
            )
            == 0
        )
        archived = json.loads(capsys.readouterr().out)
        assert archived["lifecycle"] == "closed"
        assert server.paths == [
            ("GET", "/api/v1/workspaces"),
            ("POST", "/api/v1/workspaces/work:archive"),
        ]


def test_workspace_connect_refuses_an_explicit_instance(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = cli_entrypoint.main(
        [
            "--instance",
            str(tmp_path / "instance"),
            "workspace",
            "list",
            "--connect",
            "http://host.invalid",
        ]
    )
    assert exit_code == 2
    assert "--instance cannot be combined with --connect" in capsys.readouterr().err


def test_run_diagnosis_reports_missing_context_as_public_json_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance_dir = tmp_path / "instance"
    instance_dir.mkdir()
    output = tmp_path / "diagnosis.zip"
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(instance_dir))

    exit_code = cli_entrypoint.main(
        [
            "export",
            "diagnose",
            "--context-id",
            "missing-context",
            "--output",
            str(output),
        ]
    )

    assert exit_code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    error = json.loads(captured.err)
    assert error["context_id"] == "missing-context"
    assert "run_id" not in error
    assert error["instance_dir"] == str(instance_dir)
    assert error["error_code"] == "context_root_missing"


def test_remote_access_commands_render_status_and_setup_results(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    unavailable = RemoteAccessDiagnostic(
        reason=RemoteAccessReason(kind=RemoteAccessReasonKind.CLIENT_NOT_INSTALLED),
        guide=("Install Tailscale.",),
    )

    async def observe_unavailable() -> RemoteAccessDiagnostic:
        return unavailable

    monkeypatch.setattr(
        cli_remote_access,
        "observe_remote_access",
        observe_unavailable,
    )

    assert cli_entrypoint.main(["remote-access", "status"]) == 1
    status_output = capsys.readouterr().out
    assert "Remote access unavailable" in status_output
    assert "Install Tailscale." in status_output

    started: list[bool] = []

    async def start_daemon_without_sudo(*, no_sudo: bool) -> None:
        assert no_sudo is True
        started.append(no_sudo)
        return None

    async def login_without_sudo(*, no_sudo: bool) -> None:
        assert no_sudo is True

    monkeypatch.setattr(
        cli_remote_access,
        "ensure_remote_access_daemon",
        start_daemon_without_sudo,
    )

    class Login:
        def __init__(self, **kwargs):
            pass

        async def start_login(self):
            return RemoteLoginState(phase=RemoteLoginPhase.READY)

        async def wait_for_completion(self):
            return RemoteLoginState(phase=RemoteLoginPhase.READY)

    def process_factory(*, no_sudo):
        assert no_sudo is True
        return object()

    monkeypatch.setattr(cli_remote_access, "RemoteLoginController", Login)
    monkeypatch.setattr(
        cli_remote_access, "build_tailscale_login_process_factory", process_factory
    )

    # Both commands end by reporting the observation, so neither hard-codes a
    # next step that the diagnostic might disagree with.
    assert cli_entrypoint.main(["remote-access", "daemon", "--no-sudo"]) == 0
    daemon_output = capsys.readouterr().out
    assert "Remote access unavailable" in daemon_output
    assert "Install Tailscale." in daemon_output

    assert cli_entrypoint.main(["remote-access", "setup", "--no-sudo"]) == 0
    setup_output = capsys.readouterr().out
    assert "Remote access unavailable" in setup_output
    assert "Install Tailscale." in setup_output
    assert started == [True, True]
