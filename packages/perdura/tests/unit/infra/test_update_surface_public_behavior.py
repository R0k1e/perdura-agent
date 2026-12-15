from __future__ import annotations

from importlib.metadata import PackageNotFoundError

import anyio
import pytest
from perdura.contracts.update_surface import ProductSurfaceKind, ProductUpdateStatus
from perdura.infra import update_surface


class _Response:
    def __init__(
        self, status: int, payload: bytes, headers: dict[str, str] | None = None
    ) -> None:
        self.status = status
        self._payload = payload
        self._headers = {
            key.casefold(): value for key, value in (headers or {}).items()
        }

    def read(self) -> bytes:
        return self._payload

    def getheader(self, name: str) -> str | None:
        return self._headers.get(name.casefold())


class _Connection:
    response = _Response(200, b"[]")
    requested: tuple[str, str] | None = None
    closed = False

    def __init__(self, _host: str, timeout: int) -> None:
        assert timeout == 10

    def request(self, method: str, path: str, *, headers: dict[str, str]) -> None:
        assert headers["User-Agent"] == "perdura-update-surface"
        type(self).requested = (method, path)

    def getresponse(self) -> _Response:
        return type(self).response

    def close(self) -> None:
        type(self).closed = True


class _FailingConnection(_Connection):
    failure: BaseException = TimeoutError()

    def request(self, method: str, path: str, *, headers: dict[str, str]) -> None:
        del method, path, headers
        raise type(self).failure


@pytest.mark.parametrize("surface_kind", tuple(ProductSurfaceKind))
def test_every_surface_kind_upgrades_through_a_guided_plan(
    monkeypatch: pytest.MonkeyPatch,
    surface_kind: ProductSurfaceKind,
) -> None:
    monkeypatch.setattr(update_surface, "package_version", lambda _name: "1.0.0")
    _Connection.response = _Response(
        200,
        b'[{"tag_name":"v2.0.0","draft":false,"prerelease":false}]',
    )
    monkeypatch.setattr(update_surface, "HTTPSConnection", _Connection)

    summary = update_surface.build_product_update_summary(
        surface_kind,
        current_backend_version="1.0.0",
    )

    assert summary.status == "available"
    assert summary.latest_product_version == "2.0.0"
    assert summary.guided_upgrade.steps


def test_the_desktop_app_upgrades_by_downloading_the_next_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update_surface, "package_version", lambda _name: "1.0.0")
    _Connection.response = _Response(
        200,
        b'[{"tag_name":"v2.0.0","draft":false,"prerelease":false}]',
    )
    monkeypatch.setattr(update_surface, "HTTPSConnection", _Connection)

    summary = update_surface.build_product_update_summary(
        ProductSurfaceKind.DESKTOP_APP,
        current_backend_version="1.0.0",
    )

    assert (
        summary.guided_upgrade.primary_url == update_surface.PERDURA_RELEASES_PAGE_URL
    )
    assert summary.guided_upgrade.primary_command == (
        update_surface.PERDURA_DESKTOP_QUARANTINE_COMMAND
    )


def test_latest_version_has_no_environment_override() -> None:
    assert not hasattr(update_surface, "PERDURA_UPDATE_LATEST_VERSION_ENV")


def test_update_summary_reports_up_to_date_and_unknown_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update_surface, "package_version", lambda _name: "2.0.0")
    _Connection.response = _Response(
        200,
        b'[{"tag_name":"v1.0.0","draft":false,"prerelease":false}]',
    )
    monkeypatch.setattr(update_surface, "HTTPSConnection", _Connection)
    current = update_surface.build_product_update_summary(
        ProductSurfaceKind.CLI,
        current_backend_version=None,
    )
    assert current.status == "up-to-date"
    assert "up to date" in current.detail

    monkeypatch.setattr(update_surface, "package_version", lambda _name: "unknown")
    unknown = update_surface.build_product_update_summary(
        ProductSurfaceKind.CLI,
        current_backend_version=None,
    )
    assert unknown.status == "unknown"


