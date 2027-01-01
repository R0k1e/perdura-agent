from __future__ import annotations

import json

import anyio
import pytest
from perdura.contracts.dashboard.backend import (
    FunnelMapping,
    RemoteAccessReason,
    RemoteAccessReasonKind,
)
from perdura.infra.transport.remote_access.tailscale_funnel import (
    TailscaleFunnelController,
    TailscaleFunnelState,
    TailscaleFunnelStatus,
    TailscaleFunnelTarget,
    build_funnel_disable_argv,
    build_funnel_enable_argv,
    parse_funnel_status,
)

_HOST = "device.example.ts.net"


def _status_json(port: int, *, allow: bool = True, proxy: str | None = None) -> str:
    mapping = proxy if proxy is not None else f"http://127.0.0.1:{port}"
    payload: dict[str, object] = {
        "Web": {
            f"{_HOST}:8443": {
                "Handlers": {"/": {"Proxy": mapping}},
            }
        }
    }
    if allow:
        payload["AllowFunnel"] = {f"{_HOST}:8443": True}
    return json.dumps(payload)


async def _ready_origin(_url: str) -> bool:
    return True


async def _unready_origin(_url: str) -> bool:
    return False


def test_funnel_target_is_loopback_https_argv() -> None:
    target = TailscaleFunnelTarget(port=8765)
    assert target.local_url == "http://127.0.0.1:8765"
    assert build_funnel_enable_argv(target) == (
        "tailscale",
        "funnel",
        "--yes",
        "--bg",
        "--https=8443",
        "http://127.0.0.1:8765",
    )
    assert build_funnel_disable_argv(target) == (
        "tailscale",
        "funnel",
        "--https=8443",
        "http://127.0.0.1:8765",
        "off",
    )


def test_status_parser_rejects_conflicting_https_mapping() -> None:
    payload = json.loads(_status_json(8765, proxy="http://127.0.0.1:9999"))
    status = parse_funnel_status(payload, TailscaleFunnelTarget(port=8765))
    assert status == TailscaleFunnelStatus(
        conflict=True,
        enabled=False,
        public_conflict=True,
        conflicting_targets=("http://127.0.0.1:9999",),
    )


def test_status_parser_treats_mapping_without_funnel_as_disabled() -> None:
    payload = json.loads(_status_json(8765, allow=False))
    assert parse_funnel_status(
        payload, TailscaleFunnelTarget(port=8765)
    ) == TailscaleFunnelStatus(conflict=False, enabled=False)


def test_status_parser_accepts_exact_perdura_funnel_mapping() -> None:
    payload = json.loads(_status_json(8765))
    assert parse_funnel_status(
        payload, TailscaleFunnelTarget(port=8765)
    ) == TailscaleFunnelStatus(conflict=False, enabled=True, host=_HOST)


@pytest.mark.parametrize("allow_443", [False, True])
def test_status_parser_ignores_other_ports_and_requires_exact_funnel_authority(
    allow_443: bool,
) -> None:
    payload = json.loads(_status_json(8765, allow=False))
    payload["Web"][f"{_HOST}:443"] = {
        "Handlers": {"/": {"Proxy": "http://127.0.0.1:9999"}}
    }
    payload["AllowFunnel"] = {f"{_HOST}:443": allow_443}
    target = TailscaleFunnelTarget(port=8765)
    assert parse_funnel_status(payload, target) == TailscaleFunnelStatus(
        conflict=False, enabled=False
    )
    payload["AllowFunnel"][f"{_HOST}:8443"] = True
    assert parse_funnel_status(payload, target) == TailscaleFunnelStatus(
        conflict=False, enabled=True, host=_HOST
    )


def test_status_parser_does_not_borrow_funnel_authorization_from_another_host() -> None:
    payload = json.loads(_status_json(8765, allow=False))
    payload["AllowFunnel"] = {"other.example.ts.net:8443": True}
    assert parse_funnel_status(
        payload, TailscaleFunnelTarget(port=8765)
    ) == TailscaleFunnelStatus(conflict=False, enabled=False)


def test_status_parser_reports_tcp_forward_on_funnel_port() -> None:
    payload = {"TCP": {"8443": {"TCPForward": "127.0.0.1:9999"}}}
    assert parse_funnel_status(
        payload, TailscaleFunnelTarget(port=8765)
    ) == TailscaleFunnelStatus(
        conflict=True, enabled=False, conflicting_targets=("127.0.0.1:9999",)
    )


