from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app
from perdura.bootstrap import http_server
from perdura.infra.persistence.security import api_token as credential_module
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.config import runtime_queries
from perdura.infra.transport.remote_access.login import (
    RemoteLoginController,
    TailscaleAuthenticationObservation,
    TailscaleAuthenticationState,
)
from perdura.infra.transport.remote_access.tailscale_funnel import (
    TailscaleFunnelController,
    TailscaleFunnelTarget,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_FUNNEL_ORIGIN = "https://phone.example.ts.net:8443"
_LOCAL_ORIGIN = "http://perdura.test"


@pytest.fixture(autouse=True)
def isolated_remote_access(monkeypatch):
    async def authenticated():
        return TailscaleAuthenticationObservation(
            state=TailscaleAuthenticationState.AUTHENTICATED
        )

    async def runner(argv):
        assert argv == ("tailscale", "funnel", "status", "--json")
        return 0, "{}", ""

    def build(*, task_group, port):
        return (
            TailscaleFunnelController(
                target=TailscaleFunnelTarget(port=port), command_runner=runner
            ),
            RemoteLoginController(task_group=task_group, status_reader=authenticated),
        )

    monkeypatch.setattr(http_server, "build_remote_access_runtime", build)
    monkeypatch.setattr(runtime_queries, "remote_access_client_installed", lambda: True)


@dataclass(frozen=True)
class _FunnelState:
    remote_url: str | None


@dataclass(frozen=True)
class _FunnelAuthority:
    local_url: str = _LOCAL_ORIGIN
    remote_url: str | None = f"{_FUNNEL_ORIGIN}/dashboard/ui"
    public_base_url: str = ""

    def state(self) -> _FunnelState:
        return _FunnelState(remote_url=self.remote_url)


def _code_from_dashboard_url(dashboard_url: str) -> str:
    fragment = urlsplit(dashboard_url).fragment
    assert fragment.startswith("code=")
    return fragment.removeprefix("code=")


async def test_pairing_happy_path_sets_a_device_cookie_and_refuses_public_api(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"
    app = create_test_http_app(instance, authority_reader=_FunnelAuthority())
    token = InstanceApiToken(instance)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_LOCAL_ORIGIN,
        ) as desktop:
            issued = await desktop.post(
                "/ui-api/v1/auth/pairing-codes",
                headers={
                    "Authorization": f"Bearer {token.read()}",
                    "Idempotency-Key": "issue-pairing",
                    "X-Request-ID": "issue-pairing",
                },
            )
            assert issued.status_code == 200
            code = _code_from_dashboard_url(issued.json()["dashboard_url"])
            display = issued.json()["display_code"]
            assert len(display) == 4

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_FUNNEL_ORIGIN,
        ) as phone:
            pending = await phone.post(
                "/ui-api/v1/auth/pairing",
                json={"code": code},
                headers={
                    "Idempotency-Key": "begin-pairing",
                    "X-Request-ID": "begin-pairing",
                    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile/15E148 Safari/604.1",
                },
            )
            assert pending.status_code == 200
            pairing_id = pending.json()["pairing_id"]
            assert pending.json()["display_code"] == display
            waiting = await phone.get(f"/ui-api/v1/auth/pairing/{pairing_id}")
            assert waiting.status_code == 200
            assert waiting.json()["status"] == "pending"
            assert waiting.json()["pairing_id"] == pairing_id
            assert list(phone.cookies.jar) == []

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_LOCAL_ORIGIN,
        ) as desktop:
            allowed = await desktop.post(
                f"/ui-api/v1/backend/pairing/{pairing_id}/allow",
                headers={
                    "Authorization": f"Bearer {token.read()}",
                    "Idempotency-Key": "allow-pairing",
                    "X-Request-ID": "allow-pairing",
                },
            )
            assert allowed.status_code == 204
            listed = await desktop.get(
                "/ui-api/v1/backend/section",
                params={"surface_kind": "web-browser"},
                headers={"Authorization": f"Bearer {token.read()}"},
            )
            assert listed.json()["access"]["paired_device"] is None
            devices = listed.json()["access"]["devices"]
            assert len(devices) == 1
            device_id = devices[0]["device_id"]
            assert devices[0]["label"] == "iPhone · Safari"
            assert devices[0]["created_at"]
            assert devices[0]["last_seen_at"]
            renamed = await desktop.post(
                f"/ui-api/v1/backend/devices/{device_id}/rename",
                json={"label": "Travel phone"},
                headers={
                    "Authorization": f"Bearer {token.read()}",
                    "Idempotency-Key": "rename-phone",
                },
            )
            assert renamed.status_code == 200
            assert renamed.json()["devices"][0]["label"] == "Travel phone"
            restored = InstanceApiToken(instance)
            restored.ensure()
            assert restored.list_devices()[0].label == "Travel phone"
            invalid = await desktop.post(
                f"/ui-api/v1/backend/devices/{device_id}/rename",
                json={"label": " "},
                headers={
                    "Authorization": f"Bearer {token.read()}",
                    "Idempotency-Key": "rename-empty",
                },
            )
            assert invalid.status_code == 400

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_FUNNEL_ORIGIN,
        ) as phone:
            admitted = await phone.get(f"/ui-api/v1/auth/pairing/{pairing_id}")
            assert admitted.status_code == 204
            cookie = next(iter(phone.cookies.jar))
            assert cookie.name == "perdura_dashboard_8443"
            assert cookie.has_nonstandard_attr("HttpOnly")
            assert cookie.get_nonstandard_attr("SameSite") == "strict"
            section = await phone.get(
                "/ui-api/v1/backend/section",
                params={"surface_kind": "web-browser"},
            )
            assert section.status_code == 200
            access = section.json()["access"]
            assert access["paired_device"]["device_id"] == device_id
            assert access["paired_device"]["label"] == "Travel phone"
            assert access["can_manage_devices"] is False
            assert set(access["devices"][0]) == {
                "device_id",
                "label",
                "created_at",
                "last_seen_at",
            }
            assert access["primary_action"] is None
            assert access["pairing"] is None
            remote_rename = await phone.post(
                f"/ui-api/v1/backend/devices/{device_id}/rename",
                json={"label": "Remote rename"},
                headers={"Idempotency-Key": "remote-rename"},
            )
            assert remote_rename.status_code == 403
            pending_devices = await phone.get("/ui-api/v1/backend/pairing")
            assert pending_devices.json() == []
            assert [item["device_id"] for item in access["devices"]] == [device_id]
            public = await phone.get("/api/v1/filesystem/directories")
            assert public.status_code == 403
            assert public.json()["detail"]["code"] == "forbidden"
            enable = await phone.post(
                "/ui-api/v1/backend/remote-access/enable",
                headers={
                    "Idempotency-Key": "phone-enable",
                    "X-Request-ID": "phone-enable",
                },
            )
            assert enable.status_code == 403

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_LOCAL_ORIGIN,
        ) as desktop:
            revoked = await desktop.post(
                f"/ui-api/v1/backend/devices/{device_id}/revoke",
                headers={
                    "Authorization": f"Bearer {token.read()}",
                    "Idempotency-Key": "revoke-device",
                    "X-Request-ID": "revoke-device",
                },
            )
            assert revoked.status_code == 200
            assert revoked.json()["devices"] == []

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_FUNNEL_ORIGIN,
            cookies=httpx.Cookies({cookie.name: cookie.value}),
        ) as phone:
            refused = await phone.get(
                "/ui-api/v1/backend/section",
                params={"surface_kind": "web-browser"},
            )
            assert refused.status_code == 401