@pytest.mark.parametrize(
    ("status", "payload", "expected", "succeeded"),
    (
        (
            200,
            b'[{"tag_name":"v1.0.0","draft":false,"prerelease":false},{"tag_name":"2.1.0","draft":false,"prerelease":false},{"tag_name":"junk","draft":false,"prerelease":false}]',
            "2.1.0",
            True,
        ),
        (200, b"[]", None, True),
        (404, b"{}", None, True),
        (200, b'[{"missing":"name"}]', None, False),
        (503, b"{}", None, False),
    ),
)
def test_latest_version_resolves_remote_release_contract(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    payload: bytes,
    expected: str | None,
    succeeded: bool,
) -> None:
    monkeypatch.setattr(update_surface.time, "sleep", lambda _seconds: None)
    _Connection.response = _Response(status, payload)
    _Connection.requested = None
    _Connection.closed = False
    monkeypatch.setattr(update_surface, "HTTPSConnection", _Connection)

    release = update_surface.lookup_latest_release()

    assert release.latest_product_version == expected
    assert release.succeeded is succeeded
    assert _Connection.closed


@pytest.mark.parametrize("status, payload", ((404, b"{}"), (200, b"[]")))
def test_a_repository_with_no_published_release_is_unpublished(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    payload: bytes,
) -> None:
    monkeypatch.setattr(update_surface.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(update_surface, "package_version", lambda _name: "0.1.0")
    _Connection.response = _Response(status, payload)
    monkeypatch.setattr(update_surface, "HTTPSConnection", _Connection)

    summary = update_surface.build_product_update_summary(
        ProductSurfaceKind.CLI,
        current_backend_version="0.1.0",
    )

    assert summary.status is ProductUpdateStatus.UNPUBLISHED
    assert summary.latest_product_version is None


@pytest.mark.parametrize("status", (403, 429, 503))
def test_a_failed_release_lookup_stays_unknown(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    monkeypatch.setattr(update_surface.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(update_surface, "package_version", lambda _name: "0.1.0")
    _Connection.response = _Response(status, b"{}")
    monkeypatch.setattr(update_surface, "HTTPSConnection", _Connection)

    summary = update_surface.build_product_update_summary(
        ProductSurfaceKind.CLI,
        current_backend_version="0.1.0",
    )

    assert summary.status is ProductUpdateStatus.UNKNOWN
    assert summary.latest_product_version is None


@pytest.mark.parametrize(
    ("failure", "detail_fragment"),
    (
        (TimeoutError(), "request timed out"),
        (OSError("offline"), "offline"),
    ),
)
def test_latest_version_normalizes_remote_failures(
    monkeypatch: pytest.MonkeyPatch,
    failure: BaseException,
    detail_fragment: str,
) -> None:
    monkeypatch.setattr(update_surface.time, "sleep", lambda _seconds: None)
    _FailingConnection.failure = failure
    _FailingConnection.closed = False
    monkeypatch.setattr(update_surface, "HTTPSConnection", _FailingConnection)

    release = update_surface.lookup_latest_release()

    assert release.latest_product_version is None
    assert not release.succeeded
    assert detail_fragment in release.detail
    assert _FailingConnection.closed


def test_update_resolution_handles_missing_distribution_and_invalid_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(_name: str) -> str:
        raise PackageNotFoundError

    monkeypatch.setattr(update_surface, "package_version", missing)
    assert update_surface.resolve_product_version() == "unknown"

    monkeypatch.setattr(
        update_surface, "PERDURA_RELEASES_API_URL", "http://example.test/releases"
    )
    release = update_surface.lookup_latest_release()
    assert release.latest_product_version is None
    assert "HTTPS URL" in release.detail


@pytest.mark.parametrize(("status", "requests"), ((403, 1), (429, 1), (503, 3)))
def test_a_client_error_ends_the_lookup_and_a_server_error_is_attempted_again(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    requests: int,
) -> None:
    sent: list[str] = []

    class _Counting(_Connection):
        def request(self, method: str, path: str, *, headers: dict[str, str]) -> None:
            del headers
            sent.append(f"{method} {path}")

    monkeypatch.setattr(update_surface.time, "sleep", lambda _seconds: None)
    _Connection.response = _Response(status, b"{}")
    monkeypatch.setattr(update_surface, "HTTPSConnection", _Counting)

    release = update_surface.lookup_latest_release()

    assert not release.succeeded
    assert len(sent) == requests


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _ScriptedLookups:
    def __init__(self, *answers: update_surface.ReleaseLookup) -> None:
        self._answers = list(answers)
        self.calls = 0

    def __call__(self) -> update_surface.ReleaseLookup:
        self.calls += 1
        return self._answers.pop(0)


def _found(version: str) -> update_surface.ReleaseLookup:
    return update_surface.ReleaseLookup(
        succeeded=True, latest_product_version=version, detail="found"
    )


_FAILED = update_surface.ReleaseLookup(
    succeeded=False, latest_product_version=None, detail="HTTP 403"
)


async def _latest(provider: update_surface.RecentReleaseLookup) -> str | None:
    summary = await provider(
        ProductSurfaceKind.WEB_BROWSER, current_backend_version=None
    )
    return summary.latest_product_version


@pytest.mark.anyio
async def test_a_successful_lookup_answers_queries_for_six_hours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update_surface, "package_version", lambda _name: "1.0.0")
    clock = _Clock()
    lookups = _ScriptedLookups(_found("2.0.0"), _found("3.0.0"))
    provider = update_surface.RecentReleaseLookup(lookup=lookups, clock=clock)

    first = await _latest(provider)
    clock.now += update_surface.RELEASE_LOOKUP_REUSE_SECONDS - 1
    reused = await _latest(provider)
    clock.now += 1
    refreshed = await _latest(provider)

    assert (first, reused, refreshed) == ("2.0.0", "2.0.0", "3.0.0")


@pytest.mark.anyio
async def test_a_failed_lookup_is_answered_for_fifteen_minutes_then_looked_up_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update_surface, "package_version", lambda _name: "1.0.0")
    clock = _Clock()
    lookups = _ScriptedLookups(_FAILED, _found("2.0.0"))
    provider = update_surface.RecentReleaseLookup(lookup=lookups, clock=clock)

    failed = await provider(ProductSurfaceKind.CLI, current_backend_version=None)
    clock.now += update_surface.FAILED_RELEASE_LOOKUP_HOLD_SECONDS - 1
    held = await provider(ProductSurfaceKind.CLI, current_backend_version=None)
    clock.now += 1
    recovered = await _latest(provider)

    assert failed.status == held.status == "unknown"
    assert recovered == "2.0.0"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "headers", "body", "hold"),
    [
        (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "2900"}, b"{}", 1900),
        (
            429,
            {
                "Retry-After": "1800",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "2200",
            },
            b"{}",
            1800,
        ),
        (429, {"Retry-After": "invalid"}, b"{}", 900),
        (403, {}, b'{"message":"You have exceeded a secondary rate limit."}', 900),
    ],
)
async def test_a_rate_limited_update_check_respects_the_remote_retry_window(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    headers: dict[str, str],
    body: bytes,
    hold: int,
) -> None:
    clock = _Clock()
    monkeypatch.setattr(update_surface.time, "time", lambda: 1000.0)
    monkeypatch.setattr(update_surface, "package_version", lambda _name: "1.0.0")
    _Connection.response = _Response(status, body, headers)
    monkeypatch.setattr(update_surface, "HTTPSConnection", _Connection)
    provider = update_surface.RecentReleaseLookup(clock=clock)

    limited = await provider(
        ProductSurfaceKind.WEB_BROWSER, current_backend_version=None
    )
    assert limited.status is ProductUpdateStatus.UNKNOWN
    assert f"HTTP {status}" in limited.detail
    assert str(hold) in limited.detail
    _Connection.response = _Response(
        200, b'[{"tag_name":"v2.0.0","draft":false,"prerelease":false}]'
    )
    clock.now += hold - 1
    assert (
        await provider(ProductSurfaceKind.WEB_BROWSER, current_backend_version=None)
    ) == limited
    clock.now += 1
    assert await _latest(provider) == "2.0.0"


@pytest.mark.anyio
async def test_an_expired_success_followed_by_a_failure_reports_the_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update_surface, "package_version", lambda _name: "1.0.0")
    clock = _Clock()
    lookups = _ScriptedLookups(_found("2.0.0"), _FAILED)
    provider = update_surface.RecentReleaseLookup(lookup=lookups, clock=clock)

    await _latest(provider)
    clock.now += update_surface.RELEASE_LOOKUP_REUSE_SECONDS
    after_expiry = await provider(
        ProductSurfaceKind.WEB_BROWSER, current_backend_version=None
    )

    assert after_expiry.status == "unknown"
    assert after_expiry.latest_product_version is None


@pytest.mark.anyio
async def test_concurrent_queries_share_one_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update_surface, "package_version", lambda _name: "1.0.0")
    lookups = _ScriptedLookups(_found("2.0.0"))
    provider = update_surface.RecentReleaseLookup(lookup=lookups, clock=_Clock())
    answers: list[str | None] = []

    async def query() -> None:
        answers.append(await _latest(provider))

    async with anyio.create_task_group() as group:
        for _ in range(5):
            group.start_soon(query)

    assert answers == ["2.0.0"] * 5
