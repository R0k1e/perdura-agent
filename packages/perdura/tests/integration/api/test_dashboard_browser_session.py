from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.http_app import create_test_http_app
from helpers.served_http_app import serve_http_app
from perdura.infra.persistence.security import api_token as credential_module
from perdura.infra.persistence.security.api_token import InstanceApiToken
from playwright.async_api import async_playwright

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]


@pytest.mark.parametrize("idempotency_key", [None, "", " ", "x" * 129])
async def test_sign_in_mutations_require_valid_identity_before_changing_credentials(
    tmp_path: Path, idempotency_key: str | None
) -> None:
    instance = tmp_path / "instance"
    app = create_test_http_app(instance)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://perdura.test"
        ) as browser,
    ):
        bearer = {"Authorization": f"Bearer {InstanceApiToken(instance).read()}"}
        identity = (
            {} if idempotency_key is None else {"Idempotency-Key": idempotency_key}
        )
        refused_issue = await browser.post(
            "/ui-api/v1/auth/sign-in-codes", headers={**bearer, **identity}
        )
        assert refused_issue.status_code == 400
        assert refused_issue.json()["detail"]["code"] == "validation"
        issued = await browser.post(
            "/ui-api/v1/auth/sign-in-codes",
            headers={**bearer, "Idempotency-Key": "issue-code"},
        )
        assert issued.status_code == 200
        refused_exchange = await browser.post(
            "/ui-api/v1/auth/session", json=issued.json(), headers=identity
        )
        assert refused_exchange.status_code == 400
        assert refused_exchange.json()["detail"]["code"] == "validation"
        assert list(browser.cookies.jar) == []
        exchanged = await browser.post(
            "/ui-api/v1/auth/session",
            json=issued.json(),
            headers={"Idempotency-Key": "exchange-code"},
        )
        assert exchanged.status_code == 204
        assert (await browser.get("/ui-api/v1/auth/session")).status_code == 204


async def test_browser_sign_in_cookie_survives_reopening_and_requires_no_bearer(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "instance")
    async with app.router.lifespan_context(app):
        bearer = {
            "Authorization": f"Bearer {InstanceApiToken(tmp_path / 'instance').read()}"
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
            headers={"Idempotency-Key": "browser-sign-in"},
        ) as browser:
            issued = await browser.post("/ui-api/v1/auth/sign-in-codes", headers=bearer)
            assert issued.status_code == 200
            exchanged = await browser.post(
                "/ui-api/v1/auth/session", json={"code": issued.json()["code"]}
            )
            assert exchanged.status_code == 204
            cookie = next(iter(browser.cookies.jar))
            assert cookie.path == "/ui-api/v1"
            assert cookie.expires is not None
            assert cookie.has_nonstandard_attr("HttpOnly")
            assert cookie.get_nonstandard_attr("SameSite") == "strict"
            retained_cookies = httpx.Cookies(browser.cookies)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
            headers={"Idempotency-Key": "browser-sign-in"},
            cookies=retained_cookies,
        ) as reopened:
            dashboard = await reopened.get(
                "/ui-api/v1/backend/section?surface_kind=web-browser"
            )
            assert dashboard.status_code == 200
            schema_download = await reopened.get("/ui-api/v1/openapi.json")
            assert schema_download.status_code == 200
            updated = await reopened.patch(
                "/ui-api/v1/settings/instance",
                json={"profile": {"user_timezone": "UTC"}},
                headers={"Idempotency-Key": "cookie-settings"},
            )
            assert updated.status_code == 200
            public = await reopened.get(
                "/api/v1/filesystem/directories",
                headers={"Cookie": f"{cookie.name}={cookie.value}"},
            )
            assert public.status_code == 401
            assert public.json()["detail"]["code"] == "unauthenticated"
            cookie_as_bearer = await reopened.get(
                "/api/v1/openapi.json",
                headers={"Authorization": f"Bearer {cookie.value}"},
            )
            assert cookie_as_bearer.status_code == 401


async def test_sign_in_code_is_single_use_expires_and_obeys_origin_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1000.0
    monkeypatch.setattr(credential_module, "monotonic", lambda: now)
    app = create_test_http_app(tmp_path / "instance")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
            headers={"Idempotency-Key": "browser-sign-in"},
        ) as browser,
    ):
        bearer = {
            "Authorization": f"Bearer {InstanceApiToken(tmp_path / 'instance').read()}"
        }
        anonymous_issue = await browser.post("/ui-api/v1/auth/sign-in-codes")
        assert anonymous_issue.status_code == 401
        issued = await browser.post("/ui-api/v1/auth/sign-in-codes", headers=bearer)
        code = issued.json()
        forbidden_origin = await browser.post(
            "/ui-api/v1/auth/session",
            json=code,
            headers={"Origin": "https://unrelated.example"},
        )
        assert forbidden_origin.status_code == 403
        forbidden_host = await browser.post(
            "/ui-api/v1/auth/session",
            json=code,
            headers={"Host": "unrelated.example"},
        )
        assert forbidden_host.status_code == 403
        exchanged = await browser.post("/ui-api/v1/auth/session", json=code)
        assert exchanged.status_code == 204
        reused = await browser.post("/ui-api/v1/auth/session", json=code)
        assert reused.status_code == 401
        cookie_issue = await browser.post("/ui-api/v1/auth/sign-in-codes")
        assert cookie_issue.status_code == 401
        invalid_bearer = await browser.get(
            "/ui-api/v1/auth/session",
            headers={"Authorization": "Bearer wrong"},
        )
        assert invalid_bearer.status_code == 401
        pending = await browser.post("/ui-api/v1/auth/sign-in-codes", headers=bearer)
        now += 60.0
        expired = await browser.post("/ui-api/v1/auth/session", json=pending.json())
        assert expired.status_code == 401
        assert expired.json()["detail"]["code"] == "unauthenticated"