async def _pair_phone(
    *,
    app: FastAPI,
    token: InstanceApiToken,
    key: str,
) -> tuple[str, str]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=_LOCAL_ORIGIN,
    ) as desktop:
        issued = await desktop.post(
            "/ui-api/v1/auth/pairing-codes",
            headers={
                "Authorization": f"Bearer {token.read()}",
                "Idempotency-Key": f"issue-{key}",
                "X-Request-ID": f"issue-{key}",
            },
        )
        code = _code_from_dashboard_url(issued.json()["dashboard_url"])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=_FUNNEL_ORIGIN,
    ) as phone:
        pending = await phone.post(
            "/ui-api/v1/auth/pairing",
            json={"code": code},
            headers={
                "Idempotency-Key": f"begin-{key}",
                "X-Request-ID": f"begin-{key}",
            },
        )
        pairing_id = pending.json()["pairing_id"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=_LOCAL_ORIGIN,
    ) as desktop:
        allowed = await desktop.post(
            f"/ui-api/v1/backend/pairing/{pairing_id}/allow",
            headers={
                "Authorization": f"Bearer {token.read()}",
                "Idempotency-Key": f"allow-{key}",
                "X-Request-ID": f"allow-{key}",
            },
        )
        assert allowed.status_code == 204
        listed = await desktop.get(
            "/ui-api/v1/backend/section",
            params={"surface_kind": "web-browser"},
            headers={"Authorization": f"Bearer {token.read()}"},
        )
        devices = listed.json()["access"]["devices"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=_FUNNEL_ORIGIN,
    ) as phone:
        admitted = await phone.get(f"/ui-api/v1/auth/pairing/{pairing_id}")
        assert admitted.status_code == 204
        cookie = next(iter(phone.cookies.jar))
        cookie_value = cookie.value
        device_id = devices[-1]["device_id"]
        assert cookie_value is not None
        assert isinstance(device_id, str)
        return cookie_value, device_id