@pytest.mark.anyio
async def test_a_port_shared_with_another_target_is_not_said_to_be_closed() -> None:
    payload = json.loads(_status_json(8765))
    payload["Web"][f"{_HOST}:8443"]["Handlers"]["/notes"] = {
        "Proxy": "http://127.0.0.1:9999"
    }

    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        # The other target is not Perdura's to take down.
        assert argv == ("tailscale", "funnel", "status", "--json")
        return 0, json.dumps(payload), ""

    controller = TailscaleFunnelController(
        target=TailscaleFunnelTarget(port=8765),
        command_runner=command_runner,
        origin_probe=_ready_origin,
    )

    closing = await controller.disable()

    assert closing.failure == RemoteAccessReason(
        kind=RemoteAccessReasonKind.FUNNEL_CLOSING_UNCONFIRMED
    )
    assert closing.mapping is FunnelMapping.OPEN


@pytest.mark.anyio
async def test_controller_refresh_reports_disabled_without_funnel_mapping() -> None:
    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        assert argv == ("tailscale", "funnel", "status", "--json")
        return 0, '{"Web": {}}', ""

    controller = TailscaleFunnelController(
        target=TailscaleFunnelTarget(port=8765),
        command_runner=command_runner,
        origin_probe=_ready_origin,
    )

    assert await controller.refresh() == TailscaleFunnelState()


@pytest.mark.anyio
async def test_controller_enable_returns_funnel_authorization_url() -> None:
    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        if argv == ("tailscale", "funnel", "status", "--json"):
            return 0, '{"Web": {}}', ""
        assert argv == (
            "tailscale",
            "funnel",
            "--yes",
            "--bg",
            "--https=8443",
            "http://127.0.0.1:8765",
        )
        return 124, "", "authorize at https://login.tailscale.com/a/funnel"

    controller = TailscaleFunnelController(
        target=TailscaleFunnelTarget(port=8765),
        command_runner=command_runner,
        origin_probe=_ready_origin,
    )

    state = await controller.enable()

    assert state == TailscaleFunnelState(
        mapping=FunnelMapping.CLOSED,
        authorization_url="https://login.tailscale.com/a/funnel",
    )


@pytest.mark.anyio
async def test_controller_enable_retries_after_funnel_authorization() -> None:
    responses = [
        (0, '{"Web": {}}', ""),
        (124, "", "authorize at https://login.tailscale.com/a/funnel"),
        (0, '{"Web": {}}', ""),
        (0, '{"Web": {}}', ""),
        (0, '{"Web": {}}', ""),
        (0, "", ""),
        (0, _status_json(8765), ""),
    ]

    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        if argv == ("tailscale", "funnel", "status", "--json"):
            return responses.pop(0)
        assert argv == (
            "tailscale",
            "funnel",
            "--yes",
            "--bg",
            "--https=8443",
            "http://127.0.0.1:8765",
        )
        return responses.pop(0)

    controller = TailscaleFunnelController(
        target=TailscaleFunnelTarget(port=8765),
        command_runner=command_runner,
        origin_probe=_ready_origin,
    )

    pending = await controller.enable()
    observed = await controller.refresh()
    enabled = await controller.enable()

    assert observed == pending
    assert pending.authorization_url == "https://login.tailscale.com/a/funnel"
    assert enabled == TailscaleFunnelState(
        mapping=FunnelMapping.OPEN,
        enabled=True,
        remote_url=f"https://{_HOST}:8443/dashboard/ui",
    )


@pytest.mark.anyio
async def test_controller_enable_projects_command_failure() -> None:
    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        if argv == ("tailscale", "funnel", "status", "--json"):
            return 0, '{"Web": {}}', ""
        return 1, "", "permission denied"

    controller = TailscaleFunnelController(
        target=TailscaleFunnelTarget(port=8765),
        command_runner=command_runner,
        origin_probe=_ready_origin,
    )

    state = await controller.enable()

    assert await controller.refresh() == state
    assert state.failure == RemoteAccessReason(
        kind=RemoteAccessReasonKind.FUNNEL_COMMAND_FAILED,
        detail="permission denied",
    )