async def test_cookie_survives_host_restart_until_token_rotation(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"
    first_app = create_test_http_app(instance)
    async with (
        first_app.router.lifespan_context(first_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=first_app),
            base_url="http://perdura.test",
            headers={"Idempotency-Key": "browser-sign-in"},
        ) as browser,
    ):
        original_token = InstanceApiToken(instance).read()
        bearer = {"Authorization": f"Bearer {original_token}"}
        issued = await browser.post("/ui-api/v1/auth/sign-in-codes", headers=bearer)
        exchanged = await browser.post("/ui-api/v1/auth/session", json=issued.json())
        assert exchanged.status_code == 204
        retained_cookies = httpx.Cookies(browser.cookies)

    restarted_app = create_test_http_app(instance)
    async with (
        restarted_app.router.lifespan_context(restarted_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=restarted_app),
            base_url="http://perdura.test",
            headers={"Idempotency-Key": "browser-sign-in"},
            cookies=retained_cookies,
        ) as browser,
    ):
        resumed = await browser.get("/ui-api/v1/auth/session")
        assert resumed.status_code == 204
        pending = await browser.post("/ui-api/v1/auth/sign-in-codes", headers=bearer)
        rotated = await browser.post(
            "/api/v1/auth/token:rotate",
            headers={**bearer, "Idempotency-Key": "browser-session-rotation"},
        )
        assert rotated.status_code == 204
        refused = await browser.get("/ui-api/v1/auth/session")
        assert refused.status_code == 401
        refused_code = await browser.post(
            "/ui-api/v1/auth/session", json=pending.json()
        )
        assert refused_code.status_code == 401
        refused_bearer = await browser.get("/ui-api/v1/auth/session", headers=bearer)
        assert refused_bearer.status_code == 401
        replacement = {"Authorization": f"Bearer {InstanceApiToken(instance).read()}"}
        reissued = await browser.post(
            "/ui-api/v1/auth/sign-in-codes", headers=replacement
        )
        reconnected = await browser.post(
            "/ui-api/v1/auth/session", json=reissued.json()
        )
        assert reconnected.status_code == 204
        assert (await browser.get("/ui-api/v1/auth/session")).status_code == 204


async def test_real_browser_retains_sign_in_across_browser_restart(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"
    app = create_test_http_app(instance)
    async with app.router.lifespan_context(app), serve_http_app(app) as origin:
        bearer = {"Authorization": f"Bearer {InstanceApiToken(instance).read()}"}
        async with httpx.AsyncClient(
            base_url=origin, headers={"Idempotency-Key": "browser-sign-in"}
        ) as owner:
            issued = await owner.post("/ui-api/v1/auth/sign-in-codes", headers=bearer)
            code = issued.json()["code"]
            async with async_playwright() as playwright:
                profile = tmp_path / "browser-profile"
                browser = await playwright.chromium.launch_persistent_context(profile)
                try:
                    page = await browser.new_page()
                    await page.goto(f"{origin}/dashboard/ui#code={code}")
                    await page.locator(".setup-first-run").wait_for(state="visible")
                    assert page.url == f"{origin}/dashboard/ui"
                    assert await page.evaluate("document.cookie") == ""
                finally:
                    await browser.close()

                reopened = await playwright.chromium.launch_persistent_context(profile)
                try:
                    page = await reopened.new_page()
                    await page.goto(f"{origin}/dashboard/ui")
                    await page.locator(".setup-first-run").wait_for(state="visible")
                    assert (
                        await page.evaluate(
                            "fetch('/ui-api/v1/auth/session').then(response => response.status)"
                        )
                        == 204
                    )
                    rotated = await owner.post(
                        "/api/v1/auth/token:rotate",
                        headers={**bearer, "Idempotency-Key": "real-browser-rotation"},
                    )
                    assert rotated.status_code == 204
                    await page.reload()
                    await (
                        page.locator(".api-sign-in-card")
                        .get_by_role("status")
                        .wait_for(state="visible")
                    )
                    assert await page.locator("input, textarea, form").count() == 0
                    replacement = {
                        "Authorization": f"Bearer {InstanceApiToken(instance).read()}"
                    }
                    reissued = await owner.post(
                        "/ui-api/v1/auth/sign-in-codes", headers=replacement
                    )
                    await page.goto(
                        f"{origin}/dashboard/ui#code={reissued.json()['code']}"
                    )
                    await page.locator(".setup-first-run").wait_for(state="visible")
                    assert page.url == f"{origin}/dashboard/ui"
                finally:
                    await reopened.close()