@pytest.mark.parametrize(
    "invalid_material", [b"!", b"\xe9"], ids=["ascii", "non-ascii"]
)
async def test_malformed_device_cookie_is_unauthenticated(
    tmp_path: Path, invalid_material: bytes
) -> None:
    instance = tmp_path / "instance"
    app = create_test_http_app(instance, authority_reader=_FunnelAuthority())
    token = InstanceApiToken(instance)
    async with app.router.lifespan_context(app):
        cookie, _device_id = await _pair_phone(app=app, token=token, key="malformed")
        malformed_cookie = cookie[:-1].encode("ascii") + invalid_material
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url=_FUNNEL_ORIGIN,
        ) as phone:
            refused = await phone.get(
                "/ui-api/v1/auth/session",
                headers=[(b"cookie", b"perdura_dashboard_8443=" + malformed_cookie)],
            )
            assert refused.status_code == 401
            assert refused.json()["detail"]["code"] == "unauthenticated"
            admitted = await phone.get(
                "/ui-api/v1/auth/session",
                headers={"Cookie": f"perdura_dashboard_8443={cookie}"},
            )
            assert admitted.status_code == 204


async def test_a_session_of_a_host_on_another_port_does_not_replace_this_one(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"
    app = create_test_http_app(instance, authority_reader=_FunnelAuthority())
    token = InstanceApiToken(instance)
    async with app.router.lifespan_context(app):
        cookie, _device_id = await _pair_phone(app=app, token=token, key="ports")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url=_FUNNEL_ORIGIN,
        ) as browser:
            # One browser holds this Host's session and another Host's, which
            # the same host name on port 9443 set after it.
            both = await browser.get(
                "/ui-api/v1/auth/session",
                headers={
                    "Cookie": (
                        f"perdura_dashboard_8443={cookie}; "
                        "perdura_dashboard_9443=session-of-another-host"
                    )
                },
            )
            assert both.status_code == 204
            other_only = await browser.get(
                "/ui-api/v1/auth/session",
                headers={"Cookie": f"perdura_dashboard_9443={cookie}"},
            )
            assert other_only.status_code == 401