@pytest.mark.anyio
async def test_controller_refresh_reports_enabled_exact_mapping() -> None:
    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        del argv
        return 0, _status_json(8765), ""

    controller = TailscaleFunnelController(
        target=TailscaleFunnelTarget(port=8765),
        command_runner=command_runner,
        origin_probe=_ready_origin,
    )

    assert await controller.refresh() == TailscaleFunnelState(
        mapping=FunnelMapping.OPEN,
        enabled=True,
        remote_url=f"https://{_HOST}:8443/dashboard/ui",
    )


@pytest.mark.anyio
async def test_controller_refresh_holds_qr_until_origin_answers() -> None:
    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        del argv
        return 0, _status_json(8765), ""

    controller = TailscaleFunnelController(
        target=TailscaleFunnelTarget(port=8765),
        command_runner=command_runner,
        origin_probe=_unready_origin,
    )

    assert await controller.refresh() == TailscaleFunnelState(
        mapping=FunnelMapping.OPEN,
        remote_url=f"https://{_HOST}:8443/dashboard/ui",
        failure=RemoteAccessReason(kind=RemoteAccessReasonKind.FUNNEL_ORIGIN_NOT_READY),
    )


@pytest.mark.anyio
async def test_controller_refresh_reports_conflict_without_mutating_external_state() -> (
    None
):
    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        del argv
        return 0, _status_json(8765, proxy="http://127.0.0.1:9999"), ""

    controller = TailscaleFunnelController(
        target=TailscaleFunnelTarget(port=8765),
        command_runner=command_runner,
        origin_probe=_ready_origin,
    )

    assert await controller.refresh() == TailscaleFunnelState(
        mapping=FunnelMapping.UNKNOWN,
        failure=RemoteAccessReason(
            kind=RemoteAccessReasonKind.FUNNEL_PORT_CONFLICT,
            detail="HTTPS port 8443: http://127.0.0.1:9999",
        ),
    )


@pytest.mark.anyio
async def test_controller_refresh_reports_cli_failure() -> None:
    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        del argv
        return 1, "", "tailscale daemon unavailable"

    controller = TailscaleFunnelController(
        target=TailscaleFunnelTarget(port=8765),
        command_runner=command_runner,
        origin_probe=_ready_origin,
    )

    assert await controller.refresh() == TailscaleFunnelState(
        mapping=FunnelMapping.UNKNOWN,
        failure=RemoteAccessReason(
            kind=RemoteAccessReasonKind.FUNNEL_STATUS_UNAVAILABLE,
            detail="tailscale daemon unavailable",
        ),
    )


@pytest.mark.anyio
async def test_controller_refresh_reports_invalid_status_json() -> None:
    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        del argv
        return 0, "not-json", ""

    controller = TailscaleFunnelController(
        target=TailscaleFunnelTarget(port=8765),
        command_runner=command_runner,
        origin_probe=_ready_origin,
    )

    state = await controller.refresh()

    assert state.enabled is False
    assert state.remote_url is None
    assert state.failure is not None
    assert state.failure.kind is RemoteAccessReasonKind.FUNNEL_STATUS_MALFORMED
    assert state.failure.detail is not None
    assert "Expecting value" in state.failure.detail


@pytest.mark.anyio
async def test_controller_refresh_reports_non_object_status_json() -> None:
    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        del argv
        return 0, "[]", ""

    controller = TailscaleFunnelController(
        target=TailscaleFunnelTarget(port=8765),
        command_runner=command_runner,
        origin_probe=_ready_origin,
    )

    assert await controller.refresh() == TailscaleFunnelState(
        mapping=FunnelMapping.UNKNOWN,
        failure=RemoteAccessReason(
            kind=RemoteAccessReasonKind.FUNNEL_STATUS_MALFORMED,
        ),
    )


@pytest.mark.anyio
async def test_access_is_closed_although_the_page_leaves_during_the_status_read() -> (
    None
):
    target = TailscaleFunnelTarget(port=8765)
    is_open = True

    async def command_runner(argv: tuple[str, ...]) -> tuple[int, str, str]:
        nonlocal is_open
        if argv == build_funnel_disable_argv(target):
            is_open = False
            return 0, "", ""
        assert argv == ("tailscale", "funnel", "status", "--json")
        request.cancel()
        await anyio.lowlevel.checkpoint()
        return 0, _status_json(8765) if is_open else '{"Web": {}}', ""

    controller = TailscaleFunnelController(
        target=target,
        command_runner=command_runner,
        origin_probe=_ready_origin,
    )

    with anyio.CancelScope() as request:
        await controller.disable()

    assert is_open is False
    assert controller.state().enabled is False
