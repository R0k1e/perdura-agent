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


@pytest.fixture
def owner_token_file(tmp_path: Path) -> Path:
    authority = InstanceApiToken(tmp_path / "operator-instance")
    authority.ensure()
    return authority.path


def _messages() -> dict[str, object]:
    return {"messages": [], "has_more": False, "stream_cursor": "message-cursor"}


class _RunHttpFixture:
    """A Host whose Context completes, once a first wait reached its limit."""

    def __init__(self, *, refuse: bool = False) -> None:
        self.request_body = b""
        self.waits: list[str] = []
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
                status, answer = 200, _messages()
                if self.path.startswith("/api/v1/contexts/context-cli/completion?"):
                    outer.waits.append(self.path)
                    if len(outer.waits) == 1:
                        status = 400 if refuse else 504
                        answer = {
                            "detail": {
                                "code": "refused" if refuse else "timeout",
                                "message": "The wait reached its limit.",
                                "request_id": self.headers["X-Request-ID"],
                                "detail": None,
                            }
                        }
                    else:
                        answer = {
                            "context_id": "context-cli",
                            "stop": "completed",
                            "error": None,
                            "question": None,
                            "remaining": [],
                        }
                body = json.dumps(answer).encode("utf-8")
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

    async def no_default_test() -> ProviderTestResponse:
        raise AssertionError("a named model is tested, not the default")

    dependencies = CliProviderDependencies(
        configuration=ProviderListResult(providers=(), default_model_id="", models=()),
        smoke_tester=smoke_tester,
        test_default_model=no_default_test,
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


def test_connected_run_reports_how_to_read_and_wait_after_creation(
    capsys: pytest.CaptureFixture[str], owner_token_file: Path
) -> None:
    with _RunHttpFixture(refuse=True) as server:
        origin = f"http://127.0.0.1:{server.port}"
        status = cli_entrypoint.main(
            [
                "run",
                "test",
                "--model",
                "fixture-model",
                "--mcp-servers",
                "[]",
                "--connect",
                origin,
                "--api-token-file",
                str(owner_token_file),
            ]
        )
    assert status == 2
    error = json.loads(capsys.readouterr().err.splitlines()[-1])
    assert error["context_id"] == "context-cli"
    for name, wait in (("read", False), ("wait", True)):
        assert error[name] == {
            "context_id": "context-cli",
            "path": "/api/v1/contexts/context-cli/completion",
            "connect": origin,
            "wait_for_result": wait,
        }


def test_connected_run_waits_for_the_result_and_accepts_composed_json_flags(
    capsys: pytest.CaptureFixture[str],
    owner_token_file: Path,
) -> None:
    with _RunHttpFixture() as server:
        exit_code = cli_entrypoint.main(
            [
                "run",
                "ship the CLI contract",
                "--connect",
                f"http://127.0.0.1:{server.port}",
                "--api-token-file",
                str(owner_token_file),
                "--model",
                "fixture-model",
                "--name",
                "cli-contract",
                "--user-timezone",
                "Asia/Singapore",
                "--sandbox",
                "read-only",
                "--initial-messages",
                '[{"role":"user","content":"context"}]',
                "--mcp-servers",
                "[]",
            ]
        )

    assert exit_code == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    expected = {
        "context_id": "context-cli",
        "code_run_count": 0,
        "changed_files": [],
        "outcome": "completed",
        "answer": None,
        "error": None,
        "question": None,
        "remaining": [],
    }
    assert report == {
        **expected,
        "summary": None,
        "missing_delegates": [],
        "own_usage": None,
        "usage": None,
        "model_calls": 0,
        "own_code_run_count": 0,
        "duration_ms": None,
        "active_duration_ms": 0.0,
        "retry_count": 0,
    }
    # The Host ended the first wait at its own limit; the run said so and waited on.
    assert len(server.waits) == 2
    (waiting,) = (json.loads(line) for line in captured.err.splitlines())
    assert waiting["context_id"] == "context-cli"
    assert waiting["waiting"] is True
    submitted = json.loads(server.request_body)
    assert submitted["instructions"] == "ship the CLI contract"
    assert submitted["spec"] == {
        "name": "cli-contract",
        "layer": "workspace",
        "user_timezone": "Asia/Singapore",
        "sandbox": "read-only",
        "approval": None,
        "folder": None,
        "model_id": "fixture-model",
        "interaction_mode": "interactive",
        "initial_channel_history": [],
        "initial_messages": [{"role": "user", "content": "context"}],
        "plugins": [],
        "mcp_servers": [],
        "mcp_eager_activation": True,
        "skill_eager_activation": [],
    }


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
    assert server.waits == []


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
                                "instructions": "Prepare the report",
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