async def test_revoking_one_device_leaves_the_other(tmp_path: Path) -> None:
    instance = tmp_path / "instance"
    app = create_test_http_app(instance, authority_reader=_FunnelAuthority())
    token = InstanceApiToken(instance)
    async with app.router.lifespan_context(app):
        first_cookie, first_id = await _pair_phone(app=app, token=token, key="first")
        second_cookie, _second_id = await _pair_phone(
            app=app, token=token, key="second"
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_LOCAL_ORIGIN,
        ) as desktop:
            revoked = await desktop.post(
                f"/ui-api/v1/backend/devices/{first_id}/revoke",
                headers={
                    "Authorization": f"Bearer {token.read()}",
                    "Idempotency-Key": "revoke-first",
                    "X-Request-ID": "revoke-first",
                },
            )
            assert revoked.status_code == 200
            remaining = revoked.json()["devices"]
            assert len(remaining) == 1
            assert remaining[0]["device_id"] != first_id
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_FUNNEL_ORIGIN,
            cookies=httpx.Cookies({"perdura_dashboard_8443": first_cookie}),
        ) as phone:
            refused = await phone.get(
                "/ui-api/v1/backend/section",
                params={"surface_kind": "web-browser"},
            )
            assert refused.status_code == 401
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_FUNNEL_ORIGIN,
            cookies=httpx.Cookies({"perdura_dashboard_8443": second_cookie}),
        ) as phone:
            kept = await phone.get(
                "/ui-api/v1/backend/section",
                params={"surface_kind": "web-browser"},
            )
            assert kept.status_code == 200


@pytest.mark.parametrize("surface_kind", ["web-browser", "desktop-app"])
async def test_authorized_registry_is_independent_of_surface_and_user_agent(
    tmp_path: Path, surface_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client_installed = True
    monkeypatch.setattr(
        runtime_queries, "remote_access_client_installed", lambda: client_installed
    )
    instance = tmp_path / "instance"
    app = create_test_http_app(instance, authority_reader=_FunnelAuthority())
    token = InstanceApiToken(instance)
    async with app.router.lifespan_context(app):
        first_cookie, first_id = await _pair_phone(
            app=app, token=token, key="parity-first"
        )
        _second_cookie, second_id = await _pair_phone(
            app=app, token=token, key="parity-second"
        )
        client_installed = False
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=_LOCAL_ORIGIN
        ) as desktop:
            response = await desktop.get(
                "/ui-api/v1/backend/section",
                params={"surface_kind": surface_kind},
                headers={"Authorization": f"Bearer {token.read()}"},
            )
            assert response.status_code == 200
            local_access = response.json()["access"]
            assert local_access["can_manage_devices"] is True
            assert local_access["phase"] == "unavailable"
            expected_ids = {first_id, second_id}
            assert {
                item["device_id"] for item in local_access["devices"]
            } == expected_ids
            assert local_access["pairing"] is None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_FUNNEL_ORIGIN,
            cookies=httpx.Cookies({"perdura_dashboard_8443": first_cookie}),
        ) as paired:
            for user_agent in ("PhoneBrowser/1", "DesktopBrowser/1"):
                response = await paired.get(
                    "/ui-api/v1/backend/section",
                    params={"surface_kind": surface_kind},
                    headers={"User-Agent": user_agent},
                )
                assert response.status_code == 200
                access = response.json()["access"]
                assert {item["device_id"] for item in access["devices"]} == expected_ids
                assert [
                    (item["device_id"], item["label"], item["created_at"])
                    for item in access["devices"]
                ] == [
                    (item["device_id"], item["label"], item["created_at"])
                    for item in local_access["devices"]
                ]
                assert all(
                    set(item) == {"device_id", "label", "created_at", "last_seen_at"}
                    for item in access["devices"]
                )
                assert access["paired_device"]["device_id"] == first_id
                assert access["can_manage_devices"] is False
                assert access["pairing"] is None
                assert access["authorization_url"] is None
                assert access["primary_action"] is None
            forbidden_mutations = (
                (f"/ui-api/v1/backend/devices/{second_id}/revoke", None),
                (
                    f"/ui-api/v1/backend/devices/{second_id}/rename",
                    {"label": "Changed remotely"},
                ),
                ("/ui-api/v1/backend/pairing/not-pending/allow", None),
                ("/ui-api/v1/auth/pairing-codes", None),
            )
            for index, (url, body) in enumerate(forbidden_mutations):
                refused = await paired.post(
                    url, json=body, headers={"Idempotency-Key": f"refused-{index}"}
                )
                assert refused.status_code == 403


async def test_pairing_code_is_single_use_and_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_000.0
    monkeypatch.setattr(credential_module, "monotonic", lambda: now)
    instance = tmp_path / "instance"
    app = create_test_http_app(instance, authority_reader=_FunnelAuthority())
    token = InstanceApiToken(instance)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_LOCAL_ORIGIN,
        ) as desktop:
            issued = await desktop.post(
                "/ui-api/v1/auth/pairing-codes",
                headers={
                    "Authorization": f"Bearer {token.read()}",
                    "Idempotency-Key": "issue-expired",
                    "X-Request-ID": "issue-expired",
                },
            )
            code = _code_from_dashboard_url(issued.json()["dashboard_url"])

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_FUNNEL_ORIGIN,
        ) as phone:
            first = await phone.post(
                "/ui-api/v1/auth/pairing",
                json={"code": code},
                headers={
                    "Idempotency-Key": "reuse-first",
                    "X-Request-ID": "reuse-first",
                },
            )
            assert first.status_code == 200
            assert first.json()["expires_in_seconds"] == 600
            reused = await phone.post(
                "/ui-api/v1/auth/pairing",
                json={"code": code},
                headers={
                    "Idempotency-Key": "reuse-second",
                    "X-Request-ID": "reuse-second",
                },
            )
            assert reused.status_code == 401

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_LOCAL_ORIGIN,
        ) as desktop:
            issued_again = await desktop.post(
                "/ui-api/v1/auth/pairing-codes",
                headers={
                    "Authorization": f"Bearer {token.read()}",
                    "Idempotency-Key": "issue-later",
                    "X-Request-ID": "issue-later",
                },
            )
            later_code = _code_from_dashboard_url(issued_again.json()["dashboard_url"])
        now = 1_000.0 + 601.0
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_FUNNEL_ORIGIN,
        ) as phone:
            expired_pending = await phone.get(
                f"/ui-api/v1/auth/pairing/{first.json()['pairing_id']}"
            )
            assert expired_pending.status_code == 401
            assert list(phone.cookies.jar) == []
            expired = await phone.post(
                "/ui-api/v1/auth/pairing",
                json={"code": later_code},
                headers={
                    "Idempotency-Key": "expired-code",
                    "X-Request-ID": "expired-code",
                },
            )
            assert expired.status_code == 401


async def test_denied_pairing_mints_no_cookie(tmp_path: Path) -> None:
    instance = tmp_path / "instance"
    app = create_test_http_app(instance, authority_reader=_FunnelAuthority())
    token = InstanceApiToken(instance)
    async with app.router.lifespan_context(app):
        authority = host_server_state(app).api_token
        assert isinstance(authority, InstanceApiToken)
        code, _display = authority.issue_pairing_code()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_FUNNEL_ORIGIN,
        ) as phone:
            pending = await phone.post(
                "/ui-api/v1/auth/pairing",
                json={"code": code},
                headers={
                    "Idempotency-Key": "deny-begin",
                    "X-Request-ID": "deny-begin",
                },
            )
            pairing_id = pending.json()["pairing_id"]

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_LOCAL_ORIGIN,
        ) as desktop:
            denied = await desktop.post(
                f"/ui-api/v1/backend/pairing/{pairing_id}/deny",
                headers={
                    "Authorization": f"Bearer {token.read()}",
                    "Idempotency-Key": "deny-pairing",
                    "X-Request-ID": "deny-pairing",
                },
            )
            assert denied.status_code == 204
            requests = await desktop.get(
                "/ui-api/v1/backend/pairing",
                headers={"Authorization": f"Bearer {token.read()}"},
            )
            assert requests.json() == []

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=_FUNNEL_ORIGIN,
        ) as phone:
            poll = await phone.get(f"/ui-api/v1/auth/pairing/{pairing_id}")
            assert poll.status_code == 401
            assert list(phone.cookies.jar) == []
